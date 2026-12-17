"""Rich rendering for the CLI.

One visual vocabulary across every command: the same status glyphs, the same
colours, the same units as the TUI.  Data goes to stdout; progress and
confirmations go to stderr so pipes stay clean (`torsh ls --json | jq` never
sees a spinner).
"""

from __future__ import annotations

import json
import re
from typing import Any

from rich.console import Console, Group
from rich.markup import escape
from rich.panel import Panel
from rich.progress_bar import ProgressBar
from rich.table import Table
from rich.text import Text

from .._theme import AMBER, CYAN, DIM, GREEN, MAGENTA, RED, STATUS_STYLE, VIOLET
from ..units import fmt_duration, fmt_eta, fmt_limit, fmt_percent, fmt_rate, fmt_ratio, fmt_size

__all__ = [
    "AMBER",
    "CYAN",
    "DIM",
    "GREEN",
    "MAGENTA",
    "RED",
    "STATUS_STYLE",
    "VIOLET",
    "console",
    "detail_panel",
    "econsole",
    "emit_json",
    "fail",
    "files_table",
    "inspect_files_table",
    "inspect_panel",
    "kv_panel",
    "ok",
    "peers_table",
    "progress_cell",
    "safe_markup",
    "safe_str",
    "safe_text",
    "session_panel",
    "status_text",
    "torrent_table",
    "trackers_table",
    "warn",
    "watch_view",
]

# Strip ANSI CSI/OSC/escape sequences (7-bit & 8-bit CSI) and C0/DEL/C1 control bytes (preserving \t and \n).
_CONTROL_RE = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[^\[\]])"
    r"|\x9b[0-?]*[ -/]*[@-~]|[\x00-\x08\x0b-\x1f\x7f-\x9f]"
)

_out = Console()
_err = Console(stderr=True)


def safe_str(value: str) -> str:
    """Strip ANSI escape sequences and non-printable control characters."""
    return _CONTROL_RE.sub("", value)


def safe_text(value: str, **kwargs: Any) -> Text:
    """Build a Rich :class:`Text` immune to markup injection and control chars."""
    return Text(safe_str(value), **kwargs)


def safe_markup(value: str) -> str:
    """Sanitize control chars and escape Rich markup tags for string interpolation."""
    return escape(safe_str(value))


def console() -> Console:
    return _out


def econsole() -> Console:
    return _err


def ok(message: str) -> None:
    _err.print(f"[bold {GREEN}]✓[/] {message}")


def warn(message: str) -> None:
    _err.print(f"[bold {AMBER}]![/] {message}")


def fail(message: str) -> None:
    _err.print(f"[bold {RED}]✗[/] {message}")


def emit_json(payload: Any) -> None:
    print(json.dumps(payload, indent=2, ensure_ascii=False))


def status_text(status: str) -> Text:
    glyph, color = STATUS_STYLE.get(status, ("•", "default"))
    return Text(f"{glyph} {safe_str(status)}", style=color)


def progress_cell(fraction: float, status: str, width: int = 14) -> Table | Text:
    """A compact bar + percent, packed into a borderless grid."""
    if status == "metadata" and fraction <= 0:
        # "0.0%" of an unknown size is noise — say what's actually happening.
        return Text("◌ fetching…", style=DIM)
    color = STATUS_STYLE.get(status, ("•", CYAN))[1]
    finished_style = GREEN if status in {"seeding", "downloading"} else color
    bar = ProgressBar(
        total=1.0,
        completed=min(1.0, max(0.0, fraction)),
        width=width,
        complete_style=color,
        finished_style=finished_style,
        style="grey23",
    )
    grid = Table.grid(padding=(0, 1))
    grid.add_column(width=width)
    grid.add_column(justify="right", width=6)
    grid.add_row(bar, Text(fmt_percent(fraction).strip(), style="bold"))
    return grid


def torrent_table(
    torrents: list[dict[str, Any]], *, title: str | None = None, width: int | None = None
) -> Table:
    """The `torsh ls` table; column set adapts to the terminal width."""
    width = width or _out.width
    wide = width >= 110
    medium = width >= 84

    table = Table(
        title=safe_markup(title) if title is not None else None,
        header_style=f"bold {DIM}",
        border_style="grey23",
        box=None,
        pad_edge=False,
        expand=False,
        title_style=f"bold {CYAN}",
    )
    name_width = min(48, max(18, width - (92 if wide else 66 if medium else 34)))
    table.add_column("ID", justify="right", style=DIM, no_wrap=True)
    table.add_column("NAME", overflow="ellipsis", max_width=name_width, no_wrap=True)
    table.add_column("PROGRESS", no_wrap=True)
    if medium:
        table.add_column("SIZE", justify="right", no_wrap=True)
        table.add_column("DOWN", justify="right", style=CYAN, no_wrap=True)
        table.add_column("UP", justify="right", style=GREEN, no_wrap=True)
        table.add_column("ETA", justify="right", no_wrap=True)
    if wide:
        table.add_column("RATIO", justify="right", no_wrap=True)
        table.add_column("PEERS", justify="right", style=DIM, no_wrap=True)
    table.add_column("STATUS", no_wrap=True)

    for t in torrents:
        row: list[Any] = [
            str(t["id"]),
            safe_text(str(t["name"])),
            progress_cell(t["progress"], t["status"], width=14 if medium else 8),
        ]
        if medium:
            row += [
                fmt_size(t["size"]),
                fmt_rate(t["down_rate"]),
                fmt_rate(t["up_rate"]),
                fmt_eta(t["eta"]),
            ]
        if wide:
            row += [fmt_ratio(t["ratio"]), f"{t['seeds']}/{t['peers']}"]
        row.append(status_text(t["status"]))
        table.add_row(*row)
    return table


def watch_view(torrents: list[dict[str, Any]], session: dict[str, Any]) -> Group:
    """One `ls --watch` frame: session totals, the table, an exit hint."""
    limits = session.get("limits", {})
    total = session.get("torrents", 0)
    parts = [
        f"[{GREEN}]●[/] [bold]{total}[/] torrent{'' if total == 1 else 's'}",
        f"[{CYAN}]↓ {fmt_rate(session.get('down_rate'))}[/]",
        f"[{GREEN}]↑ {fmt_rate(session.get('up_rate'))}[/]",
    ]
    if limits.get("down") or limits.get("up"):
        parts.append(f"[{AMBER}]limit ↓{fmt_limit(limits.get('down'))} ↑{fmt_limit(limits.get('up'))}[/]")
    parts.append(f"[{DIM}]dht {session.get('dht_nodes', 0)} · port {session.get('listen_port', 0)}[/]")

    body: Any = torrent_table(torrents) if torrents else Text("nothing to show", style=DIM)
    shown = f"{len(torrents)}/{session.get('torrents', 0)} shown"
    footer = f"[{DIM}]{shown} · Ctrl+C exits, downloads keep running[/]"
    return Group("  ·  ".join(parts), "", body, "", footer)


def kv_panel(title: str, rows: list[tuple[str, Any]], *, border: str = "grey23") -> Panel:
    grid = Table.grid(padding=(0, 2))
    grid.add_column(style=DIM, justify="right", no_wrap=True)
    grid.add_column(overflow="fold")
    for key, value in rows:
        cell = value if isinstance(value, Text) else safe_text(str(value))
        grid.add_row(safe_text(str(key)), cell)
    return Panel(
        grid,
        title=f"[bold {CYAN}]{safe_markup(title)}[/]",
        border_style=border,
        title_align="left",
        padding=(1, 2),
    )


def _pieces_bar(pieces_map: list[float], cells: int = 24) -> Text:
    """Compact piece-completion bar using block shades (░▒▓█)."""
    n = len(pieces_map)
    buckets: list[float] = []
    if n >= cells:
        for idx in range(cells):
            start = (idx * n) // cells
            end = ((idx + 1) * n) // cells
            chunk = pieces_map[start:end]
            buckets.append(sum(chunk) / len(chunk) if chunk else 0.0)
    else:
        buckets = [pieces_map[(idx * n) // cells] for idx in range(cells)]

    bar = Text()
    for val in buckets:
        if val >= 1.0:
            bar.append("█", style=GREEN)
        elif val >= 0.5:
            bar.append("▓", style=CYAN)
        elif val > 0.0:
            bar.append("▒", style=CYAN)
        else:
            bar.append("░", style=DIM)
    return bar


def _append_detail_extras(rows: list[tuple[str, Any]], view: dict[str, Any]) -> None:
    if view.get("queue", -1) >= 0:
        # -1 means "not queued" (paused or manually managed); only a real
        # position is worth a row — it explains a `queued` status.
        rows.append(("queue", f"#{view['queue']}"))
    if view.get("piece_count"):
        pieces = f"{view.get('pieces_have', 0)}/{view['piece_count']} × {fmt_size(view.get('piece_size'))}"
        rows.append(("pieces", pieces))
    if view.get("pieces_map"):
        rows.append(("piece map", _pieces_bar(view["pieces_map"])))
    if view.get("file_count") is not None:
        rows.append(("files", str(view["file_count"])))
    if view.get("current_tracker"):
        rows.append(("tracker", view["current_tracker"]))
    next_announce = view.get("next_announce")
    if next_announce is not None and next_announce >= 0:
        rows.append(("next announce", fmt_duration(next_announce)))
    active_for = view.get("active_for")
    if active_for is not None and active_for > 0:
        rows.append(("active", fmt_duration(active_for)))


def _append_detail_meta(rows: list[tuple[str, Any]], view: dict[str, Any]) -> None:
    if view.get("creator"):
        rows.append(("creator", view["creator"]))
    if view.get("comment"):
        rows.append(("comment", view["comment"]))
    if view.get("private"):
        rows.append(("private", "yes"))
    if view.get("error"):
        rows.append(("error", safe_text(str(view["error"]), style=RED)))


def detail_panel(view: dict[str, Any]) -> Panel:
    percent = fmt_percent(view["progress"]).strip()
    done_of_size = f"{percent}  ({fmt_size(view['done'])} of {fmt_size(view['size'])})"
    up_down = f"↓ {fmt_size(view['downloaded'])} / ↑ {fmt_size(view['uploaded'])}"
    transferred = f"{fmt_ratio(view['ratio'])}  ({up_down})"
    rows: list[tuple[str, Any]] = [
        ("status", status_text(view["status"])),
        ("progress", done_of_size),
        ("speed", f"↓ {fmt_rate(view['down_rate'])}   ↑ {fmt_rate(view['up_rate'])}"),
        ("eta", fmt_eta(view["eta"])),
        ("ratio", transferred),
        ("peers", f"{view['peers']} connected, {view['seeds']} seeds"),
        ("path", view["save_path"]),
        ("hash", safe_text(str(view["hash"]), style=DIM)),
    ]
    if view.get("sequential"):
        rows.insert(2, ("mode", Text("sequential (streaming)", style=MAGENTA)))
    _append_detail_extras(rows, view)
    _append_detail_meta(rows, view)
    return kv_panel(f"#{view['id']}  {view['name']}", rows)


def inspect_panel(meta: dict[str, Any]) -> Panel:
    """Summary panel for standalone ``torsh inspect`` output."""
    rows: list[tuple[str, Any]] = [("hash", safe_text(str(meta["hash"]), style=DIM))]
    if meta.get("size"):
        rows.append(("size", fmt_size(meta["size"])))
    if meta.get("piece_count"):
        rows.append(("pieces", f"{meta['piece_count']} × {fmt_size(meta.get('piece_size'))}"))
    if meta.get("files"):
        rows.append(("files", str(len(meta["files"]))))
    if meta.get("trackers"):
        rows.append(("trackers", "\n".join(str(u) for u in meta["trackers"])))
    if meta.get("creator"):
        rows.append(("creator", meta["creator"]))
    if meta.get("comment"):
        rows.append(("comment", meta["comment"]))
    if meta.get("private"):
        rows.append(("private", "yes"))
    return kv_panel(str(meta["name"]), rows)


def inspect_files_table(files: list[dict[str, Any]], *, width: int | None = None) -> Table:
    """File list table for standalone ``torsh inspect`` output."""
    avail = width or _out.width
    path_width = max(20, avail - 20)
    table = Table(header_style=f"bold {DIM}", box=None, pad_edge=False)
    table.add_column("#", justify="right", style=DIM)
    table.add_column("FILE", overflow="ellipsis", max_width=path_width)
    table.add_column("SIZE", justify="right")
    for idx, f in enumerate(files):
        table.add_row(str(idx), safe_text(str(f["path"])), fmt_size(f["size"]))
    return table


def session_panel(info: dict[str, Any]) -> Panel:
    limits = info.get("limits", {})
    rows: list[tuple[str, Any]] = [
        ("torrents", f"{info['torrents']} total — {info['active']} active, {info['paused']} paused"),
        ("speed", f"↓ {fmt_rate(info['down_rate'])}   ↑ {fmt_rate(info['up_rate'])}"),
        ("limits", f"↓ {fmt_limit(limits.get('down'))}   ↑ {fmt_limit(limits.get('up'))}"),
        ("transferred", f"↓ {fmt_size(info['downloaded'])}   ↑ {fmt_size(info['uploaded'])}"),
        ("dht", f"{info['dht_nodes']} nodes"),
        ("listen port", str(info["listen_port"])),
        ("engine", info["engine"]),
    ]
    if info.get("listen_error"):
        rows.append(("listen error", safe_text(str(info["listen_error"]), style=RED)))
    return kv_panel("session", rows)


def files_table(files: list[dict[str, Any]], *, width: int | None = None) -> Table:
    avail = width or _out.width
    path_width = max(20, avail - 36)
    table = Table(header_style=f"bold {DIM}", box=None, pad_edge=False)
    table.add_column("#", justify="right", style=DIM)
    table.add_column("FILE", overflow="ellipsis", max_width=path_width)
    table.add_column("SIZE", justify="right")
    table.add_column("DONE", justify="right")
    table.add_column("PRIORITY")
    prio_style = {"skip": DIM, "low": AMBER, "normal": "default", "high": MAGENTA}
    for f in files:
        label = str(f["priority_label"])
        table.add_row(
            str(f["index"]),
            safe_text(str(f["path"])),
            fmt_size(f["size"]),
            fmt_percent(f["progress"]).strip(),
            safe_text(label, style=prio_style.get(label, "default")),
        )
    return table


def peers_table(peers: list[dict[str, Any]], *, width: int | None = None) -> Table:
    avail = width or _out.width
    client_width = max(16, min(40, avail - 62))
    table = Table(header_style=f"bold {DIM}", box=None, pad_edge=False)
    table.add_column("ADDRESS")
    table.add_column("CLIENT", overflow="ellipsis", max_width=client_width)
    table.add_column("DOWN", justify="right", style=CYAN)
    table.add_column("UP", justify="right", style=GREEN)
    table.add_column("HAVE", justify="right")
    table.add_column("VIA", style=DIM)
    for p in peers:
        table.add_row(
            safe_text(str(p["address"])),
            safe_text(str(p["client"])),
            fmt_rate(p["down_rate"]),
            fmt_rate(p["up_rate"]),
            fmt_percent(p["progress"]).strip(),
            safe_text(str(p["connection"])),
        )
    return table


def trackers_table(trackers: list[dict[str, Any]], *, width: int | None = None) -> Table:
    avail = width or _out.width
    url_width = max(24, avail - 44)
    table = Table(header_style=f"bold {DIM}", box=None, pad_edge=False)
    table.add_column("TRACKER", overflow="ellipsis", max_width=url_width)
    table.add_column("TIER", justify="right", style=DIM)
    table.add_column("SEEDS", justify="right")
    table.add_column("LEECHES", justify="right")
    table.add_column("STATUS")
    for t in trackers:
        if t["working"]:
            status: Text = Text("✓ ok", style=GREEN)
        elif t["fails"]:
            msg = safe_str(str(t["message"] or "failing"))
            status = Text(f"✗ {msg}"[:40], style=RED)
        else:
            status = Text("… waiting", style=DIM)
        table.add_row(
            safe_text(str(t["url"])),
            str(t["tier"]),
            str(t["seeds"]) if t["seeds"] else "—",
            str(t["leeches"]) if t["leeches"] else "—",
            status,
        )
    return table
