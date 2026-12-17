"""TUI smoke tests with Textual's headless pilot against a live daemon."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.test_daemon import running_daemon  # noqa: F401 - fixture reuse
from tests.test_engine import make_torrent
from torsh import config as config_mod
from torsh import ipc
from torsh.tui.app import TorshApp, _expand_uri


def test_expand_uri_normalises_local_paths(tmp_path):
    """The daemon has its own cwd — the TUI must send absolute paths."""
    torrent = tmp_path / "a.torrent"
    torrent.write_bytes(b"x")
    assert _expand_uri(str(torrent)) == str(torrent.resolve())
    assert _expand_uri("magnet:?xt=urn:btih:abc") == "magnet:?xt=urn:btih:abc"
    assert _expand_uri("https://example.org/a.torrent") == "https://example.org/a.torrent"
    assert _expand_uri("no-such-file.torrent") == "no-such-file.torrent"


def test_modals_do_not_shadow_textual_internals():
    """`_name` belongs to Textual's DOMNode — modals must not squat on it."""
    from torsh.tui.modals import MoveModal, PrioritiesModal

    move = MoveModal("ubuntu.iso", "/srv/downloads")
    assert move.name is None
    assert move._torrent_name == "ubuntu.iso"

    priorities = PrioritiesModal("ubuntu.iso", [])
    assert priorities.name is None
    assert priorities._torrent_name == "ubuntu.iso"


@pytest.fixture
def app(running_daemon):  # noqa: F811
    return TorshApp(config_mod.load())


@pytest.fixture
def torrent_added(running_daemon, tmp_path):  # noqa: F811
    src = tmp_path / "src"
    src.mkdir()
    _, meta = make_torrent(src)
    file = tmp_path / "tui.torrent"
    file.write_bytes(meta)
    with ipc.Client() as client:
        view = client.call("add", uri=str(file), paused=True)
    return view


@pytest.mark.asyncio
async def test_boot_renders_and_connects(app):
    async with app.run_test(size=(120, 35)) as pilot:
        await app.refresh_data()
        await pilot.pause()
        assert app.connected is True
        assert app.session["engine"].startswith("libtorrent")


@pytest.mark.asyncio
async def test_table_shows_torrent(app, torrent_added):
    async with app.run_test(size=(120, 35)) as pilot:
        await app.refresh_data()
        await pilot.pause()
        table = app.query_one("#torrents")
        assert table.row_count == 1
        assert app.view_rows[0]["name"] == "payload.bin"


@pytest.mark.asyncio
async def test_filter_narrows_list(app, torrent_added):
    async with app.run_test(size=(120, 35)) as pilot:
        await app.refresh_data()
        await pilot.press("slash")
        await pilot.pause()
        assert app.query_one("#filter-input").has_focus
        await pilot.press("z", "z", "z")
        await pilot.pause()
        assert app.view_rows == []
        await pilot.press("escape")
        await pilot.pause()
        assert app.filter_text == ""
        assert len(app.view_rows) == 1


@pytest.mark.asyncio
async def test_selection_and_pause_resume(app, torrent_added):
    async with app.run_test(size=(120, 35)) as pilot:
        await app.refresh_data()
        await pilot.pause()
        await pilot.press("x")
        assert len(app.selected) == 1
        await pilot.press("escape")
        assert app.selected == set()

        # resume the paused torrent via space (smart toggle); the daemon's
        # status cache refreshes at ~1 Hz, so poll for the transition.
        await pilot.press("space")
        statuses: set[str] = set()
        for _ in range(30):
            await pilot.pause(0.3)
            await app.refresh_data()
            statuses = {t["status"] for t in app.torrents}
            if statuses & {"downloading", "queued", "checking", "metadata", "seeding"}:
                break
        assert statuses & {"downloading", "queued", "checking", "metadata", "seeding"}


@pytest.mark.asyncio
async def test_add_modal_opens_and_cancels(app):
    from torsh.tui.modals import AddTorrentModal

    async with app.run_test(size=(120, 35)) as pilot:
        await pilot.press("a")
        await pilot.pause(0.3)
        assert isinstance(app.screen, AddTorrentModal)
        await pilot.press("escape")
        await pilot.pause(0.3)
        assert not isinstance(app.screen, AddTorrentModal)


@pytest.mark.asyncio
async def test_help_modal(app):
    from torsh.tui.modals import HelpModal

    async with app.run_test(size=(120, 35)) as pilot:
        await pilot.press("question_mark")
        await pilot.pause(0.3)
        assert isinstance(app.screen, HelpModal)
        await pilot.press("escape")
        await pilot.pause(0.3)
        assert not isinstance(app.screen, HelpModal)


@pytest.mark.asyncio
async def test_sort_and_status_filter_cycle(app, torrent_added):
    async with app.run_test(size=(120, 35)) as pilot:
        await app.refresh_data()
        await pilot.press("2")  # sort by name
        assert app.sort_key == "name"
        await pilot.press("2")
        assert app.sort_reverse is True

        await pilot.press("f")
        assert app.status_filter == "active"
        await pilot.press("f")
        assert app.status_filter == "downloading"
        await pilot.press("escape")  # clears filters
        assert app.status_filter == "all"


@pytest.mark.asyncio
async def test_queue_move_from_the_keyboard(app, torrent_added, tmp_path):
    src = tmp_path / "second"
    src.mkdir()
    _, meta = make_torrent(src, name="second.bin")
    file = tmp_path / "second.torrent"
    file.write_bytes(meta)
    with ipc.Client() as client:
        client.call("add", uri=str(file), paused=True)

    async with app.run_test(size=(120, 35)) as pilot:
        await app.refresh_data()
        await pilot.pause()
        target = app.view_rows[0]["hash"]  # cursor starts on the first row

        def position() -> int:
            return next(t["queue"] for t in app.torrents if t["hash"] == target)

        before = position()
        await pilot.press("shift+down")
        for _ in range(25):
            await pilot.pause(0.2)
            await app.refresh_data()
            if position() != before:
                break
        assert position() == before + 1


@pytest.mark.asyncio
async def test_details_panel_toggle(app, torrent_added):
    async with app.run_test(size=(120, 35)) as pilot:
        await app.refresh_data()
        await pilot.pause()
        visible_before = app._details_visible
        await pilot.press("i")
        await pilot.pause()
        assert app._details_visible is (not visible_before)


@pytest.mark.asyncio
async def test_the_daemon_socket_is_released_on_exit(app):
    """The daemon outlives the UI on purpose; its socket must not."""
    async with app.run_test(size=(120, 35)):
        await app.refresh_data()
        assert app.client.connected
    assert not app.client.connected


# ---------------------------------------------------------------------------
# Modals
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_untouched_limit_does_not_drift(app):
    """The prefill is rounded for humans ("1.2 MiB"). Parsing it back on
    Apply would quietly change a limit the user never touched — every time.
    """
    from torsh.tui.modals import LimitsModal

    exact = 1_234_567
    async with app.run_test(size=(120, 35)) as pilot:
        applied: list[object] = []
        app.push_screen(LimitsModal("Limits", exact, 0), applied.append)
        await pilot.pause()
        await pilot.press("enter")  # Apply, without editing either field
        await pilot.pause()
    assert applied == [(exact, 0)]


@pytest.mark.asyncio
async def test_an_edited_limit_is_parsed_and_garbage_is_refused(app):
    from textual.widgets import Input, Static

    from torsh.tui.modals import LimitsModal

    async with app.run_test(size=(120, 35)) as pilot:
        applied: list[object] = []
        app.push_screen(LimitsModal("Limits", 0, 0), applied.append)
        await pilot.pause()
        modal = app.screen
        modal.query_one("#down", Input).value = "12 parrots"
        await pilot.press("enter")
        await pilot.pause()
        assert applied == [], "a dialog that closes on bad input loses the edit"
        # Textual renamed Static.renderable → .content mid-range; torsh
        # supports both, so the test must read whichever exists.
        error_box = modal.query_one("#limit-error", Static)
        shown = getattr(error_box, "content", None) or getattr(error_box, "renderable", "")
        assert "parrots" in str(shown)

        modal.query_one("#down", Input).value = "2M"
        await pilot.press("enter")
        await pilot.pause()
    assert applied == [(2 * 1024**2, 0)]


@pytest.mark.asyncio
async def test_priorities_modal_collects_changes_as_you_go(app):
    from torsh.tui.modals import PrioritiesModal

    files = [
        {"index": 0, "path": "disc/movie.mkv", "size": 10, "progress": 0.0, "priority_label": "normal"},
        {"index": 1, "path": "disc/sample.mkv", "size": 10, "progress": 0.0, "priority_label": "normal"},
    ]
    async with app.run_test(size=(120, 35)) as pilot:
        applied: list[object] = []
        app.push_screen(PrioritiesModal("ubuntu.iso", files), applied.append)
        await pilot.pause()
        await pilot.press("s")  # skip the first file; the cursor advances
        await pilot.press("h")  # high on the second
        await pilot.press("enter")  # apply
        await pilot.pause()
    assert applied == [{"0": "skip", "1": "high"}]


@pytest.mark.asyncio
async def test_remove_modal_defaults_to_keeping_the_files(app):
    """Destructive by accident is not an option: Cancel is focused and the
    "keep" radio is preselected."""
    from torsh.tui.modals import RemoveModal

    async with app.run_test(size=(120, 35)) as pilot:
        chosen: list[object] = []
        app.push_screen(RemoveModal(["ubuntu.iso", "fedora.iso"]), chosen.append)
        await pilot.pause()
        assert app.screen.query_one("#cancel").has_focus
        await pilot.press("enter")  # activates the focused Cancel button
        await pilot.pause()
    assert chosen == [None]


# ---------------------------------------------------------------------------
# Actions that reach the daemon
# ---------------------------------------------------------------------------


async def _settle(pilot, app, predicate, tries: int = 30):
    """Poll the daemon until a change lands (its cache refreshes at ~1 Hz)."""
    for _ in range(tries):
        await pilot.pause(0.2)
        await app.refresh_data()
        if predicate():
            return True
    return False


@pytest.mark.asyncio
async def test_removing_from_the_table_asks_first_and_then_removes(app, torrent_added):
    from torsh.tui.modals import RemoveModal

    async with app.run_test(size=(120, 35)) as pilot:
        await app.refresh_data()
        await pilot.pause()
        assert len(app.torrents) == 1

        await pilot.press("d")
        await pilot.pause(0.3)
        assert isinstance(app.screen, RemoveModal), "removal must be confirmed"

        app.screen.dismiss("keep")  # keep the files, drop the torrent
        assert await _settle(pilot, app, lambda: app.torrents == [])


@pytest.mark.asyncio
async def test_sequential_toggles_for_the_row_under_the_cursor(app, torrent_added):
    async with app.run_test(size=(120, 35)) as pilot:
        await app.refresh_data()
        await pilot.pause()
        assert app.torrents[0]["sequential"] is False

        await pilot.press("s")
        assert await _settle(pilot, app, lambda: app.torrents[0]["sequential"] is True)

        await pilot.press("s")
        assert await _settle(pilot, app, lambda: app.torrents[0]["sequential"] is False)


@pytest.mark.asyncio
async def test_global_limits_round_trip_through_the_daemon(app):
    from torsh.tui.modals import LimitsModal

    async with app.run_test(size=(120, 35)) as pilot:
        await app.refresh_data()
        app.action_global_limits()
        await pilot.pause(0.3)
        assert isinstance(app.screen, LimitsModal)

        app.screen.dismiss((2 * 1024**2, 512 * 1024))
        assert await _settle(
            pilot, app, lambda: app.session.get("limits") == {"down": 2 * 1024**2, "up": 512 * 1024}
        )

    with ipc.Client() as client:  # ...and it is the daemon that now believes it
        assert client.call("global_limits") == {"down": 2 * 1024**2, "up": 512 * 1024}


@pytest.mark.asyncio
async def test_a_vanishing_daemon_is_reported_not_fatal(app, torrent_added):
    """The daemon can restart under the UI; the UI must survive and recover."""
    async with app.run_test(size=(120, 35)) as pilot:
        await app.refresh_data()
        await pilot.pause()
        assert app.connected is True

        with pytest.MonkeyPatch.context() as patch:

            async def unreachable(*args, **kwargs):
                raise ipc.DaemonUnavailable("daemon went away")

            patch.setattr(app.client, "call", unreachable)
            await app.refresh_data()
            assert app.connected is False

        await app.refresh_data()  # the real client is back
        assert app.connected is True


def test_absolute_dir_anchors_to_the_user_not_the_daemon(tmp_path, monkeypatch):
    from torsh.tui.app import _absolute_dir

    assert _absolute_dir("") is None
    monkeypatch.chdir(tmp_path)
    assert _absolute_dir("isos") == str(tmp_path / "isos")
    assert _absolute_dir("~/isos") == str(Path.home() / "isos")


# ---------------------------------------------------------------------------
# Wave 3B — safety, focus, details, actions, selection, resize, metadata
# ---------------------------------------------------------------------------


def test_status_order_and_sortable_alignment():
    from torsh.select import GROUPS
    from torsh.tui.app import _SORTABLE, STATUS_ORDER

    assert set(GROUPS) == set(STATUS_ORDER)
    assert len(GROUPS) == len(STATUS_ORDER)
    assert "added" in _SORTABLE


class _StubClient:
    """Minimal async RPC stub for deterministic TUI unit tests."""

    def __init__(
        self,
        *,
        torrents: list[dict] | None = None,
        files: list[dict] | None = None,
        peers: list[dict] | None = None,
        trackers: list[dict] | None = None,
        detail_extra: dict | None = None,
    ) -> None:
        self.torrents = torrents if torrents is not None else []
        self.files = files if files is not None else []
        self.peers = peers if peers is not None else []
        self.trackers = trackers if trackers is not None else []
        self.detail_extra = detail_extra or {}
        self.calls: list[tuple[str, dict]] = []

    def _snapshot(self) -> dict:
        return {
            "torrents": list(self.torrents),
            "session": {
                "torrents": len(self.torrents),
                "down_rate": 0,
                "up_rate": 0,
                "dht_nodes": 12,
                "limits": {"down": 0, "up": 0},
            },
        }

    def _set_priorities(self, changes: dict) -> list[int]:
        for idx, label in changes.items():
            for f in self.files:
                if str(f["index"]) == str(idx):
                    f["priority_label"] = label
        return [4] * len(self.files)

    async def call(self, method: str, **params):
        self.calls.append((method, params))
        if method == "snapshot":
            return self._snapshot()
        if method == "get":
            base = next(t for t in self.torrents if t["hash"] == params["hash"])
            return {**base, **self.detail_extra}
        if method == "magnet":
            return f"magnet:?xt=urn:btih:{params['hash']}"
        if method == "priorities":
            return self._set_priorities(params["changes"])
        static = {"files": self.files, "peers": self.peers, "trackers": self.trackers}
        if method in static:
            return list(static[method])
        return True

    async def close(self) -> None:
        pass


def _sample_torrent(
    tid: int = 1,
    info_hash: str = "a" * 40,
    name: str = "ubuntu.iso",
    status: str = "downloading",
    progress: float = 0.5,
) -> dict:
    return {
        "id": tid,
        "hash": info_hash,
        "name": name,
        "status": status,
        "progress": progress,
        "size": 1024 * 1024,
        "done": int(1024 * 1024 * progress),
        "downloaded": int(1024 * 1024 * progress),
        "uploaded": 0,
        "down_rate": 1000,
        "up_rate": 0,
        "eta": 60,
        "ratio": 0.0,
        "peers": 2,
        "seeds": 3,
        "sequential": False,
        "has_metadata": True,
        "queue": -1,
        "save_path": "/srv/downloads",
        "added": 1750000000 + tid,
        "error": "",
    }


@pytest.mark.asyncio
async def test_rich_markup_brackets_do_not_crash():
    from textual.widgets import Input, Static

    from torsh.tui.modals import LimitsModal, MoveModal, PrioritiesModal, RemoveModal

    nasty_name = "Movie [1080p] [/] [bold red]\x1b[31m.mkv"
    t = _sample_torrent(name=nasty_name, status="error")
    t["error"] = "bad [/] bracket error"
    stub = _StubClient(
        torrents=[t],
        detail_extra={
            "save_path": "/srv/[1080p]/[/]",
            "comment": "note [/] [b]raw",
            "creator": "maker [/]",
            "current_tracker": "http://tracker.local/[/]",
            "pieces_map": [1.0, 0.5, 0.2, 0.0],
        },
    )
    tui = TorshApp(config_mod.Config())
    tui.client = stub  # type: ignore[assignment]

    async with tui.run_test(size=(120, 35)) as pilot:
        await tui.refresh_data()
        await pilot.pause()

        # Filter bar with broken Rich markup brackets must not crash
        tui.action_focus_filter()
        tui.query_one("#filter-input", Input).value = "[/] [1080p]"
        await pilot.pause()
        assert tui.filter_text == "[/] [1080p]"

        # LimitsModal with markup-like garbage input escapes the error text
        tui.push_screen(LimitsModal(f"Limits — {nasty_name}", 0, 0))
        await pilot.pause()
        tui.screen.query_one("#down", Input).value = "[/]bad"
        await pilot.press("enter")
        await pilot.pause()
        err = tui.screen.query_one("#limit-error", Static)
        shown = getattr(err, "content", None) or getattr(err, "renderable", "")
        assert "bad" in str(shown)
        await pilot.press("escape")
        await pilot.pause()

        # Other modals with markup brackets in names/paths render safely
        prio_files = [
            {"index": 0, "path": "dir/[1080p]/[/].mkv", "size": 10, "progress": 0.0, "priority_label": "normal"}
        ]
        for modal in (
            RemoveModal([nasty_name]),
            MoveModal(nasty_name, "/srv/[1080p]"),
            PrioritiesModal(nasty_name, prio_files),
        ):
            tui.push_screen(modal)
            await pilot.pause()
            await pilot.press("escape")
            await pilot.pause()


@pytest.mark.asyncio
async def test_tab_does_not_focus_hidden_filter_input():
    stub = _StubClient(torrents=[_sample_torrent()])
    tui = TorshApp(config_mod.Config())
    tui.client = stub  # type: ignore[assignment]

    async with tui.run_test(size=(120, 35)) as pilot:
        await tui.refresh_data()
        await pilot.pause()
        filter_input = tui.query_one("#filter-input")
        for _ in range(10):
            await pilot.press("tab")
            await pilot.pause()
            assert tui.focused is not filter_input


@pytest.mark.asyncio
async def test_priorities_modal_enter_on_cancel_cancels_and_skips_noops():
    from torsh.tui.modals import PrioritiesModal

    files = [
        {"index": 0, "path": "a.mkv", "size": 10, "progress": 0.0, "priority_label": "normal"},
        {"index": 1, "path": "b.mkv", "size": 10, "progress": 0.0, "priority_label": "normal"},
    ]
    tui = TorshApp(config_mod.Config())
    tui.client = _StubClient()  # type: ignore[assignment]

    async with tui.run_test(size=(80, 24)) as pilot:
        chosen: list[object] = []
        tui.push_screen(PrioritiesModal("disc", files), chosen.append)
        await pilot.pause()
        # Buttons stay visible even on an 80x24 terminal
        cancel_btn = tui.screen.query_one("#cancel")
        assert cancel_btn.region.y + cancel_btn.region.height <= 24

        await pilot.press("s")  # change file 0 to skip
        cancel_btn.focus()
        await pilot.pause()
        await pilot.press("enter")  # must cancel, NOT apply!
        await pilot.pause()
        assert chosen == [None]

        # Changing a file and reverting back to its initial priority records no-op -> None
        reverted: list[object] = []
        tui.push_screen(PrioritiesModal("disc", files), reverted.append)
        await pilot.pause()
        await pilot.press("s")  # row 0 -> skip, cursor advances to row 1
        await pilot.press("k")  # back to row 0
        await pilot.press("n")  # back to initial "normal"
        await pilot.press("enter")  # apply via RowSelected
        await pilot.pause()
        assert reverted == [None]


@pytest.mark.asyncio
async def test_action_move_resolves_relative_dir(tmp_path, monkeypatch):
    from textual.widgets import Input

    monkeypatch.chdir(tmp_path)
    t = _sample_torrent()
    stub = _StubClient(torrents=[t])
    tui = TorshApp(config_mod.Config())
    tui.client = stub  # type: ignore[assignment]

    async with tui.run_test(size=(120, 35)) as pilot:
        await tui.refresh_data()
        await pilot.pause()
        tui.action_move()
        await pilot.pause()
        tui.screen.query_one("#dir", Input).value = "moved_here"
        await pilot.press("enter")
        await pilot.pause(0.2)

    move_calls = [params for method, params in stub.calls if method == "move"]
    assert move_calls == [{"hash": t["hash"], "dir": str(tmp_path / "moved_here")}]


@pytest.mark.asyncio
async def test_add_modal_respects_start_paused_and_rejects_empty():
    from textual.widgets import Static, Switch

    from torsh.tui.modals import AddTorrentModal

    cfg = config_mod.Config()
    cfg.downloads.start_paused = True
    tui = TorshApp(cfg)
    tui.client = _StubClient()  # type: ignore[assignment]

    async with tui.run_test(size=(80, 24)) as pilot:
        tui.action_add()
        await pilot.pause()
        assert isinstance(tui.screen, AddTorrentModal)
        assert tui.screen.query_one("#paused", Switch).value is True
        ok_btn = tui.screen.query_one("#ok")
        assert ok_btn.region.y + ok_btn.region.height <= 24

        # Submitting empty URIs displays an inline error and keeps modal open
        tui.screen.action_submit()
        await pilot.pause()
        assert isinstance(tui.screen, AddTorrentModal)
        err = tui.screen.query_one("#add-error", Static)
        shown = getattr(err, "content", None) or getattr(err, "renderable", "")
        assert shown
        await pilot.press("escape")
        await pilot.pause()


@pytest.mark.asyncio
async def test_limits_modal_rejects_above_max_rate():
    from textual.widgets import Input, Static

    from torsh.tui.modals import LimitsModal

    tui = TorshApp(config_mod.Config())
    tui.client = _StubClient()  # type: ignore[assignment]

    async with tui.run_test(size=(120, 35)) as pilot:
        applied: list[object] = []
        tui.push_screen(LimitsModal("Limits", 0, 0), applied.append)
        await pilot.pause()
        tui.screen.query_one("#down", Input).value = "10G"
        await pilot.press("enter")
        await pilot.pause()
        assert applied == []
        err = tui.screen.query_one("#limit-error", Static)
        shown = getattr(err, "content", None) or getattr(err, "renderable", "")
        assert "maximum" in str(shown)


@pytest.mark.asyncio
async def test_details_panel_renders_tabs_and_clears_when_empty():
    from io import StringIO

    from rich.console import Console
    from textual.widgets import DataTable, Static, TabbedContent

    t = _sample_torrent()
    stub = _StubClient(
        torrents=[t],
        files=[{"index": 0, "path": "movie.mkv", "size": 500, "progress": 0.5, "priority_label": "normal"}],
        peers=[
            {
                "address": "1.1.1.1:6881",
                "client": "slow",
                "connection": "TCP",
                "down_rate": 100,
                "up_rate": 0,
                "progress": 0.2,
            },
            {
                "address": "2.2.2.2:51413",
                "client": "fast",
                "connection": "uTP",
                "down_rate": 9000,
                "up_rate": 100,
                "progress": 0.8,
            },
        ],
        trackers=[
            {
                "tier": 1,
                "url": "udp://tracker.example:1337",
                "working": True,
                "fails": 0,
                "seeds": 12,
                "leeches": 4,
                "message": "",
            }
        ],
        detail_extra={
            "pieces_map": [1.0, 0.6, 0.2, 0.0],
            "active_for": 125,
            "next_announce": 42,
            "current_tracker": "udp://tracker.example:1337",
            "file_count": 1,
            "private": True,
            "comment": "hello world",
            "creator": "torsh",
        },
    )
    cfg = config_mod.Config()
    cfg.ui.show_details = True
    tui = TorshApp(cfg)
    tui.client = stub  # type: ignore[assignment]

    async with tui.run_test(size=(140, 35)) as pilot:
        await tui.refresh_data()
        await pilot.pause()

        overview_widget = tui.query_one("#overview-body", Static)
        renderable = getattr(overview_widget, "content", None) or getattr(overview_widget, "renderable", "")
        buf = StringIO()
        Console(file=buf, width=80).print(renderable)
        rendered = buf.getvalue()
        assert "█▓▒░" in rendered
        assert "hello world" in rendered
        assert "udp://tracker.example:1337" in rendered

        tabs = tui.query_one(TabbedContent)
        tabs.active = "files"
        await tui._refresh_details()
        assert tui.query_one("#files-table", DataTable).row_count == 1

        tabs.active = "peers"
        await tui._refresh_details()
        peers_table = tui.query_one("#peers-table", DataTable)
        assert peers_table.row_count == 2
        # Sorted by speed descending: 2.2.2.2 (uTP) comes first
        first_peer = peers_table.get_row_at(0)
        assert "2.2.2.2" in str(first_peer[0])
        assert str(first_peer[2]) == "uTP"

        tabs.active = "trackers"
        await tui._refresh_details()
        trackers_table = tui.query_one("#trackers-table", DataTable)
        assert trackers_table.row_count == 1
        first_tracker = trackers_table.get_row_at(0)
        assert str(first_tracker[0]) == "1"
        assert str(first_tracker[2]) == "12/4"

        # Empty library clears all detail tables and overview
        stub.torrents = []
        await tui.refresh_data()
        await pilot.pause()
        assert tui.query_one("#files-table", DataTable).row_count == 0
        assert tui.query_one("#peers-table", DataTable).row_count == 0
        assert tui.query_one("#trackers-table", DataTable).row_count == 0


@pytest.mark.asyncio
async def test_inline_files_tab_priority_keys():
    from textual.widgets import DataTable, TabbedContent

    t = _sample_torrent()
    stub = _StubClient(
        torrents=[t],
        files=[{"index": 0, "path": "track.flac", "size": 100, "progress": 0.0, "priority_label": "normal"}],
    )
    cfg = config_mod.Config()
    cfg.ui.show_details = True
    tui = TorshApp(cfg)
    tui.client = stub  # type: ignore[assignment]

    async with tui.run_test(size=(140, 35)) as pilot:
        await tui.refresh_data()
        tui.query_one(TabbedContent).active = "files"
        await tui._refresh_details()
        files_table = tui.query_one("#files-table", DataTable)
        files_table.focus()
        await pilot.pause()

        await pilot.press("h")
        await pilot.pause(0.1)
        await pilot.press("s")
        await pilot.pause(0.1)
        await pilot.press("space")  # skip -> normal
        await pilot.pause(0.1)

    prio_calls = [params["changes"] for method, params in stub.calls if method == "priorities"]
    assert prio_calls == [{"0": "high"}, {"0": "skip"}, {"0": "normal"}]


@pytest.mark.asyncio
async def test_copy_magnet_action_copies_to_clipboard():
    t = _sample_torrent()
    stub = _StubClient(torrents=[t])
    tui = TorshApp(config_mod.Config())
    tui.client = stub  # type: ignore[assignment]
    copied: list[str] = []

    async with tui.run_test(size=(120, 35)) as pilot:
        tui.copy_to_clipboard = copied.append  # type: ignore[method-assign]
        await tui.refresh_data()
        await pilot.pause()
        await pilot.press("y")
        await pilot.pause(0.1)

    assert copied == [f"magnet:?xt=urn:btih:{t['hash']}"]


@pytest.mark.asyncio
async def test_selection_pruning_and_filtered_select_all():
    t1 = _sample_torrent(tid=1, info_hash="1" * 40, name="ubuntu.iso", status="downloading")
    t2 = _sample_torrent(tid=2, info_hash="2" * 40, name="fedora.iso", status="seeding", progress=1.0)
    stub = _StubClient(torrents=[t1, t2])
    tui = TorshApp(config_mod.Config())
    tui.client = stub  # type: ignore[assignment]

    async with tui.run_test(size=(120, 35)):
        await tui.refresh_data()
        # Select both, then filter to seeding only
        tui.action_select_all()
        assert tui.selected == {t1["hash"], t2["hash"]}

        tui.set_status_filter("seeding")
        assert [t["hash"] for t in tui._targets()] == [t2["hash"]]

        # Pressing select_all while all visible (t2) are selected deselects only visible (t2)
        tui.action_select_all()
        assert tui.selected == {t1["hash"]}

        # Pressing select_all again adds visible (t2) back
        tui.action_select_all()
        assert tui.selected == {t1["hash"], t2["hash"]}

        # Removing t1 from snapshot prunes its stale hash from selected
        stub.torrents = [t2]
        await tui.refresh_data()
        assert tui.selected == {t2["hash"]}


@pytest.mark.asyncio
async def test_resize_reflows_name_width_and_compact_header():
    from textual.widgets import DataTable

    stub = _StubClient(torrents=[_sample_torrent()])
    cfg = config_mod.Config()
    cfg.ui.show_details = False
    tui = TorshApp(cfg)
    tui.client = stub  # type: ignore[assignment]

    async with tui.run_test(size=(140, 35)) as pilot:
        await tui.refresh_data()
        header = tui.query_one("#header")
        table = tui.query_one("#torrents", DataTable)
        assert not header.has_class("-compact")
        wide_name_w = table.columns["name"].width  # type: ignore[index]

        await pilot.resize_terminal(88, 30)
        await pilot.pause()
        assert header.has_class("-compact")
        narrow_name_w = table.columns["name"].width  # type: ignore[index]
        assert narrow_name_w != wide_name_w


@pytest.mark.asyncio
async def test_quit_and_stop_returns_stopped_sentinel():
    stub = _StubClient(torrents=[_sample_torrent()])
    tui = TorshApp(config_mod.Config())
    tui.client = stub  # type: ignore[assignment]

    async with tui.run_test(size=(120, 35)) as pilot:
        await tui.refresh_data()
        tui.action_quit_and_stop()
        await pilot.pause(0.2)

    assert tui.return_value == "stopped"
    assert any(method == "shutdown" for method, _ in stub.calls)
