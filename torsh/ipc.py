"""Client ↔ daemon IPC.

A deliberately tiny protocol: newline-delimited JSON objects over a Unix
domain socket (macOS/Linux) or a token-guarded loopback TCP socket
(Windows, where ``AF_UNIX`` is unavailable to Python).

Request::

    {"id": 1, "method": "list", "params": {}}

Response::

    {"id": 1, "ok": true,  "result": ...}
    {"id": 1, "ok": false, "error": {"code": "not_found", "message": "…"}}

Both a synchronous client (CLI — no event loop, snappy startup) and an
asyncio client (TUI, re-exported lazily from :mod:`torsh._aio` so the CLI
never imports asyncio) are provided, plus :func:`ensure_daemon`, which
transparently spawns the daemon when it is not running yet.
"""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import socket
import subprocess
import sys
import time
import warnings
from pathlib import Path
from typing import Any

from . import atomic, log, paths

LOG = log.get(__name__)

PROTOCOL_VERSION = 1
MAX_MESSAGE = 64 * 1024 * 1024  # a files() reply for a huge torrent fits
_MAX_AUTH_LINE = 4096
_LOG_TAIL_BYTES = 16 * 1024
_CONNECT_TIMEOUT = 5.0
_CALL_TIMEOUT = 120.0  # add() may fetch a .torrent over HTTP
_SPAWN_WAIT = 15.0

_IS_WINDOWS = sys.platform == "win32"


class DaemonUnavailable(Exception):
    """The daemon is not running and could not be started."""


class RpcError(Exception):
    """The daemon answered with an error."""

    def __init__(self, code: str, message: str, data: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.data = data or {}


class _SendFailed(Exception):
    """The request never left this process — always safe to retry."""


# Only read-only methods may be retried when the connection drops *after* the
# request bytes were written; mutations (`add`, `remove`, `queue`, `shutdown`,
# ...) may already have executed on the daemon.
_RETRYABLE_AFTER_SEND = frozenset(
    {
        "ping",
        "health",
        "list",
        "get",
        "files",
        "peers",
        "trackers",
        "session",
        "snapshot",
        "magnet",
    }
)


def encode_request(request_id: int, method: str, params: dict[str, Any]) -> bytes:
    return (json.dumps({"id": request_id, "method": method, "params": params}) + "\n").encode()


def decode_message(line: bytes) -> dict[str, Any]:
    message = json.loads(line.decode("utf-8"))
    if not isinstance(message, dict):
        raise ValueError("protocol messages must be JSON objects")
    return message


def _raise_on_error(response: dict[str, Any]) -> Any:
    if response.get("ok"):
        return response.get("result")
    error = response.get("error")
    if not isinstance(error, dict):
        error = {}
    raise RpcError(
        str(error.get("code", "error")),
        str(error.get("message", "daemon error")),
        error.get("data") if isinstance(error.get("data"), dict) else {},
    )


# ---------------------------------------------------------------------------
# TCP fallback endpoint (Windows)
# ---------------------------------------------------------------------------


def endpoint_file() -> Path:
    return paths.state_dir() / "daemon.endpoint"


def write_tcp_endpoint(port: int, token: str | None = None) -> str:
    if token is None:
        token = secrets.token_hex(16)
    # Atomic and private from the first byte: a write-then-chmod would leave
    # the auth token world-readable for the width of that window.
    atomic.write_text(endpoint_file(), json.dumps({"port": port, "token": token}))
    return token


def read_tcp_endpoint() -> tuple[int, str]:
    data = json.loads(endpoint_file().read_text(encoding="utf-8"))
    return int(data["port"]), str(data["token"])


def use_tcp() -> bool:
    return _IS_WINDOWS or not hasattr(socket, "AF_UNIX")


# ---------------------------------------------------------------------------
# Synchronous client (CLI)
# ---------------------------------------------------------------------------


class Client:
    """Blocking JSON-RPC client with one persistent connection."""

    def __init__(
        self,
        call_timeout: float = _CALL_TIMEOUT,
        connect_timeout: float = _CONNECT_TIMEOUT,
    ) -> None:
        self._sock: socket.socket | None = None
        self._file: Any = None
        self._next_id = 0
        self._call_timeout = call_timeout
        self._connect_timeout = connect_timeout

    # -- connection -----------------------------------------------------

    def connect(self, timeout: float | None = None) -> None:
        self.close()
        effective_timeout = self._connect_timeout if timeout is None else timeout
        if use_tcp():
            sock, reader = self._connect_tcp(effective_timeout)
            self._adopt(sock, reader)
        else:
            sock = self._connect_unix(effective_timeout)
            self._adopt(sock)

    def _connect_unix(self, timeout: float) -> socket.socket:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        try:
            sock.connect(str(paths.socket_path()))
        except OSError as exc:
            sock.close()
            raise DaemonUnavailable(f"daemon not reachable: {exc}") from exc
        return sock

    def _connect_tcp(self, timeout: float) -> tuple[socket.socket, Any]:
        try:
            port, token = read_tcp_endpoint()
        except (OSError, ValueError, KeyError) as exc:
            raise DaemonUnavailable("daemon endpoint not found") from exc
        try:
            sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
        except OSError as exc:
            raise DaemonUnavailable(f"daemon not reachable: {exc}") from exc
        sock.settimeout(timeout)
        reader = sock.makefile("rb")
        try:
            sock.sendall((json.dumps({"auth": token}) + "\n").encode())
            ack_line = reader.readline(_MAX_AUTH_LINE + 1)
        except OSError as exc:
            _close_handles(sock, reader)
            raise DaemonUnavailable(f"daemon auth failed: {exc}") from exc
        if not ack_line or not ack_line.endswith(b"\n"):
            _close_handles(sock, reader)
            raise DaemonUnavailable("daemon closed connection during auth")
        try:
            ack = decode_message(ack_line)
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as exc:
            _close_handles(sock, reader)
            raise DaemonUnavailable(f"invalid daemon auth response: {exc}") from exc
        if not ack.get("ok"):
            _close_handles(sock, reader)
            _raise_on_error(ack)
        return sock, reader

    def _adopt(self, sock: socket.socket, reader: Any | None = None) -> None:
        sock.settimeout(self._call_timeout)
        self._sock = sock
        self._file = reader if reader is not None else sock.makefile("rb")

    def close(self) -> None:
        _close_handles(self._sock, self._file)
        self._sock = None
        self._file = None

    @property
    def connected(self) -> bool:
        return self._sock is not None

    # -- calls ------------------------------------------------------------

    def call(self, method: str, **params: Any) -> Any:
        return self._call(method, params, self._call_timeout)

    def call_with_timeout(self, method: str, timeout: float, **params: Any) -> Any:
        return self._call(method, params, timeout)

    def _call(self, method: str, params: dict[str, Any], timeout: float) -> Any:
        if self._sock is None:
            self.connect()
        try:
            return self._roundtrip(method, params, timeout)
        except TimeoutError as exc:
            self.close()
            raise RpcError("timeout", f"timed out waiting for '{method}' reply") from exc
        except _SendFailed as exc:
            self.close()
            if method == "shutdown":
                raise DaemonUnavailable(f"daemon connection failed: {exc}") from exc
            # Request never reached the daemon: safe to reconnect and retry.
            self.connect()
            return self._final_attempt(method, params, timeout)
        except (ConnectionResetError, OSError) as exc:
            # The request may have EXECUTED and only the reply was lost —
            # only read-only methods are safe to replay.
            self.close()
            if method not in _RETRYABLE_AFTER_SEND:
                raise RpcError(
                    "connection_lost",
                    f"connection lost waiting for the '{method}' reply — check `torsh ls` before retrying",
                ) from exc
            self.connect()
            return self._final_attempt(method, params, timeout)

    def _final_attempt(self, method: str, params: dict[str, Any], timeout: float) -> Any:
        try:
            return self._roundtrip(method, params, timeout)
        except TimeoutError as exc:
            self.close()
            raise RpcError("timeout", f"timed out waiting for '{method}' reply") from exc
        except (_SendFailed, ConnectionResetError, OSError) as exc:
            self.close()
            raise DaemonUnavailable(f"daemon connection failed: {exc}") from exc

    def _roundtrip(self, method: str, params: dict[str, Any], timeout: float) -> Any:
        assert self._sock is not None and self._file is not None
        self._next_id += 1
        expected_id = self._next_id
        self._sock.settimeout(timeout)
        try:
            self._send_request(expected_id, method, params)
            line = self._read_reply_line()
            return self._parse_reply(line, expected_id)
        finally:
            if self._sock is not None:
                with contextlib.suppress(OSError):
                    self._sock.settimeout(self._call_timeout)

    def _send_request(self, request_id: int, method: str, params: dict[str, Any]) -> None:
        assert self._sock is not None
        try:
            self._sock.sendall(encode_request(request_id, method, params))
        except TimeoutError:
            raise
        except OSError as exc:
            raise _SendFailed(str(exc)) from exc

    def _read_reply_line(self) -> bytes:
        assert self._file is not None
        line: bytes = self._file.readline(MAX_MESSAGE)
        if not line:
            raise ConnectionResetError("daemon closed the connection")
        if not line.endswith(b"\n"):
            if len(line) >= MAX_MESSAGE:
                # The rest of the giant reply is still in flight — this connection
                # can never realign with request boundaries again. Drop it.
                self.close()
                raise RpcError("oversized", f"daemon reply exceeded {MAX_MESSAGE // 1024**2} MiB")
            raise ConnectionResetError("daemon closed the connection")
        return line

    def _parse_reply(self, line: bytes, expected_id: int) -> Any:
        try:
            response = decode_message(line)
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
            self.close()
            raise
        if response.get("id") != expected_id:
            self.close()
            raise RpcError("protocol_error", "mismatched response id")
        return _raise_on_error(response)

    def __enter__(self) -> Client:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


def _close_handles(sock: socket.socket | None, reader: Any | None) -> None:
    if reader is not None:
        with contextlib.suppress(OSError):
            reader.close()
    if sock is not None:
        with contextlib.suppress(OSError):
            sock.close()


# ---------------------------------------------------------------------------
# Async client (TUI) — lazy re-export so the CLI never imports asyncio
# ---------------------------------------------------------------------------


def __getattr__(name: str) -> Any:
    if name == "AsyncClient":
        from ._aio import AsyncClient

        return AsyncClient
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# ---------------------------------------------------------------------------
# Daemon discovery & autostart
# ---------------------------------------------------------------------------


def daemon_running() -> bool:
    """Probe with tight timeouts — a stale socket must not hang callers."""
    client = Client(call_timeout=3.0, connect_timeout=1.0)
    try:
        client.connect(timeout=1.0)
        client.call("ping")
        return True
    except (DaemonUnavailable, RpcError, OSError, ValueError):
        return False
    finally:
        client.close()


class _DetachedPopen(subprocess.Popen[bytes]):
    """Popen handle for an intentionally detached daemon (silences ResourceWarning)."""

    def __del__(self, *args: Any, **kwargs: Any) -> None:
        base_del = getattr(subprocess.Popen, "__del__", None)
        if base_del is None:
            return
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", ResourceWarning)
            base_del(self, *args, **kwargs)


def spawn_daemon() -> subprocess.Popen[bytes]:
    """Start `torsh daemon run` as a detached background process.

    The handle comes back so the caller can notice an immediate death (a
    broken libtorrent install, an unwritable state dir) instead of waiting
    out the whole startup budget for a daemon that will never appear.
    """
    paths.ensure_dirs()
    state_dir = paths.state_dir()
    logfile = open(paths.daemon_log_file(), "ab")  # noqa: SIM115 - handed to the child
    try:
        kwargs: dict[str, Any] = {}
        if _IS_WINDOWS:  # pragma: no cover - windows only
            kwargs["creationflags"] = 0x00000008 | 0x00000200  # DETACHED_PROCESS | NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
        return _DetachedPopen(
            [sys.executable, "-m", "torsh", "daemon", "run", "--quiet"],
            cwd=str(state_dir),
            stdin=subprocess.DEVNULL,
            stdout=logfile,
            stderr=logfile,
            close_fds=True,
            **kwargs,
        )
    finally:
        logfile.close()


def log_tail(lines: int = 3) -> str:
    """The last few daemon log lines, for pasting into an error message."""
    if lines <= 0:
        return ""
    try:
        with paths.daemon_log_file().open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - _LOG_TAIL_BYTES))
            chunk = fh.read()
    except OSError:
        return ""
    non_empty = [line.strip() for line in chunk.decode("utf-8", errors="replace").splitlines() if line.strip()]
    return " / ".join(non_empty[-lines:])


def _try_connect_ping(client: Client, timeout: float) -> Exception | None:
    try:
        client.connect(timeout=timeout)
        client.call_with_timeout("ping", timeout)
        return None
    except (DaemonUnavailable, RpcError, OSError, ValueError) as exc:
        client.close()
        return exc


def ensure_daemon(*, autostart: bool = True, wait: float = _SPAWN_WAIT) -> Client:
    """Return a connected client, starting the daemon if needed."""
    client = Client()
    initial_error = _try_connect_ping(client, timeout=1.5)
    if initial_error is None:
        return client
    if not autostart:
        if isinstance(initial_error, DaemonUnavailable):
            raise initial_error
        raise DaemonUnavailable(f"daemon not reachable: {initial_error}") from initial_error

    LOG.info("daemon not running — starting it")
    process = spawn_daemon()
    deadline = time.monotonic() + wait
    last_error: Exception | None = initial_error
    while time.monotonic() < deadline:
        probe_error = _try_connect_ping(client, timeout=1.0)
        if probe_error is None:
            return client
        last_error = probe_error
        exit_code = process.poll()
        if exit_code is not None:
            # Our spawned child may have lost an autostart race to a peer that
            # just became ready — give it one final liveness check first.
            if _try_connect_ping(client, timeout=1.0) is None:
                return client
            raise DaemonUnavailable(
                f"daemon exited immediately (status {exit_code})"
                + (f": {tail}" if (tail := log_tail()) else " — check `torsh daemon log`")
            ) from last_error
        time.sleep(0.15)
    raise DaemonUnavailable(
        f"daemon did not come up within {wait:.0f}s — check `torsh daemon log`"
    ) from last_error
