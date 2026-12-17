"""The torsh TUI: a live dashboard over the daemon's RPC socket.

Design notes
------------
* All data arrives over :class:`torsh.ipc.AsyncClient`; the UI owns no
  torrent state beyond the last snapshot, so it can reconnect at any time.
* The table diffs cell-by-cell against row keys (infohashes): no flicker,
  no cursor jumps, updates in O(changed cells).
* Every action goes through the command palette (ctrl+p) as well as a key,
  so features stay discoverable.
"""

from __future__ import annotations

import contextlib
import os
import sys
import time
from collections import deque
from functools import partial
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.markup import escape
from rich.progress_bar import ProgressBar
from rich.table import Table as RichTable
from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.command import DiscoveryHit, Hit, Hits, Provider
from textual.containers import Container, Horizontal
from textual.css.query import NoMatches
from textual.events import Resize
from textual.fuzzy import Matcher
from textual.theme import Theme
from textual.widgets import (
    DataTable,
    Footer,
    Input,
    Sparkline,
    Static,
    TabbedContent,
    TabPane,
)

from .. import __version__, ipc
from .. import config as config_mod
from .._theme import AMBER, CYAN, DIM, GREEN, MAGENTA, MAX_RATE, RED, STATUS_STYLE, VIOLET
from ..select import GROUPS, SORT_KEYS
from ..units import fmt_duration, fmt_eta, fmt_limit, fmt_percent, fmt_rate, fmt_ratio, fmt_size
from .modals import (
    AddTorrentModal,
    HelpModal,
    LimitsModal,
    MoveModal,
    PrioritiesModal,
    RemoveModal,
    clean_text,
)

TORSH_THEME = Theme(
    name="torsh",
    primary=CYAN,
    secondary=VIOLET,
    accent=MAGENTA,
    success=GREEN,
    warning=AMBER,
    error=RED,
    foreground="#c9d4ff",
    background="#0a0e1a",
    surface="#10152a",
    panel="#161c33",
    dark=True,
)

# Backwards-compatible alias for the shared palette in torsh._theme.
STATUS_GLYPHS: dict[str, tuple[str, str]] = STATUS_STYLE

STATUS_ORDER = ["all", "active", "downloading", "seeding", "queued", "paused", "done", "errored"]

COLUMNS_WIDE = ["sel", "id", "name", "progress", "size", "down", "up", "eta", "ratio", "peers", "status"]
COLUMNS_MEDIUM = ["sel", "id", "name", "progress", "size", "down", "status"]
COLUMNS_NARROW = ["sel", "id", "name", "progress", "status"]
_SORTABLE = ["id", "name", "progress", "size", "down", "up", "eta", "ratio", "added"]

_HEADER_LABELS = {
    "sel": " ",
    "id": "ID",
    "name": "NAME",
    "progress": "PROGRESS",
    "size": "SIZE",
    "down": "DOWN",
    "up": "UP",
    "eta": "ETA",
    "ratio": "RATIO",
    "peers": "PEERS",
    "status": "STATUS",
}

_COLUMN_WIDTHS = {
    "sel": 1,
    "id": 4,
    "progress": 21,
    "size": 9,
    "down": 11,
    "up": 11,
    "eta": 7,
    "ratio": 7,
    "peers": 5,
    "status": 13,
}

_DETAILS_WIDTH = 44
_COMPACT_HEADER_WIDTH = 100
_MAX_BACKOFF = 5.0
_PIECES_BAR_WIDTH = 28


def _expand_uri(uri: str) -> str:
    """Local paths become absolute — the daemon has its own cwd."""
    if uri.startswith(("magnet:", "http://", "https://")):
        return uri
    path = Path(uri).expanduser()
    if path.exists():
        return str(path.resolve())
    return uri


def _absolute_dir(value: str) -> str | None:
    """`~/isos` or `isos` means the user's path, never the daemon's cwd."""
    return os.path.abspath(os.path.expanduser(value)) if value else None


def _pick_columns(table_width: int) -> list[str]:
    if table_width >= 128:
        return COLUMNS_WIDE
    if table_width >= 84:
        return COLUMNS_MEDIUM
    return COLUMNS_NARROW


def status_cell(status: str) -> Text:
    glyph, color = STATUS_STYLE.get(status, ("•", "white"))
    return Text(f"{glyph} {status}", style=color)


def _pieces_map_bar(buckets: list[float], max_width: int = _PIECES_BAR_WIDTH) -> Text:
    """Render a downsampled pieces availability strip using block characters."""
    if not buckets:
        return Text("")
    if len(buckets) > max_width:
        step = len(buckets) / max_width
        sampled = [
            sum(buckets[int(i * step) : max(int((i + 1) * step), int(i * step) + 1)])
            / max(1, max(int((i + 1) * step), int(i * step) + 1) - int(i * step))
            for i in range(max_width)
        ]
    else:
        sampled = buckets
    bar = Text()
    for val in sampled:
        if val >= 1.0:
            bar.append("█", style=GREEN)
        elif val >= 0.5:
            bar.append("▓", style=CYAN)
        elif val > 0.0:
            bar.append("▒", style=CYAN)
        else:
            bar.append("░", style=DIM)
    return bar


class TorshCommands(Provider):
    """Command palette provider: every torsh action, fuzzy-searchable."""

    @property
    def _commands(self) -> list[tuple[str, str, Any]]:
        app = self.app
        assert isinstance(app, TorshApp)
        entries: list[tuple[str, str, Any]] = [
            ("add: torrent / magnet / URL", "Open the add dialog", app.action_add),
            ("pause: selection", "Pause selected or focused torrent(s)", partial(app.bulk, "pause")),
            ("resume: selection", "Resume selected or focused torrent(s)", partial(app.bulk, "resume")),
            ("pause: everything", "Pause all torrents", partial(app.bulk, "pause", "all")),
            ("resume: everything", "Resume all torrents", partial(app.bulk, "resume", "all")),
            ("remove: selection", "Remove selected or focused torrent(s)", app.action_remove),
            ("verify: selection", "Verify local data for selection", app.action_verify),
            ("reannounce: selection", "Reannounce selection to trackers", app.action_reannounce),
            ("move: torrent data", "Move focused torrent data to another directory", app.action_move),
            ("sequential: toggle", "Toggle sequential (streaming) mode", app.action_sequential),
            ("priorities: per-file", "Set per-file download priorities", app.action_priorities),
            ("limits: torrent speed", "Set download/upload limits for focused torrent", app.action_limits),
            ("limits: global speed", "Set global download/upload limits", app.action_global_limits),
            ("export: save .torrent file", "Export focused torrent metadata to disk", app.action_export),
            ("copy: magnet URI", "Copy focused torrent magnet URI to clipboard", app.action_copy_magnet),
            ("queue: move to top", "Run this torrent first", partial(app.action_queue_move, "top")),
            ("queue: move to bottom", "Run this torrent last", partial(app.action_queue_move, "bottom")),
            ("select: all visible", "Toggle selection of all visible rows", app.action_select_all),
            ("select: clear selection", "Clear all selected torrents", app.clear_selection),
            ("details: toggle panel", "Show or hide the details panel", app.action_toggle_details),
            ("filter: clear", "Clear name filter and status filter", app.clear_filters),
            ("daemon: reload config", "Reload config.toml in the running daemon", app.action_reload_config),
            ("daemon: stop and quit", "Quit and stop the background daemon", app.action_quit_and_stop),
            ("help: keys", "Show the keyboard reference", app.action_help),
        ]
        entries.extend(
            (f"filter: {status}", f"Show {status} torrents", partial(app.set_status_filter, status))
            for status in STATUS_ORDER
        )
        entries.extend(
            (f"sort: {key}", f"Sort the list by {key}", partial(app.set_sort, key)) for key in _SORTABLE
        )
        return entries

    async def discover(self) -> Hits:
        for name, help_text, callback in self._commands[:10]:
            yield DiscoveryHit(name, callback, help=help_text)

    async def search(self, query: str) -> Hits:
        matcher: Matcher = self.matcher(query)
        for name, help_text, callback in self._commands:
            score = matcher.match(name)
            if score > 0:
                yield Hit(score, matcher.highlight(name), callback, help=help_text)


class TorshApp(App[str | None]):
    """torsh's interactive dashboard."""

    TITLE = "torsh"
    CSS_PATH = "styles.tcss"
    COMMANDS = App.COMMANDS | {TorshCommands}

    BINDINGS = [
        # visible in the footer
        Binding("a", "add", "Add"),
        Binding("space", "pause_resume", "Pause/Go"),
        Binding("d", "remove", "Remove"),
        Binding("slash", "focus_filter", "Filter"),
        Binding("i", "toggle_details", "Info"),
        Binding("question_mark", "help", "Help"),
        Binding("q", "quit", "Quit"),
        # power keys (documented in help)
        Binding("x", "toggle_select", show=False),
        Binding("asterisk", "select_all", show=False),
        Binding("escape", "clear_ui", show=False, priority=False),
        Binding("s", "sequential", show=False),
        Binding("v", "verify", show=False),
        Binding("t", "reannounce", show=False),
        Binding("m", "move", show=False),
        Binding("l", "limits", show=False),
        Binding("L", "global_limits", show=False),
        Binding("p", "priorities", show=False),
        Binding("y", "copy_magnet", show=False),
        Binding("e", "export", show=False),
        Binding("h", "file_priority('high')", show=False),
        Binding("n", "file_priority('normal')", show=False),
        Binding("shift+up", "queue_move('up')", show=False),
        Binding("shift+down", "queue_move('down')", show=False),
        Binding("f", "cycle_status_filter", show=False),
        Binding("r", "refresh_now", show=False),
        Binding("j", "cursor_down", show=False),
        Binding("k", "cursor_up", show=False),
        Binding("g", "cursor_top", show=False),
        Binding("G", "cursor_bottom", show=False),
        *[Binding(str(n), f"sort_column({n})", show=False) for n in range(1, 9)],
    ]

    HELP_SECTIONS = [
        (
            "Act",
            [
                ("a", "add torrents (paste many at once)"),
                ("space", "pause / resume (or toggle skip on Files tab)"),
                ("d", "remove (choose: keep or delete files)"),
                ("v / t", "verify data / reannounce"),
                ("m", "move data to another directory"),
                ("y", "copy magnet URI to clipboard"),
                ("e", "export .torrent file"),
            ],
        ),
        (
            "Tune",
            [
                ("s", "toggle sequential (streaming) order"),
                ("p", "per-file priorities modal"),
                ("h n l s / space", "in Files tab: set priority / toggle skip"),
                ("l / L", "torrent limits / global limits"),
                ("shift+↑ ↓", "move up / down the download queue"),
            ],
        ),
        (
            "Find",
            [
                ("/", "fuzzy filter by name (Esc clears)"),
                ("f", "cycle status filter"),
                ("1–8", "sort by column (again: reverse)"),
            ],
        ),
        (
            "Select",
            [
                ("x", "select / deselect row"),
                ("*", "select all visible"),
                ("Esc", "clear selection · filter · dialog"),
            ],
        ),
        (
            "Move",
            [
                ("j k / ↑ ↓", "move cursor (active table)"),
                ("g / G", "jump to top / bottom"),
                ("i", "toggle the details panel"),
                ("r", "refresh now"),
                ("q", "quit (downloads keep running)"),
            ],
        ),
    ]

    def __init__(self, config: config_mod.Config) -> None:
        super().__init__()
        self.config = config
        self.client = ipc.AsyncClient()
        self.torrents: list[dict[str, Any]] = []
        self.view_rows: list[dict[str, Any]] = []
        self.selected: set[str] = set()
        self.filter_text = ""
        self.status_filter = config.ui.status_filter if config.ui.status_filter in STATUS_ORDER else "all"
        sort = config.ui.sort.lstrip("-")
        self.sort_key = sort if sort in SORT_KEYS else "id"
        self.sort_reverse = config.ui.sort.startswith("-")
        self.connected = False
        self._ever_connected = False
        self._warned_disconnected = False
        self._backoff = 1.0
        self._next_retry_at = 0.0
        self.session: dict[str, Any] = {}
        self._down_hist: deque[float] = deque([0.0] * 60, maxlen=60)
        self._up_hist: deque[float] = deque([0.0] * 60, maxlen=60)
        self._refresh_interval = 1.0 / max(0.2, config.ui.refresh_hz)
        self._last_spark_at = 0.0
        self._prev_progress: dict[str, float] = {}
        self._prev_status: dict[str, str] = {}
        self._row_snapshot: dict[str, tuple[Any, ...]] = {}
        self._columns = COLUMNS_WIDE
        self._last_table_width = 0
        self._refreshing = False
        self._details_visible = config.ui.show_details
        self._details_timer: Any = None
        self._details_seq = 0
        self._detail_tab_hash: dict[str, str | None] = {}
        self._files_snapshot: dict[str, tuple[Any, ...]] = {}
        self._peers_snapshot: dict[str, tuple[Any, ...]] = {}
        self._trackers_snapshot: dict[str, tuple[Any, ...]] = {}
        self._files_cache: dict[str, dict[str, Any]] = {}
        self._persist_gen = 0

    # ------------------------------------------------------------------
    # Layout
    # ------------------------------------------------------------------

    def compose(self) -> ComposeResult:
        with Horizontal(id="header"):
            yield Static(f"⌁ torsh [dim]{__version__}[/]", id="brand")
            yield Static("connecting…", id="session-line")
            with Horizontal(classes="spark-box"):
                yield Static("↓", classes="spark-label -down")
                yield Sparkline(list(self._down_hist), id="spark-down")
            with Horizontal(classes="spark-box"):
                yield Static("↑", classes="spark-label -up")
                yield Sparkline(list(self._up_hist), id="spark-up")
        with Horizontal(id="filter-bar"):
            yield Input(placeholder="fuzzy filter… (Esc to clear)", id="filter-input")
        with Horizontal(id="main"):
            yield DataTable(id="torrents", cursor_type="row", zebra_stripes=True)
            with Container(id="details"), TabbedContent(initial="overview"):
                with TabPane("Overview", id="overview"):
                    yield Static("", id="overview-body")
                with TabPane("Files", id="files"):
                    yield DataTable(id="files-table", cursor_type="row")
                with TabPane("Peers", id="peers"):
                    yield DataTable(id="peers-table", cursor_type="row")
                with TabPane("Trackers", id="trackers"):
                    yield DataTable(id="trackers-table", cursor_type="row")
        yield Static("", id="status-bar")
        yield Footer()

    async def on_mount(self) -> None:
        self.register_theme(TORSH_THEME)
        self.theme = "torsh"

        self._columns = _pick_columns(self._table_width())
        self._setup_columns()
        self._setup_detail_tables()
        self._reflow_header()
        if self._details_visible:
            self.query_one("#details").add_class("-visible")

        self.set_interval(self._refresh_interval, partial(self.refresh_data, scheduled=True))
        await self.refresh_data()
        self.query_one("#torrents", DataTable).focus()

    async def on_unmount(self) -> None:
        # The daemon deliberately outlives the UI; its socket must not. Textual
        # dispatches Unmount to the App itself on shutdown, so this covers
        # every exit path (q, ctrl+c, the palette, an exception).
        with contextlib.suppress(Exception):
            await self.client.close()

    def _table_width(self, total_width: int | None = None) -> int:
        width = self.size.width if total_width is None else total_width
        if self._details_visible:
            details_w = min(_DETAILS_WIDTH, max(20, width // 2))
            return max(20, width - details_w)
        return width

    def _column_label(self, key: str) -> str:
        base = _HEADER_LABELS[key]
        if key == self.sort_key:
            return f"{base} {'▼' if self.sort_reverse else '▲'}"
        return base

    def _setup_columns(self, table_width: int | None = None) -> None:
        table = self.query_one("#torrents", DataTable)
        table.clear(columns=True)
        resolved_width = self._table_width() if table_width is None else table_width
        self._last_table_width = resolved_width
        fixed = sum(_COLUMN_WIDTHS[k] for k in self._columns if k != "name")
        padding = 2 * len(self._columns)
        name_width = max(12, min(52, resolved_width - fixed - padding - 2))
        for key in self._columns:
            width = name_width if key == "name" else _COLUMN_WIDTHS[key]
            table.add_column(self._column_label(key), key=key, width=width)
        self._row_snapshot.clear()

    def _setup_detail_tables(self) -> None:
        files = self.query_one("#files-table", DataTable)
        files.add_columns("file", "size", "done", "pri")
        peers = self.query_one("#peers-table", DataTable)
        peers.add_columns("address", "client", "via", "↓", "↑", "have")
        trackers = self.query_one("#trackers-table", DataTable)
        trackers.add_columns("tier", "tracker", "s/l", "status")

    def on_resize(self, event: Resize) -> None:
        # `App.is_mounted` is a *method* (is_mounted(widget)), so testing it
        # for truthiness would silently never guard anything — is_running is
        # the App-level "the DOM exists now" flag. Use `event.size.width`
        # because `self.size` may still hold the previous dimensions here.
        if not self.is_running:
            return
        width = event.size.width
        self._reflow_header(width)
        self._reflow_columns(width)
        with contextlib.suppress(NoMatches):
            self._update_session_line(width)

    def _reflow_header(self, total_width: int | None = None) -> None:
        """Below ~100 columns the sparklines crowd out the session summary."""
        width = self.size.width if total_width is None else total_width
        with contextlib.suppress(NoMatches):
            self.query_one("#header").set_class(width < _COMPACT_HEADER_WIDTH, "-compact")

    def _reflow_columns(self, total_width: int | None = None) -> None:
        table_width = self._table_width(total_width)
        wanted = _pick_columns(table_width)
        if wanted is not self._columns or abs(table_width - self._last_table_width) >= 2:
            self._columns = wanted
            try:
                self._setup_columns(table_width)
            except NoMatches:  # a resize can still land before compose() runs
                return
            self._render_table(full=True)

    # ------------------------------------------------------------------
    # Data refresh
    # ------------------------------------------------------------------

    async def refresh_data(self, *, scheduled: bool = False) -> None:
        if self._refreshing:
            return
        if scheduled and not self.connected and time.monotonic() < self._next_retry_at:
            return
        self._refreshing = True
        try:
            snapshot = await self._fetch_snapshot()
            if snapshot is None:
                return
            await self._apply_snapshot(snapshot["torrents"], snapshot["session"], scheduled=scheduled)
        finally:
            self._refreshing = False

    async def _fetch_snapshot(self) -> dict[str, Any] | None:
        try:
            snapshot = await self.client.call("snapshot")
        except Exception:  # noqa: BLE001 - daemon may be restarting
            self._mark_disconnected()
            return None
        self._mark_connected()
        return snapshot

    def _mark_connected(self) -> None:
        was_connected = self.connected
        self.connected = True
        self._backoff = 1.0
        self._next_retry_at = 0.0
        self._warned_disconnected = False
        if self._ever_connected and not was_connected:
            self.notify("connection restored", severity="information", markup=False)
        self._ever_connected = True
        with contextlib.suppress(NoMatches):
            self.query_one("#torrents", DataTable).remove_class("-disconnected")

    def _mark_disconnected(self) -> None:
        was_connected = self.connected
        self.connected = False
        if was_connected or not self._warned_disconnected:
            self._warned_disconnected = True
            self.notify("daemon unreachable — retrying…", severity="warning", markup=False)
        self._next_retry_at = time.monotonic() + self._backoff
        self._backoff = min(_MAX_BACKOFF, self._backoff * 2.0)
        with contextlib.suppress(NoMatches):
            self.query_one("#torrents", DataTable).add_class("-disconnected")
            self._update_session_line()

    async def _apply_snapshot(
        self,
        torrents: list[dict[str, Any]],
        session: dict[str, Any],
        *,
        scheduled: bool,
    ) -> None:
        self.torrents = torrents
        self.session = session
        if self.selected:
            alive = {t["hash"] for t in torrents}
            self.selected &= alive
        try:
            self._notify_transitions(torrents)
            self._append_rates(session, scheduled=scheduled)
            self._update_session_line()
            self._apply_view()
            self._render_table()
            if self._details_visible:
                await self._refresh_details()
            self._update_status_bar()
        except NoMatches:
            # A timer tick (or an RPC reply) can land while the DOM is being
            # torn down on exit — a vanished widget just means "stop painting".
            return

    def _notify_transitions(self, torrents: list[dict[str, Any]]) -> None:
        for t in torrents:
            h = t["hash"]
            prev = self._prev_progress.get(h)
            if prev is not None and prev < 1.0 <= t["progress"]:
                self.notify(
                    f"✓ {clean_text(t['name'])[:44]} finished",
                    severity="information",
                    timeout=6,
                    markup=False,
                )
            prev_status = self._prev_status.get(h)
            if prev_status not in (None, "error") and t["status"] == "error":
                name = clean_text(t["name"])[:38]
                err = clean_text(t.get("error", ""))[:60]
                self.notify(f"✗ {name}: {err}", severity="error", timeout=8, markup=False)
            self._prev_progress[h] = t["progress"]
            self._prev_status[h] = t["status"]
        if len(self._prev_progress) > len(torrents):
            alive = {t["hash"] for t in torrents}
            self._prev_progress = {h: v for h, v in self._prev_progress.items() if h in alive}
            self._prev_status = {h: v for h, v in self._prev_status.items() if h in alive}

    def _append_rates(self, session: dict[str, Any], *, scheduled: bool) -> None:
        if not scheduled:
            return
        now = time.monotonic()
        if now - self._last_spark_at < 0.8 * self._refresh_interval:
            return
        self._last_spark_at = now
        self._down_hist.append(float(session.get("down_rate", 0)))
        self._up_hist.append(float(session.get("up_rate", 0)))
        self.query_one("#spark-down", Sparkline).data = list(self._down_hist)
        self.query_one("#spark-up", Sparkline).data = list(self._up_hist)

    def _update_session_line(self, total_width: int | None = None) -> None:
        line = self.query_one("#session-line", Static)
        if not self.connected:
            line.update(f"[{RED}]● reconnecting…[/]")
            return
        s = self.session or {}
        limits = s.get("limits", {})
        width = self.size.width if total_width is None else total_width
        parts = [
            f"[{GREEN}]●[/] {s.get('torrents', 0)} torrents",
            f"[{CYAN}]↓ {fmt_rate(s.get('down_rate'))}[/]",
            f"[{GREEN}]↑ {fmt_rate(s.get('up_rate'))}[/]",
        ]
        # Chips drop off right-to-left as the terminal narrows: a session line
        # that wraps would push the header past its fixed three rows.
        if width >= 96 and (limits.get("down") or limits.get("up")):
            parts.append(f"[{AMBER}]limit ↓{fmt_limit(limits.get('down'))} ↑{fmt_limit(limits.get('up'))}[/]")
        if width >= 76:
            parts.append(f"[dim]dht {s.get('dht_nodes', 0)}[/]")
        line.update(" · ".join(parts))

    # ------------------------------------------------------------------
    # View pipeline: filter → sort → render
    # ------------------------------------------------------------------

    def _apply_view(self) -> None:
        torrents = self.torrents
        if self.status_filter != "all":
            torrents = [t for t in torrents if GROUPS[self.status_filter](t)]
        if self.filter_text:
            matcher = Matcher(self.filter_text)
            torrents = [t for t in torrents if matcher.match(t["name"]) > 0]
        self.view_rows = sorted(torrents, key=SORT_KEYS[self.sort_key], reverse=self.sort_reverse)

    def _row_cells(self, t: dict[str, Any]) -> dict[str, Any]:
        _, color = STATUS_STYLE.get(t["status"], ("•", "white"))
        bar = ProgressBar(
            total=1.0,
            completed=t["progress"],
            width=13,
            complete_style=color,
            finished_style=GREEN,
            style="grey23",
        )
        grid = RichTable.grid(padding=(0, 1))
        grid.add_column(width=13)
        grid.add_column(justify="right", width=6)
        grid.add_row(bar, Text(fmt_percent(t["progress"]).strip()))
        cells = {
            "sel": Text("▌", style=MAGENTA) if t["hash"] in self.selected else Text(" "),
            "id": Text(str(t["id"]), style=DIM, justify="right"),
            "name": Text(clean_text(t["name"]), overflow="ellipsis", no_wrap=True),
            "progress": grid,
            "size": Text(fmt_size(t["size"]), justify="right"),
            "down": Text(fmt_rate(t["down_rate"]), style=CYAN, justify="right"),
            "up": Text(fmt_rate(t["up_rate"]), style=GREEN, justify="right"),
            "eta": Text(fmt_eta(t["eta"]), justify="right"),
            "ratio": Text(fmt_ratio(t["ratio"]), justify="right"),
            "peers": Text(f"{t['seeds']}/{t['peers']}", style=DIM, justify="right"),
            "status": status_cell(t["status"]),
        }
        return {k: cells[k] for k in self._columns}

    def _row_fingerprint(self, t: dict[str, Any]) -> tuple[Any, ...]:
        return (
            t["hash"] in self.selected,
            t["id"],
            t["name"],
            round(t["progress"], 4),
            t["progress"] >= 1.0,
            t["size"],
            t["down_rate"],
            t["up_rate"],
            t["eta"],
            round(t["ratio"], 2),
            t["peers"],
            t["seeds"],
            t["status"],
        )

    def _render_table(self, full: bool = False) -> None:
        table = self.query_one("#torrents", DataTable)
        desired = [t["hash"] for t in self.view_rows]
        current = [key.value for key in table.rows]

        if full or desired != current:
            cursor_hash = self._cursor_hash()
            old_row = table.cursor_coordinate.row if table.row_count else 0
            table.clear()
            self._row_snapshot.clear()
            for t in self.view_rows:
                table.add_row(*self._row_cells(t).values(), key=t["hash"])
                self._row_snapshot[t["hash"]] = self._row_fingerprint(t)
            if cursor_hash in desired:
                table.move_cursor(row=desired.index(cursor_hash))
            elif desired:
                table.move_cursor(row=min(old_row, len(desired) - 1))
            return

        for t in self.view_rows:
            fingerprint = self._row_fingerprint(t)
            if self._row_snapshot.get(t["hash"]) == fingerprint:
                continue
            cells = self._row_cells(t)
            for column_key, value in cells.items():
                table.update_cell(t["hash"], column_key, value)
            self._row_snapshot[t["hash"]] = fingerprint

    def _cursor_hash(self) -> str | None:
        try:
            table = self.query_one("#torrents", DataTable)
        except NoMatches:  # a timer can land before compose() or after teardown
            return None
        if not table.row_count:
            return None
        try:
            row_key, _ = table.coordinate_to_cell_key(table.cursor_coordinate)
            return row_key.value
        except Exception:  # noqa: BLE001
            return None

    def _current(self) -> dict[str, Any] | None:
        h = self._cursor_hash()
        return next((t for t in self.view_rows if t["hash"] == h), None)

    def _targets(self) -> list[dict[str, Any]]:
        """Selected torrents, or the cursor row when nothing is selected."""
        if self.selected:
            pool = self.view_rows if (self.filter_text or self.status_filter != "all") else self.torrents
            return [t for t in pool if t["hash"] in self.selected]
        current = self._current()
        return [current] if current else []

    def _update_status_bar(self) -> None:
        parts = []
        if self.selected:
            parts.append(f"[{MAGENTA}]{len(self.selected)} selected[/]")
        if self.filter_text:
            parts.append(f"filter: [b]{escape(clean_text(self.filter_text))}[/]")
        if self.status_filter != "all":
            parts.append(f"show: [b]{self.status_filter}[/]")
        arrow = "▲" if not self.sort_reverse else "▼"
        parts.append(f"sort: {self.sort_key} {arrow}")
        parts.append(f"{len(self.view_rows)}/{len(self.torrents)}")
        self.query_one("#status-bar", Static).update("  ·  ".join(parts))

    # ------------------------------------------------------------------
    # Details panel
    # ------------------------------------------------------------------

    def _clear_details(self) -> None:
        self.query_one("#overview-body", Static).update("[dim]no torrent under the cursor[/]")
        for table_id in ("#files-table", "#peers-table", "#trackers-table"):
            self.query_one(table_id, DataTable).clear()
        self._files_snapshot.clear()
        self._peers_snapshot.clear()
        self._trackers_snapshot.clear()
        self._files_cache.clear()
        self._detail_tab_hash.clear()

    def _is_stale_detail(self, seq: int, target_hash: str, active_tab: str) -> bool:
        if seq != self._details_seq or not self._details_visible:
            return True
        if self._cursor_hash() != target_hash:
            return True
        try:
            return self.query_one(TabbedContent).active != active_tab
        except NoMatches:
            return True

    async def _fetch_detail(self, active_tab: str, target_hash: str) -> Any:
        method = {"overview": "get", "files": "files", "peers": "peers", "trackers": "trackers"}.get(active_tab)
        if method is None:
            return None
        return await self.client.call(method, hash=target_hash)

    def _render_detail(self, active_tab: str, target_hash: str, payload: Any) -> None:
        if active_tab == "overview":
            self.query_one("#overview-body", Static).update(self._overview_renderable(payload))
            self._detail_tab_hash["overview"] = target_hash
        elif active_tab == "files":
            self._fill_files(target_hash, payload)
        elif active_tab == "peers":
            self._fill_peers(target_hash, payload)
        elif active_tab == "trackers":
            self._fill_trackers(target_hash, payload)

    async def _refresh_details(self) -> None:
        if not self._details_visible:
            return
        self._details_seq += 1
        seq = self._details_seq
        try:
            current = self._current()
            if current is None:
                self._clear_details()
                return
            active_tab = self.query_one(TabbedContent).active
        except NoMatches:
            return
        target_hash = current["hash"]
        try:
            payload = await self._fetch_detail(active_tab, target_hash)
        except Exception:  # noqa: BLE001 - torrent may vanish mid-refresh
            return
        if payload is None or self._is_stale_detail(seq, target_hash, active_tab):
            return
        with contextlib.suppress(NoMatches):
            self._render_detail(active_tab, target_hash, payload)

    @staticmethod
    def _overview_base_rows(d: dict[str, Any]) -> list[tuple[str, Any]]:
        return [
            ("", Text(clean_text(d["name"]), style="bold")),
            ("status", status_cell(d["status"])),
            ("progress", f"{fmt_percent(d['progress']).strip()} of {fmt_size(d['size'])}"),
            ("speed", f"↓ {fmt_rate(d['down_rate'])}  ↑ {fmt_rate(d['up_rate'])}"),
            ("eta", fmt_eta(d["eta"])),
            ("ratio", f"{fmt_ratio(d['ratio'])} (↑ {fmt_size(d['uploaded'])})"),
            ("peers", f"{d['peers']} peers · {d['seeds']} seeds"),
            ("mode", "sequential" if d.get("sequential") else "rarest-first"),
            ("path", Text(clean_text(d["save_path"]))),
        ]

    @staticmethod
    def _overview_meta_rows(d: dict[str, Any]) -> list[tuple[str, Any]]:
        rows: list[tuple[str, Any]] = []
        if d.get("queue", -1) >= 0:
            rows.append(("queue", f"#{d['queue']}"))
        if d.get("file_count"):
            rows.append(("files", str(d["file_count"])))
        if d.get("active_for"):
            rows.append(("active", fmt_duration(d["active_for"])))
        if d.get("next_announce") is not None:
            rows.append(("announce", fmt_duration(d["next_announce"])))
        if d.get("current_tracker"):
            rows.append(("tracker", Text(clean_text(d["current_tracker"]))))
        if d.get("piece_count"):
            pieces = f"{d.get('pieces_have', 0)}/{d['piece_count']} × {fmt_size(d.get('piece_size'))}"
            rows.append(("pieces", pieces))
        if d.get("pieces_map"):
            rows.append(("map", _pieces_map_bar(d["pieces_map"])))
        return rows

    @staticmethod
    def _overview_tail_rows(d: dict[str, Any]) -> list[tuple[str, Any]]:
        rows: list[tuple[str, Any]] = []
        if d.get("private"):
            rows.append(("private", "yes"))
        if d.get("creator"):
            rows.append(("creator", Text(clean_text(d["creator"]))))
        if d.get("comment"):
            rows.append(("comment", Text(clean_text(d["comment"]))))
        if d.get("error"):
            rows.append(("error", Text(clean_text(d["error"]), style=RED)))
        rows.append(("hash", Text(clean_text(d["hash"]), style="#3d4666")))
        return rows

    def _overview_renderable(self, d: dict[str, Any]) -> RichTable:
        grid = RichTable.grid(padding=(0, 1))
        grid.add_column(justify="right", style=DIM, no_wrap=True)
        grid.add_column(overflow="fold")
        rows = self._overview_base_rows(d) + self._overview_meta_rows(d) + self._overview_tail_rows(d)
        for key, value in rows:
            grid.add_row(key, value if isinstance(value, Text) else str(value))
        return grid

    def _diff_detail_table(
        self,
        table_id: str,
        tab_key: str,
        torrent_hash: str,
        rows: list[tuple[str, tuple[Any, ...], list[Any]]],
        snapshots: dict[str, tuple[Any, ...]],
    ) -> None:
        table = self.query_one(table_id, DataTable)
        desired_keys = [k for k, _, _ in rows]
        current_keys = [k.value for k in table.rows]
        changed_torrent = self._detail_tab_hash.get(tab_key) != torrent_hash

        if changed_torrent or desired_keys != current_keys:
            old_key, old_row = self._table_cursor_state(table, changed_torrent)
            table.clear()
            snapshots.clear()
            for key, fp, cells in rows:
                table.add_row(*cells, key=key)
                snapshots[key] = fp
            self._detail_tab_hash[tab_key] = torrent_hash
            self._restore_detail_cursor(table, desired_keys, old_key, old_row, changed_torrent)
            return

        col_keys = [col.key for col in table.ordered_columns]
        for key, fp, cells in rows:
            if snapshots.get(key) == fp:
                continue
            for col_key, value in zip(col_keys, cells, strict=False):
                table.update_cell(key, col_key, value)
            snapshots[key] = fp

    @staticmethod
    def _table_cursor_state(table: DataTable, reset: bool) -> tuple[str | None, int]:
        if reset or not table.row_count:
            return None, 0
        old_row = table.cursor_coordinate.row
        try:
            row_key, _ = table.coordinate_to_cell_key(table.cursor_coordinate)
            return row_key.value, old_row
        except Exception:  # noqa: BLE001
            return None, old_row

    @staticmethod
    def _restore_detail_cursor(
        table: DataTable,
        desired_keys: list[str],
        old_key: str | None,
        old_row: int,
        changed_torrent: bool,
    ) -> None:
        if changed_torrent or not desired_keys:
            return
        if old_key in desired_keys:
            table.move_cursor(row=desired_keys.index(old_key))
        else:
            table.move_cursor(row=min(old_row, len(desired_keys) - 1))

    def _fill_files(self, torrent_hash: str, files: list[dict[str, Any]]) -> None:
        self._files_cache = {str(f["index"]): f for f in files}
        rows: list[tuple[str, tuple[Any, ...], list[Any]]] = []
        for f in files:
            key = str(f["index"])
            fp = (f["path"], f["size"], round(f["progress"], 4), f["priority_label"])
            cells: list[Any] = [
                Text(clean_text(f["path"]), overflow="ellipsis", no_wrap=True),
                fmt_size(f["size"]),
                fmt_percent(f["progress"]).strip(),
                f["priority_label"],
            ]
            rows.append((key, fp, cells))
        self._diff_detail_table("#files-table", "files", torrent_hash, rows, self._files_snapshot)

    def _fill_peers(self, torrent_hash: str, peers: list[dict[str, Any]]) -> None:
        ordered = sorted(
            peers,
            key=lambda p: (p.get("down_rate", 0) + p.get("up_rate", 0), p.get("progress", 0.0)),
            reverse=True,
        )
        rows: list[tuple[str, tuple[Any, ...], list[Any]]] = []
        seen: dict[str, int] = {}
        for p in ordered:
            addr = str(p["address"])
            count = seen.get(addr, 0)
            seen[addr] = count + 1
            key = addr if count == 0 else f"{addr}#{count}"
            via = clean_text(p.get("connection") or "TCP")
            fp = (addr, p["client"], via, p["down_rate"], p["up_rate"], round(p["progress"], 4))
            cells: list[Any] = [
                Text(clean_text(addr), overflow="ellipsis", no_wrap=True),
                Text(clean_text(p["client"]), overflow="ellipsis", no_wrap=True),
                via,
                fmt_rate(p["down_rate"]),
                fmt_rate(p["up_rate"]),
                fmt_percent(p["progress"]).strip(),
            ]
            rows.append((key, fp, cells))
        self._diff_detail_table("#peers-table", "peers", torrent_hash, rows, self._peers_snapshot)

    def _fill_trackers(self, torrent_hash: str, trackers: list[dict[str, Any]]) -> None:
        rows: list[tuple[str, tuple[Any, ...], list[Any]]] = []
        seen: dict[str, int] = {}
        for t in trackers:
            tier = t.get("tier", 0)
            base_key = f"{tier}:{t['url']}"
            count = seen.get(base_key, 0)
            seen[base_key] = count + 1
            key = base_key if count == 0 else f"{base_key}#{count}"
            state = "✓" if t.get("working") else ("✗" if t.get("fails") else "…")
            seeds = t.get("seeds", 0) or 0
            leeches = t.get("leeches", 0) or 0
            sl = f"{seeds}/{leeches}" if (seeds or leeches) else "—"
            msg = clean_text(t.get("message", ""))[:24]
            status_val = Text(f"{state} {msg}" if msg else state)
            fp = (tier, t["url"], seeds, leeches, state, msg)
            cells: list[Any] = [
                str(tier),
                Text(clean_text(t["url"]), overflow="ellipsis", no_wrap=True),
                sl,
                status_val,
            ]
            rows.append((key, fp, cells))
        self._diff_detail_table("#trackers-table", "trackers", torrent_hash, rows, self._trackers_snapshot)

    # ------------------------------------------------------------------
    # RPC helpers
    # ------------------------------------------------------------------

    @work(exclusive=False)
    async def bulk(self, method: str, scope: str | None = None) -> None:
        """Run a bulk RPC (pause/resume/recheck/reannounce) and report."""
        source = self.torrents if scope == "all" else self._targets()
        hashes = [t["hash"] for t in source]
        if not hashes:
            return
        try:
            count = await self.client.call(method, hashes=hashes)
            self.notify(f"{method}: {count} torrent(s)", severity="information", timeout=3, markup=False)
        except Exception as exc:  # noqa: BLE001
            self.notify(clean_text(exc), severity="error", markup=False)
        await self.refresh_data()

    # ------------------------------------------------------------------
    # Focus & table helpers
    # ------------------------------------------------------------------

    def _active_table(self) -> DataTable:
        focused = self.focused
        if isinstance(focused, DataTable):
            return focused
        return self.query_one("#torrents", DataTable)

    def _files_table_focused(self) -> bool:
        try:
            return self.focused is self.query_one("#files-table", DataTable)
        except NoMatches:
            return False

    def _focused_file_key(self) -> str | None:
        try:
            table = self.query_one("#files-table", DataTable)
        except NoMatches:
            return None
        if not table.row_count:
            return None
        try:
            row_key, _ = table.coordinate_to_cell_key(table.cursor_coordinate)
            return row_key.value
        except Exception:  # noqa: BLE001
            return None

    async def _apply_file_priority(self, label: str) -> None:
        current = self._current()
        file_key = self._focused_file_key()
        if current is None or file_key is None or self._detail_tab_hash.get("files") != current["hash"]:
            return
        try:
            await self.client.call("priorities", hash=current["hash"], changes={file_key: label})
            self.notify(f"file #{file_key} → {label}", timeout=2, markup=False)
        except Exception as exc:  # noqa: BLE001
            self.notify(clean_text(exc), severity="error", markup=False)
            return
        await self._refresh_details()

    # ------------------------------------------------------------------
    # Actions — navigation & selection
    # ------------------------------------------------------------------

    def action_cursor_down(self) -> None:
        self._active_table().action_cursor_down()

    def action_cursor_up(self) -> None:
        self._active_table().action_cursor_up()

    def action_cursor_top(self) -> None:
        self._active_table().move_cursor(row=0)

    def action_cursor_bottom(self) -> None:
        table = self._active_table()
        table.move_cursor(row=max(0, table.row_count - 1))

    def action_toggle_select(self) -> None:
        current = self._current()
        if current is None:
            return
        h = current["hash"]
        if h in self.selected:
            self.selected.discard(h)
        else:
            self.selected.add(h)
        self._row_snapshot.pop(h, None)  # force this row to re-render
        self._render_table()
        self.query_one("#torrents", DataTable).action_cursor_down()
        self._update_status_bar()

    def action_select_all(self) -> None:
        view_hashes = {t["hash"] for t in self.view_rows}
        if view_hashes and view_hashes <= self.selected:
            self.selected -= view_hashes
        else:
            self.selected |= view_hashes
        self._row_snapshot.clear()
        self._render_table()
        self._update_status_bar()

    def clear_selection(self) -> None:
        if not self.selected:
            return
        self.selected.clear()
        self._row_snapshot.clear()
        self._render_table()
        self._update_status_bar()

    def action_clear_ui(self) -> None:
        filter_input = self.query_one("#filter-input", Input)
        if filter_input.has_focus:
            filter_input.value = ""
            self.filter_text = ""
            self.query_one("#filter-bar").remove_class("-visible")
            self.query_one("#torrents", DataTable).focus()
            self._apply_view()
            self._render_table(full=True)
            self._update_status_bar()
        elif self.filter_text or self.status_filter != "all":
            self.clear_filters()
        elif self.selected:
            self.clear_selection()

    # ------------------------------------------------------------------
    # Actions — filter & sort
    # ------------------------------------------------------------------

    def action_focus_filter(self) -> None:
        self.query_one("#filter-bar").add_class("-visible")
        self.query_one("#filter-input", Input).focus()

    @on(Input.Changed, "#filter-input")
    def _on_filter_change(self, event: Input.Changed) -> None:
        self.filter_text = event.value.strip()
        self._apply_view()
        self._render_table(full=True)
        self._update_status_bar()

    @on(Input.Submitted, "#filter-input")
    def _on_filter_submit(self) -> None:
        self.query_one("#torrents", DataTable).focus()
        if not self.filter_text:
            self.query_one("#filter-bar").remove_class("-visible")

    def clear_filters(self) -> None:
        self.filter_text = ""
        self.status_filter = "all"
        self.query_one("#filter-input", Input).value = ""
        self.query_one("#filter-bar").remove_class("-visible")
        self._apply_view()
        self._render_table(full=True)
        self._update_status_bar()
        self._persist_ui()

    def set_status_filter(self, status: str) -> None:
        self.status_filter = status
        self._apply_view()
        self._render_table(full=True)
        self._update_status_bar()
        self._persist_ui()

    def action_cycle_status_filter(self) -> None:
        index = STATUS_ORDER.index(self.status_filter) if self.status_filter in STATUS_ORDER else 0
        self.set_status_filter(STATUS_ORDER[(index + 1) % len(STATUS_ORDER)])
        self.notify(f"showing: {self.status_filter}", timeout=2, markup=False)

    def set_sort(self, key: str) -> None:
        if self.sort_key == key:
            self.sort_reverse = not self.sort_reverse
        else:
            self.sort_key, self.sort_reverse = key, False
        self._apply_view()
        self._setup_columns()
        self._render_table(full=True)
        self._update_status_bar()
        self._persist_ui()

    def action_sort_column(self, number: int) -> None:
        if 1 <= number <= len(_SORTABLE):
            self.set_sort(_SORTABLE[number - 1])

    @on(DataTable.HeaderSelected, "#torrents")
    def _on_header(self, event: DataTable.HeaderSelected) -> None:
        key = event.column_key.value
        if key in SORT_KEYS:
            self.set_sort(key)

    @on(DataTable.RowHighlighted, "#torrents")
    def _on_row_highlight(self) -> None:
        # Debounced: holding j/k must not fire one RPC per row crossed.
        if not self._details_visible:
            return
        if self._details_timer is not None:
            self._details_timer.stop()
        self._details_timer = self.set_timer(0.15, self._refresh_details)

    @on(TabbedContent.TabActivated)
    async def _on_tab(self) -> None:
        if self._details_visible:
            await self._refresh_details()

    # ------------------------------------------------------------------
    # Actions — torrent operations
    # ------------------------------------------------------------------

    @work(exclusive=True, group="modal")
    async def action_add(self) -> None:
        result = await self.push_screen_wait(
            AddTorrentModal(
                str(self.config.downloads.resolved_dir()),
                self.config.downloads.sequential,
                start_paused_default=self.config.downloads.start_paused,
            )
        )
        if not result:
            return
        directory = _absolute_dir(result["dir"])
        added = 0
        for uri in result["uris"]:
            try:
                view = await self.client.call(
                    "add",
                    uri=_expand_uri(uri),
                    dir=directory,
                    paused=result["paused"],
                    sequential=result["sequential"],
                )
                added += 1
                self.notify(
                    f"+ {clean_text(view['name'])[:44]}",
                    severity="information",
                    timeout=4,
                    markup=False,
                )
            except Exception as exc:  # noqa: BLE001
                self.notify(f"✗ {clean_text(exc)[:70]}", severity="error", timeout=6, markup=False)
        if added:
            await self.refresh_data()

    @work(exclusive=False)
    async def _toggle_focused_file_priority(self) -> None:
        file_key = self._focused_file_key()
        if file_key is None:
            return
        info = self._files_cache.get(file_key, {})
        next_label = "normal" if info.get("priority_label") == "skip" else "skip"
        await self._apply_file_priority(next_label)

    @work(exclusive=False)
    async def action_file_priority(self, label: str) -> None:
        if not self._files_table_focused():
            return
        await self._apply_file_priority(label)

    def action_pause_resume(self) -> None:
        if self._files_table_focused():
            self._toggle_focused_file_priority()
            return
        targets = self._targets()
        if not targets:
            return
        active = [t for t in targets if t["status"] not in {"paused", "queued"}]
        self.bulk("pause" if active else "resume")

    async def _remove_targets(self, targets: list[dict[str, Any]], delete_data: bool) -> int:
        hashes = [t["hash"] for t in targets]
        try:
            count = await self.client.call("remove", hashes=hashes, delete_data=delete_data)
            for h in hashes:
                self.selected.discard(h)
            return int(count)
        except Exception as exc:  # noqa: BLE001
            if len(hashes) <= 1:
                self.notify(clean_text(exc), severity="error", markup=False)
                return 0
        # Fallback: remove surviving torrents one-by-one so one vanished hash
        # does not abort the whole selection.
        removed = 0
        for h in hashes:
            try:
                removed += int(await self.client.call("remove", hashes=[h], delete_data=delete_data))
                self.selected.discard(h)
            except Exception as exc:  # noqa: BLE001
                self.selected.discard(h)
                self.notify(clean_text(exc), severity="error", markup=False)
        return removed

    @work(exclusive=True, group="modal")
    async def action_remove(self) -> None:
        targets = self._targets()
        if not targets:
            return
        if self.config.ui.confirm_delete:
            mode = await self.push_screen_wait(RemoveModal([t["name"] for t in targets]))
            if mode is None:
                return
        else:
            mode = "keep"  # no-confirm mode never deletes data implicitly
        count = await self._remove_targets(targets, delete_data=mode == "data")
        if count:
            self.notify(
                f"removed {count} torrent(s)" + (" + files" if mode == "data" else ""),
                severity="warning",
                timeout=4,
                markup=False,
            )
        await self.refresh_data()

    def action_verify(self) -> None:
        self.bulk("recheck")

    def action_reannounce(self) -> None:
        self.bulk("reannounce")

    @work(exclusive=False)
    async def action_sequential(self) -> None:
        if self._files_table_focused():
            await self._apply_file_priority("skip")
            return
        targets = self._targets()
        if not targets:
            return
        enable = not targets[0]["sequential"]
        succeeded = 0
        for t in targets:
            try:
                await self.client.call("sequential", hash=t["hash"], enabled=enable)
                succeeded += 1
            except Exception as exc:  # noqa: BLE001
                self.notify(clean_text(exc), severity="error", markup=False)
        if succeeded:
            self.notify(
                f"sequential {'on' if enable else 'off'} · {succeeded} torrent(s)",
                timeout=3,
                markup=False,
            )
            await self.refresh_data()

    @work(exclusive=False)
    async def action_queue_move(self, move: str) -> None:
        current = self._current()
        if current is None:
            return
        try:
            position = await self.client.call("queue", hash=current["hash"], move=move)
        except Exception as exc:  # noqa: BLE001
            self.notify(clean_text(exc), severity="error", markup=False)
            return
        self.notify(
            f"queue #{position} · {clean_text(current['name'])[:36]}",
            timeout=2,
            markup=False,
        )
        await self.refresh_data()

    @work(exclusive=True, group="modal")
    async def action_move(self) -> None:
        current = self._current()
        if current is None:
            return
        new_dir = await self.push_screen_wait(MoveModal(current["name"], current["save_path"]))
        if not new_dir:
            return
        target_dir = _absolute_dir(new_dir)
        if not target_dir:
            return
        try:
            await self.client.call("move", hash=current["hash"], dir=target_dir)
            self.notify(f"moving → {clean_text(target_dir)}", timeout=4, markup=False)
        except Exception as exc:  # noqa: BLE001
            self.notify(clean_text(exc), severity="error", markup=False)
            return
        await self.refresh_data()

    @work(exclusive=True, group="modal")
    async def action_limits(self) -> None:
        # Every RPC is wrapped: an unhandled worker exception exits the whole
        # app (Textual's exit_on_error), and the daemon may vanish at any time.
        if self._files_table_focused():
            await self._apply_file_priority("low")
            return
        current = self._current()
        if current is None:
            return
        try:
            limits = await self.client.call("torrent_limits", hash=current["hash"])
        except Exception as exc:  # noqa: BLE001
            self.notify(clean_text(exc), severity="error", markup=False)
            return
        result = await self.push_screen_wait(
            LimitsModal(f"Limits — {clean_text(current['name'])[:40]}", limits["down"], limits["up"])
        )
        if result is None:
            return
        down, up = result
        try:
            await self.client.call("torrent_limits", hash=current["hash"], down=down, up=up)
            self.notify(f"limits: ↓ {fmt_limit(down)} ↑ {fmt_limit(up)}", timeout=3, markup=False)
        except Exception as exc:  # noqa: BLE001
            self.notify(clean_text(exc), severity="error", markup=False)
            return
        await self.refresh_data()

    @work(exclusive=True, group="modal")
    async def action_global_limits(self) -> None:
        try:
            limits = await self.client.call("global_limits")
        except Exception as exc:  # noqa: BLE001
            self.notify(clean_text(exc), severity="error", markup=False)
            return
        result = await self.push_screen_wait(LimitsModal("Global limits", limits["down"], limits["up"]))
        if result is None:
            return
        down, up = result
        try:
            await self.client.call("global_limits", down=down, up=up)
            self.notify(f"global limits: ↓ {fmt_limit(down)} ↑ {fmt_limit(up)}", timeout=3, markup=False)
        except Exception as exc:  # noqa: BLE001
            self.notify(clean_text(exc), severity="error", markup=False)
            return
        await self.refresh_data()

    @work(exclusive=True, group="modal")
    async def action_priorities(self) -> None:
        current = self._current()
        if current is None:
            return
        try:
            files = await self.client.call("files", hash=current["hash"])
        except Exception as exc:  # noqa: BLE001
            self.notify(clean_text(exc), severity="error", markup=False)
            return
        if not files:
            self.notify("metadata not downloaded yet", severity="warning", markup=False)
            return
        changes = await self.push_screen_wait(PrioritiesModal(current["name"], files))
        if not changes:
            return
        try:
            await self.client.call("priorities", hash=current["hash"], changes=changes)
            self.notify(f"priorities updated ({len(changes)} file(s))", timeout=3, markup=False)
        except Exception as exc:  # noqa: BLE001
            self.notify(clean_text(exc), severity="error", markup=False)
            return
        await self.refresh_data()

    @work(exclusive=False)
    async def action_copy_magnet(self) -> None:
        current = self._current()
        if current is None:
            return
        try:
            uri = await self.client.call("magnet", hash=current["hash"])
        except Exception as exc:  # noqa: BLE001
            self.notify(clean_text(exc), severity="error", markup=False)
            return
        self.copy_to_clipboard(uri)
        self.notify(f"copied magnet · {clean_text(current['name'])[:36]}", timeout=3, markup=False)

    @work(exclusive=True, group="modal")
    async def action_export(self) -> None:
        current = self._current()
        if current is None:
            return
        default_dir = str(self.config.downloads.resolved_dir())
        target = await self.push_screen_wait(
            MoveModal(
                current["name"],
                default_dir,
                title="Export .torrent",
                prompt="Destination file or directory:",
                ok_label="Export",
            )
        )
        if not target:
            return
        resolved = _absolute_dir(target)
        if not resolved:
            return
        if target.strip().endswith(("/", os.sep)) and not resolved.endswith(("/", os.sep)):
            resolved = f"{resolved}{os.sep}"
        try:
            written = await self.client.call("export", hash=current["hash"], target=resolved)
            self.notify(f"exported → {clean_text(written)}", timeout=4, markup=False)
        except Exception as exc:  # noqa: BLE001
            self.notify(clean_text(exc), severity="error", markup=False)

    @work(exclusive=False)
    async def action_reload_config(self) -> None:
        try:
            await self.client.call("reload")
            self.notify("daemon config reloaded", severity="information", timeout=3, markup=False)
        except Exception as exc:  # noqa: BLE001
            self.notify(clean_text(exc), severity="error", markup=False)
            return
        await self.refresh_data()

    def action_toggle_details(self) -> None:
        self._details_visible = not self._details_visible
        panel = self.query_one("#details")
        panel.set_class(self._details_visible, "-visible")
        if self._details_visible:
            self.call_after_refresh(self._refresh_details)
        elif self._details_timer is not None:
            self._details_timer.stop()
            self._details_timer = None
        self._reflow_columns()  # the table just gained/lost ~44 columns of width
        self._persist_ui()

    async def action_refresh_now(self) -> None:
        await self.refresh_data()

    @work(exclusive=True, group="modal")
    async def action_help(self) -> None:
        await self.push_screen_wait(HelpModal(self.HELP_SECTIONS))

    @work(exclusive=True, group="shutdown")
    async def action_quit_and_stop(self) -> None:
        with contextlib.suppress(Exception):  # it may already be gone
            await self.client.call("shutdown")
        self.exit(result="stopped", message="daemon stopped — nothing is seeding now")

    async def action_quit(self) -> None:
        # async to match App.action_quit's signature — Textual invokes actions
        # through `invoke()`, but a callback may also await it directly.
        active = sum(1 for t in self.torrents if t["status"] in {"downloading", "seeding", "metadata"})
        message = None
        if active:
            message = (
                f"{active} torrent(s) keep running in the daemon — "
                "`torsh ls` to peek, `torsh daemon stop` to stop everything"
            )
        self.exit(message=message)

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    def _persist_ui(self) -> None:
        # Update the in-memory config immediately and offload the locked
        # read-modify-write onto a worker thread so disk I/O never stalls
        # the Textual event loop.
        sort = ("-" if self.sort_reverse else "") + self.sort_key
        status_filter = self.status_filter
        show_details = self._details_visible
        self.config.ui.sort = sort
        self.config.ui.status_filter = status_filter
        self.config.ui.show_details = show_details
        self._persist_gen += 1
        self._write_ui_config(self._persist_gen, sort, status_filter, show_details)

    @work(thread=True, exclusive=True, group="persist")
    def _write_ui_config(self, gen: int, sort: str, status_filter: str, show_details: bool) -> None:
        def _apply(cfg: config_mod.Config) -> None:
            if gen != self._persist_gen:
                return
            cfg.ui.sort = sort
            cfg.ui.status_filter = status_filter
            cfg.ui.show_details = show_details

        with contextlib.suppress(OSError, ValueError):
            config_mod.update_config(_apply)


def run_tui() -> None:
    """CLI entry: make sure the daemon is up, then hand over the terminal."""
    console = Console(stderr=True)
    config = config_mod.load()

    if not ipc.daemon_running():
        if not config.daemon.autostart:
            console.print(f"[{RED}]✗ daemon is not running[/] — start it with [bold]torsh daemon start[/]")
            sys.exit(1)
        with console.status(f"[{CYAN}]starting the torsh daemon…", spinner="dots"):
            try:
                ipc.ensure_daemon(autostart=True).close()
            except ipc.DaemonUnavailable as exc:
                console.print(f"[{RED}]✗ {escape(str(exc))}[/]")
                sys.exit(1)

    app = TorshApp(config)
    result = app.run()  # textual prints the app's exit message (background hint) itself
    if result != "stopped":
        console.print(f"[{DIM}]torsh out — happy seeding.[/]")


__all__ = [
    "COLUMNS_MEDIUM",
    "COLUMNS_NARROW",
    "COLUMNS_WIDE",
    "MAX_RATE",
    "STATUS_GLYPHS",
    "STATUS_ORDER",
    "TORSH_THEME",
    "TorshApp",
    "TorshCommands",
    "run_tui",
    "status_cell",
]
