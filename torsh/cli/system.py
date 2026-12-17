"""System commands: daemon lifecycle, configuration, diagnostics."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import rich_click as click
from rich.text import Text

from .. import __version__, ipc, paths
from .. import config as config_mod
from ..units import fmt_duration, fmt_size
from . import render
from .common import handle_errors

# NOTE: `torsh.daemon` (and through it libtorrent) is imported inside the
# daemon subcommands only — `torsh ls`/`--help` must stay import-light.

# ---------------------------------------------------------------------------
# daemon
# ---------------------------------------------------------------------------


@click.group()
def daemon() -> None:
    """Manage the background daemon that runs your torrents."""


@daemon.command(name="run")
@click.option("--quiet", is_flag=True, help="No startup banner (for supervisors).")
@handle_errors
def daemon_run(quiet: bool) -> None:
    """Run the daemon in the foreground (systemd/launchd friendly)."""
    from .. import daemon as daemon_mod

    if not quiet:
        render.econsole().print(f"[bold {render.CYAN}]torsh daemon[/] v{__version__} — Ctrl+C to stop")
    daemon_mod.run_daemon(config_mod.load())


@daemon.command(name="start")
@handle_errors
def daemon_start() -> None:
    """Start the daemon in the background."""
    if ipc.daemon_running():
        render.warn("daemon is already running")
        return
    with ipc.ensure_daemon(autostart=True) as client:
        pong = client.call("ping")
    render.ok(f"daemon started [dim](pid {pong['pid']})[/]")


@daemon.command(name="stop")
@handle_errors
def daemon_stop() -> None:
    """Stop the daemon (saves resume data for every torrent)."""
    from .. import daemon as daemon_mod

    if not (ipc.daemon_running() or daemon_mod.daemon_lock_held()):
        render.warn("daemon is not running")
        return
    if daemon_mod.stop_daemon():
        render.ok("daemon stopped")
    else:
        render.fail("daemon did not stop in time — check `torsh daemon log`")
        sys.exit(1)


@daemon.command(name="restart")
@handle_errors
def daemon_restart() -> None:
    """Stop and start the daemon."""
    from .. import daemon as daemon_mod

    if (ipc.daemon_running() or daemon_mod.daemon_lock_held()) and not daemon_mod.stop_daemon():
        render.fail("daemon did not stop in time")
        sys.exit(1)
    with ipc.ensure_daemon(autostart=True) as client:
        pong = client.call("ping")
    render.ok(f"daemon restarted [dim](pid {pong['pid']})[/]")


@daemon.command(name="status")
@click.option("--json", "as_json", is_flag=True)
@handle_errors
def daemon_status(as_json: bool) -> None:
    """Is the daemon alive, and what is it doing?"""
    try:
        with ipc.Client(call_timeout=3.0, connect_timeout=1.0) as client:
            pong = client.call("ping")
            session = client.call("session")
    except ipc.DaemonUnavailable:
        if as_json:
            render.emit_json({"running": False})
        else:
            render.warn("daemon is not running — `torsh daemon start`")
        sys.exit(3)
    if as_json:
        render.emit_json({"running": True, **pong, "session": session})
        return
    rows = [
        ("state", Text("● running", style=render.GREEN)),
        ("pid", str(pong["pid"])),
        ("uptime", fmt_duration(pong["uptime"], compact=False)),
        ("torrents", f"{session['torrents']} ({session['active']} active)"),
        ("socket", str(paths.socket_path())),
        ("version", pong["version"]),
    ]
    render.console().print(render.kv_panel("daemon", rows))


def _read_tail_lines(logfile: Path, count: int) -> list[str]:
    """Read the last *count* lines by seeking backwards from EOF."""
    chunk_size = 8192
    with logfile.open("rb") as fh:
        fh.seek(0, os.SEEK_END)
        pos = fh.tell()
        buf = b""
        while pos > 0 and buf.count(b"\n") <= count:
            read_size = min(chunk_size, pos)
            pos -= read_size
            fh.seek(pos)
            buf = fh.read(read_size) + buf
            chunk_size *= 2
    return buf.decode("utf-8", errors="replace").splitlines()[-count:]


def _follow_log(logfile: Path, lines: int) -> None:
    if os.name == "posix" and shutil.which("tail"):
        subprocess.run(["tail", "-n", str(lines), "-f", str(logfile)], check=False)
        return
    for line in _read_tail_lines(logfile, lines):
        render.console().print(render.safe_str(line), markup=False, highlight=False)
    with logfile.open("r", encoding="utf-8", errors="replace") as fh:
        fh.seek(0, os.SEEK_END)
        try:
            while True:
                line = fh.readline()
                if line:
                    render.console().print(render.safe_str(line.rstrip("\r\n")), markup=False, highlight=False)
                else:
                    time.sleep(0.25)
        except KeyboardInterrupt:
            sys.exit(130)


@daemon.command(name="log")
@click.option("--follow", "-f", is_flag=True, help="Keep printing as new lines arrive.")
@click.option(
    "--lines",
    "-n",
    type=click.IntRange(min=1),
    default=40,
    show_default=True,
    help="How many lines to show.",
)
@handle_errors
def daemon_log(follow: bool, lines: int) -> None:
    """Show the daemon's log."""
    logfile = paths.daemon_log_file()
    if not logfile.exists():
        render.warn(f"no log yet at {render.safe_markup(str(logfile))}")
        return
    if follow:
        _follow_log(logfile, lines)
        return
    for line in _read_tail_lines(logfile, lines):
        render.console().print(render.safe_str(line), markup=False, highlight=False)


# ---------------------------------------------------------------------------
# config
# ---------------------------------------------------------------------------


def _complete_config_key(_ctx: click.Context, _param: click.Parameter, incomplete: str) -> list[str]:
    return [key for key, _ in config_mod.list_keys(config_mod.Config()) if key.startswith(incomplete)]


@click.group(name="config")
def config_group() -> None:
    """Read and edit torsh's configuration."""


def _reload_daemon_if_running() -> None:
    try:
        with ipc.Client(call_timeout=3.0, connect_timeout=1.0) as client:
            client.call("reload")
    except ipc.DaemonUnavailable:
        return
    render.ok("daemon reloaded")


@config_group.command(name="list")
@click.option("--json", "as_json", is_flag=True)
@handle_errors
def config_list(as_json: bool) -> None:
    """Show every setting and its current value."""
    config = config_mod.load()
    pairs = config_mod.list_keys(config)
    if as_json:
        render.emit_json(dict(pairs))
        return
    rows = [(key, _pretty_value(key, value)) for key, value in pairs]
    render.console().print(render.kv_panel(str(paths.config_file()), rows))


def _pretty_value(key: str, value: object) -> str:
    if key in {"limits.download", "limits.upload"} and isinstance(value, int):
        return f"{value} ({fmt_size(value)}/s)" if value else "0 (unlimited)"
    return repr(value) if isinstance(value, str) else str(value)


@config_group.command(name="get")
@click.argument("key", shell_complete=_complete_config_key)
@handle_errors
def config_get(key: str) -> None:
    """Print one setting, e.g. `torsh config get limits.download`."""
    config = config_mod.load()
    try:
        print(config_mod.get_key(config, key))
    except KeyError:
        render.fail(f"unknown key {render.safe_markup(repr(key))} — see `torsh config list`")
        sys.exit(1)


@config_group.command(name="set")
@click.argument("key", shell_complete=_complete_config_key)
@click.argument("value")
@handle_errors
def config_set(key: str, value: str) -> None:
    """Change a setting, e.g. `torsh config set limits.download 2M`.

    The running daemon picks the change up immediately.
    """
    applied: Any = None

    def _mutate(cfg: config_mod.Config) -> None:
        nonlocal applied
        applied = config_mod.set_key(cfg, key, value)

    try:
        config_mod.update_config(_mutate)
    except KeyError:
        render.fail(f"unknown key {render.safe_markup(repr(key))} — see `torsh config list`")
        sys.exit(1)
    except ValueError as exc:
        render.fail(render.safe_markup(str(exc)))
        sys.exit(1)
    render.ok(f"{render.safe_markup(key)} = {render.safe_markup(str(applied))}")
    if key in {"network.port", "network.interface"}:
        render.warn("run `torsh daemon restart` for bind changes to take effect")
    _reload_daemon_if_running()


@config_group.command(name="path")
@handle_errors
def config_path() -> None:
    """Print the config file location."""
    print(paths.config_file())


@config_group.command(name="edit")
@handle_errors
def config_edit() -> None:
    """Open the config in $VISUAL/$EDITOR, then reload the daemon."""
    config_mod.load()  # materialise the file with defaults first
    editor = os.environ.get("VISUAL") or os.environ.get("EDITOR") or "vi"
    try:
        argv = shlex.split(editor)
    except ValueError as exc:
        render.fail(
            f"invalid editor command {render.safe_markup(repr(editor))}: {render.safe_markup(str(exc))}"
        )
        sys.exit(1)
    if not argv:
        argv = ["vi"]
    result = subprocess.run([*argv, str(paths.config_file())], check=False)
    if result.returncode != 0:
        render.warn(f"editor exited with status {result.returncode} — daemon not reloaded")
        sys.exit(result.returncode)
    broken = config_mod.parse_error()
    if broken:
        render.fail(f"config is not valid TOML — daemon not reloaded ({render.safe_markup(broken)})")
        sys.exit(1)
    _reload_daemon_if_running()


# ---------------------------------------------------------------------------
# doctor / completion
# ---------------------------------------------------------------------------


_LOW_DISK = 2 * 1024**3


class _Report:
    """Doctor's running tally: records checks and optionally streams to stderr."""

    def __init__(self, *, emit_text: bool = True) -> None:
        self.failures = 0
        self.checks: list[dict[str, str]] = []
        self._emit_text = emit_text

    def ok(self, name: str, message: str) -> None:
        self.checks.append({"name": name, "status": "ok", "message": message})
        if self._emit_text:
            render.ok(render.safe_markup(message))

    def warn(self, name: str, message: str) -> None:
        self.checks.append({"name": name, "status": "warn", "message": message})
        if self._emit_text:
            render.warn(render.safe_markup(message))

    def fail(self, name: str, message: str) -> None:
        self.failures += 1
        self.checks.append({"name": name, "status": "fail", "message": message})
        if self._emit_text:
            render.fail(render.safe_markup(message))


def _probe_writable(directory: Path) -> str | None:
    """Return an error string if *directory* cannot be written to, else None."""
    try:
        with tempfile.NamedTemporaryFile(dir=directory, prefix=".torsh-probe-", delete=True):
            pass
    except OSError as exc:
        return exc.strerror or str(exc)
    return None


def _check_runtime(report: _Report, config: config_mod.Config) -> None:
    report.ok("runtime", f"torsh {__version__} on Python {sys.version.split()[0]}")
    try:
        import libtorrent as lt

        report.ok("libtorrent", f"libtorrent {lt.version}")
    except ImportError as exc:  # pragma: no cover - a broken wheel, not a code path
        report.fail("libtorrent", f"libtorrent import failed: {exc}")


def _check_config(report: _Report, config: config_mod.Config) -> None:
    broken = config_mod.parse_error()
    if broken:
        # load() falls back to defaults silently, so without this the user
        # just sees their settings "not working" with nothing to point at.
        report.fail(
            "config",
            f"config at {paths.config_file()} is not valid TOML — running on defaults ({broken})",
        )
    else:
        report.ok("config", f"config at {paths.config_file()}")


def _check_state(report: _Report, config: config_mod.Config) -> None:
    state = paths.state_dir()
    try:
        paths.ensure_dirs()
    except OSError as exc:
        report.fail("state", f"state dir {state} unusable: {exc}")
        return
    unwritable = _probe_writable(state)
    if unwritable is not None:
        report.fail("state", f"state dir {state} not writable: {unwritable}")
        return
    report.ok("state", f"state at {state}")
    corrupt = sorted(paths.resume_dir().glob("*.corrupt"))
    if corrupt:
        report.warn("resume", f"{len(corrupt)} quarantined corrupt resume file(s) in {paths.resume_dir()}")


def _check_downloads(report: _Report, config: config_mod.Config) -> None:
    download_dir = config.downloads.resolved_dir()
    try:
        download_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        report.fail("downloads", f"downloads dir {download_dir} not writable: {exc}")
        return
    unwritable = _probe_writable(download_dir)
    if unwritable is not None:
        report.fail("downloads", f"downloads dir {download_dir} not writable: {unwritable}")
        return
    try:
        usage = shutil.disk_usage(download_dir)
    except OSError as exc:
        report.fail("downloads", f"downloads dir {download_dir} unusable: {exc}")
        return
    line = f"downloads → {download_dir} ({fmt_size(usage.free)} free)"
    if usage.free < _LOW_DISK:
        report.warn("downloads", f"{line} — less than {fmt_size(_LOW_DISK)} free")
    else:
        report.ok("downloads", line)


def _check_daemon(report: _Report, config: config_mod.Config) -> None:
    try:
        with ipc.Client(call_timeout=3.0, connect_timeout=1.0) as client:
            pong = client.call("ping")
            session = client.call("session")
    except ipc.DaemonUnavailable:
        if config.daemon.autostart:
            report.ok("daemon", "daemon not running (will autostart on demand)")
        else:
            report.warn("daemon", "daemon not running (autostart disabled — run `torsh daemon start`)")
        return
    report.ok("daemon", f"daemon running — {session['torrents']} torrent(s), port {session['listen_port']}")
    if session.get("listen_error"):
        report.warn("listen", f"listen error: {session['listen_error']}")
    if pong["version"] != __version__:
        # A pip upgrade leaves the *old* daemon running, so every command
        # keeps talking to yesterday's engine — baffling in the wild.
        report.warn(
            "version",
            f"daemon is running torsh {pong['version']}, this CLI is {__version__}"
            " — `torsh daemon restart` to pick up the upgrade",
        )
    if not config.network.dht:
        report.ok("dht", "DHT disabled by config")
    elif session["dht_nodes"] > 0:
        report.ok("dht", f"DHT: {session['dht_nodes']} nodes")
    else:
        report.warn("dht", "DHT: 0 nodes (still bootstrapping?) — magnets may resolve slowly")


# Order matters: cheapest and most fundamental first, so the output reads as
# a narrowing diagnosis rather than a bag of unrelated lines.
_CHECKS = (_check_runtime, _check_config, _check_state, _check_downloads, _check_daemon)


@click.command()
@click.option("--json", "as_json", is_flag=True, help="Emit diagnostic results as JSON.")
@handle_errors
def doctor(as_json: bool) -> None:
    """Check that everything torsh needs is in order."""
    report = _Report(emit_text=not as_json)
    config = config_mod.load(create=False)
    for check in _CHECKS:
        check(report, config)
    if as_json:
        render.emit_json({"ok": report.failures == 0, "checks": report.checks})
    if report.failures:
        sys.exit(1)


_COMPLETION_HOWTO = {
    "bash": 'eval "$(_TORSH_COMPLETE=bash_source torsh)"   # add to ~/.bashrc',
    "zsh": 'eval "$(_TORSH_COMPLETE=zsh_source torsh)"    # add to ~/.zshrc',
    "fish": "_TORSH_COMPLETE=fish_source torsh | source    # add to ~/.config/fish/config.fish",
}


@click.command()
@click.argument("shell", type=click.Choice(["bash", "zsh", "fish"]))
@handle_errors
def completion(shell: str) -> None:
    """Print the shell-completion script for bash, zsh or fish."""
    from click.shell_completion import get_completion_class

    from . import main

    comp_cls = get_completion_class(shell)
    if comp_cls is None:  # pragma: no cover - guarded by click.Choice
        render.fail(f"unsupported shell: {render.safe_markup(shell)}")
        sys.exit(1)
    script = comp_cls(main, {}, "torsh", "_TORSH_COMPLETE").source()
    print(script, end="" if script.endswith("\n") else "\n", flush=True)
    render.econsole().print(f"[dim]# activate: {_COMPLETION_HOWTO[shell]}[/]")
