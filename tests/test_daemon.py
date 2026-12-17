"""Daemon + IPC integration: a real server process, a real socket.

The daemon runs in-process (asyncio task) for speed and determinism; the
sync client talks to it from a worker thread exactly like the CLI would.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import json
import os
import signal
import socket
import stat
import threading
import time
from typing import Any

import pytest

from tests.test_engine import make_torrent
from torsh import config as config_mod
from torsh import daemon as daemon_mod
from torsh import ipc, paths
from torsh.engine import EngineBackend, FakeEngine


def _quiet_config(tmp_path):
    """A daemon that talks to nobody: no DHT, no port mapping, no LSD."""
    config = config_mod.load()
    config.downloads.dir = str(tmp_path / "dl")
    config.network.dht = False
    config.network.upnp = False
    config.network.natpmp = False
    config.network.lsd = False
    config_mod.save(config)
    return config


def _serve_in_background(config: config_mod.Config, *, engine: EngineBackend | None = None):
    """Run a real daemon on its own event loop until the test is done."""
    loop = asyncio.new_event_loop()
    done = threading.Event()
    startup_error: list[BaseException] = []

    def runner() -> None:
        try:
            loop.run_until_complete(daemon_mod.serve(config, engine=engine))
        except BaseException as exc:  # noqa: BLE001 - propagate SystemExit / startup failures to caller
            startup_error.append(exc)
        finally:
            loop.close()
            done.set()

    threading.Thread(target=runner, daemon=True).start()

    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline:
        if startup_error:
            raise startup_error[0]
        if done.is_set():
            raise AssertionError("daemon exited before becoming ready")
        if ipc.daemon_running():
            break
        time.sleep(0.05)
    else:
        raise AssertionError("daemon did not come up")

    try:
        yield config
    finally:
        # Ungated on purpose: a test may have patched the very RPC that
        # reports the daemon as alive, and a daemon that outlives its test
        # leaks a whole libtorrent session into the rest of the run.
        daemon_mod.stop_daemon(timeout=15)
        assert done.wait(timeout=20), "the daemon under test outlived it"


@pytest.fixture
def running_daemon(tmp_path):
    """The normal transport: a private Unix socket with real libtorrent engine."""
    yield from _serve_in_background(_quiet_config(tmp_path))


@pytest.fixture
def fake_daemon(tmp_path):
    """Fast Unix-socket daemon backed by FakeEngine (for RPC/protocol tests)."""
    config = _quiet_config(tmp_path)
    yield from _serve_in_background(config, engine=FakeEngine(config))


@pytest.fixture
def tcp_daemon(tmp_path, monkeypatch):
    """The Windows fallback: token-guarded loopback TCP, forced on here so
    the path gets exercised on the platforms CI actually runs."""
    monkeypatch.setattr(ipc, "use_tcp", lambda: True)
    yield from _serve_in_background(_quiet_config(tmp_path))


def _raw_rpc(payload: bytes) -> dict[str, Any]:
    """Send raw bytes over the Unix socket and parse one JSON reply line."""
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(5.0)
    try:
        sock.connect(str(paths.socket_path()))
        sock.sendall(payload)
        with sock.makefile("rb") as reader:
            line = reader.readline()
        assert line, "expected a JSON reply line"
        return json.loads(line.decode("utf-8"))
    finally:
        sock.close()


# ---------------------------------------------------------------------------
# Core RPC & engine integration
# ---------------------------------------------------------------------------


def test_ping_health_and_session(running_daemon):
    with ipc.Client() as client:
        pong = client.call("ping")
        assert pong["protocol"] == ipc.PROTOCOL_VERSION
        assert pong["pid"] > 0

        health = client.call("health")
        assert health["protocol"] == ipc.PROTOCOL_VERSION
        assert health["pid"] == os.getpid()
        assert health["engine_alive"] is True
        assert health["shutting_down"] is False
        assert health["clients"] >= 1
        assert health["state_dir"] == str(paths.state_dir())
        assert health["socket_path"] == str(paths.socket_path())

        session = client.call("session")
        assert session["torrents"] == 0
        assert session["engine"].startswith("libtorrent")


def test_snapshot_bundles_list_and_session(running_daemon):
    with ipc.Client() as client:
        snapshot = client.call("snapshot")
        assert snapshot["torrents"] == []
        assert snapshot["session"]["engine"].startswith("libtorrent")


def test_duplicate_add_returns_structured_hash(running_daemon, tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _, meta = make_torrent(src)
    (tmp_path / "dup.torrent").write_bytes(meta)
    with ipc.Client() as client:
        view = client.call("add", uri=str(tmp_path / "dup.torrent"), paused=True)
        with pytest.raises(ipc.RpcError) as excinfo:
            client.call("add", uri=str(tmp_path / "dup.torrent"), paused=True)
        assert excinfo.value.code == "duplicate"
        assert excinfo.value.data["hash"] == view["hash"]


def test_add_list_get_remove_over_rpc(running_daemon, tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _, meta = make_torrent(src)
    torrent_file = tmp_path / "rpc.torrent"
    torrent_file.write_bytes(meta)

    with ipc.Client() as client:
        view = client.call("add", uri=str(torrent_file), paused=True)
        assert view["name"] == "payload.bin"
        assert view["id"] == 1

        torrents = client.call("list")
        assert len(torrents) == 1

        detail = client.call("get", hash=view["hash"])
        assert detail["piece_count"] > 0

        files = client.call("files", hash=view["hash"])
        assert files[0]["path"] == "payload.bin"

        assert client.call("remove", hashes=[view["hash"]], delete_data=True) == 1
        assert client.call("list") == []


def test_rpc_magnet_and_trackers(fake_daemon):
    with ipc.Client() as client:
        view = client.call("add", uri="magnet:?xt=urn:btih:" + "a" * 40 + "&dn=demo")
        info_hash = view["hash"]

        uri = client.call("magnet", hash=info_hash)
        assert uri.startswith("magnet:?")
        assert info_hash in uri

        added = client.call("add_tracker", hash=info_hash, url="https://tracker.example/announce", tier=2)
        assert any(t["url"] == "https://tracker.example/announce" and t["tier"] == 2 for t in added)

        remaining = client.call("remove_tracker", hash=info_hash, url="https://tracker.example/announce")
        assert not any(t["url"] == "https://tracker.example/announce" for t in remaining)


def test_rpc_add_preserves_paused_none_for_config_default(tmp_path):
    config = _quiet_config(tmp_path)
    config.downloads.start_paused = True
    config_mod.save(config)
    gen = _serve_in_background(config, engine=FakeEngine(config))
    next(gen)
    try:
        with ipc.Client() as client:
            # Omitting paused -> None -> config.downloads.start_paused applies
            default_view = client.call("add", uri="magnet:?xt=urn:btih:" + "1" * 40)
            assert default_view["status"] == "paused"

            # Explicit paused=False overrides config.downloads.start_paused
            active_view = client.call("add", uri="magnet:?xt=urn:btih:" + "2" * 40, paused=False)
            assert active_view["status"] != "paused"
    finally:
        with pytest.raises(StopIteration):
            next(gen)


# ---------------------------------------------------------------------------
# Validation, framing & error handling
# ---------------------------------------------------------------------------


def test_errors_carry_codes(running_daemon):
    with ipc.Client() as client:
        with pytest.raises(ipc.RpcError) as excinfo:
            client.call("get", hash="f" * 40)
        assert excinfo.value.code == "not_found"

        with pytest.raises(ipc.RpcError) as excinfo:
            client.call("frobnicate")
        assert excinfo.value.code == "unknown_method"

        with pytest.raises(ipc.RpcError) as excinfo:
            client.call("add", uri="not a torrent at all")
        assert excinfo.value.code == "invalid"

        with pytest.raises(ipc.RpcError) as excinfo:
            client.call("get")  # missing required param
        assert excinfo.value.code == "bad_params"


@pytest.mark.parametrize("bad_params", [[], "", 0, False, 123])
def test_server_rejects_falsy_and_non_dict_params(fake_daemon, bad_params):
    reply = _raw_rpc((json.dumps({"id": 7, "method": "ping", "params": bad_params}) + "\n").encode())
    assert reply["id"] == 7
    assert reply["ok"] is False
    assert reply["error"]["code"] == "invalid"


def test_server_rejects_invalid_json(fake_daemon):
    reply = _raw_rpc(b"{not valid json\n")
    assert reply["ok"] is False
    assert reply["error"]["code"] == "bad_request"


@pytest.mark.parametrize(
    ("method", "params"),
    [
        ("pause", {"hashes": "a" * 40}),
        ("resume", {"hashes": [123]}),
        ("remove", {"hashes": ["a" * 40], "delete_data": "yes"}),
        ("add_tracker", {"hash": "a" * 40, "url": "https://t.example/a", "tier": True}),
        ("global_limits", {"down": True}),
        ("global_limits", {"up": False}),
        ("connect", {"hash": "a" * 40, "host": "127.0.0.1", "port": True}),
        ("get", {"hash": 123}),
    ],
)
def test_server_rejects_bad_param_types(fake_daemon, method, params):
    with ipc.Client() as client, pytest.raises(ipc.RpcError) as excinfo:
        client.call(method, **params)
    assert excinfo.value.code == "bad_params"


def _raise_type_error(self):
    raise TypeError("an internal bug, not a caller mistake")


def test_internal_typeerror_is_not_blamed_on_the_caller(running_daemon, monkeypatch):
    """`bad_params` must mean "you called it wrong", nothing else."""
    monkeypatch.setattr(daemon_mod.Service, "rpc_ping", _raise_type_error)
    with ipc.Client() as client, pytest.raises(ipc.RpcError) as excinfo:
        client.call("ping")
    assert excinfo.value.code == "internal"


def test_unserializable_result_returns_internal_error_without_dropping_connection(fake_daemon, monkeypatch):
    monkeypatch.setattr(daemon_mod.Service, "rpc_session", lambda self: {"bad": float("nan")})
    with ipc.Client() as client:
        with pytest.raises(ipc.RpcError) as excinfo:
            client.call("session")
        assert excinfo.value.code == "internal"
        # Connection is still alive and usable
        assert client.call("ping")["protocol"] == ipc.PROTOCOL_VERSION


def test_shutting_down_rejects_non_control_rpcs(tmp_path):
    config = _quiet_config(tmp_path)
    engine = FakeEngine(config)
    engine.start()
    service = daemon_mod.Service(config, engine=engine)
    service.shutting_down = True
    try:
        ping_reply = json.loads(
            asyncio.run(daemon_mod._process_line(service, ipc.encode_request(1, "ping", {})))
        )
        assert ping_reply["ok"] is True

        health_reply = json.loads(
            asyncio.run(daemon_mod._process_line(service, ipc.encode_request(2, "health", {})))
        )
        assert health_reply["ok"] is True
        assert health_reply["result"]["shutting_down"] is True

        list_reply = json.loads(
            asyncio.run(daemon_mod._process_line(service, ipc.encode_request(3, "list", {})))
        )
        assert list_reply["ok"] is False
        assert list_reply["error"]["code"] == "shutting_down"
    finally:
        service.close_executors()
        engine.stop()


def test_max_connections_cap(fake_daemon, monkeypatch):
    monkeypatch.setattr(daemon_mod, "_MAX_CONNECTIONS", 2)
    c1 = ipc.Client()
    c2 = ipc.Client()
    c3 = ipc.Client()
    try:
        assert c1.call("ping")["pid"] == os.getpid()
        assert c2.call("ping")["pid"] == os.getpid()
        with pytest.raises((ipc.DaemonUnavailable, ipc.RpcError, OSError)):
            c3.connect(timeout=1.0)
            c3.call("ping")
    finally:
        c1.close()
        c2.close()
        c3.close()


# ---------------------------------------------------------------------------
# Config persistence & reload safety
# ---------------------------------------------------------------------------


def test_global_limits_persist_to_config(running_daemon):
    with ipc.Client() as client:
        limits = client.call("global_limits", down=2 * 1024**2, up=512 * 1024)
        assert limits == {"down": 2 * 1024**2, "up": 512 * 1024}
    saved = config_mod.load()
    assert saved.limits.download == 2 * 1024**2
    assert saved.limits.upload == 512 * 1024


def test_rpc_reload_rejects_malformed_toml_and_preserves_live_config(fake_daemon):
    with ipc.Client() as client:
        client.call("global_limits", down=1_000_000, up=500_000)

        # Corrupt config.toml on disk
        paths.config_file().write_text("[limits\ndownload = oops\n", encoding="utf-8")
        with pytest.raises(ipc.RpcError) as excinfo:
            client.call("reload")
        assert excinfo.value.code == "invalid"
        assert "TOML" in str(excinfo.value)

        # Live settings were NOT wiped to defaults
        assert client.call("global_limits") == {"down": 1_000_000, "up": 500_000}

        # Repair config.toml and reload succeeds
        fresh = config_mod.Config()
        fresh.limits.download = 2_000_000
        fresh.limits.upload = 750_000
        config_mod.save(fresh)
        assert client.call("reload") is True
        assert client.call("global_limits") == {"down": 2_000_000, "up": 750_000}


# ---------------------------------------------------------------------------
# Exclusive lockfile, stale socket hardening & shutdown lifecycle
# ---------------------------------------------------------------------------


def test_exclusive_lock_blocks_second_daemon_without_corrupting_winner(fake_daemon, tmp_path):
    """A second serve() must fail on daemon.lock before touching engine or winner files."""
    started = False

    class CountingEngine(FakeEngine):
        def start(self) -> None:
            nonlocal started
            started = True
            super().start()

    lock_data = json.loads(paths.lock_file().read_text(encoding="utf-8"))
    assert lock_data["pid"] == os.getpid()
    assert isinstance(lock_data["started_at"], float)

    with pytest.raises(SystemExit, match="already running"):
        asyncio.run(daemon_mod.serve(_quiet_config(tmp_path), engine=CountingEngine()))

    assert started is False, "loser must never start its engine"
    assert paths.socket_path().exists()
    assert paths.pid_file().exists()
    assert ipc.daemon_running() is True


def test_remove_stale_socket_hardening(tmp_path, monkeypatch):
    # Regular file must NEVER be unlinked
    regular = tmp_path / "not-a-socket"
    regular.write_text("keep me", encoding="utf-8")
    with pytest.raises(OSError, match="non-socket"):
        daemon_mod._remove_stale_socket(regular)
    assert regular.exists()

    # Broken symlink IS unlinked
    broken_link = tmp_path / "broken.sock"
    broken_link.symlink_to(tmp_path / "does-not-exist")
    daemon_mod._remove_stale_socket(broken_link)
    assert not broken_link.is_symlink()

    # Symlink to existing target must NOT be unlinked
    live_link = tmp_path / "live.sock"
    live_link.symlink_to(regular)
    with pytest.raises(OSError, match="symlink"):
        daemon_mod._remove_stale_socket(live_link)
    assert live_link.is_symlink()

    # Non-ECONNREFUSED/ENOENT connect error (e.g. EPERM / TimeoutError) must NOT unlink socket
    paths.ensure_dirs()
    sock_file = paths.socket_path()
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(sock_file))
    listener.close()  # dead socket on disk

    class PermErrorSocket:
        def settimeout(self, timeout: float) -> None:
            pass

        def connect(self, address: str) -> None:
            raise PermissionError(errno.EPERM, "permission denied")

        def close(self) -> None:
            pass

    try:
        monkeypatch.setattr(daemon_mod.socket, "socket", lambda *a, **kw: PermErrorSocket())
        with pytest.raises(PermissionError):
            daemon_mod._remove_stale_socket(sock_file)
        assert sock_file.exists(), "must not unlink socket on EPERM"
    finally:
        sock_file.unlink(missing_ok=True)


def test_async_client(running_daemon):
    async def scenario():
        async with ipc.AsyncClient() as client:
            pong = await client.call("ping")
            torrents = await client.call("list")
            return pong, torrents

    pong, torrents = asyncio.run(scenario())
    assert pong["pid"] > 0
    assert pong["protocol"] == ipc.PROTOCOL_VERSION
    assert torrents == []


def test_stop_daemon(running_daemon):
    assert daemon_mod.stop_daemon(timeout=20) is True
    assert not ipc.daemon_running()
    assert not paths.socket_path().exists()
    assert not paths.pid_file().exists()


def test_running_pid_is_the_daemon_s_own_answer(running_daemon):
    """Asked over RPC, not read from a file that a crash could have staled."""
    assert daemon_mod.running_pid() == os.getpid()
    assert paths.pid_file().read_text(encoding="utf-8").strip() == str(os.getpid())


def test_stop_escalates_to_sigterm_when_shutdown_is_ignored(running_daemon):
    """A wedged daemon must still be stoppable — that is what SIGTERM is for."""
    signalled: list[tuple[int, int]] = []
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(daemon_mod.Service, "rpc_shutdown", lambda self: True)  # accepted, ignored
        patch.setattr(daemon_mod, "_TERM_GRACE", 0.5)
        patch.setattr(daemon_mod.os, "kill", lambda pid, sig: signalled.append((pid, sig)))
        assert daemon_mod.stop_daemon(timeout=1.0) is False  # our fake kill did nothing

    assert signalled == [(os.getpid(), signal.SIGTERM)]


def test_stop_recovers_pid_from_held_lockfile_when_rpc_wedged(tmp_path, monkeypatch):
    """When RPC is unresponsive but daemon.lock IS held, never sweep files and escalate via lock PID."""
    paths.ensure_dirs()
    lock_fd = daemon_mod._acquire_daemon_lock()
    try:
        # Simulate another process (PID 999999) holding daemon.lock while RPC is dead
        fake_pid = 999999
        payload = (json.dumps({"pid": fake_pid, "started_at": time.time()}) + "\n").encode()
        os.lseek(lock_fd, 0, os.SEEK_SET)
        os.ftruncate(lock_fd, 0)
        os.write(lock_fd, payload)
        paths.pid_file().write_text(f"{fake_pid}\n", encoding="utf-8")

        signalled: list[tuple[int, int]] = []

        def fake_kill(pid: int, sig: int) -> None:
            signalled.append((pid, sig))
            # Simulate the wedged daemon exiting on SIGTERM and releasing the lock
            daemon_mod._release_daemon_lock(lock_fd)

        monkeypatch.setattr(daemon_mod, "_TERM_GRACE", 1.0)
        monkeypatch.setattr(daemon_mod.os, "kill", fake_kill)

        # Before SIGTERM, _settled must NOT unlink files while lock is held
        assert daemon_mod._settled(0.1) is False
        assert paths.pid_file().exists()

        # stop_daemon falls through failed shutdown RPC -> _settled -> lockfile PID -> SIGTERM
        assert daemon_mod.stop_daemon(timeout=0.2) is True
        assert signalled == [(fake_pid, signal.SIGTERM)]
        assert not paths.pid_file().exists()
    finally:
        daemon_mod._release_daemon_lock(lock_fd)


def test_stop_sweeps_after_a_daemon_that_died_without_cleaning_up(running_daemon):
    """SIGKILL, or a power cut: the files outlive the process."""
    assert daemon_mod.stop_daemon(timeout=20) is True
    paths.pid_file().write_text("4242\n", encoding="utf-8")
    paths.socket_path().touch()

    assert daemon_mod.stop_daemon(timeout=2) is True
    assert not paths.pid_file().exists()
    assert not paths.socket_path().exists()


def test_a_daemon_that_finds_a_live_peer_spares_its_files(tmp_path, monkeypatch):
    """Autostart race: the loser must not sweep the winner's files on the way out."""
    paths.ensure_dirs()
    monkeypatch.setattr(daemon_mod.ipc, "daemon_running", lambda: False)
    sock_path = paths.socket_path()
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(sock_path))
    listener.listen(1)
    paths.pid_file().write_text("4242\n", encoding="utf-8")
    try:
        with pytest.raises(SystemExit, match="already running"):
            asyncio.run(daemon_mod.serve(_quiet_config(tmp_path)))
        assert sock_path.exists()
        assert paths.pid_file().exists()
    finally:
        listener.close()
        sock_path.unlink(missing_ok=True)
        paths.pid_file().unlink(missing_ok=True)


def test_spawn_ensure_daemon_and_sigterm_clean_shutdown(tmp_path):
    """Real detached subprocess via spawn_daemon()/ensure_daemon() exits cleanly on SIGTERM."""
    _quiet_config(tmp_path)
    client = ipc.ensure_daemon(autostart=True, wait=15.0)
    pid: int | None = None
    try:
        pong = client.call("ping")
        pid = int(pong["pid"])
        assert pid != os.getpid()
        assert pong["protocol"] == ipc.PROTOCOL_VERSION

        health = client.call("health")
        assert health["engine_alive"] is True
        assert health["pid"] == pid
        client.close()

        # SIGTERM triggers the real signal handler and cleans up files + lock
        os.kill(pid, signal.SIGTERM)
        assert daemon_mod._settled(15.0) is True
        assert not ipc.daemon_running()
        assert not paths.socket_path().exists()
        assert not paths.pid_file().exists()
    finally:
        client.close()
        if pid is not None:
            daemon_mod.stop_daemon(timeout=5.0)


# ---------------------------------------------------------------------------
# The TCP fallback transport (used on Windows, forced on here)
# ---------------------------------------------------------------------------


def test_tcp_transport_works_end_to_end(tcp_daemon):
    port, token = ipc.read_tcp_endpoint()
    assert 0 < port < 65536
    assert len(token) == 32
    with ipc.Client() as client:
        pong = client.call("ping")
        assert pong["pid"] == os.getpid()
        assert pong["protocol"] == ipc.PROTOCOL_VERSION
        assert client.call("list") == []

    async def async_check():
        async with ipc.AsyncClient() as aclient:
            return await aclient.call("ping")

    assert asyncio.run(async_check())["pid"] == os.getpid()


def test_tcp_endpoint_file_is_private(tcp_daemon):
    """It holds the auth token — nobody else on the box may read it."""
    assert stat.S_IMODE(ipc.endpoint_file().stat().st_mode) == 0o600


@pytest.mark.parametrize("presented", ["wrong-token", "", "0" * 32])
def test_tcp_transport_rejects_a_bad_token(tcp_daemon, presented):
    port, real = ipc.read_tcp_endpoint()
    assert presented != real
    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
    try:
        sock.sendall(json.dumps({"auth": presented}).encode() + b"\n")
        sock.sendall(ipc.encode_request(1, "ping", {}))
        sock.settimeout(5)
        with sock.makefile("rb") as reader:
            reply_line = reader.readline()
            assert reply_line, "expected explicit unauthorized JSON reply"
            reply = json.loads(reply_line.decode("utf-8"))
            assert reply["ok"] is False
            assert reply["error"]["code"] == "unauthorized"
            # Pipelined ping must NEVER be answered; server closes immediately
            # (on BSD/macOS closing with unread pipelined bytes may send RST).
            with contextlib.suppress(ConnectionResetError):
                assert reader.readline() == b""
    finally:
        sock.close()
    with ipc.Client() as client:  # ...and the daemon is unharmed
        assert client.call("ping")["pid"] == os.getpid()


def test_tcp_transport_rejects_oversized_auth_line(tcp_daemon):
    port, _ = ipc.read_tcp_endpoint()
    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
    try:
        sock.sendall(b"a" * (daemon_mod._MAX_AUTH_LINE + 64) + b"\n")
        sock.settimeout(5)
        with sock.makefile("rb") as reader:
            try:
                line = reader.readline()
            except ConnectionResetError:
                line = b""
            if line:
                reply = json.loads(line.decode("utf-8"))
                assert reply["ok"] is False
                assert reply["error"]["code"] == "unauthorized"
    finally:
        sock.close()


def test_tcp_transport_hangs_up_on_a_silent_client(tcp_daemon, monkeypatch):
    """A peer that connects and never authenticates must not hold a slot."""
    monkeypatch.setattr(daemon_mod, "_AUTH_TIMEOUT", 0.3)
    port, _ = ipc.read_tcp_endpoint()
    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
    try:
        sock.settimeout(5)
        assert _hung_up_on(sock), "the daemon should have closed the connection"
    finally:
        sock.close()


def _hung_up_on(sock: socket.socket) -> bool:
    """Did the peer close without answering?"""
    try:
        return sock.recv(4096) == b""
    except ConnectionResetError:
        return True


def test_stop_daemon_with_idle_client(running_daemon):
    """An idle connection must not stall shutdown."""
    idle = ipc.Client()
    idle.connect()
    try:
        started = time.monotonic()
        assert daemon_mod.stop_daemon(timeout=15) is True
        assert time.monotonic() - started < 10.0, "shutdown stalled behind an idle client"
        assert not ipc.daemon_running()
    finally:
        idle.close()


def test_move_null_dir_returns_bad_params(running_daemon):
    with ipc.Client() as client:
        with pytest.raises(ipc.RpcError) as excinfo:
            client.call("move", hash="0" * 40, dir=None)
        assert excinfo.value.code == "bad_params"


def test_shutdown_still_triggers_if_client_disconnects_early(isolated_home, tmp_path):
    """If the shutdown caller drops its socket before draining, daemon still exits."""
    config = _quiet_config(tmp_path)
    config.downloads.dir = str(tmp_path / "dl")
    service = daemon_mod.Service(config, engine=FakeEngine(config))

    async def exercise() -> bool:
        reader = asyncio.StreamReader()
        reader.feed_data(ipc.encode_request(1, "shutdown", {}))
        reader.feed_eof()

        class DropWriter:
            transport = None

            def write(self, _data: bytes) -> None:
                pass

            async def drain(self) -> None:
                raise ConnectionResetError("client vanished")

            def close(self) -> None:
                pass

            async def wait_closed(self) -> None:
                pass

        await daemon_mod._handle_connection(service, reader, DropWriter(), token=None)  # type: ignore[arg-type]
        return service.shutdown_event.is_set()

    try:
        assert asyncio.run(exercise()) is True
    finally:
        service.close_executors()
