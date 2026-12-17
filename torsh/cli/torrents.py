"""Torrent commands: the day-to-day verbs."""

from __future__ import annotations

import fnmatch
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import rich_click as click

from .. import config as config_mod
from .. import ipc
from .._theme import PRIORITY_WORDS, QUEUE_MOVES
from ..select import GROUPS, SORT_KEYS, SelectorError
from ..units import fmt_limit, fmt_size, parse_size
from . import render
from .common import client, handle_errors, hashes, pick, pick_one, summarize

# Straight from the selector registry — `--status` and a bare selector word
# must never drift apart.
STATUS_CHOICES = list(GROUPS)

# Re-exported from torsh._theme so tests and callers can inspect the CLI
# vocabularies without importing torsh.engine (or libtorrent).
__all__ = ["PRIORITY_WORDS", "QUEUE_MOVES", "STATUS_CHOICES"]


def _expand_uri(uri: str) -> str:
    """Local paths become absolute — the daemon has its own cwd."""
    cleaned = uri.strip()
    if cleaned.lower().startswith(("magnet:", "http://", "https://")):
        return cleaned
    expanded = os.path.expanduser(cleaned)
    if Path(expanded).exists():
        return os.path.abspath(expanded)
    return cleaned


def _prepare_add_uri(uri: str) -> str:
    """Validate and expand a URI before sending it to the daemon."""
    cleaned = uri.strip()
    if not cleaned:
        raise SelectorError("empty URI")
    if cleaned.lower().startswith(("magnet:", "http://", "https://")):
        return cleaned
    expanded = os.path.expanduser(cleaned)
    path = Path(expanded)
    if path.is_dir():
        raise SelectorError(f"expected a .torrent file or URI, got a directory: {cleaned}")
    if path.exists():
        return os.path.abspath(expanded)
    if cleaned.lower().endswith(".torrent"):
        raise SelectorError(f"torrent file not found: {cleaned}")
    return cleaned


def _expand_dir(directory: str | None) -> str | None:
    """`-d isos` means ./isos from the user's shell, not the daemon's cwd."""
    if directory is None:
        return None
    return os.path.abspath(os.path.expanduser(directory))


def _read_stdin_uris() -> list[str]:
    """`torsh add -` — one URI per line (ignoring blanks and # comments)."""
    if sys.stdin is None or sys.stdin.isatty():
        raise SelectorError("`-` reads URIs from stdin, but stdin is a terminal")
    result: list[str] = []
    for raw in sys.stdin:
        line = raw.strip()
        if line and not line.startswith("#"):
            result.append(line)
    return result


def _filter_torrents(torrents: list[dict[str, Any]], query: str | None, status: str) -> list[dict[str, Any]]:
    result = torrents
    if status != "all":
        result = [t for t in result if GROUPS[status](t)]
    if query:
        needle = query.lower()
        result = [t for t in result if needle in t["name"].lower() or t["hash"].lower().startswith(needle)]
    return result


def _sorted_filtered(
    torrents: list[dict[str, Any]], query: str | None, status: str, sort: str, reverse: bool
) -> list[dict[str, Any]]:
    filtered = _filter_torrents(torrents, query, status)
    return sorted(filtered, key=SORT_KEYS[sort], reverse=reverse)


# ---------------------------------------------------------------------------
# add / ls / get
# ---------------------------------------------------------------------------


@click.command()
@click.argument("uris", nargs=-1, required=True, metavar="URI...")
@click.option("--dir", "-d", "directory", default=None, help="Download directory for these torrents.")
@click.option("--paused/--no-paused", default=None, help="Add paused (or force start, overriding config).")
@click.option(
    "--sequential/--no-sequential",
    "-s",
    default=None,
    help="Stream-friendly piece order (overrides config).",
)
@click.option("--json", "as_json", is_flag=True, help="Print the added torrents as JSON.")
@handle_errors
def add(
    uris: tuple[str, ...],
    directory: str | None,
    paused: bool | None,
    sequential: bool | None,
    as_json: bool,
) -> None:
    """Add torrents: magnet links, .torrent files, URLs or infohashes.

    A lone [bold]-[/] reads one URI per line from stdin.

    \b
    Examples:
      torsh add magnet:?xt=urn:btih:…
      torsh add ubuntu.torrent fedora.torrent -d ~/isos
      torsh add https://example.org/arch.torrent --sequential
      cat magnets.txt | torsh add -
    """
    if "-" in uris:
        uris = tuple(u for u in uris if u != "-") + tuple(_read_stdin_uris())
        if not uris:
            raise SelectorError("nothing on stdin to add")
    resolved_dir = _expand_dir(directory)
    added, failed = _add_batch(uris, resolved_dir, paused, sequential, as_json)
    if as_json:
        render.emit_json(added)
    elif len(uris) > 1:
        tally = f"{len(added)} of {len(uris)} added"
        (render.warn if failed else render.ok)(tally)
    if failed:
        sys.exit(1)


def _add_batch(
    uris: tuple[str, ...],
    directory: str | None,
    paused: bool | None,
    sequential: bool | None,
    as_json: bool,
) -> tuple[list[dict[str, Any]], int]:
    added: list[dict[str, Any]] = []
    failed = 0
    with client() as cli:
        for uri in uris:
            try:
                prepared = _prepare_add_uri(uri)
                view = cli.call("add", uri=prepared, dir=directory, paused=paused, sequential=sequential)
                added.append(view)
                if not as_json:
                    extra = " [magenta](sequential)[/]" if view["sequential"] else ""
                    size = fmt_size(view["size"]) if view["has_metadata"] else "fetching metadata…"
                    name = render.safe_markup(view["name"])
                    render.ok(f"added [bold]{name}[/] [dim]#{view['id']} · {size}[/]" + extra)
            except (ipc.RpcError, SelectorError, ValueError) as exc:
                failed += 1
                render.fail(f"{render.safe_markup(uri)}: {render.safe_markup(str(exc))}")
    return added, failed


def _watch_interval(interval: float | None) -> float:
    if interval is not None:
        return interval
    hz = config_mod.load(create=False).ui.refresh_hz
    return 1.0 / hz if hz > 0 else 1.0


def _watch_json(
    cli: ipc.Client, query: str | None, status: str, sort: str, reverse: bool, sleep_s: float
) -> None:
    try:
        while True:
            torrents = _sorted_filtered(cli.call("list"), query, status, sort, reverse)
            print(json.dumps(torrents, ensure_ascii=False), flush=True)
            time.sleep(sleep_s)
    except KeyboardInterrupt:
        sys.exit(130)


def _watch_live(
    cli: ipc.Client, query: str | None, status: str, sort: str, reverse: bool, sleep_s: float
) -> None:
    from rich.live import Live

    def frame() -> Any:
        snap = cli.call("snapshot")
        torrents = _sorted_filtered(snap["torrents"], query, status, sort, reverse)
        return render.watch_view(torrents, snap["session"])

    with Live(frame(), console=render.console(), refresh_per_second=4) as live:
        try:
            while True:
                time.sleep(sleep_s)
                live.update(frame())
        except KeyboardInterrupt:
            sys.exit(130)


@click.command(name="ls")
@click.argument("query", required=False)
@click.option("--status", "-s", type=click.Choice(STATUS_CHOICES), default="all", help="Filter by state.")
@click.option("--sort", "-o", type=click.Choice(list(SORT_KEYS)), default="id", help="Sort column.")
@click.option("--reverse", "-r", is_flag=True, help="Reverse the sort order.")
@click.option("--watch", "-w", is_flag=True, help="Live-updating view (Ctrl+C to exit).")
@click.option(
    "--interval",
    type=click.FloatRange(min=0.1),
    default=None,
    help="Refresh interval in seconds for --watch.",
)
@click.option("--quiet", "-q", is_flag=True, help="Print only torrent IDs, one per line.")
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output.")
@handle_errors
def ls(
    query: str | None,
    status: str,
    sort: str,
    reverse: bool,
    watch: bool,
    interval: float | None,
    quiet: bool,
    as_json: bool,
) -> None:
    """List torrents (optionally filtered by a name or hash QUERY).

    \b
    Examples:
      torsh ls
      torsh ls ubuntu --status downloading
      torsh ls --sort down -r --watch
      torsh pause $(torsh ls ubuntu -q)
    """
    with client() as cli:
        if watch:
            sleep_s = _watch_interval(interval)
            if as_json:
                _watch_json(cli, query, status, sort, reverse, sleep_s)
            else:
                _watch_live(cli, query, status, sort, reverse, sleep_s)
            return

        torrents = _sorted_filtered(cli.call("list"), query, status, sort, reverse)

    if as_json:
        render.emit_json(torrents)
        return
    if quiet:
        for t in torrents:
            print(t["id"])
        return
    if not torrents:
        filtered = bool(query or status != "all")
        render.warn("no torrents match" if filtered else "no torrents yet — `torsh add <uri>`")
        return
    render.console().print(render.torrent_table(torrents))


def _is_complete(current: dict[str, Any]) -> bool:
    return bool(
        current["has_metadata"]
        and (
            current["status"] == "seeding"
            or (current["progress"] >= 1.0 and current["status"] not in {"checking", "error", "metadata"})
        )
    )


def _add_or_attach_for_get(
    cli: ipc.Client,
    uri: str,
    directory: str | None,
    sequential: bool | None,
    *,
    silent: bool,
) -> dict[str, Any]:
    try:
        view = cli.call(
            "add", uri=_prepare_add_uri(uri), dir=_expand_dir(directory), paused=False, sequential=sequential
        )
        if not silent:
            render.ok(f"added [bold]{render.safe_markup(view['name'])}[/]")
        return view
    except ipc.RpcError as exc:
        existing_hash = exc.data.get("hash") if exc.code == "duplicate" else None
        if not existing_hash:
            raise
        view = cli.call("get", hash=existing_hash)
        resumed_note = ""
        if view["status"] in {"paused", "queued"}:
            cli.call("resume", hashes=[existing_hash])
            resumed_note = " (resumed)"
        elif view["status"] == "checking":
            # A freshly added --paused torrent briefly reports "checking" while
            # checking resume data before settling into "paused"; resume it too.
            cli.call("resume", hashes=[existing_hash])
        if not silent:
            render.warn(f"already added{resumed_note} — watching [bold]{render.safe_markup(view['name'])}[/]")
        return view


def _progress_numbers(current: dict[str, Any], done: bool) -> tuple[int | None, int]:
    size = current["size"]
    if size:
        return size, current["done"]
    if current["has_metadata"]:
        return 1, 1 if done else 0
    return None, 0


def _watch_download_quiet(cli: ipc.Client, info_hash: str) -> None:
    try:
        while True:
            current = cli.call("get", hash=info_hash)
            if _is_complete(current):
                return
            if current["status"] == "error" and current["error"]:
                render.fail(render.safe_markup(current["error"]))
                sys.exit(1)
            time.sleep(0.5)
    except KeyboardInterrupt:
        sys.exit(130)


def _watch_download_progress(cli: ipc.Client, view: dict[str, Any]) -> None:
    from rich.progress import (
        BarColumn,
        DownloadColumn,
        Progress,
        SpinnerColumn,
        TextColumn,
        TimeRemainingColumn,
        TransferSpeedColumn,
    )

    info_hash = view["hash"]
    progress = Progress(
        SpinnerColumn(style=render.CYAN),
        TextColumn("[progress.description]{task.description}", justify="left"),
        BarColumn(bar_width=30, complete_style=render.CYAN, finished_style=render.GREEN),
        TextColumn("{task.percentage:>5.1f}%"),
        DownloadColumn(),
        TransferSpeedColumn(),
        TimeRemainingColumn(),
        console=render.econsole(),
        transient=False,
    )
    initial_label = render.safe_markup(render.safe_str(view["name"])[:36])
    with progress:
        task = progress.add_task(initial_label, total=view["size"] or None)
        try:
            while True:
                current = cli.call("get", hash=info_hash)
                done = _is_complete(current)
                label = render.safe_markup(render.safe_str(current["name"])[:36])
                if not current["has_metadata"]:
                    label = f"{label} [dim](metadata…)[/]"
                total, completed = _progress_numbers(current, done)
                progress.update(task, total=total, completed=completed, description=label)
                if done:
                    return
                if current["status"] == "error" and current["error"]:
                    progress.stop()
                    render.fail(render.safe_markup(current["error"]))
                    sys.exit(1)
                time.sleep(0.5)
        except KeyboardInterrupt:
            progress.stop()
            render.warn("detached — the download continues in the background (`torsh ls`)")
            sys.exit(130)


@click.command()
@click.argument("uri")
@click.option("--dir", "-d", "directory", default=None, help="Download directory.")
@click.option(
    "--sequential/--no-sequential",
    "-s",
    default=None,
    help="Stream-friendly piece order (overrides config).",
)
@click.option("--quiet", "-q", is_flag=True, help="Suppress progress; print only the completed path to stdout.")
@click.option("--json", "as_json", is_flag=True, help="Print the final torrent JSON to stdout on completion.")
@handle_errors
def get(uri: str, directory: str | None, sequential: bool | None, quiet: bool, as_json: bool) -> None:
    """Download one torrent in the foreground and exit when it completes.

    Ctrl+C leaves the download running in the daemon (`torsh ls` to check).

    \b
    Examples:
      torsh get magnet:?xt=urn:btih:…
      torsh get ubuntu.torrent -d ~/isos --sequential
      torsh get ubuntu.torrent -q
    """
    with client() as cli:
        view = _add_or_attach_for_get(cli, uri, directory, sequential, silent=quiet or as_json)
        if quiet or as_json:
            _watch_download_quiet(cli, view["hash"])
        else:
            _watch_download_progress(cli, view)
        final = cli.call("get", hash=view["hash"])

    completed_path = Path(final["save_path"]) / final["name"]
    if as_json:
        render.emit_json(final)
    elif quiet:
        print(completed_path)
    else:
        render.ok(f"done → [bold]{render.safe_markup(str(completed_path))}[/]")


# ---------------------------------------------------------------------------
# info / files / peers / trackers / magnet / path
# ---------------------------------------------------------------------------


@click.command()
@click.argument("selector")
@click.option("--json", "as_json", is_flag=True)
@handle_errors
def info(selector: str, as_json: bool) -> None:
    """Everything about one torrent (accepts id, name or hash)."""
    with client() as cli:
        torrent = pick_one(cli, selector)
        view = cli.call("get", hash=torrent["hash"])
    if as_json:
        render.emit_json(view)
        return
    render.console().print(render.detail_panel(view))


@click.command()
@click.argument("selector")
@click.option("--json", "as_json", is_flag=True)
@handle_errors
def files(selector: str, as_json: bool) -> None:
    """List a torrent's files with progress and priorities."""
    with client() as cli:
        torrent = pick_one(cli, selector)
        file_list = cli.call("files", hash=torrent["hash"])
    if as_json:
        render.emit_json(file_list)
        return
    if not file_list:
        render.warn("metadata not downloaded yet")
        return
    render.console().print(render.files_table(file_list))


@click.command()
@click.argument("selector")
@click.option("--json", "as_json", is_flag=True)
@handle_errors
def peers(selector: str, as_json: bool) -> None:
    """Show connected peers for a torrent."""
    with client() as cli:
        torrent = pick_one(cli, selector)
        peer_list = cli.call("peers", hash=torrent["hash"])
    if as_json:
        render.emit_json(peer_list)
        return
    if not peer_list:
        render.warn("no peers connected")
        return
    render.console().print(render.peers_table(peer_list))


@click.command()
@click.argument("selector")
@click.option("--add", "add_urls", multiple=True, metavar="URL", help="Add a tracker URL (repeatable).")
@click.option("--rm", "rm_urls", multiple=True, metavar="URL", help="Remove a tracker URL (repeatable).")
@click.option(
    "--tier", type=click.IntRange(min=0), default=0, show_default=True, help="Tier for added trackers."
)
@click.option("--json", "as_json", is_flag=True)
@handle_errors
def trackers(
    selector: str,
    add_urls: tuple[str, ...],
    rm_urls: tuple[str, ...],
    tier: int,
    as_json: bool,
) -> None:
    """Show or edit trackers for a torrent."""
    mutating = bool(add_urls or rm_urls)
    with client() as cli:
        torrent = pick_one(cli, selector)
        tracker_list: list[dict[str, Any]] = []
        for url in add_urls:
            tracker_list = cli.call("add_tracker", hash=torrent["hash"], url=url, tier=tier)
            if not as_json:
                render.ok(f"added tracker {render.safe_markup(url)}")
        for url in rm_urls:
            tracker_list = cli.call("remove_tracker", hash=torrent["hash"], url=url)
            if not as_json:
                render.ok(f"removed tracker {render.safe_markup(url)}")
        if not mutating:
            tracker_list = cli.call("trackers", hash=torrent["hash"])
    if as_json:
        render.emit_json(tracker_list)
        return
    if mutating:
        return
    if not tracker_list:
        render.warn("no trackers (DHT/PEX only)")
        return
    render.console().print(render.trackers_table(tracker_list))


@click.command()
@click.argument("selector")
@handle_errors
def magnet(selector: str) -> None:
    """Print the magnet URI for a torrent."""
    with client() as cli:
        torrent = pick_one(cli, selector)
        uri = cli.call("magnet", hash=torrent["hash"])
    print(uri)


@click.command()
@click.argument("selector")
@handle_errors
def path(selector: str) -> None:
    """Print the local filesystem path for a torrent."""
    with client() as cli:
        torrent = pick_one(cli, selector)
    print(Path(torrent["save_path"]) / torrent["name"])


# ---------------------------------------------------------------------------
# inspect / create (standalone — lazy-import torsh.engine.create)
# ---------------------------------------------------------------------------


@click.command()
@click.argument("source")
@click.option("--json", "as_json", is_flag=True, help="Print metadata as JSON.")
@handle_errors
def inspect(source: str, as_json: bool) -> None:
    """Inspect a local .torrent file or magnet URI without starting the daemon."""
    from ..engine.create import inspect_torrent
    from ..engine.protocol import EngineError

    try:
        meta = inspect_torrent(source)
    except EngineError as exc:
        render.fail(render.safe_markup(str(exc)))
        sys.exit(1)
    if as_json:
        render.emit_json(meta)
        return
    render.console().print(render.inspect_panel(meta))
    if meta["files"]:
        render.console().print(render.inspect_files_table(meta["files"]))


def _resolve_create_output(source: Path, output: str | None) -> Path:
    if output is None:
        return Path.cwd() / f"{source.name}.torrent"
    trailing_sep = output.endswith(("/", os.sep))
    out_path = Path(os.path.abspath(os.path.expanduser(output)))
    if trailing_sep or out_path.is_dir():
        return out_path / f"{source.name}.torrent"
    return out_path


@click.command()
@click.argument("source_path", metavar="PATH", type=click.Path())
@click.option("--tracker", "-t", "trackers", multiple=True, metavar="URL", help="Tracker announce URL.")
@click.option("--private", is_flag=True, help="Mark the torrent private (disables DHT/PEX).")
@click.option("--piece-size", default=None, metavar="SIZE", help="Piece size (e.g. 256K, 1M; default auto).")
@click.option("--comment", "-c", default="", help="Optional comment embedded in the .torrent.")
@click.option("--output", "-o", default=None, type=click.Path(), help="Output .torrent path or directory.")
@click.option("--seed", is_flag=True, help="Add the new torrent to the daemon and start seeding.")
@click.option("--json", "as_json", is_flag=True, help="Print creation result as JSON.")
@handle_errors
def create(
    source_path: str,
    trackers: tuple[str, ...],
    private: bool,
    piece_size: str | None,
    comment: str,
    output: str | None,
    seed: bool,
    as_json: bool,
) -> None:
    """Create a .torrent file from a local file or directory."""
    from rich.progress import BarColumn, Progress, SpinnerColumn, TextColumn

    from ..engine.create import create_torrent
    from ..engine.protocol import EngineError

    source = Path(os.path.abspath(os.path.expanduser(source_path)))
    out_path = _resolve_create_output(source, output)
    piece_bytes = parse_size(piece_size) if piece_size is not None else 0

    progress = Progress(
        SpinnerColumn(style=render.CYAN),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(bar_width=30, complete_style=render.CYAN, finished_style=render.GREEN),
        TextColumn("{task.completed}/{task.total}"),
        console=render.econsole(),
        transient=True,
    )
    try:
        with progress:
            task = progress.add_task(
                f"hashing {render.safe_markup(render.safe_str(source.name)[:36])}", total=None
            )
            meta = create_torrent(
                source,
                out_path,
                trackers=trackers,
                comment=comment,
                private=private,
                piece_size=piece_bytes,
                on_progress=lambda done, total: progress.update(task, total=total, completed=done),
            )
    except EngineError as exc:
        render.fail(render.safe_markup(str(exc)))
        sys.exit(1)

    if seed:
        with client() as cli:
            view = cli.call("add", uri=os.path.abspath(meta["path"]), dir=str(source.parent), paused=False)
        meta["seeded"] = True
        meta["id"] = view["id"]

    if as_json:
        render.emit_json(meta)
        return
    render.ok(
        f"created [bold]{render.safe_markup(meta['path'])}[/] "
        f"[dim]({fmt_size(meta['size'])}, {meta['piece_count']} pieces)[/]"
    )
    if seed:
        render.ok(f"seeding [bold]{render.safe_markup(meta['name'])}[/] [dim]#{meta['id']}[/]")


# ---------------------------------------------------------------------------
# pause / resume / verify / reannounce / rm / move / export / queue
# ---------------------------------------------------------------------------


def _bulk_command(name: str, rpc_method: str, done_verb: str, help_text: str):
    @click.command(name=name, help=help_text)
    @click.argument("selectors", nargs=-1, required=True, metavar="SELECTOR...")
    @handle_errors
    def command(selectors: tuple[str, ...]) -> None:
        with client() as cli:
            picked = pick(cli, selectors)
            count = cli.call(rpc_method, hashes=hashes(picked))
        render.ok(f"{done_verb} {count} torrent(s): {render.safe_markup(summarize(picked))}")

    return command


pause = _bulk_command("pause", "pause", "paused", "Pause torrents (id, name, hash, or all/active/done).")
resume = _bulk_command("resume", "resume", "resumed", "Resume torrents (id, name, hash, or all/paused).")
verify = _bulk_command("verify", "recheck", "verifying", "Re-check downloaded data against piece hashes.")
reannounce = _bulk_command("reannounce", "reannounce", "reannounced", "Ask trackers and DHT for fresh peers.")


@click.command(name="rm")
@click.argument("selectors", nargs=-1, required=True, metavar="SELECTOR...")
@click.option("--data", "-D", is_flag=True, help="Also delete the downloaded files.")
@click.option("--yes", "-y", is_flag=True, help="Skip the confirmation prompt.")
@handle_errors
def rm(selectors: tuple[str, ...], data: bool, yes: bool) -> None:
    """Remove torrents (keeps downloaded data unless --data).

    \b
    Examples:
      torsh rm 3
      torsh rm done -y          # clear out everything finished
      torsh rm ubuntu --data    # delete the files too
    """
    with client() as cli:
        picked = pick(cli, selectors)
        if not yes:
            stake = "[bold red]and their files[/] " if data else "[dim](files kept)[/] "
            summary = render.safe_markup(summarize(picked, 5))
            render.econsole().print(f"remove [bold]{len(picked)}[/] torrent(s) {stake}— {summary}")
            if not click.confirm("continue?", default=False, err=True):
                render.warn("aborted")
                return
        count = cli.call("remove", hashes=hashes(picked), delete_data=data)
    render.ok(f"removed {count} torrent(s)" + (" with data" if data else ""))


@click.command()
@click.argument("selector")
@click.argument("directory", type=click.Path())
@handle_errors
def move(selector: str, directory: str) -> None:
    """Move a torrent's data to another directory."""
    target = _expand_dir(directory)
    assert target is not None
    with client() as cli:
        torrent = pick_one(cli, selector)
        cli.call("move", hash=torrent["hash"], dir=target)
    render.ok(f"moving [bold]{render.safe_markup(torrent['name'])}[/] → {render.safe_markup(target)}")


@click.command()
@click.argument("selector")
@click.argument("target", required=False, type=click.Path())
@handle_errors
def export(selector: str, target: str | None) -> None:
    """Save a torrent's metadata as a .torrent file (magnets included).

    TARGET is a directory or an explicit path; it defaults to the current
    directory.

    \b
    Examples:
      torsh export ubuntu                  # ./ubuntu-24.04….torrent
      torsh export 3 ~/torrents/
      torsh export 3 ~/torrents/mine.torrent
    """
    raw_target = target or "."
    trailing_sep = raw_target.endswith(("/", os.sep))
    destination = os.path.abspath(os.path.expanduser(raw_target))
    if trailing_sep and not destination.endswith(os.sep):
        destination += os.sep
    with client() as cli:
        torrent = pick_one(cli, selector)
        written = cli.call("export", hash=torrent["hash"], target=destination)
    render.ok(f"exported [bold]{render.safe_markup(torrent['name'])}[/] → {render.safe_markup(written)}")


@click.command()
@click.argument("selector")
@click.argument("move", type=click.Choice(list(QUEUE_MOVES)), required=False)
@handle_errors
def queue(selector: str, move: str | None) -> None:
    """Show or change a torrent's place in the download queue.

    torsh runs a limited number of torrents at once (see
    [bold]limits.active_downloads[/]); everything else waits as
    [bold]queued[/]. This is how you jump the line.

    \b
    Examples:
      torsh queue ubuntu top
      torsh queue 4 down
      torsh queue 4            # just show the position
    """
    with client() as cli:
        torrent = pick_one(cli, selector)
        name = render.safe_markup(torrent["name"])
        if move is None:
            # -1 is libtorrent's "not queued" — finished torrents leave the queue.
            position = torrent["queue"]
            where = f"queue position {position}" if position >= 0 else "not queued (finished)"
            render.console().print(f"[bold]{name}[/] — {where}")
            return
        position = cli.call("queue", hash=torrent["hash"], move=move)
    render.ok(f"[bold]{name}[/] moved {move} — queue position {position}")


# ---------------------------------------------------------------------------
# seq / prio / limit / speed / stats
# ---------------------------------------------------------------------------


@click.command()
@click.argument("selector")
@click.argument("state", type=click.Choice(["on", "off"]), required=False)
@handle_errors
def seq(selector: str, state: str | None) -> None:
    """Toggle sequential (streaming) download order.

    \b
    Examples:
      torsh seq movie on     # watch while it downloads
      torsh seq movie        # show the current mode
    """
    with client() as cli:
        torrent = pick_one(cli, selector)
        name = render.safe_markup(torrent["name"])
        if state is None:
            mode = "on" if torrent["sequential"] else "off"
            render.console().print(f"sequential: [bold]{mode}[/] — {name}")
            return
        cli.call("sequential", hash=torrent["hash"], enabled=state == "on")
    render.ok(f"sequential {state} for [bold]{name}[/]")


def _resolve_prio_spec(spec: str, file_list: list[dict[str, Any]], change: str) -> list[int]:
    if spec.lower() == "all":
        return [int(f["index"]) for f in file_list]
    if spec.isascii() and spec.isdigit():
        return [int(spec)]
    if "-" in spec:
        lo_s, _, hi_s = spec.partition("-")
        if lo_s.isascii() and lo_s.isdigit() and hi_s.isascii() and hi_s.isdigit():
            lo, hi = int(lo_s), int(hi_s)
            if lo > hi:
                raise SelectorError(f"bad file range in {change!r} (start > end)")
            matched = [int(f["index"]) for f in file_list if lo <= int(f["index"]) <= hi]
            if not matched:
                raise SelectorError(f"no files in range {spec!r}")
            return matched
    if any(ch in spec for ch in "*?["):
        matched = [
            int(f["index"])
            for f in file_list
            if fnmatch.fnmatch(f["path"], spec) or fnmatch.fnmatch(Path(f["path"]).name, spec)
        ]
        if not matched:
            raise SelectorError(f"no files match pattern {spec!r}")
        return matched
    raise SelectorError(f"bad file index in {change!r}")


@click.command()
@click.argument("selector")
@click.argument("changes", nargs=-1, required=True, metavar="INDEX=PRIORITY...")
@handle_errors
def prio(selector: str, changes: tuple[str, ...]) -> None:
    """Set per-file priorities: skip, low, normal or high.

    Accepts single indices, inclusive ranges (0-5), globs (*.mkv), or ``all``.

    \b
    Examples:
      torsh prio ubuntu 0=high 3=skip
      torsh prio 2 all=skip 0-2=normal
      torsh prio 2 '*.nfo=skip' '*.mkv=high'
    """
    with client() as cli:
        torrent = pick_one(cli, selector)
        file_list = cli.call("files", hash=torrent["hash"])
        if not file_list:
            raise SelectorError("metadata not downloaded yet — try again shortly")

        parsed: dict[str, str] = {}
        for change in changes:
            spec, _, priority = change.partition("=")
            if not priority or priority.lower() not in PRIORITY_WORDS:
                raise SelectorError(f"bad priority {change!r} — use INDEX=skip|low|normal|high")
            for idx in _resolve_prio_spec(spec, file_list, change):
                parsed[str(idx)] = priority.lower()

        cli.call("priorities", hash=torrent["hash"], changes=parsed)
    render.ok(f"updated {len(parsed)} file(s) in [bold]{render.safe_markup(torrent['name'])}[/]")


def _resolve_rate_args(
    pos_down: str | None,
    pos_up: str | None,
    opt_down: str | None,
    opt_up: str | None,
) -> tuple[int | None, int | None]:
    if pos_down is not None and opt_down is not None:
        raise SelectorError("specify download limit positionally or with --down, not both")
    if pos_up is not None and opt_up is not None:
        raise SelectorError("specify upload limit positionally or with --up, not both")
    raw_down = opt_down if opt_down is not None else pos_down
    raw_up = opt_up if opt_up is not None else pos_up
    down_bytes = parse_size(raw_down) if raw_down is not None else None
    up_bytes = parse_size(raw_up) if raw_up is not None else None
    return down_bytes, up_bytes


@click.command()
@click.argument("selector")
@click.argument("down", required=False)
@click.argument("up", required=False)
@click.option("--down", "down_opt", default=None, metavar="RATE", help="Download limit (e.g. 2M, off).")
@click.option("--up", "up_opt", default=None, metavar="RATE", help="Upload limit (e.g. 500K, off).")
@click.option("--json", "as_json", is_flag=True, help="Print limits as JSON.")
@handle_errors
def limit(
    selector: str,
    down: str | None,
    up: str | None,
    down_opt: str | None,
    up_opt: str | None,
    as_json: bool,
) -> None:
    """Per-torrent speed limits (human units; 'off' = unlimited).

    \b
    Examples:
      torsh limit ubuntu 2M 500K
      torsh limit ubuntu --up 250K
      torsh limit ubuntu off off
      torsh limit ubuntu           # show current limits
    """
    down_bytes, up_bytes = _resolve_rate_args(down, up, down_opt, up_opt)
    with client() as cli:
        torrent = pick_one(cli, selector)
        limits = cli.call("torrent_limits", hash=torrent["hash"], down=down_bytes, up=up_bytes)
    if as_json:
        render.emit_json(limits)
        return
    name = render.safe_markup(torrent["name"])
    line = f"[bold]{name}[/] — ↓ {fmt_limit(limits['down'])}  ↑ {fmt_limit(limits['up'])}"
    if down_bytes is not None or up_bytes is not None:
        render.ok(line)
    else:
        render.console().print(line)


@click.command()
@click.argument("down", required=False)
@click.argument("up", required=False)
@click.option("--down", "down_opt", default=None, metavar="RATE", help="Global download limit (e.g. 4M, off).")
@click.option("--up", "up_opt", default=None, metavar="RATE", help="Global upload limit (e.g. 1M, off).")
@click.option("--json", "as_json", is_flag=True, help="Print limits as JSON.")
@handle_errors
def speed(
    down: str | None,
    up: str | None,
    down_opt: str | None,
    up_opt: str | None,
    as_json: bool,
) -> None:
    """Global speed limits (human units; 'off' = unlimited).

    \b
    Examples:
      torsh speed            # show
      torsh speed 4M 1M      # cap download and upload
      torsh speed --up 500K  # cap upload only
      torsh speed off off    # no limits
    """
    down_bytes, up_bytes = _resolve_rate_args(down, up, down_opt, up_opt)
    with client() as cli:
        limits = cli.call("global_limits", down=down_bytes, up=up_bytes)
    if as_json:
        render.emit_json(limits)
        return
    line = f"global limits — ↓ {fmt_limit(limits['down'])}  ↑ {fmt_limit(limits['up'])}"
    if down_bytes is not None or up_bytes is not None:
        render.ok(line)
    else:
        render.console().print(line)


@click.command()
@click.option("--json", "as_json", is_flag=True)
@handle_errors
def stats(as_json: bool) -> None:
    """Session overview: speeds, totals, DHT, listen port."""
    with client() as cli:
        info_ = cli.call("session")
    if as_json:
        render.emit_json(info_)
        return
    render.console().print(render.session_panel(info_))
