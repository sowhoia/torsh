"""Client-side RPC semantics, driven by a daemon we can make misbehave.

The interesting logic in :mod:`torsh.ipc` is what happens when a call goes
wrong: a request that never left the process is always safe to re-send, but
one whose *reply* was lost may already have executed — re-sending a mutation
there would double-execute it.  A real daemon is a bad place to test that, so
this file brings its own.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import secrets
import shutil
import socket
import tempfile
import threading
from pathlib import Path
from typing import Any

import pytest

from torsh import ipc


class FakeDaemon:
    """A minimal RPC server whose per-request behaviour is programmable."""

    def __init__(
        self,
        path: Path | None = None,
        behaviour: str = "reply",
        *,
        tcp: bool = False,
        token: str | None = None,
        delay: float = 0.0,
    ) -> None:
        self.behaviour = behaviour
        self.tcp = tcp
        self.token = token if token is not None else secrets.token_hex(16)
        self.delay = delay
        self.requests: list[dict[str, Any]] = []
        self.connections = 0
        self._lock = threading.Lock()
        self._closing = False
        self._clients: set[socket.socket] = set()
        self._threads: list[threading.Thread] = []
        self._received = threading.Event()
        self._release = threading.Event()
        if tcp:
            self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self._sock.bind(("127.0.0.1", 0))
            self.port: int = self._sock.getsockname()[1]
        else:
            assert path is not None
            self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self._sock.bind(str(path))
            self.port = 0
        self._sock.listen(8)
        self._accept_thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._accept_thread.start()

    def wait_for_request(self, timeout: float = 3.0) -> bool:
        return self._received.wait(timeout=timeout)

    def release(self) -> None:
        self._release.set()

    def _accept_loop(self) -> None:
        while not self._closing:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            with self._lock:
                self.connections += 1
                self._clients.add(conn)
            thread = threading.Thread(target=self._session, args=(conn,), daemon=True)
            with self._lock:
                self._threads.append(thread)
            thread.start()

    def _handle_tcp_auth(self, conn: socket.socket, reader: Any) -> bool:
        line = reader.readline()
        if not line:
            return False
        if self.behaviour == "auth_eof":
            return False
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            return False
        if self.behaviour == "auth_reject" or msg.get("auth") != self.token:
            reply = {"ok": False, "error": {"code": "unauthorized", "message": "invalid auth token"}}
            conn.sendall((json.dumps(reply) + "\n").encode())
            return False
        ack = {"ok": True, "protocol": ipc.PROTOCOL_VERSION}
        conn.sendall((json.dumps(ack) + "\n").encode())
        return True

    def _session(self, conn: socket.socket) -> None:
        try:
            with conn, conn.makefile("rb") as reader:
                if self.tcp and not self._handle_tcp_auth(conn, reader):
                    return
                for line in reader:
                    request = json.loads(line)
                    with self._lock:
                        self.requests.append(request)
                        seen = len(self.requests)
                    self._received.set()
                    if not self._respond(conn, request, seen):
                        return
        except OSError:
            pass
        finally:
            with self._lock:
                self._clients.discard(conn)

    def _respond(self, conn: socket.socket, request: dict[str, Any], seen: int) -> bool:
        if self.delay > 0:
            self._release.wait(timeout=self.delay)
        if self.behaviour == "drop_first" and seen == 1:
            return False  # hang up without answering: the reply is "lost"
        if self.behaviour == "never_reply":
            return False
        if self.behaviour == "truncated_eof":
            conn.sendall(b'{"id": 1, "ok": ')  # short partial frame, then EOF
            return False
        if self.behaviour == "truncated_eof_first" and seen == 1:
            conn.sendall(b'{"id": 1, "ok": ')
            return False
        if self.behaviour == "oversized":
            conn.sendall(b"x" * 4096)  # no newline: the line never ends
            return False
        if self.behaviour == "bad_json":
            conn.sendall(b"not-valid-json\n")
            return False
        if self.behaviour == "wrong_id":
            reply = json.dumps({"id": request["id"] + 99, "ok": True, "result": "stale"}) + "\n"
            conn.sendall(reply.encode())
            return True
        if self.behaviour == "hold_first" and seen == 1:
            self._release.wait(timeout=5.0)
            reply = json.dumps({"id": request["id"], "ok": True, "result": "delayed"}) + "\n"
            with contextlib.suppress(OSError):
                conn.sendall(reply.encode())
            return True
        reply = json.dumps({"id": request["id"], "ok": True, "result": "pong"}) + "\n"
        conn.sendall(reply.encode())
        return True

    def close(self) -> None:
        self._closing = True
        self._release.set()
        with contextlib.suppress(OSError):
            self._sock.close()
        with self._lock:
            clients = list(self._clients)
            threads = list(self._threads)
        for conn in clients:
            with contextlib.suppress(OSError):
                conn.shutdown(socket.SHUT_RDWR)
            with contextlib.suppress(OSError):
                conn.close()
        self._accept_thread.join(timeout=2.0)
        for thread in threads:
            thread.join(timeout=2.0)


@pytest.fixture
def daemon_at(monkeypatch):
    """Point torsh at a FakeDaemon on a short-enough socket path."""
    directory = Path(tempfile.mkdtemp(prefix="torsh-rpc-"))  # AF_UNIX caps paths at ~104 bytes
    monkeypatch.setenv("TORSH_SOCKET", str(directory / "rpc.sock"))
    servers: list[FakeDaemon] = []

    def start(behaviour: str = "reply", *, delay: float = 0.0) -> FakeDaemon:
        server = FakeDaemon(directory / "rpc.sock", behaviour, delay=delay)
        servers.append(server)
        return server

    yield start
    for server in servers:
        server.close()
    shutil.rmtree(directory, ignore_errors=True)


@pytest.fixture
def tcp_daemon_at(monkeypatch):
    """Point torsh at a TCP FakeDaemon with endpoint file."""
    monkeypatch.setattr(ipc, "use_tcp", lambda: True)
    servers: list[FakeDaemon] = []

    def start(behaviour: str = "reply", *, token: str | None = None) -> FakeDaemon:
        resolved_token = token if token is not None else secrets.token_hex(16)
        server = FakeDaemon(behaviour=behaviour, tcp=True, token=resolved_token)
        ipc.paths.ensure_dirs()
        ipc.write_tcp_endpoint(server.port, token=resolved_token)
        servers.append(server)
        return server

    yield start
    for server in servers:
        server.close()


# ---------------------------------------------------------------------------
# Happy path & protocol helpers
# ---------------------------------------------------------------------------


def test_call_roundtrips_and_reuses_one_connection(daemon_at):
    server = daemon_at()
    with ipc.Client() as client:
        assert client.call("ping") == "pong"
        assert client.call("list") == "pong"
    assert server.connections == 1, "calls must share the persistent connection"
    assert [r["method"] for r in server.requests] == ["ping", "list"]
    assert [r["id"] for r in server.requests] == [1, 2], "ids must not repeat"


def test_errors_become_rpc_errors_with_their_code(daemon_at):
    daemon_at()
    payload = {"ok": False, "error": {"code": "not_found", "message": "nope", "data": {"hash": "ab"}}}
    with pytest.raises(ipc.RpcError) as excinfo:
        ipc._raise_on_error(payload)
    assert excinfo.value.code == "not_found"
    assert excinfo.value.data == {"hash": "ab"}


def test_decode_message_rejects_non_objects():
    assert ipc.decode_message(b'{"ok": true}') == {"ok": True}
    with pytest.raises(ValueError, match="JSON objects"):
        ipc.decode_message(b"[1, 2, 3]")


def test_write_tcp_endpoint_backward_compatible_and_explicit_token():
    ipc.paths.ensure_dirs()
    generated = ipc.write_tcp_endpoint(12345)
    assert len(generated) == 32
    assert ipc.read_tcp_endpoint() == (12345, generated)

    expected = secrets.token_hex(16)
    explicit = ipc.write_tcp_endpoint(54321, token=expected)
    assert explicit == expected
    assert ipc.read_tcp_endpoint() == (54321, expected)


def test_tcp_client_verifies_auth_ack_and_rejects_bad_auth(tcp_daemon_at):
    tcp_daemon_at("reply")
    with ipc.Client() as client:
        assert client.call("ping") == "pong"

    # Explicit auth rejection raises RpcError("unauthorized") and closes socket
    tcp_daemon_at("auth_reject")
    client = ipc.Client()
    with pytest.raises(ipc.RpcError) as excinfo:
        client.connect()
    assert excinfo.value.code == "unauthorized"
    assert client.connected is False

    # EOF during auth raises DaemonUnavailable and closes socket
    tcp_daemon_at("auth_eof")
    client = ipc.Client()
    with pytest.raises(ipc.DaemonUnavailable):
        client.connect()
    assert client.connected is False


# ---------------------------------------------------------------------------
# Failure handling — the part that decides whether a retry is safe
# ---------------------------------------------------------------------------


def test_a_request_that_never_left_is_retried_transparently(daemon_at):
    server = daemon_at()
    client = ipc.Client()
    client.connect()

    broken = {"once": False}
    real_send = client._send_request

    def flaky_send(request_id: int, method: str, params: dict[str, Any]) -> None:
        if not broken["once"]:
            broken["once"] = True
            raise ipc._SendFailed("the daemon restarted under us")
        real_send(request_id, method, params)

    client._send_request = flaky_send  # type: ignore[method-assign]
    try:
        assert client.call("add", uri="magnet:?x") == "pong"
    finally:
        client.close()
    # Even `add` is safe here: the bytes provably never reached the daemon.
    assert len(server.requests) == 1


def test_a_lost_reply_is_retried_only_for_idempotent_methods(daemon_at):
    server = daemon_at("drop_first")
    with ipc.Client() as client:
        assert client.call("list") == "pong"
    assert len(server.requests) == 2, "a lost `list` reply should be re-asked"


@pytest.mark.parametrize("method", ["add", "remove", "queue", "shutdown", "pause", "move"])
def test_a_lost_reply_is_never_retried_for_mutations(daemon_at, method):
    """Mutations may have executed already — a blind retry would double-execute."""
    server = daemon_at("drop_first")
    with ipc.Client() as client, pytest.raises(ipc.RpcError) as excinfo:
        client.call(method)
    assert excinfo.value.code == "connection_lost"
    assert method in str(excinfo.value)
    assert len(server.requests) == 1, "the request must not be replayed"


def test_client_never_retries_after_timeout(daemon_at):
    server = daemon_at("reply", delay=2.0)
    with ipc.Client(call_timeout=0.15) as client:
        with pytest.raises(ipc.RpcError) as excinfo:
            client.call("list")
        assert excinfo.value.code == "timeout"
        assert client.connected is False
    server.release()
    assert len(server.requests) == 1, "timeouts must not replay requests"


def test_client_call_with_timeout_restores_default_timeout(daemon_at):
    server = daemon_at("reply", delay=1.0)
    with ipc.Client(call_timeout=5.0) as client:
        with pytest.raises(ipc.RpcError) as excinfo:
            client.call_with_timeout("list", 0.1)
        assert excinfo.value.code == "timeout"
        server.delay = 0.0
        server.release()
        assert client.call("ping") == "pong"


def test_truncated_eof_is_not_misclassified_as_oversized(daemon_at):
    """A short partial frame before EOF is a dropped connection, not an oversized reply."""
    server = daemon_at("truncated_eof_first")
    with ipc.Client() as client:
        # Read-only method retries transparently rather than raising `oversized`
        assert client.call("list") == "pong"
    assert len(server.requests) == 2

    server.behaviour = "truncated_eof"
    server.requests.clear()
    with ipc.Client() as client, pytest.raises(ipc.RpcError) as excinfo:
        client.call("add", uri="magnet:?x")
    assert excinfo.value.code == "connection_lost"
    assert len(server.requests) == 1


def test_an_oversized_reply_drops_the_connection_instead_of_desyncing(daemon_at, monkeypatch):
    monkeypatch.setattr(ipc, "MAX_MESSAGE", 1024)
    daemon_at("oversized")
    client = ipc.Client()
    try:
        with pytest.raises(ipc.RpcError) as excinfo:
            client.call("list")
        assert excinfo.value.code == "oversized"
        assert client.connected is False
    finally:
        client.close()


def test_client_rejects_mismatched_response_id_and_closes(daemon_at):
    daemon_at("wrong_id")
    client = ipc.Client()
    try:
        with pytest.raises(ipc.RpcError) as excinfo:
            client.call("ping")
        assert excinfo.value.code == "protocol_error"
        assert client.connected is False
    finally:
        client.close()


def test_client_closes_on_malformed_json(daemon_at):
    daemon_at("bad_json")
    client = ipc.Client()
    try:
        with pytest.raises(json.JSONDecodeError):
            client.call("ping")
        assert client.connected is False
    finally:
        client.close()


def test_an_unreachable_daemon_is_reported_not_retried_forever(monkeypatch, tmp_path):
    monkeypatch.setenv("TORSH_SOCKET", str(tmp_path / "nothing-here.sock"))
    with pytest.raises(ipc.DaemonUnavailable):
        ipc.Client().call("ping")
    assert ipc.daemon_running() is False


def test_ensure_daemon_reports_a_child_that_dies_at_once(monkeypatch, tmp_path):
    """A daemon that exits on startup must not cost the user the full wait."""

    class DeadProcess:
        def poll(self) -> int:
            return 3

    monkeypatch.setenv("TORSH_SOCKET", str(tmp_path / "never.sock"))
    monkeypatch.setattr(ipc, "spawn_daemon", lambda: DeadProcess())
    (tmp_path / "log").write_text("Traceback\nImportError: no libtorrent here\n", encoding="utf-8")
    monkeypatch.setattr(ipc.paths, "daemon_log_file", lambda: tmp_path / "log")

    with pytest.raises(ipc.DaemonUnavailable) as excinfo:
        ipc.ensure_daemon(wait=60.0)  # would hang for a minute without the poll
    assert "status 3" in str(excinfo.value)
    assert "no libtorrent here" in str(excinfo.value), "the daemon's last words help"


def test_ensure_daemon_succeeds_if_peer_won_autostart_race(daemon_at, monkeypatch):
    """If our spawned child exits because another peer won the race, connect to the peer."""
    started = {"peer": False}

    class RaceLoserProcess:
        def poll(self) -> int:
            if not started["peer"]:
                started["peer"] = True
                daemon_at("reply")
            return 1

    monkeypatch.setattr(ipc, "spawn_daemon", lambda: RaceLoserProcess())
    client = ipc.ensure_daemon(wait=5.0)
    try:
        assert client.call("ping") == "pong"
    finally:
        client.close()


def test_ensure_daemon_respects_autostart_off(monkeypatch, tmp_path):
    monkeypatch.setenv("TORSH_SOCKET", str(tmp_path / "never.sock"))
    monkeypatch.setattr(ipc, "spawn_daemon", lambda: pytest.fail("must not spawn"))
    with pytest.raises(ipc.DaemonUnavailable):
        ipc.ensure_daemon(autostart=False)


def test_log_tail_reads_tail_of_large_log(monkeypatch, tmp_path):
    log_file = tmp_path / "daemon.log"
    monkeypatch.setattr(ipc.paths, "daemon_log_file", lambda: log_file)
    # Write > 32 KiB so log_tail must seek from EOF
    prefix = ("x" * 200 + "\n") * 200
    log_file.write_text(prefix + "line-a\nline-b\nline-c\n", encoding="utf-8")
    assert ipc.log_tail(3) == "line-a / line-b / line-c"
    assert ipc.log_tail(0) == ""


# ---------------------------------------------------------------------------
# The asyncio client (the TUI's side) must make the same promises
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_async_client_roundtrips_and_context_manager(daemon_at):
    server = daemon_at()
    async with ipc.AsyncClient() as client:
        assert client.connected is False
        assert await client.call("ping") == "pong"
        assert client.connected is True
    assert client.connected is False
    assert len(server.requests) == 1


@pytest.mark.asyncio
async def test_async_client_retries_an_idempotent_call_after_a_lost_reply(daemon_at):
    server = daemon_at("drop_first")
    async with ipc.AsyncClient() as client:
        assert await client.call("list") == "pong"
    assert len(server.requests) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["add", "remove", "queue", "shutdown"])
async def test_async_client_never_replays_a_mutation(daemon_at, method):
    """The TUI's mutations must not replay just because a reply went missing."""
    server = daemon_at("drop_first")
    async with ipc.AsyncClient() as client:
        with pytest.raises(ipc.RpcError) as excinfo:
            await client.call(method)
        assert excinfo.value.code == "connection_lost"
    assert len(server.requests) == 1


@pytest.mark.asyncio
async def test_async_client_cancelled_mid_call_closes_transport_without_desync(daemon_at):
    """Cancelling an in-flight call must drop the socket so the next call never reads the stale reply."""
    server = daemon_at("hold_first")
    async with ipc.AsyncClient() as client:
        task = asyncio.create_task(client.call("ping"))
        # Wait until the server has received request #1 and is holding the reply
        assert await asyncio.to_thread(server.wait_for_request, 3.0)
        assert len(server.requests) == 1

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        # Transport must have been dropped on cancellation
        assert client.connected is False
        server.release()

        # Next call reconnects cleanly and receives its own fresh reply (not "delayed")
        assert await client.call("ping") == "pong"
    assert server.connections == 2


@pytest.mark.asyncio
async def test_async_client_oversized_reply_normalized_and_closes(daemon_at, monkeypatch):
    monkeypatch.setattr(ipc, "MAX_MESSAGE", 1024)
    daemon_at("oversized")
    async with ipc.AsyncClient() as client:
        with pytest.raises(ipc.RpcError) as excinfo:
            await client.call("list")
        assert excinfo.value.code == "oversized"
        assert "daemon reply exceeded" in str(excinfo.value)
        assert client.connected is False


@pytest.mark.asyncio
async def test_async_client_timeout_does_not_retry(daemon_at):
    server = daemon_at("reply", delay=2.0)
    async with ipc.AsyncClient(call_timeout=0.15) as client:
        with pytest.raises(ipc.RpcError) as excinfo:
            await client.call("list")
        assert excinfo.value.code == "timeout"
        assert client.connected is False
    server.release()
    assert len(server.requests) == 1


@pytest.mark.asyncio
async def test_async_client_rejects_mismatched_response_id(daemon_at):
    daemon_at("wrong_id")
    async with ipc.AsyncClient() as client:
        with pytest.raises(ipc.RpcError) as excinfo:
            await client.call("ping")
        assert excinfo.value.code == "protocol_error"
        assert client.connected is False


@pytest.mark.asyncio
async def test_async_client_closes_on_malformed_json(daemon_at):
    daemon_at("bad_json")
    async with ipc.AsyncClient() as client:
        with pytest.raises(json.JSONDecodeError):
            await client.call("ping")
        assert client.connected is False


@pytest.mark.asyncio
async def test_async_client_tcp_auth_ack_and_rejection(tcp_daemon_at):
    tcp_daemon_at("reply")
    async with ipc.AsyncClient() as client:
        assert await client.call("ping") == "pong"

    tcp_daemon_at("auth_reject")
    async with ipc.AsyncClient() as client:
        with pytest.raises(ipc.RpcError) as excinfo:
            await client.connect()
        assert excinfo.value.code == "unauthorized"
        assert client.connected is False


@pytest.mark.asyncio
async def test_async_client_reports_an_unreachable_daemon(monkeypatch, tmp_path):
    monkeypatch.setenv("TORSH_SOCKET", str(tmp_path / "nothing.sock"))
    async with ipc.AsyncClient() as client:
        with pytest.raises(ipc.DaemonUnavailable):
            await client.call("ping")
