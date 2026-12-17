"""CLI rendering: pure functions over torrent dicts, checked via rich capture."""

from __future__ import annotations

from typing import Any

from rich.console import Console

from torsh.cli import render


def _capture(renderable: Any, width: int = 120) -> str:
    console = Console(width=width, force_terminal=False)
    with console.capture() as cap:
        console.print(renderable)
    return cap.get()


def _torrent(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": 1,
        "name": "payload",
        "progress": 0.5,
        "status": "downloading",
        "size": 1024**2,
        "done": 512 * 1024,
        "down_rate": 10_240,
        "up_rate": 0,
        "eta": 51,
        "ratio": 0.25,
        "peers": 3,
        "seeds": 1,
    }
    base.update(overrides)
    return base


def test_progress_cell_shows_metadata_state():
    assert "fetching" in _capture(render.progress_cell(0.0, "metadata"))


def test_progress_cell_shows_bar_otherwise():
    out = _capture(render.progress_cell(0.5, "downloading"))
    assert "50.0%" in out


def test_torrent_table_adapts_and_formats():
    wide = _capture(render.torrent_table([_torrent()], width=120))
    assert "payload" in wide
    assert "10.0 KiB/s" in wide
    assert "downloading" in wide
    assert "1/3" in wide  # seeds/peers column present in the wide layout

    narrow = _capture(render.torrent_table([_torrent()], width=60), width=60)
    assert "payload" in narrow
    assert "10.0 KiB/s" not in narrow  # rate column dropped when space is tight


def _detail(**overrides: Any) -> dict[str, Any]:
    base = _torrent(hash="e2" * 20, downloaded=512 * 1024, uploaded=0, save_path="/srv/downloads")
    base.update(overrides)
    return base


def test_detail_panel_shows_queue_position_only_when_queued():
    assert "queue" in _capture(render.detail_panel(_detail(queue=3, status="queued")))
    # -1 is libtorrent's "not queued"; a bogus "#-1" row would just confuse.
    assert "queue" not in _capture(render.detail_panel(_detail(queue=-1)))


def test_watch_view_shows_session_header_and_hint():
    session = {
        "torrents": 2,
        "down_rate": 2048,
        "up_rate": 0,
        "limits": {"down": 2 * 1024**2, "up": 0},
        "dht_nodes": 42,
        "listen_port": 6881,
    }
    out = _capture(render.watch_view([_torrent()], session))
    assert "2" in out and "torrents" in out
    assert "dht 42" in out
    assert "limit" in out  # a set limit is surfaced
    assert "1/2 shown" in out
    assert "Ctrl+C" in out


def test_watch_view_empty_state():
    session = {"torrents": 0, "down_rate": 0, "up_rate": 0, "limits": {}, "dht_nodes": 0, "listen_port": 0}
    out = _capture(render.watch_view([], session))
    assert "nothing to show" in out


def test_detail_panel_surfaces_an_error_and_streaming_mode():
    out = _capture(render.detail_panel(_detail(status="error", error="disk is full", sequential=True)))
    assert "disk is full" in out
    assert "sequential" in out


def test_session_panel_shows_unlimited_as_infinity():
    out = _capture(
        render.session_panel(
            {
                "torrents": 3,
                "active": 2,
                "paused": 1,
                "down_rate": 1024,
                "up_rate": 0,
                "downloaded": 2048,
                "uploaded": 512,
                "limits": {"down": 0, "up": 2 * 1024**2},
                "dht_nodes": 7,
                "listen_port": 6881,
                "engine": "libtorrent 2.0.11",
            }
        )
    )
    assert "∞" in out  # no download limit set
    assert "2.0 MiB/s" in out
    assert "libtorrent 2.0.11" in out


def test_files_table_labels_priorities():
    files = [
        {"index": 0, "path": "disc/movie.mkv", "size": 1024**3, "progress": 0.5, "priority_label": "high"},
        {"index": 1, "path": "disc/sample.mkv", "size": 1024, "progress": 0.0, "priority_label": "skip"},
    ]
    out = _capture(render.files_table(files))
    assert "movie.mkv" in out and "high" in out
    assert "sample.mkv" in out and "skip" in out
    assert "1.0 GiB" in out


def test_peers_table_shows_transport_and_rates():
    peers = [
        {
            "address": "10.0.0.5:51413",
            "client": "qBittorrent 4.6",
            "down_rate": 2048,
            "up_rate": 0,
            "progress": 1.0,
            "connection": "uTP",
        }
    ]
    out = _capture(render.peers_table(peers))
    assert "10.0.0.5:51413" in out
    assert "2.0 KiB/s" in out
    assert "100.0%" in out
    assert "uTP" in out


def test_trackers_table_distinguishes_working_failing_and_pending():
    trackers = [
        {
            "url": "http://ok.example/announce",
            "tier": 0,
            "working": True,
            "message": "",
            "fails": 0,
            "seeds": 12,
            "leeches": 3,
        },
        {
            "url": "http://bad.example/announce",
            "tier": 1,
            "working": False,
            "message": "timed out",
            "fails": 4,
            "seeds": 0,
            "leeches": 0,
        },
        {
            "url": "http://new.example/announce",
            "tier": 2,
            "working": False,
            "message": "",
            "fails": 0,
            "seeds": 0,
            "leeches": 0,
        },
    ]
    out = _capture(render.trackers_table(trackers))
    assert "✓ ok" in out
    assert "timed out" in out
    assert "waiting" in out
    assert "12" in out
    assert "—" in out  # no scrape numbers yet for the others


def test_both_renderers_know_every_status_the_engine_can_emit():
    """A new engine status with no glyph renders as a meaningless bullet.

    The vocabulary is read out of the engine itself so adding a status
    without teaching the CLI and the TUI about it fails here.
    """
    import inspect
    import re

    from torsh.engine import Engine
    from torsh.tui.app import STATUS_GLYPHS

    source = inspect.getsource(Engine._derive_status)
    emitted = set(re.findall(r'"([a-z]+)"', source))
    assert len(emitted) >= 8, f"the status vocabulary moved: {emitted}"
    assert emitted <= set(render.STATUS_STYLE), "the CLI is missing a status"
    assert emitted <= set(STATUS_GLYPHS), "the TUI is missing a status"
    assert set(render.STATUS_STYLE) == set(STATUS_GLYPHS), "the two surfaces disagree"


def test_safe_str_strips_ansi_and_control_chars():
    raw = "\x1b[31mred\x1b[0m\x00\x07\x08ok\tline1\nline2\x7f"
    assert render.safe_str(raw) == "redok\tline1\nline2"


def test_markup_injection_is_rendered_literally():
    evil_name = "[SubsPlease] AC[/]DC [link=http://x]y[/link]\x1b[31m"
    table_out = _capture(
        render.torrent_table([_torrent(name=evil_name)], title="[bold]List[/]", width=200), width=200
    )
    assert "[SubsPlease]" in table_out
    assert "AC[/]DC" in table_out
    assert "[link=http://x]y[/link]" in table_out
    assert "\x1b" not in table_out

    detail_out = _capture(
        render.detail_panel(
            _detail(
                name=evil_name,
                save_path="/srv/[bold]dir[/]",
                comment="[red]comment[/]",
                creator="[italic]creator[/]",
                current_tracker="http://tracker.example/[a]/announce",
                error="[bold]boom[/]\x07",
            )
        ),
        width=200,
    )
    assert "[SubsPlease]" in detail_out
    assert "/srv/[bold]dir[/]" in detail_out
    assert "[red]comment[/]" in detail_out
    assert "[italic]creator[/]" in detail_out
    assert "[bold]boom[/]" in detail_out
    assert "\x07" not in detail_out

    files_out = _capture(
        render.files_table(
            [
                {
                    "index": 0,
                    "path": "[SubsPlease]/AC[/]DC.mkv",
                    "size": 1024,
                    "progress": 0.5,
                    "priority_label": "high",
                }
            ]
        ),
        width=140,
    )
    assert "[SubsPlease]/AC[/]DC.mkv" in files_out

    peers_out = _capture(
        render.peers_table(
            [
                {
                    "address": "10.0.0.1:6881",
                    "client": "[bold]AC[/]DC\x1b[31m",
                    "down_rate": 0,
                    "up_rate": 0,
                    "progress": 1.0,
                    "connection": "TCP",
                }
            ]
        ),
        width=140,
    )
    assert "[bold]AC[/]DC" in peers_out
    assert "\x1b" not in peers_out

    trackers_out = _capture(
        render.trackers_table(
            [
                {
                    "url": "http://t.example/[x]/announce",
                    "tier": 0,
                    "working": False,
                    "message": "[red]bad[/]\x1b[31m",
                    "fails": 2,
                    "seeds": 0,
                    "leeches": 0,
                }
            ]
        ),
        width=140,
    )
    assert "http://t.example/[x]/announce" in trackers_out
    assert "[red]bad[/]" in trackers_out
    assert "\x1b" not in trackers_out


def test_progress_cell_uses_status_color_when_finished_not_active():
    from rich.progress_bar import ProgressBar

    seeding_grid = render.progress_cell(1.0, "seeding")
    paused_grid = render.progress_cell(1.0, "paused")
    assert not isinstance(seeding_grid, str)
    assert not isinstance(paused_grid, str)
    seeding_bar = next(c for col in seeding_grid.columns for c in col._cells if isinstance(c, ProgressBar))
    paused_bar = next(c for col in paused_grid.columns for c in col._cells if isinstance(c, ProgressBar))
    assert seeding_bar.finished_style == render.GREEN
    assert paused_bar.finished_style == render.DIM


def test_detail_panel_renders_extended_metadata_and_piece_bar():
    out = _capture(
        render.detail_panel(
            _detail(
                creator="torsh/1.0.0",
                current_tracker="http://tracker.example/announce",
                next_announce=95,
                active_for=3665,
                piece_count=4,
                pieces_have=2,
                piece_size=16384,
                pieces_map=[1.0, 0.75, 0.25, 0.0],
            )
        ),
        width=140,
    )
    assert "torsh/1.0.0" in out
    assert "http://tracker.example/announce" in out
    assert "1m 35s" in out
    assert "1h 01m" in out
    for glyph in ("█", "▓", "▒", "░"):
        assert glyph in out


def test_tables_adapt_column_widths_dynamically():
    files = [
        {
            "index": 0,
            "path": "a/" + "x" * 100 + ".mkv",
            "size": 100,
            "progress": 1.0,
            "priority_label": "normal",
        }
    ]
    narrow = render.files_table(files, width=60)
    wide = render.files_table(files, width=160)
    assert (narrow.columns[1].max_width or 0) < (wide.columns[1].max_width or 0)

    peers = [
        {
            "address": "1.2.3.4:1234",
            "client": "Client " + "v" * 40,
            "down_rate": 0,
            "up_rate": 0,
            "progress": 0.5,
            "connection": "TCP",
        }
    ]
    assert (render.peers_table(peers, width=80).columns[1].max_width or 0) < (
        render.peers_table(peers, width=140).columns[1].max_width or 0
    )

    trackers = [
        {
            "url": "http://tracker.example/" + "p" * 80,
            "tier": 0,
            "working": True,
            "message": "",
            "fails": 0,
            "seeds": 1,
            "leeches": 0,
        }
    ]
    assert (render.trackers_table(trackers, width=80).columns[0].max_width or 0) < (
        render.trackers_table(trackers, width=160).columns[0].max_width or 0
    )


def test_session_panel_surfaces_listen_error():
    out = _capture(
        render.session_panel(
            {
                "torrents": 0,
                "active": 0,
                "paused": 0,
                "down_rate": 0,
                "up_rate": 0,
                "downloaded": 0,
                "uploaded": 0,
                "limits": {"down": 0, "up": 0},
                "dht_nodes": 0,
                "listen_port": 0,
                "engine": "libtorrent 2.0",
                "listen_error": "address already in use",
            }
        )
    )
    assert "address already in use" in out


def test_safe_str_strips_osc_and_c1_preserving_tab_newline():
    raw = "ok\t1\n\x1b]0;evil-title\x07\x1b]2;st\x1b\\\x9b31mred\x1b[32mgreen"
    assert render.safe_str(raw) == "ok\t1\nredgreen"
