"""The torsh daemon: owns the engine, serves the JSON-RPC socket.

Started explicitly with ``torsh daemon run`` (foreground, systemd-friendly)
or spawned on demand by any CLI/TUI command via :func:`torsh.ipc.ensure_daemon`.
Downloads keep running after every frontend exits; ``torsh daemon stop``
shuts it down cleanly (saving fast-resume data for every torrent).
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import inspect
import json
import os
import secrets
import signal
import socket
import stat
import sys
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

if sys.platform == "win32":  # pragma: no cover - Windows
    import msvcrt

from . import __version__, atomic, ipc, log, paths
from . import config as config_mod
from .engine import Engine, EngineBackend, EngineError

LOG = log.get(__name__)

_AUTH_TIMEOUT = 5.0  # seconds a TCP client gets to present its token
_MAX_AUTH_LINE = 4096  # unauthenticated TCP clients cannot buffer 64 MiB
_WRITE_TIMEOUT = 15.0  # slow/dead clients cannot hang connection tasks forever
_SHUTDOWN_DRAIN_TIMEOUT = 5.0  # grace period for active RPC handlers on stop
_MAX_CONNECTIONS = 64
_TERM_GRACE = 10.0  # seconds to wait after escalating to SIGTERM

_LOOP_METHODS = frozenset({"ping", "health", "shutdown"})
_SLOW_METHODS = frozenset({"add", "export", "priorities", "reload"})
_SHUTDOWN_ALLOWED = frozenset({"ping", "health"})


def _check_str_list(name: str, value: Any) -> None:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise EngineError(f"parameter {name!r} must be a list of strings", code="bad_params")


def _check_int(name: str, value: Any) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        raise EngineError(f"parameter {name!r} must be an integer", code="bad_params")


def _check_str(name: str, value: Any) -> None:
    if not isinstance(value, str):
        raise EngineError(f"parameter {name!r} must be a string", code="bad_params")


def _check_bool(name: str, value: Any) -> None:
    if not isinstance(value, bool):
        raise EngineError(f"parameter {name!r} must be a boolean", code="bad_params")


def _check_dict(name: str, value: Any) -> None:
    if not isinstance(value, dict):
        raise EngineError(f"parameter {name!r} must be an object", code="bad_params")


_PARAM_CHECKERS: dict[str, Callable[[str, Any], None]] = {
    "hashes": _check_str_list,
    "down": _check_int,
    "up": _check_int,
    "port": _check_int,
    "tier": _check_int,
    "hash": _check_str,
    "uri": _check_str,
    "dir": _check_str,
    "move": _check_str,
    "target": _check_str,
    "url": _check_str,
    "host": _check_str,
    "paused": _check_bool,
    "sequential": _check_bool,
    "delete_data": _check_bool,
    "enabled": _check_bool,
    "changes": _check_dict,
}


def _validate_param(name: str, value: Any, *, optional: bool = False) -> None:
    """Validate runtime JSON types for RPC parameters (caller errors -> bad_params)."""
    checker = _PARAM_CHECKERS.get(name)
    if checker is None:
        return
    if value is None:
        if optional:
            return
        raise EngineError(f"parameter {name!r} must not be null", code="bad_params")
    checker(name, value)


class Service:
    """RPC method registry around one :class:`EngineBackend`."""

    def __init__(self, config: config_mod.Config, engine: EngineBackend | None = None) -> None:
        self.config = config
        self.engine: EngineBackend = engine if engine is not None else Engine(config)
        self.started_at = time.monotonic()
        self.connections = 0
        self.shutting_down = False
        self._shutdown_requested = False
        self._engine_started = False
        self.shutdown_event = asyncio.Event()
        self._idle_event = asyncio.Event()
        self._idle_event.set()
        self.loop: asyncio.AbstractEventLoop | None = None
        # Live client connections. On 3.12+ Server.wait_closed() blocks until
        # every handler finishes, so shutdown must distinguish idle vs active.
        self.writers: set[asyncio.StreamWriter] = set()
        self.active_writers: set[asyncio.StreamWriter] = set()
        self._fast_pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix="torsh-rpc")
        self._slow_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="torsh-io")

    def close_executors(self) -> None:
        self._fast_pool.shutdown(wait=False, cancel_futures=True)
        self._slow_pool.shutdown(wait=False, cancel_futures=True)

    def _engine_alive(self) -> bool:
        if hasattr(self.engine, "_session"):
            session = getattr(self.engine, "_session", None)
            thread = getattr(self.engine, "_alert_thread", None)
            return session is not None and (thread is None or bool(thread.is_alive()))
        if hasattr(self.engine, "_running"):
            return bool(getattr(self.engine, "_running", False))
        return self._engine_started

    # -- Control RPCs (run directly on the event loop; cannot be starved) --

    def rpc_ping(self) -> dict[str, Any]:
        return {
            "protocol": ipc.PROTOCOL_VERSION,
            "version": __version__,
            "pid": os.getpid(),
            "uptime": int(time.monotonic() - self.started_at),
            "clients": self.connections,
        }

    def rpc_health(self) -> dict[str, Any]:
        return {
            "protocol": ipc.PROTOCOL_VERSION,
            "version": __version__,
            "pid": os.getpid(),
            "uptime": int(time.monotonic() - self.started_at),
            "engine_alive": self._engine_alive(),
            "shutting_down": self.shutting_down,
            "clients": self.connections,
            "state_dir": str(paths.state_dir()),
            "socket_path": str(paths.socket_path()),
        }

    def rpc_shutdown(self) -> bool:
        # Mark shutting down now; the connection handler flushes this "ok"
        # reply via writer.drain() and then sets shutdown_event immediately.
        self.shutting_down = True
        self._shutdown_requested = True
        return True

    # -- Engine RPCs (run on dedicated fast / slow ThreadPoolExecutors) ----

    def rpc_list(self) -> list[dict[str, Any]]:
        return self.engine.torrents()

    def rpc_get(self, hash: str) -> dict[str, Any]:
        return self.engine.get(hash)

    def rpc_add(
        self,
        uri: str,
        dir: str | None = None,
        paused: bool | None = None,
        sequential: bool | None = None,
    ) -> dict[str, Any]:
        return self.engine.add(uri, download_dir=dir, paused=paused, sequential=sequential)

    def rpc_pause(self, hashes: list[str]) -> int:
        return self.engine.pause(hashes)

    def rpc_resume(self, hashes: list[str]) -> int:
        return self.engine.resume(hashes)

    def rpc_recheck(self, hashes: list[str]) -> int:
        return self.engine.recheck(hashes)

    def rpc_reannounce(self, hashes: list[str]) -> int:
        return self.engine.reannounce(hashes)

    def rpc_remove(self, hashes: list[str], delete_data: bool = False) -> int:
        return self.engine.remove(hashes, delete_data=delete_data)

    def rpc_move(self, hash: str, dir: str) -> bool:
        self.engine.move(hash, dir)
        return True

    def rpc_sequential(self, hash: str, enabled: bool) -> bool:
        self.engine.set_sequential(hash, enabled)
        return True

    def rpc_queue(self, hash: str, move: str) -> int:
        return self.engine.set_queue_position(hash, move)

    def rpc_export(self, hash: str, target: str) -> str:
        return self.engine.export(hash, target)

    def rpc_magnet(self, hash: str) -> str:
        return self.engine.magnet(hash)

    def rpc_files(self, hash: str) -> list[dict[str, Any]]:
        return self.engine.files(hash)

    def rpc_priorities(self, hash: str, changes: dict[str, Any]) -> list[int]:
        return self.engine.set_file_priorities(hash, changes)

    def rpc_peers(self, hash: str) -> list[dict[str, Any]]:
        return self.engine.peers(hash)

    def rpc_trackers(self, hash: str) -> list[dict[str, Any]]:
        return self.engine.trackers(hash)

    def rpc_add_tracker(self, hash: str, url: str, tier: int = 0) -> list[dict[str, Any]]:
        return self.engine.add_tracker(hash, url, tier=tier)

    def rpc_remove_tracker(self, hash: str, url: str) -> list[dict[str, Any]]:
        return self.engine.remove_tracker(hash, url)

    def rpc_torrent_limits(self, hash: str, down: int | None = None, up: int | None = None) -> dict[str, int]:
        if down is not None or up is not None:
            self.engine.set_torrent_limits(hash, down, up)
        return self.engine.get_torrent_limits(hash)

    def rpc_global_limits(self, down: int | None = None, up: int | None = None) -> dict[str, int]:
        if down is not None or up is not None:
            self.engine.set_global_limits(down, up)
            new_down = self.engine.config.limits.download
            new_up = self.engine.config.limits.upload
            if down is not None:
                self.config.limits.download = new_down
            if up is not None:
                self.config.limits.upload = new_up

            def _apply(cfg: config_mod.Config) -> None:
                if down is not None:
                    cfg.limits.download = new_down
                if up is not None:
                    cfg.limits.upload = new_up

            try:
                config_mod.update_config(_apply)
            except ValueError as exc:
                raise EngineError(str(exc), code="invalid") from exc
        limits = self.engine.config.limits
        return {"down": limits.download, "up": limits.upload}

    def rpc_session(self) -> dict[str, Any]:
        return self.engine.session_info()

    def rpc_snapshot(self) -> dict[str, Any]:
        """Torrent list + session stats in one round-trip (the TUI's tick)."""
        return {"torrents": self.engine.torrents(), "session": self.engine.session_info()}

    def rpc_connect(self, hash: str, host: str, port: int) -> bool:
        """Introduce a peer by hand (debug/testing aid, e.g. LAN seedboxes)."""
        self.engine.connect_peer(hash, host, port)
        return True

    def rpc_reload(self) -> bool:
        broken = config_mod.parse_error()
        if broken is not None:
            raise EngineError(f"config is not valid TOML: {broken}", code="invalid")
        fresh = config_mod.load()
        self.config = fresh
        self.engine.apply_config(fresh)
        return True

    def dispatch(self, method: str, params: dict[str, Any]) -> Any:
        handler = getattr(self, f"rpc_{method}", None)
        if handler is None or not callable(handler):
            raise EngineError(f"unknown method {method!r}", code="unknown_method")
        sig = inspect.signature(handler)
        try:
            bound = sig.bind(**params)
        except TypeError as exc:
            # Bind first so a *caller's* mistake is reported as bad_params —
            # a TypeError raised inside the handler is our bug, not theirs,
            # and must keep its "internal" code and traceback.
            raise EngineError(str(exc), code="bad_params") from exc
        for name, value in bound.arguments.items():
            _validate_param(name, value, optional=sig.parameters[name].default is None)
        return handler(*bound.args, **bound.kwargs)


# ---------------------------------------------------------------------------
# Connection handling
# ---------------------------------------------------------------------------


async def _read_auth_line(reader: asyncio.StreamReader) -> bytes:
    """Read one newline-terminated auth line bounded by ``_MAX_AUTH_LINE``."""
    deadline = time.monotonic() + _AUTH_TIMEOUT
    buf = bytearray()
    while len(buf) < _MAX_AUTH_LINE:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("auth timeout")
        chunk = await asyncio.wait_for(reader.read(1), timeout=remaining)
        if not chunk:
            return bytes(buf)
        buf.extend(chunk)
        if chunk == b"\n":
            return bytes(buf)
    raise ValueError("auth line too long")


async def _send_auth_error(writer: asyncio.StreamWriter) -> None:
    payload = (
        json.dumps(
            {
                "ok": False,
                "error": {"code": "unauthorized", "message": "invalid auth token"},
            }
        )
        + "\n"
    ).encode("utf-8")
    with contextlib.suppress(OSError, TimeoutError, asyncio.TimeoutError):
        writer.write(payload)
        await asyncio.wait_for(writer.drain(), timeout=_AUTH_TIMEOUT)


async def _authenticate_tcp(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    token: str,
) -> bool:
    try:
        line = await _read_auth_line(reader)
    except (TimeoutError, asyncio.TimeoutError, OSError):
        return False
    except ValueError:
        LOG.warning("rejected a connection with an oversized auth line")
        await _send_auth_error(writer)
        return False
    if not line:
        return False
    try:
        auth = ipc.decode_message(line)
    except (ValueError, json.JSONDecodeError, UnicodeDecodeError):
        LOG.warning("rejected a connection with a malformed auth message")
        await _send_auth_error(writer)
        return False
    presented = auth.get("auth")
    # compare_digest, not ==: token comparison must not leak matching prefix length.
    if not isinstance(presented, str) or not secrets.compare_digest(presented, token):
        LOG.warning("rejected a connection with a bad auth token")
        await _send_auth_error(writer)
        return False
    reply = (json.dumps({"ok": True, "protocol": ipc.PROTOCOL_VERSION}) + "\n").encode("utf-8")
    try:
        writer.write(reply)
        await asyncio.wait_for(writer.drain(), timeout=_AUTH_TIMEOUT)
    except (OSError, TimeoutError, asyncio.TimeoutError):
        return False
    return True


async def _handle_connection(
    service: Service,
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    *,
    token: str | None,
) -> None:
    if service.connections >= _MAX_CONNECTIONS:
        LOG.warning("rejecting connection: limit of %d reached", _MAX_CONNECTIONS)
        writer.close()
        with contextlib.suppress(OSError):
            await writer.wait_closed()
        return

    service.connections += 1
    service._idle_event.clear()
    service.writers.add(writer)
    try:
        if token is not None and not await _authenticate_tcp(reader, writer, token):
            return
        await _serve_connection(service, reader, writer)
    except (OSError, TimeoutError, asyncio.TimeoutError):
        pass
    finally:
        service.connections -= 1
        service.active_writers.discard(writer)
        service.writers.discard(writer)
        if service.connections == 0:
            service._idle_event.set()
        writer.close()
        with contextlib.suppress(OSError):
            await writer.wait_closed()


async def _serve_connection(
    service: Service,
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
) -> None:
    while not service.shutdown_event.is_set():
        try:
            line = await reader.readline()
        except (ValueError, ConnectionResetError, asyncio.LimitOverrunError):
            break  # oversized or torn message: drop the connection
        if not line:
            break
        service.active_writers.add(writer)
        try:
            payload = await _process_line(service, line)
            writer.write(payload)
            await asyncio.wait_for(writer.drain(), timeout=_WRITE_TIMEOUT)
        finally:
            if service._shutdown_requested:
                service.shutdown_event.set()
            service.active_writers.discard(writer)


def _encode_response(request_id: Any, response: dict[str, Any]) -> bytes:
    try:
        return (json.dumps(response, allow_nan=False) + "\n").encode("utf-8")
    except (TypeError, ValueError) as exc:
        LOG.exception("failed to serialize RPC response")
        safe_id = request_id if isinstance(request_id, (int, str, type(None))) else None
        fallback = {
            "id": safe_id,
            "ok": False,
            "error": {"code": "internal", "message": f"response serialization failed: {exc}"},
        }
        return (json.dumps(fallback, allow_nan=False) + "\n").encode("utf-8")


async def _dispatch_method(service: Service, method: str, params: dict[str, Any]) -> Any:
    if service.shutting_down and method not in _SHUTDOWN_ALLOWED:
        raise EngineError("daemon is shutting down", code="shutting_down")
    if method in _LOOP_METHODS:
        return service.dispatch(method, params)
    pool = service._slow_pool if method in _SLOW_METHODS else service._fast_pool
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(pool, service.dispatch, method, params)


async def _process_line(service: Service, line: bytes) -> bytes:
    request_id: Any = None
    try:
        message = ipc.decode_message(line)
        request_id = message.get("id")
        raw_method = message.get("method", "")
        if not isinstance(raw_method, str):
            raise EngineError("method must be a string", code="invalid")
        raw_params = message.get("params")
        if raw_params is None:
            params: dict[str, Any] = {}
        elif isinstance(raw_params, dict):
            params = raw_params
        else:
            raise EngineError("params must be an object", code="invalid")
        result = await _dispatch_method(service, raw_method, params)
        response: dict[str, Any] = {"id": request_id, "ok": True, "result": result}
    except EngineError as exc:
        error: dict[str, Any] = {"code": exc.code, "message": str(exc)}
        if exc.data:
            error["data"] = exc.data
        response = {"id": request_id, "ok": False, "error": error}
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as exc:
        response = {"id": request_id, "ok": False, "error": {"code": "bad_request", "message": str(exc)}}
    except Exception as exc:
        LOG.exception("internal error")
        response = {"id": request_id, "ok": False, "error": {"code": "internal", "message": str(exc)}}
    return _encode_response(request_id, response)


# ---------------------------------------------------------------------------
# Exclusive daemon lockfile
# ---------------------------------------------------------------------------


def _try_lock_fd(fd: int) -> bool:
    """Attempt a non-blocking exclusive lock on *fd*. Return True if acquired."""
    if fcntl is not None:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                return False
            raise
        return True
    if sys.platform == "win32":  # pragma: no cover - Windows
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True
    return True  # pragma: no cover


def _unlock_fd(fd: int) -> None:
    if fcntl is not None:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
    elif sys.platform == "win32":  # pragma: no cover - Windows
        with contextlib.suppress(OSError):
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)


def _acquire_daemon_lock() -> int:
    """Acquire the exclusive daemon lockfile and record our PID."""
    lock_path = paths.lock_file()
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, atomic.PRIVATE)
    try:
        if not _try_lock_fd(fd):
            raise SystemExit("torsh daemon is already running")
        payload = (json.dumps({"pid": os.getpid(), "started_at": time.time()}) + "\n").encode("utf-8")
        os.lseek(fd, 0, os.SEEK_SET)
        os.ftruncate(fd, 0)
        os.write(fd, payload)
        with contextlib.suppress(OSError):
            os.fsync(fd)
    except BaseException:
        with contextlib.suppress(OSError):
            os.close(fd)
        raise
    return fd


def _release_daemon_lock(fd: int) -> None:
    _unlock_fd(fd)
    with contextlib.suppress(OSError):
        os.close(fd)


def _read_lock_pid(path: Path) -> int | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    pid = data.get("pid")
    if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0 and pid != os.getpid():
        return pid
    return None


def _probe_daemon_lock() -> tuple[bool, int | None]:
    """Return ``(held, pid)`` by probing ``daemon.lock`` without blocking.

    ``pid`` is populated only when the lock is actively held by another live
    process (never our own PID and never from an unlocked stale file).
    """
    lock_path = paths.lock_file()
    try:
        fd = os.open(lock_path, os.O_RDWR)
    except OSError:
        return False, None
    try:
        if _try_lock_fd(fd):
            _unlock_fd(fd)
            return False, None
        return True, _read_lock_pid(lock_path)
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)


def _daemon_lock_held() -> bool:
    held, _ = _probe_daemon_lock()
    return held


# ---------------------------------------------------------------------------
# Server lifecycle
# ---------------------------------------------------------------------------


async def _start_rpc_server(service: Service) -> asyncio.AbstractServer:
    if ipc.use_tcp():  # pragma: no cover - windows path
        token = secrets.token_hex(16)
        server = await asyncio.start_server(
            lambda r, w: _handle_connection(service, r, w, token=token),
            "127.0.0.1",
            0,
            limit=ipc.MAX_MESSAGE,
            start_serving=False,
        )
        try:
            port = server.sockets[0].getsockname()[1]
            ipc.write_tcp_endpoint(port, token=token)
            await server.start_serving()
        except BaseException:
            server.close()
            raise
        return server

    sock_path = paths.socket_path()
    await asyncio.to_thread(_remove_stale_socket, sock_path)
    old_umask = os.umask(0o077)
    try:
        server = await asyncio.start_unix_server(
            lambda r, w: _handle_connection(service, r, w, token=None),
            path=str(sock_path),
            limit=ipc.MAX_MESSAGE,
        )
    finally:
        os.umask(old_umask)
    os.chmod(sock_path, 0o600)
    return server


async def _close_rpc_server(server: asyncio.AbstractServer, service: Service) -> None:
    server.close()
    # Close idle writers immediately; leave active RPC handlers running so
    # their replies can flush cleanly before the engine shuts down.
    for writer in list(service.writers - service.active_writers):
        writer.close()

    with contextlib.suppress(TimeoutError, asyncio.TimeoutError):
        await asyncio.wait_for(service._idle_event.wait(), timeout=_SHUTDOWN_DRAIN_TIMEOUT)

    if service.writers:
        LOG.warning("aborting %d stuck client connection(s)", len(service.writers))
        for writer in list(service.writers):
            transport = writer.transport
            if transport is not None:
                transport.abort()
            else:
                writer.close()

    with contextlib.suppress(TimeoutError, asyncio.TimeoutError):
        await asyncio.wait_for(server.wait_closed(), timeout=_SHUTDOWN_DRAIN_TIMEOUT)


async def _reload_from_sighup(service: Service) -> None:
    try:
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(service._slow_pool, service.rpc_reload)
        LOG.info("reloaded config on SIGHUP")
    except Exception:
        LOG.exception("SIGHUP config reload failed")


def _install_signal_handlers(
    loop: asyncio.AbstractEventLoop,
    service: Service,
    reload_tasks: set[asyncio.Task[None]],
) -> Callable[[], None]:
    installed: list[int] = []

    def _uninstall() -> None:
        for sig in installed:
            with contextlib.suppress(NotImplementedError, RuntimeError):
                loop.remove_signal_handler(sig)
        installed.clear()

    def _on_shutdown_signal() -> None:
        _uninstall()
        service.shutting_down = True
        service.shutdown_event.set()

    def _on_sighup() -> None:
        if service.shutting_down:
            return
        task = loop.create_task(_reload_from_sighup(service))
        reload_tasks.add(task)
        task.add_done_callback(reload_tasks.discard)

    # Signal handlers only exist on the main thread (tests run the loop
    # elsewhere) — RuntimeError there, NotImplementedError on Windows.
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError, RuntimeError):
            loop.add_signal_handler(sig, _on_shutdown_signal)
            installed.append(sig)
    if hasattr(signal, "SIGHUP"):
        with contextlib.suppress(NotImplementedError, RuntimeError):
            loop.add_signal_handler(signal.SIGHUP, _on_sighup)
            installed.append(signal.SIGHUP)

    return _uninstall


async def _cancel_tasks(tasks: set[asyncio.Task[None]]) -> None:
    if not tasks:
        return
    pending = list(tasks)
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)


async def serve(config: config_mod.Config, *, engine: EngineBackend | None = None) -> None:
    paths.ensure_dirs()
    lock_fd = _acquire_daemon_lock()
    try:
        await _serve_locked(config, engine=engine)
    finally:
        _release_daemon_lock(lock_fd)


async def _serve_locked(config: config_mod.Config, *, engine: EngineBackend | None = None) -> None:
    # Secondary probe for peers listening on a custom TORSH_SOCKET with a
    # different state dir; off-loaded so we never block the event loop.
    if await asyncio.to_thread(ipc.daemon_running):
        raise SystemExit("torsh daemon is already running")

    service = Service(config, engine=engine)
    loop = asyncio.get_running_loop()
    service.loop = loop

    server: asyncio.AbstractServer | None = None
    engine_starting = False
    reload_tasks: set[asyncio.Task[None]] = set()
    cleanup_signals: Callable[[], None] | None = None

    try:
        LOG.info("starting engine (torsh %s)", __version__)
        engine_starting = True
        await asyncio.to_thread(service.engine.start)
        service._engine_started = True

        server = await _start_rpc_server(service)
        # Atomic, so a supervisor reading it never sees a truncated number.
        atomic.write_text(paths.pid_file(), f"{os.getpid()}\n")
        cleanup_signals = _install_signal_handlers(loop, service, reload_tasks)

        LOG.info("daemon ready (pid %d)", os.getpid())
        await service.shutdown_event.wait()
    finally:
        LOG.info("shutting down")
        service.shutting_down = True
        if cleanup_signals is not None:
            cleanup_signals()
        await _cancel_tasks(reload_tasks)
        if server is not None:
            await _close_rpc_server(server, service)
        if engine_starting:
            await asyncio.to_thread(service.engine.stop)
            service._engine_started = False
        service.close_executors()
        if server is not None:
            # Only the daemon that bound the endpoint may sweep it.
            _cleanup_files()
        LOG.info("bye")


def _remove_stale_socket(sock_path: Path) -> None:
    try:
        st = os.lstat(sock_path)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode):
        if not sock_path.exists():
            sock_path.unlink(missing_ok=True)
            return
        raise OSError(f"refusing to remove symlink at socket path: {sock_path}")
    if not stat.S_ISSOCK(st.st_mode):
        raise OSError(f"refusing to remove non-socket path: {sock_path}")

    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    probe.settimeout(1.0)
    try:
        probe.connect(str(sock_path))
    except OSError as exc:
        if exc.errno in (errno.ECONNREFUSED, errno.ENOENT):
            sock_path.unlink(missing_ok=True)
            return
        raise
    else:
        raise SystemExit("torsh daemon is already running")
    finally:
        probe.close()


def _cleanup_files() -> None:
    paths.pid_file().unlink(missing_ok=True)
    if not ipc.use_tcp():
        paths.socket_path().unlink(missing_ok=True)
    else:  # pragma: no cover - windows path
        ipc.endpoint_file().unlink(missing_ok=True)


def daemon_lock_held() -> bool:
    """Return whether another daemon process currently holds ``daemon.lock``."""
    return _daemon_lock_held()


def run_daemon(config: config_mod.Config) -> None:
    """Blocking entry point for ``torsh daemon run``."""
    log.setup(paths.daemon_log_file())
    with contextlib.suppress(KeyboardInterrupt):  # pragma: no cover
        asyncio.run(serve(config))


def running_pid() -> int | None:
    """The live daemon's pid, straight out of its own ``ping`` reply.

    Deliberately not the pid file: that can be stale after a crash, and a
    signal aimed at a recycled pid would land on an unrelated process.  If
    the daemon can still answer, its answer is the only trustworthy source.
    """
    client = ipc.Client(call_timeout=3.0, connect_timeout=1.0)
    try:
        return int(client.call("ping")["pid"])
    except (ipc.DaemonUnavailable, ipc.RpcError, OSError, KeyError, TypeError, ValueError):
        return None
    finally:
        client.close()


def stop_daemon(timeout: float = 20.0) -> bool:
    """Ask the daemon to exit and wait until it is fully gone.

    "Gone" means the RPC endpoint no longer answers, ``daemon.lock`` is
    released, *and* its files are cleaned up, so a ``stop && start`` sequence
    never races the old process.  A daemon that ignores the request (or whose
    RPC loop is wedged) is escalated to SIGTERM.
    """
    client = ipc.Client(call_timeout=min(5.0, max(1.0, timeout)))
    try:
        client.connect(timeout=min(2.0, max(0.5, timeout)))
        client.call("shutdown")
    except (ipc.DaemonUnavailable, ipc.RpcError, OSError):
        pass  # Always fall through to _settled() + SIGTERM escalation
    finally:
        client.close()

    if _settled(timeout):
        return True

    # Still alive after a clean request: escalate to SIGTERM. Prefer the live
    # RPC pid; if RPC is wedged, fall back to daemon.lock ONLY when the lock is
    # actively held by another process.
    pid = running_pid()
    if pid is None:
        locked, lock_pid = _probe_daemon_lock()
        if not locked:
            return _settled(0.0)
        pid = lock_pid
    if pid is None:
        return False
    LOG.warning("daemon %d ignored `shutdown` — escalating to SIGTERM", pid)
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError as exc:  # already gone, or not ours to signal
        LOG.warning("could not signal daemon %d: %s", pid, exc)
        return _settled(0.0)
    return _settled(_TERM_GRACE)


def _settled(timeout: float) -> bool:
    """Wait for the daemon to be gone *and* tidy; sweep after it if it isn't.

    Never unlinks files or reports settled while ``daemon.lock`` is still
    actively held by a live (possibly wedged) process.
    """
    deadline = time.monotonic() + timeout
    while True:
        if not _daemon_lock_held() and not ipc.daemon_running() and _files_gone():
            return True
        if time.monotonic() >= deadline:
            break
        time.sleep(0.2)
    if not _daemon_lock_held() and not ipc.daemon_running():
        _cleanup_files()
        return True
    return False


def _files_gone() -> bool:
    """Every runtime file the daemon owns is off disk.

    The pid file is the load-bearing half: Python 3.13's asyncio unlinks the
    unix socket the moment ``Server.close()`` runs, but the daemon only sweeps
    the pid file *after* saving engine state — so a vanished socket no longer
    means a finished daemon.
    """
    return not paths.pid_file().exists() and _endpoint_gone()


def _endpoint_gone() -> bool:
    if ipc.use_tcp():  # pragma: no cover - windows path
        return not ipc.endpoint_file().exists()
    return not paths.socket_path().exists()
