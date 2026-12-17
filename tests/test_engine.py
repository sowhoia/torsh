"""Engine integration tests against real libtorrent sessions.

The centrepiece is a genuine localhost transfer: a bare libtorrent seeder on
one side, the torsh :class:`Engine` downloading on the other.  If that
passes, add/status/progress/resume/files all work for real — no mocks.
"""

from __future__ import annotations

import os
import stat
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import libtorrent as lt
import pytest

from torsh.config import Config
from torsh.engine import PRIORITY_NAMES, Engine, EngineError

PIECE = 16 * 1024


def make_torrent(directory: Path, name: str = "payload.bin", size: int = PIECE * 40) -> tuple[Path, bytes]:
    """Create a random payload plus its bencoded .torrent metadata."""
    payload = directory / name
    payload.write_bytes(os.urandom(size))
    fs = lt.file_storage()
    lt.add_files(fs, str(payload))
    creator = lt.create_torrent(fs, PIECE)
    lt.set_piece_hashes(creator, str(directory))
    return payload, lt.bencode(creator.generate())


def quiet_config(tmp_path: Path) -> Config:
    config = Config()
    config.downloads.dir = str(tmp_path / "downloads")
    config.network.dht = False
    config.network.upnp = False
    config.network.natpmp = False
    config.network.lsd = False
    return config


@pytest.fixture
def engine(tmp_path):
    eng = Engine(quiet_config(tmp_path))
    eng.start()
    yield eng
    eng.stop()


def wait_for(predicate, timeout: float = 30.0, interval: float = 0.2):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    raise AssertionError("condition not met within timeout")


# ---------------------------------------------------------------------------
# Adding & basic lifecycle
# ---------------------------------------------------------------------------


def test_add_torrent_file_and_list(engine, tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _, meta = make_torrent(src)
    torrent_file = tmp_path / "payload.torrent"
    torrent_file.write_bytes(meta)

    view = engine.add(str(torrent_file), paused=True)
    assert view["id"] == 1
    assert view["name"] == "payload.bin"
    assert view["status"] in {"paused", "checking"}
    assert view["size"] == PIECE * 40
    assert len(view["hash"]) == 40

    listed = engine.torrents()
    assert len(listed) == 1
    assert listed[0]["hash"] == view["hash"]


def test_add_magnet_shows_metadata_state(engine):
    view = engine.add(
        "magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa&dn=ghost",
        paused=False,
    )
    assert view["name"] == "ghost"
    assert view["has_metadata"] is False


def test_add_raw_infohash(engine):
    view = engine.add("bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb")
    assert view["hash"] == "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"


def test_duplicate_add_is_a_clean_error(engine, tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _, meta = make_torrent(src)
    torrent_file = tmp_path / "dup.torrent"
    torrent_file.write_bytes(meta)

    engine.add(str(torrent_file), paused=True)
    with pytest.raises(EngineError) as excinfo:
        engine.add(str(torrent_file), paused=True)
    assert excinfo.value.code == "duplicate"


def test_add_garbage_is_a_clean_error(engine):
    with pytest.raises(EngineError) as excinfo:
        engine.add("definitely not a torrent")
    assert excinfo.value.code == "invalid"


def test_fetch_url_rejects_non_http_schemes():
    with pytest.raises(EngineError) as excinfo:
        Engine._fetch_url("file:///etc/passwd")
    assert excinfo.value.code == "invalid"


def test_pause_resume_and_remove(engine, tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _, meta = make_torrent(src)
    (tmp_path / "t.torrent").write_bytes(meta)
    view = engine.add(str(tmp_path / "t.torrent"))
    info_hash = view["hash"]

    assert engine.pause([info_hash]) == 1
    wait_for(lambda: engine.get(info_hash)["status"] == "paused")

    assert engine.resume([info_hash]) == 1
    wait_for(lambda: engine.get(info_hash)["status"] != "paused")

    assert engine.remove([info_hash]) == 1
    assert engine.torrents() == []
    with pytest.raises(EngineError):
        engine.get(info_hash)


def test_unknown_hash_raises_not_found(engine):
    with pytest.raises(EngineError) as excinfo:
        engine.pause(["f" * 40])
    assert excinfo.value.code == "not_found"


def test_pause_reflects_in_list_immediately(engine, tmp_path):
    """Mutations must refresh the status cache — no ~1s stale window."""
    src = tmp_path / "src"
    src.mkdir()
    _, meta = make_torrent(src)
    (tmp_path / "fresh.torrent").write_bytes(meta)
    view = engine.add(str(tmp_path / "fresh.torrent"))

    engine.pause([view["hash"]])
    listed = {t["hash"]: t for t in engine.torrents()}[view["hash"]]
    assert listed["status"] == "paused"

    engine.resume([view["hash"]])
    listed = {t["hash"]: t for t in engine.torrents()}[view["hash"]]
    assert listed["status"] != "paused"


def test_add_rejects_relative_download_dir(engine, tmp_path):
    """A relative -d would resolve against the daemon's cwd — refuse it."""
    src = tmp_path / "src"
    src.mkdir()
    _, meta = make_torrent(src)
    (tmp_path / "rel.torrent").write_bytes(meta)
    with pytest.raises(EngineError) as excinfo:
        engine.add(str(tmp_path / "rel.torrent"), download_dir="relative/dl", paused=True)
    assert excinfo.value.code == "invalid"


def test_move_rejects_relative_path(engine, tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _, meta = make_torrent(src)
    (tmp_path / "mv.torrent").write_bytes(meta)
    view = engine.add(str(tmp_path / "mv.torrent"), paused=True)
    with pytest.raises(EngineError) as excinfo:
        engine.move(view["hash"], "relative/subdir")
    assert excinfo.value.code == "invalid"


def test_add_reports_an_unusable_download_dir_as_io(engine, tmp_path):
    """A dir that can't be created is the user's problem, not an ICE."""
    src = tmp_path / "src"
    src.mkdir()
    _, meta = make_torrent(src)
    (tmp_path / "io.torrent").write_bytes(meta)
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")

    with pytest.raises(EngineError) as excinfo:
        engine.add(str(tmp_path / "io.torrent"), download_dir=str(blocker / "sub"), paused=True)
    assert excinfo.value.code == "io"


def test_duplicate_error_carries_hash(engine, tmp_path):
    """Frontends attach to duplicates by structured hash, not message text."""
    src = tmp_path / "src"
    src.mkdir()
    _, meta = make_torrent(src)
    (tmp_path / "dup2.torrent").write_bytes(meta)
    view = engine.add(str(tmp_path / "dup2.torrent"), paused=True)
    with pytest.raises(EngineError) as excinfo:
        engine.add(str(tmp_path / "dup2.torrent"), paused=True)
    assert excinfo.value.data.get("hash") == view["hash"]


def test_sequential_toggle_and_limits(engine, tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _, meta = make_torrent(src)
    (tmp_path / "seq.torrent").write_bytes(meta)
    view = engine.add(str(tmp_path / "seq.torrent"), paused=True, sequential=False)
    info_hash = view["hash"]
    assert view["sequential"] is False

    engine.set_sequential(info_hash, True)
    assert engine.get(info_hash)["sequential"] is True

    engine.set_torrent_limits(info_hash, 100 * 1024, 0)
    assert engine.get_torrent_limits(info_hash) == {"down": 100 * 1024, "up": 0}

    engine.set_global_limits(2 * 1024**2, 512 * 1024)
    info = engine.session_info()
    assert info["limits"] == {"down": 2 * 1024**2, "up": 512 * 1024}


# ---------------------------------------------------------------------------
# Queue & export
# ---------------------------------------------------------------------------


def test_queue_moves_reorder_torrents(engine, tmp_path):
    hashes = []
    for index in range(3):
        src = tmp_path / f"q{index}"
        src.mkdir()
        _, meta = make_torrent(src, name=f"q{index}.bin", size=PIECE * 4)
        (tmp_path / f"q{index}.torrent").write_bytes(meta)
        hashes.append(engine.add(str(tmp_path / f"q{index}.torrent"))["hash"])

    last = hashes[-1]
    assert engine.get(last)["queue"] == 2
    assert engine.set_queue_position(last, "top") == 0
    assert engine.get(last)["queue"] == 0
    assert engine.set_queue_position(last, "down") == 1
    assert engine.set_queue_position(last, "bottom") == 2

    with pytest.raises(EngineError) as excinfo:
        engine.set_queue_position(last, "sideways")
    assert excinfo.value.code == "invalid"


def test_export_writes_a_loadable_torrent(engine, tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _, meta = make_torrent(src)
    (tmp_path / "src.torrent").write_bytes(meta)
    view = engine.add(str(tmp_path / "src.torrent"), paused=True)

    out_dir = tmp_path / "exports"
    written = Path(engine.export(view["hash"], str(out_dir)))
    assert written.parent == out_dir
    assert written.name == "payload.bin.torrent"
    # The whole point: the export must be a real torrent for the same data.
    assert str(lt.torrent_info(str(written)).info_hashes().get_best()) == view["hash"]

    explicit = tmp_path / "exports" / "chosen.torrent"
    assert engine.export(view["hash"], str(explicit)) == str(explicit)
    assert explicit.exists()
    assert not list(out_dir.glob("*.tmp"))


def test_export_rejects_relative_paths_and_bare_magnets(engine, tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _, meta = make_torrent(src)
    (tmp_path / "rel-export.torrent").write_bytes(meta)
    view = engine.add(str(tmp_path / "rel-export.torrent"), paused=True)
    with pytest.raises(EngineError) as excinfo:
        engine.export(view["hash"], "somewhere/relative")
    assert excinfo.value.code == "invalid"

    magnet = engine.add("magnet:?xt=urn:btih:" + "c" * 40 + "&dn=ghost")
    with pytest.raises(EngineError) as excinfo:
        engine.export(magnet["hash"], str(tmp_path))
    assert excinfo.value.code == "pending"


def test_export_sanitises_hostile_names(tmp_path):
    from torsh.engine import _safe_filename

    # A torrent name comes from a stranger: it must never steer the write.
    # One path component with no separators can't climb out of the target dir.
    hostile = _safe_filename("../../etc/passwd")
    assert Path(hostile).name == hostile
    assert not {"/", "\\"} & set(hostile)
    assert _safe_filename("a/b\\c:d") == "a_b_c_d"
    assert _safe_filename("  . ") == "torrent"
    assert _safe_filename("nul\x00byte") == "nul_byte"
    assert _safe_filename("del\x7fchar") == "del_char"
    assert _safe_filename("CON") == "_CON"
    assert _safe_filename("nul.txt") == "_nul.txt"
    assert _safe_filename("COM1") == "_COM1"
    assert _safe_filename("lpt9.tar") == "_lpt9.tar"
    long_ascii = _safe_filename("x" * 400)
    assert len(long_ascii.encode("utf-8")) <= 180
    long_utf8 = _safe_filename("a" + "\U0001f600" * 100)
    assert len(long_utf8.encode("utf-8")) <= 180
    assert long_utf8.encode("utf-8").decode("utf-8") == long_utf8


# ---------------------------------------------------------------------------
# Files & priorities
# ---------------------------------------------------------------------------


def test_files_and_priorities(engine, tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _, meta = make_torrent(src, size=PIECE * 8)
    (tmp_path / "files.torrent").write_bytes(meta)
    view = engine.add(str(tmp_path / "files.torrent"), paused=True)

    files = engine.files(view["hash"])
    assert len(files) == 1
    assert files[0]["size"] == PIECE * 8
    assert files[0]["priority_label"] == "normal"

    # The engine confirms the async commit — the effect is visible on return.
    engine.set_file_priorities(view["hash"], {0: "high"})
    assert engine.files(view["hash"])[0]["priority"] == PRIORITY_NAMES["high"]

    engine.set_file_priorities(view["hash"], {0: 0})
    assert engine.files(view["hash"])[0]["priority_label"] == "skip"

    with pytest.raises(EngineError):
        engine.set_file_priorities(view["hash"], {5: "high"})
    with pytest.raises(EngineError):
        engine.set_file_priorities(view["hash"], {0: "sideways"})


def test_remove_survives_in_flight_resume_save(engine, tmp_path):
    """A resume save racing remove() must not resurrect the .resume file."""
    from torsh import paths

    src = tmp_path / "src"
    src.mkdir()
    _, meta = make_torrent(src)
    (tmp_path / "race.torrent").write_bytes(meta)
    view = engine.add(str(tmp_path / "race.torrent"), paused=True)
    info_hash = view["hash"]
    resume_file = paths.resume_dir() / f"{info_hash}.resume"
    wait_for(lambda: resume_file.exists())  # add() persists metadata promptly

    # Queue one more save, then remove before its alert is processed.
    import libtorrent as _lt

    engine._handles[info_hash].save_resume_data(_lt.save_resume_flags_t.save_info_dict)
    engine.remove([info_hash])
    assert not resume_file.exists()

    time.sleep(1.5)  # let the in-flight alert land — it must be ignored
    assert not resume_file.exists()


# ---------------------------------------------------------------------------
# Input handling: what counts as a torrent
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text,expected",
    [
        ("e" * 40, True),  # hex v1 infohash
        ("E" * 40, True),  # ...case-insensitively
        ("a" * 64, True),  # hex v2 infohash (BEP-52)
        ("A" * 64, True),
        ("ABCDEFGHIJKLMNOPQRSTUVWXYZ234567", True),  # base32 v1
        ("abcdefghijklmnopqrstuvwxyz234567", True),
        ("z" * 40, False),  # 40 chars, not hex
        ("z" * 64, False),  # 64 chars, not hex
        ("a" * 63, False),
        ("ABCDEFGHIJKLMNOPQRSTUVWXYZ2345678", False),  # 33 chars
        ("ABCDEFGHIJKLMNOPQRSTUVWXYZ23456!", False),  # right length, wrong alphabet
        ("ПРИВЕТМИРПРИВЕТМИРПРИВЕТМИРПРИВЕ", False),  # 32 letters, but not base32
        ("ubuntu", False),
    ],
)
def test_looks_like_hash_is_strict(text, expected):
    """`str.isalnum()` would wave through any 32-character word, turning a
    typo into a baffling "not a valid torrent" from the magnet parser."""
    from torsh.engine import _looks_like_hash

    assert _looks_like_hash(text) is expected


def _serve_bytes(payload: bytes):
    """A one-shot localhost HTTP server: `/torrent` serves *payload*,
    `/redirect` bounces to another scheme."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # http.server's own naming convention
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "ftp://example.invalid/evil.torrent")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass  # keep pytest output clean

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_add_from_an_http_url(engine, tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _, meta = make_torrent(src)
    server = _serve_bytes(meta)
    try:
        port = server.server_address[1]
        view = engine.add(f"http://127.0.0.1:{port}/torrent", paused=True)
        assert view["name"] == "payload.bin"
    finally:
        server.shutdown()


def test_a_torrent_url_may_not_redirect_off_http(engine):
    """A checked scheme is worth nothing if a 302 can change it: urllib
    follows redirects into ftp:// by default."""
    server = _serve_bytes(b"")
    try:
        port = server.server_address[1]
        with pytest.raises(EngineError) as excinfo:
            engine.add(f"http://127.0.0.1:{port}/redirect")
        assert excinfo.value.code == "io"
        assert "refusing redirect" in str(excinfo.value)
    finally:
        server.shutdown()


def test_an_oversized_download_is_refused(engine, tmp_path, monkeypatch):
    """A .torrent is kilobytes; anything huge is a mistake or a tarpit."""
    monkeypatch.setattr("torsh.engine._TORRENT_URL_MAX_BYTES", 32)
    server = _serve_bytes(b"x" * 4096)
    try:
        port = server.server_address[1]
        with pytest.raises(EngineError) as excinfo:
            engine.add(f"http://127.0.0.1:{port}/torrent")
        assert excinfo.value.code == "invalid"
        assert "larger than" in str(excinfo.value)
    finally:
        server.shutdown()


# ---------------------------------------------------------------------------
# Lifecycle
# ---------------------------------------------------------------------------


def test_start_twice_is_refused(engine):
    with pytest.raises(EngineError) as excinfo:
        engine.start()
    assert excinfo.value.code == "running"


def test_a_failed_start_leaves_nothing_running(tmp_path, monkeypatch):
    """Half a started engine is worse than none: the caller sees the error
    but the alert pump would keep running a session nobody owns."""

    def boom(self, expected, timeout=8.0):
        raise RuntimeError("startup went wrong after the pump began")

    monkeypatch.setattr(Engine, "_wait_for_registration", boom)
    engine = Engine(quiet_config(tmp_path))
    with pytest.raises(RuntimeError, match="startup went wrong"):
        engine.start()

    assert engine._session is None
    assert engine._alert_thread is None
    assert not [t for t in threading.enumerate() if t.name == "torsh-alerts"]


def test_a_failed_start_never_overwrites_the_id_map(tmp_path, monkeypatch):
    """Startup failure must not cost the user their `torsh ls` numbering.

    stop() runs on the failure path and persists state; if it fired before
    ids.json had been read, it would write the empty map it happens to hold.
    """
    from torsh import paths

    paths.ensure_dirs()
    paths.ids_file().parent.mkdir(parents=True, exist_ok=True)
    original = '{"next": 9, "map": {"' + "a" * 40 + '": 8}}'
    paths.ids_file().write_text(original, encoding="utf-8")

    def boom(self):
        raise OSError("the state dir went away mid-start")

    monkeypatch.setattr(Engine, "_load_session_state", boom)
    engine = Engine(quiet_config(tmp_path))
    with pytest.raises(OSError):
        engine.start()

    assert paths.ids_file().read_text(encoding="utf-8") == original


def test_a_damaged_id_map_costs_numbering_not_torrents(engine, tmp_path):
    """ids.json is a convenience; garbage in it must not block startup."""
    from torsh import paths

    engine.stop()  # release the fixture's session before reusing the home
    paths.ids_file().write_text('["not", "a", "map"]', encoding="utf-8")

    reborn = Engine(quiet_config(tmp_path))
    reborn.start()
    try:
        src = tmp_path / "afterwards"
        src.mkdir()
        _, meta = make_torrent(src)
        (tmp_path / "after.torrent").write_bytes(meta)
        assert reborn.add(str(tmp_path / "after.torrent"), paused=True)["id"] == 1
    finally:
        reborn.stop()


def test_a_stopped_engine_owns_nothing_and_can_start_again(tmp_path):
    engine = Engine(quiet_config(tmp_path))
    engine.start()
    try:
        src = tmp_path / "src"
        src.mkdir()
        _, meta = make_torrent(src)
        (tmp_path / "cycle.torrent").write_bytes(meta)
        info_hash = engine.add(str(tmp_path / "cycle.torrent"), paused=True)["hash"]
    finally:
        engine.stop()

    assert engine.torrents() == []
    with pytest.raises(EngineError) as excinfo:
        engine.add("magnet:?xt=urn:btih:" + "d" * 40)
    assert excinfo.value.code == "stopped"

    engine.start()  # ...and the same object comes back up cleanly
    try:
        assert wait_for(lambda: engine.torrents())[0]["hash"] == info_hash
    finally:
        engine.stop()


def test_apply_config_reaches_the_live_session(engine, tmp_path):
    port_before = engine.listen_port()
    fresh = quiet_config(tmp_path)
    fresh.limits.download = 3 * 1024**2
    fresh.network.max_connections = 123
    fresh.network.port = port_before + 1 if port_before else 6881
    engine.apply_config(fresh)

    settings = engine._session.get_settings()
    assert settings["download_rate_limit"] == 3 * 1024**2
    assert settings["connections_limit"] == 123
    # The port is the one setting held back: re-binding sockets mid-flight
    # would drop every connected peer for a setting nobody asked to take
    # effect right now.
    assert engine.listen_port() == port_before


class _FakeStatus:
    """Just enough of a torrent_status for _enforce_ratio and the caches."""

    def __init__(self, info_hash: str, *, upload: int, download: int, paused: bool):
        self.info_hashes = SimpleNamespace(get_best=lambda: info_hash)
        self.all_time_upload = upload
        self.all_time_download = download
        self.total_done = download
        self.is_finished = True
        self.paused = paused
        self.name = "payload.bin"


def _seeded_torrent(engine, tmp_path: Path) -> str:
    src = tmp_path / "src"
    src.mkdir()
    _, meta = make_torrent(src)
    (tmp_path / "t.torrent").write_bytes(meta)
    return engine.add(str(tmp_path / "t.torrent"), paused=True)["hash"]


def test_manual_resume_is_not_undone_by_the_ratio_cap(engine, tmp_path):
    """`torsh resume` on a ratio-paused torrent must stick.

    resume() leaves the handled-mark alone: discarding it would let the very
    next state_update (~1 Hz) re-pause what the user just asked to keep
    seeding — "a manual resume wins over us", as _enforce_ratio promises.
    """
    info_hash = _seeded_torrent(engine, tmp_path)
    st = _FakeStatus(info_hash, upload=400, download=100, paused=False)

    engine._enforce_ratio([st], limit=2.0)
    wait_for(lambda: engine.get(info_hash)["status"] == "paused")

    assert engine.resume([info_hash]) == 1
    wait_for(lambda: engine.get(info_hash)["status"] != "paused")

    engine._enforce_ratio([st], limit=2.0)  # the very next tick
    time.sleep(0.3)
    assert engine.get(info_hash)["status"] != "paused", "ratio cap undid a manual resume"


def test_a_new_ratio_limit_re_arms_enforcement(engine, tmp_path):
    """Changing limits.ratio is a new policy; an unrelated edit is not."""
    info_hash = _seeded_torrent(engine, tmp_path)
    st = _FakeStatus(info_hash, upload=400, download=100, paused=False)

    engine._enforce_ratio([st], limit=2.0)
    wait_for(lambda: engine.get(info_hash)["status"] == "paused")

    unrelated = quiet_config(tmp_path)
    unrelated.limits.download = 7 * 1024**2
    engine.apply_config(unrelated)
    assert engine.resume([info_hash]) == 1
    engine._enforce_ratio([st], limit=2.0)
    time.sleep(0.3)
    assert engine.get(info_hash)["status"] != "paused", "an unrelated edit must not re-arm the cap"

    fresh = quiet_config(tmp_path)
    fresh.limits.ratio = 2.0
    engine.apply_config(fresh)  # the ratio itself changed → eligible again
    engine._enforce_ratio([st], limit=2.0)
    wait_for(lambda: engine.get(info_hash)["status"] == "paused")


def test_state_update_does_not_resurrect_a_removed_torrent(engine, tmp_path):
    """A status batched just before remove_torrent() must not re-insert a
    ghost row that `ls` would show and `rm` could never reach."""
    info_hash = _seeded_torrent(engine, tmp_path)
    assert engine.remove([info_hash]) == 1

    ghost = _FakeStatus(info_hash, upload=0, download=0, paused=False)
    alert = SimpleNamespace(status=[ghost])
    engine._on_state_update(alert)

    assert engine.torrents() == []
    with pytest.raises(EngineError):
        engine.get(info_hash)


# ---------------------------------------------------------------------------
# Restart persistence (fast-resume)
# ---------------------------------------------------------------------------


def test_resume_data_is_written_privately(engine, tmp_path):
    """Resume blobs say what you are downloading — 0600, like the state dir."""
    from torsh import paths

    src = tmp_path / "src"
    src.mkdir()
    _, meta = make_torrent(src)
    (tmp_path / "priv.torrent").write_bytes(meta)
    view = engine.add(str(tmp_path / "priv.torrent"), paused=True)

    resume_file = paths.resume_dir() / f"{view['hash']}.resume"
    wait_for(resume_file.exists)
    assert stat.S_IMODE(resume_file.stat().st_mode) == 0o600
    assert not list(paths.resume_dir().glob(".*.tmp")), "no staging litter"


def test_torrents_survive_engine_restart(tmp_path):
    engine = Engine(quiet_config(tmp_path))
    engine.start()
    try:
        src = tmp_path / "src"
        src.mkdir()
        _, meta = make_torrent(src)
        (tmp_path / "keep.torrent").write_bytes(meta)
        first = engine.add(str(tmp_path / "keep.torrent"), paused=True)
    finally:
        engine.stop()

    reborn = Engine(quiet_config(tmp_path))
    reborn.start()
    try:
        views = wait_for(lambda: reborn.torrents())
        assert len(views) == 1
        assert views[0]["hash"] == first["hash"]
        assert views[0]["name"] == "payload.bin"
        assert views[0]["id"] == first["id"]  # ids are stable across restarts
    finally:
        reborn.stop()


# ---------------------------------------------------------------------------
# The real thing: a localhost transfer
# ---------------------------------------------------------------------------


def test_localhost_download_end_to_end(engine, tmp_path):
    seed_dir = tmp_path / "seed"
    seed_dir.mkdir()
    payload, meta = make_torrent(seed_dir, size=PIECE * 64)
    torrent_file = tmp_path / "xfer.torrent"
    torrent_file.write_bytes(meta)

    # Plain libtorrent seeder on localhost — deliberately not our Engine.
    seeder = lt.session(
        {
            "listen_interfaces": "127.0.0.1:0",
            "enable_dht": False,
            "enable_upnp": False,
            "enable_natpmp": False,
            "enable_lsd": False,
            "alert_mask": lt.alert.category_t.status_notification,
        }
    )
    atp = lt.load_torrent_buffer(meta)
    atp.save_path = str(seed_dir)
    seed_handle = seeder.add_torrent(atp)

    def seeder_ready():
        status = seed_handle.status()
        return status.is_seeding or status.state == lt.torrent_status.states.seeding

    wait_for(seeder_ready, timeout=20)
    seed_port = seeder.listen_port()

    view = engine.add(str(torrent_file))
    info_hash = view["hash"]

    # No tracker/DHT in play: introduce the peer by hand (public API).
    engine.connect_peer(info_hash, "127.0.0.1", seed_port)

    done = wait_for(lambda: engine.get(info_hash)["progress"] >= 1.0, timeout=60)
    assert done

    final = engine.get(info_hash)
    assert final["status"] == "seeding"
    assert final["eta"] == 0

    downloaded = Path(final["save_path"]) / "payload.bin"
    assert downloaded.read_bytes() == payload.read_bytes()

    info = engine.session_info()
    assert info["torrents"] == 1
    assert info["engine"].startswith("libtorrent")

    # A finished torrent has left the queue; reordering it must say so rather
    # than no-op and report libtorrent's -1 sentinel as a position.
    assert final["queue"] == -1
    with pytest.raises(EngineError) as excinfo:
        engine.set_queue_position(info_hash, "top")
    assert excinfo.value.code == "invalid"
    assert "queue" in str(excinfo.value)


# ---------------------------------------------------------------------------
# Wave 1B: modular engine hardening, BEP-52, trackers, create/inspect, FakeEngine
# ---------------------------------------------------------------------------


def make_torrent_flags(
    directory: Path,
    *,
    name: str = "payload.bin",
    size: int = PIECE * 4,
    flags: int = 0,
    trackers: tuple[str, ...] = (),
) -> tuple[Path, bytes]:
    """Create a torrent with explicit libtorrent creation flags and trackers."""
    payload = directory / name
    payload.write_bytes(os.urandom(size))
    fs = lt.file_storage()
    lt.add_files(fs, str(payload))
    creator = lt.create_torrent(fs, PIECE, flags)
    for url in trackers:
        creator.add_tracker(url)
    lt.set_piece_hashes(creator, str(directory))
    return payload, lt.bencode(creator.generate())


def test_config_survives_restart_over_state_dat(tmp_path):
    """state.dat stores DHT only; config.toml settings must win after restart."""
    from torsh import paths

    cfg_a = quiet_config(tmp_path)
    cfg_a.limits.download = 1_111_000
    cfg_a.network.max_connections = 111
    eng_a = Engine(cfg_a)
    eng_a.start()
    eng_a.stop()
    assert paths.session_state_file().exists()

    cfg_b = quiet_config(tmp_path)
    cfg_b.limits.download = 2_222_000
    cfg_b.network.max_connections = 222
    eng_b = Engine(cfg_b)
    eng_b.start()
    try:
        settings = eng_b._session.get_settings()
        assert settings["download_rate_limit"] == 2_222_000
        assert settings["connections_limit"] == 222
    finally:
        eng_b.stop()


def test_corrupt_state_dat_falls_back_cleanly(tmp_path):
    from torsh import paths

    paths.ensure_dirs()
    paths.session_state_file().parent.mkdir(parents=True, exist_ok=True)
    paths.session_state_file().write_bytes(b"not valid bencode {{{")

    eng = Engine(quiet_config(tmp_path))
    eng.start()
    try:
        assert eng.session_info()["torrents"] == 0
    finally:
        eng.stop()


def test_metadata_less_magnet_survives_restart(tmp_path):
    """A magnet that has not resolved metadata yet must still persist on stop()."""
    info_hash = "d" * 40
    eng = Engine(quiet_config(tmp_path))
    eng.start()
    try:
        added = eng.add(
            f"magnet:?xt=urn:btih:{info_hash}&dn=unresolved-magnet&tr=http://tracker.invalid/announce",
            paused=True,
        )
        assert added["has_metadata"] is False
    finally:
        eng.stop()

    reborn = Engine(quiet_config(tmp_path))
    reborn.start()
    try:
        views = wait_for(lambda: reborn.torrents())
        assert len(views) == 1
        assert views[0]["hash"] == info_hash
        assert views[0]["name"] == "unresolved-magnet"
        assert views[0]["has_metadata"] is False
    finally:
        reborn.stop()


def test_move_triggers_resume_save_and_survives_restart(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _, meta = make_torrent(src, size=PIECE * 4)
    tf = tmp_path / "mv.torrent"
    tf.write_bytes(meta)

    moved_dir = tmp_path / "moved_here"
    eng = Engine(quiet_config(tmp_path))
    eng.start()
    try:
        view = eng.add(str(tf), paused=True)
        info_hash = view["hash"]
        eng.move(info_hash, str(moved_dir))
        wait_for(lambda: Path(eng.get(info_hash)["save_path"]) == moved_dir)
        # Allow storage_moved_alert's resume save to land on disk too.
        time.sleep(0.3)
    finally:
        eng.stop()

    reborn = Engine(quiet_config(tmp_path))
    reborn.start()
    try:
        views = wait_for(lambda: reborn.torrents())
        assert Path(views[0]["save_path"]) == moved_dir
    finally:
        reborn.stop()


def test_remove_delete_data_removes_files_on_disk(engine, tmp_path):
    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    payload, meta = make_torrent(dl_dir, name="delete_me.bin", size=PIECE * 4)
    tf = tmp_path / "del.torrent"
    tf.write_bytes(meta)

    view = engine.add(str(tf), download_dir=str(dl_dir), paused=True)
    assert payload.exists()

    assert engine.remove([view["hash"]], delete_data=True) == 1
    wait_for(lambda: not payload.exists(), timeout=10.0)


def test_bep52_v2_torrent_add_and_export(engine, tmp_path):
    src = tmp_path / "v2src"
    src.mkdir()
    _, meta = make_torrent_flags(
        src,
        name="v2file.bin",
        flags=lt.create_torrent.v2_only,
        trackers=("http://v2tracker.invalid/announce",),
    )
    tf = tmp_path / "v2.torrent"
    tf.write_bytes(meta)

    view = engine.add(str(tf), paused=True)
    detail = engine.get(view["hash"])
    assert detail["info_hash_v1"] == ""
    assert len(detail["info_hash_v2"]) == 64

    # Lookup by full 64-char v2 hash alias must work.
    assert engine.get(detail["info_hash_v2"])["hash"] == view["hash"]

    out_dir = tmp_path / "v2export"
    exported = Path(engine.export(detail["info_hash_v2"], f"{out_dir}/"))
    assert exported.parent == out_dir
    reloaded = lt.torrent_info(str(exported))
    assert reloaded.info_hashes().has_v2()
    assert str(reloaded.info_hashes().v2) == detail["info_hash_v2"]
    assert [t.url for t in reloaded.trackers()] == ["http://v2tracker.invalid/announce"]


def test_hybrid_duplicate_v1_and_v2_detection(engine, tmp_path):
    src = tmp_path / "hybridsrc"
    src.mkdir()
    _, meta = make_torrent_flags(src, name="hybrid.bin", flags=0)
    tf = tmp_path / "hybrid.torrent"
    tf.write_bytes(meta)

    view = engine.add(str(tf), paused=True)
    detail = engine.get(view["hash"])
    assert len(detail["info_hash_v1"]) == 40
    assert len(detail["info_hash_v2"]) == 64

    # Adding the v1-only magnet for the same hybrid torrent is a duplicate.
    with pytest.raises(EngineError) as exc_v1:
        engine.add(f"magnet:?xt=urn:btih:{detail['info_hash_v1']}")
    assert exc_v1.value.code == "duplicate"
    assert exc_v1.value.data["hash"] == view["hash"]

    # Adding the v2-only magnet (or bare 64-hex hash) is also a duplicate.
    with pytest.raises(EngineError) as exc_v2:
        engine.add(detail["info_hash_v2"])
    assert exc_v2.value.code == "duplicate"
    assert exc_v2.value.data["hash"] == view["hash"]


def test_export_preserves_trackers_including_added_ones(engine, tmp_path):
    src = tmp_path / "trsrc"
    src.mkdir()
    _, meta = make_torrent_flags(
        src,
        name="tracked.bin",
        flags=lt.create_torrent.v1_only,
        trackers=("http://one.invalid/announce",),
    )
    tf = tmp_path / "tracked.torrent"
    tf.write_bytes(meta)

    view = engine.add(str(tf), paused=True)
    engine.add_tracker(view["hash"], "udp://two.invalid:6969/announce", tier=1)

    exported = Path(engine.export(view["hash"], str(tmp_path / "out.torrent")))
    reloaded = lt.torrent_info(str(exported))
    urls = {t.url for t in reloaded.trackers()}
    assert urls == {"http://one.invalid/announce", "udp://two.invalid:6969/announce"}


def test_encryption_settings_and_interface_binding(tmp_path):
    cfg = quiet_config(tmp_path)
    cfg.network.encryption = "prefer"
    eng = Engine(cfg)
    eng.start()
    try:
        settings = eng._session.get_settings()
        assert settings["out_enc_policy"] == int(lt.enc_policy.enabled)
        assert settings["in_enc_policy"] == int(lt.enc_policy.enabled)
        assert settings["allowed_enc_level"] == int(lt.enc_level.pe_both)
        assert settings["prefer_rc4"] is True
    finally:
        eng.stop()

    cfg_req = quiet_config(tmp_path)
    cfg_req.network.encryption = "require"
    pack_req = Engine(cfg_req)._settings_pack()
    assert pack_req["out_enc_policy"] == int(lt.enc_policy.forced)
    assert pack_req["allowed_enc_level"] == int(lt.enc_level.rc4)
    assert pack_req["prefer_rc4"] is True

    cfg_allow = quiet_config(tmp_path)
    cfg_allow.network.encryption = "allow"
    pack_allow = Engine(cfg_allow)._settings_pack()
    assert pack_allow["out_enc_policy"] == int(lt.enc_policy.enabled)
    assert pack_allow["prefer_rc4"] is False

    # Interface binding (tolerates Wave 1A adding NetworkConfig.interface dynamically)
    cfg_iface = quiet_config(tmp_path)
    cfg_iface.network.interface = "127.0.0.1"  # type: ignore[attr-defined]
    pack_iface = Engine(cfg_iface)._settings_pack()
    assert pack_iface["outgoing_interfaces"] == "127.0.0.1"
    assert pack_iface["listen_interfaces"].startswith("127.0.0.1:")


def test_rate_limits_above_int32_max_are_clamped(engine, tmp_path):
    from torsh.engine import MAX_RATE

    huge = MAX_RATE + 50_000
    engine.set_global_limits(huge, huge)
    assert engine.session_info()["limits"] == {"down": MAX_RATE, "up": MAX_RATE}
    assert engine._session.get_settings()["download_rate_limit"] == MAX_RATE

    info_hash = _seeded_torrent(engine, tmp_path)
    # Must clamp to INT32_MAX without raising OverflowError (libtorrent treats
    # INT32_MAX itself as unlimited/0 on per-torrent channels, and INT32_MAX-1
    # as the maximum finite cap).
    engine.set_torrent_limits(info_hash, huge, huge)
    assert engine.get_torrent_limits(info_hash) == {"down": 0, "up": 0}
    engine.set_torrent_limits(info_hash, MAX_RATE - 1, MAX_RATE - 1)
    assert engine.get_torrent_limits(info_hash) == {"down": MAX_RATE - 1, "up": MAX_RATE - 1}


def test_resume_clears_error(engine, tmp_path):
    info_hash = _seeded_torrent(engine, tmp_path)
    real_handle = engine._handles[info_hash]
    called: list[str] = []

    class _SpyHandle:
        def __getattr__(self, name):
            return getattr(real_handle, name)

        def clear_error(self):
            called.append("clear_error")
            real_handle.clear_error()

    engine._handles[info_hash] = _SpyHandle()  # type: ignore[assignment]
    try:
        assert engine.resume([info_hash]) == 1
        assert called == ["clear_error"]
    finally:
        engine._handles[info_hash] = real_handle


def test_magnet_and_tracker_mutations(engine, tmp_path):
    src = tmp_path / "msrc"
    src.mkdir()
    _, meta = make_torrent_flags(
        src,
        name="mag.bin",
        flags=lt.create_torrent.v1_only,
        trackers=("http://initial.invalid/announce",),
    )
    tf = tmp_path / "mag.torrent"
    tf.write_bytes(meta)

    view = engine.add(str(tf), paused=True)
    h = view["hash"]

    uri = engine.magnet(h)
    assert uri.startswith("magnet:?")
    assert h in uri.lower()

    after_add = engine.add_tracker(h, "https://second.invalid/announce", tier=2)
    assert [t["url"] for t in after_add] == [
        "http://initial.invalid/announce",
        "https://second.invalid/announce",
    ]

    with pytest.raises(EngineError) as exc_dup:
        engine.add_tracker(h, "https://second.invalid/announce")
    assert exc_dup.value.code == "duplicate"

    with pytest.raises(EngineError) as exc_bad:
        engine.add_tracker(h, "ftp://bad.invalid/announce")
    assert exc_bad.value.code == "invalid"

    after_rm = engine.remove_tracker(h, "https://second.invalid/announce")
    assert [t["url"] for t in after_rm] == ["http://initial.invalid/announce"]

    with pytest.raises(EngineError) as exc_nf:
        engine.remove_tracker(h, "https://nonexistent.invalid/announce")
    assert exc_nf.value.code == "not_found"


def test_pieces_map_for_magnet_and_large_torrent(engine, tmp_path):
    magnet = engine.add("magnet:?xt=urn:btih:" + "e" * 40 + "&dn=nopieces")
    assert engine.get(magnet["hash"])["pieces_map"] == []

    # >60 pieces must be downsampled to exactly 60 buckets in [0.0, 1.0].
    src = tmp_path / "big"
    src.mkdir()
    _, meta = make_torrent(src, name="big.bin", size=PIECE * 80)
    tf = tmp_path / "big.torrent"
    tf.write_bytes(meta)

    view = engine.add(str(tf), paused=True)
    pmap = engine.get(view["hash"])["pieces_map"]
    assert len(pmap) == 60
    assert all(0.0 <= val <= 1.0 for val in pmap)


def test_create_and_inspect_torrent(tmp_path):
    from torsh.engine import create_torrent, inspect_torrent

    # Single-file creation + progress callback
    single = tmp_path / "hello.bin"
    single.write_bytes(os.urandom(PIECE * 3))
    out_single = tmp_path / "hello.torrent"
    progress: list[tuple[int, int]] = []
    meta = create_torrent(
        single,
        out_single,
        trackers=["http://tracker.invalid/announce"],
        comment="test comment",
        private=True,
        piece_size=PIECE,
        on_progress=lambda done, total: progress.append((done, total)),
    )
    assert Path(meta["path"]) == out_single
    assert meta["name"] == "hello.bin"
    assert meta["size"] == PIECE * 3
    assert meta["piece_size"] == PIECE
    assert meta["private"] is True
    assert len(meta["files"]) == 1
    assert progress and progress[-1][0] == progress[-1][1]

    inspected = inspect_torrent(str(out_single))
    assert inspected["hash"] == meta["hash"]
    assert inspected["comment"] == "test comment"
    assert inspected["private"] is True
    assert inspected["trackers"] == ["http://tracker.invalid/announce"]
    assert inspected["files"] == [{"path": "hello.bin", "size": PIECE * 3}]

    # Multi-file directory creation
    folder = tmp_path / "album"
    folder.mkdir()
    (folder / "01.bin").write_bytes(os.urandom(PIECE))
    (folder / "02.bin").write_bytes(os.urandom(PIECE))
    out_dir_t = tmp_path / "album.torrent"
    dir_meta = create_torrent(folder, out_dir_t)
    assert dir_meta["name"] == "album"
    assert len(dir_meta["files"]) == 2

    # Inspect a magnet URI
    mag_info = inspect_torrent("magnet:?xt=urn:btih:" + "1" * 40 + "&dn=demo&tr=http://t.invalid/a")
    assert mag_info["name"] == "demo"
    assert mag_info["info_hash_v1"] == "1" * 40
    assert mag_info["trackers"] == ["http://t.invalid/a"]

    # Validation errors
    with pytest.raises(EngineError) as exc_missing:
        create_torrent(tmp_path / "does_not_exist", tmp_path / "x.torrent")
    assert exc_missing.value.code == "invalid"

    with pytest.raises(EngineError) as exc_piece:
        create_torrent(single, tmp_path / "badpiece.torrent", piece_size=12345)
    assert exc_piece.value.code == "invalid"

    with pytest.raises(EngineError) as exc_dir:
        inspect_torrent(str(folder))
    assert exc_dir.value.code == "invalid"


def test_connect_peer_and_priority_validation(engine, tmp_path):
    info_hash = _seeded_torrent(engine, tmp_path)

    for bad_host, bad_port in [("", 6881), ("127.0.0.1", 0), ("127.0.0.1", 70000), ("127.0.0.1", True)]:
        with pytest.raises(EngineError) as excinfo:
            engine.connect_peer(info_hash, bad_host, bad_port)
        assert excinfo.value.code == "invalid"

    for bad_prio in [{True: "high"}, {"abc": "high"}, {0: True}, {0: False}]:
        with pytest.raises(EngineError) as excinfo:
            engine.set_file_priorities(info_hash, bad_prio)
        assert excinfo.value.code == "invalid"


def test_http_magnet_redirect_and_gzip_handling(engine, tmp_path, monkeypatch):
    import gzip
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    src = tmp_path / "gzsrc"
    src.mkdir()
    _, meta = make_torrent(src, name="gz.bin", size=PIECE * 2)
    gz_valid = gzip.compress(meta)
    gz_bomb = gzip.compress(b"A" * 100_000)
    target_hash = "7" * 40

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/magnet":
                self.send_response(302)
                self.send_header("Location", f"magnet:?xt=urn:btih:{target_hash}&dn=redir-mag")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if self.path == "/gzip":
                self.send_response(200)
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(gz_valid)))
                self.end_headers()
                self.wfile.write(gz_valid)
                return
            self.send_response(200)
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(gz_bomb)))
            self.end_headers()
            self.wfile.write(gz_bomb)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        port = server.server_address[1]
        mag_view = engine.add(f"HTTP://127.0.0.1:{port}/magnet")
        assert mag_view["hash"] == target_hash
        assert mag_view["name"] == "redir-mag"

        gz_view = engine.add(f"http://127.0.0.1:{port}/gzip", paused=True)
        assert gz_view["name"] == "gz.bin"

        monkeypatch.setattr("torsh.engine._TORRENT_URL_MAX_BYTES", 4096)
        with pytest.raises(EngineError) as exc_bomb:
            engine.add(f"http://127.0.0.1:{port}/bomb")
        assert exc_bomb.value.code == "invalid"
        assert "larger than" in str(exc_bomb.value)
    finally:
        server.shutdown()


def test_corrupt_resume_rename_failure_is_tolerated(tmp_path, monkeypatch):
    from torsh import paths

    paths.ensure_dirs()
    bad = paths.resume_dir() / ("9" * 40 + ".resume")
    bad.write_bytes(b"corrupt resume bytes")

    def fail_replace(self, target):
        raise OSError("read-only filesystem")

    monkeypatch.setattr(Path, "replace", fail_replace)
    eng = Engine(quiet_config(tmp_path))
    eng.start()
    try:
        assert eng.torrents() == []
    finally:
        eng.stop()


def test_apply_config_when_stopped_does_not_mutate_config(tmp_path):
    cfg_initial = quiet_config(tmp_path)
    cfg_initial.limits.ratio = 1.5
    eng = Engine(cfg_initial)
    eng._ratio_handled.add("a" * 40)

    cfg_new = quiet_config(tmp_path)
    cfg_new.limits.ratio = 3.0
    with pytest.raises(EngineError) as excinfo:
        eng.apply_config(cfg_new)
    assert excinfo.value.code == "stopped"
    assert eng.config is cfg_initial
    assert "a" * 40 in eng._ratio_handled


def test_start_paused_config_can_be_overridden_by_explicit_paused_false(tmp_path):
    cfg = quiet_config(tmp_path)
    cfg.downloads.start_paused = True
    eng = Engine(cfg)
    eng.start()
    try:
        src = tmp_path / "sp"
        src.mkdir()
        _, meta1 = make_torrent(src, name="one.bin", size=PIECE * 2)
        _, meta2 = make_torrent(src, name="two.bin", size=PIECE * 2)
        t1, t2 = tmp_path / "one.torrent", tmp_path / "two.torrent"
        t1.write_bytes(meta1)
        t2.write_bytes(meta2)

        v1 = eng.add(str(t1))  # paused=None -> honors config.downloads.start_paused
        wait_for(lambda: eng.get(v1["hash"])["status"] == "paused")

        v2 = eng.add(str(t2), paused=False)  # explicit False overrides start_paused
        wait_for(lambda: eng.get(v2["hash"])["status"] != "paused")
    finally:
        eng.stop()


def test_persistence_store_prune_and_generation_guard(tmp_path):
    from torsh import paths
    from torsh.engine import PersistenceStore

    paths.ensure_dirs()
    store = PersistenceStore()
    store.load_ids()
    h1, h2 = "1" * 40, "2" * 40
    assert store.assign_id(h1, persist=False) == 1
    assert store.assign_id(h2, persist=False) == 2
    assert store.prune_ids({h1}) is True
    assert store.get_id(h1) == 1
    assert store.get_id(h2) == 0

    # Stale generation must not write a resume file.
    store.start()
    try:
        store.schedule_resume(h2, 1, b"stale", lambda _h, _g: False)
        store.schedule_resume(h1, 2, b"fresh", lambda h, g: h == h1 and g == 2)
    finally:
        store.drain_and_stop(timeout=5.0)
    assert not store.resume_file(h2).exists()
    assert store.resume_file(h1).read_bytes() == b"fresh"


def test_fake_engine_conforms_to_backend_protocol(engine, tmp_path):
    from torsh.engine import MAX_RATE, EngineBackend, FakeEngine

    fake = FakeEngine(quiet_config(tmp_path))
    assert isinstance(engine, EngineBackend)
    assert isinstance(fake, EngineBackend)

    fake.start()
    try:
        v1 = fake.add(str(tmp_path / "alpha.torrent"), download_dir=str(tmp_path))
        v2 = fake.add(str(tmp_path / "beta.torrent"), download_dir=str(tmp_path))
        assert v1["id"] == 1
        assert v2["id"] == 2
        assert fake.pause([v1["hash"]]) == 1
        assert fake.get(v1["hash"])["status"] == "paused"
        assert fake.resume([v1["hash"]]) == 1
        assert fake.recheck([v1["hash"]]) == 1
        assert fake.reannounce([v1["hash"]]) == 1

        assert fake.set_queue_position(v2["hash"], "top") == 0
        fake.move(v1["hash"], str(tmp_path / "moved"))
        assert fake.get(v1["hash"])["save_path"] == str(tmp_path / "moved")

        fake.set_sequential(v1["hash"], True)
        assert fake.get(v1["hash"])["sequential"] is True

        fake.set_torrent_limits(v1["hash"], MAX_RATE + 1, 1024)
        assert fake.get_torrent_limits(v1["hash"]) == {"down": MAX_RATE, "up": 1024}
        fake.set_global_limits(MAX_RATE + 1, 2048)
        assert fake.session_info()["limits"] == {"down": MAX_RATE, "up": 2048}

        assert fake.set_file_priorities(v1["hash"], {0: "high"}) == [7]
        assert fake.files(v1["hash"])[0]["priority_label"] == "high"

        fake.add_tracker(v1["hash"], "http://fake.invalid/announce")
        assert len(fake.trackers(v1["hash"])) == 1
        assert "fake.invalid" in fake.magnet(v1["hash"])
        assert fake.remove_tracker(v1["hash"], "http://fake.invalid/announce") == []

        fake.connect_peer(v1["hash"], "::1", 6881)
        assert fake.peers(v1["hash"])[0]["address"] == "[::1]:6881"

        exported = Path(fake.export(v1["hash"], str(tmp_path / "exp")))
        assert exported.exists()

        assert fake.listen_port() > 0
        assert fake.remove([v1["hash"], v2["hash"]]) == 2
        assert fake.torrents() == []
    finally:
        fake.stop()


def test_create_torrent_rejects_oversized_piece_size(tmp_path):
    from torsh.engine import create_torrent

    single = tmp_path / "data.bin"
    single.write_bytes(b"x" * 1024)
    with pytest.raises(EngineError) as excinfo:
        create_torrent(single, tmp_path / "out.torrent", piece_size=256 * 1024 * 1024)
    assert excinfo.value.code == "invalid"


def test_stop_preserve_stopping_guards_valid_resume_after_reset(tmp_path):
    from torsh import paths
    from torsh.engine import PersistenceStore

    paths.ensure_dirs()
    eng = Engine(quiet_config(tmp_path))
    h_valid = "a" * 40
    h_removed = "b" * 40
    with eng._lock:
        eng._handles[h_valid] = object()  # type: ignore[assignment]
        eng._gen[h_valid] = 1
        eng._handles[h_removed] = object()  # type: ignore[assignment]
        eng._gen[h_removed] = 2

    eng._unregister(h_removed)
    with eng._lock:
        eng._stopping = True
    eng._reset_state(preserve_stopping=True)

    # A slow worker finishing after stop() timeout must keep valid resume data
    # while still sweeping explicitly removed torrents.
    store = PersistenceStore()
    store._write_one(h_valid, 1, b"valid-resume", eng._is_current_gen)
    store._write_one(h_removed, 2, b"removed-resume", eng._is_current_gen)
    assert store.resume_file(h_valid).read_bytes() == b"valid-resume"
    assert not store.resume_file(h_removed).exists()


def test_settings_pack_brackets_ipv6_interface(tmp_path):
    cfg = quiet_config(tmp_path)
    cfg.network.interface = "::1"
    cfg.network.port = 51413
    eng = Engine(cfg)
    pack = eng._settings_pack()
    assert pack["listen_interfaces"] == "[::1]:51413"
    assert pack["outgoing_interfaces"] == "::1"
