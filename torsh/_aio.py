"""The asyncio JSON-RPC client (TUI side of :mod:`torsh.ipc`).

Lives in its own module so the synchronous CLI never pays the asyncio
import on startup — ``torsh.ipc`` re-exports :class:`AsyncClient` lazily.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from typing import Any

from . import ipc, paths


async def _close_writer(writer: asyncio.StreamWriter) -> None:
    writer.close()
    with contextlib.suppress(OSError):
        await writer.wait_closed()


def _abort_writer(writer: asyncio.StreamWriter) -> None:
    with contextlib.suppress(OSError):
        writer.close()


class AsyncClient:
    """asyncio JSON-RPC client; calls are serialised over one connection."""

    def __init__(
        self,
        *,
        connect_timeout: float = ipc._CONNECT_TIMEOUT,
        call_timeout: float = ipc._CALL_TIMEOUT,
    ) -> None:
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._lock = asyncio.Lock()
        self._next_id = 0
        self._connect_timeout = connect_timeout
        self._call_timeout = call_timeout

    async def connect(self, timeout: float | None = None) -> None:
        await self.close()
        effective_timeout = self._connect_timeout if timeout is None else timeout
        if ipc.use_tcp():  # pragma: no cover - windows path
            reader, writer = await self._connect_tcp(effective_timeout)
        else:
            reader, writer = await self._connect_unix(effective_timeout)
        self._reader, self._writer = reader, writer

    async def _connect_unix(self, timeout: float) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        try:
            return await asyncio.wait_for(
                asyncio.open_unix_connection(str(paths.socket_path()), limit=ipc.MAX_MESSAGE),
                timeout=timeout,
            )
        except (OSError, TimeoutError, asyncio.TimeoutError) as exc:
            raise ipc.DaemonUnavailable(f"daemon not reachable: {exc}") from exc

    async def _connect_tcp(self, timeout: float) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        deadline = time.monotonic() + timeout
        try:
            port, token = ipc.read_tcp_endpoint()
        except (OSError, ValueError, KeyError) as exc:
            raise ipc.DaemonUnavailable("daemon endpoint not found") from exc
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection("127.0.0.1", port, limit=ipc.MAX_MESSAGE),
                timeout=max(0.01, deadline - time.monotonic()),
            )
        except (OSError, TimeoutError, asyncio.TimeoutError) as exc:
            raise ipc.DaemonUnavailable(f"daemon not reachable: {exc}") from exc
        await self._authenticate_tcp(reader, writer, token, deadline)
        return reader, writer

    async def _authenticate_tcp(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        token: str,
        deadline: float,
    ) -> None:
        try:
            writer.write((json.dumps({"auth": token}) + "\n").encode())
            await asyncio.wait_for(writer.drain(), timeout=max(0.01, deadline - time.monotonic()))
            ack_line = await asyncio.wait_for(
                reader.readline(),
                timeout=max(0.01, deadline - time.monotonic()),
            )
        except (OSError, TimeoutError, asyncio.TimeoutError, asyncio.LimitOverrunError, ValueError) as exc:
            await _close_writer(writer)
            raise ipc.DaemonUnavailable(f"daemon auth failed: {exc}") from exc
        except BaseException:
            _abort_writer(writer)
            raise
        if not ack_line or not ack_line.endswith(b"\n"):
            await _close_writer(writer)
            raise ipc.DaemonUnavailable("daemon closed connection during auth")
        try:
            ack = ipc.decode_message(ack_line)
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as exc:
            await _close_writer(writer)
            raise ipc.DaemonUnavailable(f"invalid daemon auth response: {exc}") from exc
        if not ack.get("ok"):
            await _close_writer(writer)
            ipc._raise_on_error(ack)

    async def close(self) -> None:
        writer = self._writer
        try:
            if writer is not None:
                writer.close()
                with contextlib.suppress(OSError):
                    await writer.wait_closed()
        finally:
            self._reader = None
            self._writer = None

    def _drop_connection(self) -> None:
        """Synchronously drop transport state (safe inside CancelledError cleanup)."""
        writer = self._writer
        self._reader = None
        self._writer = None
        if writer is not None:
            _abort_writer(writer)

    @property
    def connected(self) -> bool:
        return self._writer is not None

    async def call(self, method: str, **params: Any) -> Any:
        return await self._call(method, params, self._call_timeout)

    async def call_with_timeout(self, method: str, timeout: float, **params: Any) -> Any:
        return await self._call(method, params, timeout)

    async def _call(self, method: str, params: dict[str, Any], timeout: float) -> Any:
        async with self._lock:
            if self._writer is None:
                await self.connect()
            try:
                return await self._roundtrip(method, params, timeout)
            except (TimeoutError, asyncio.TimeoutError) as exc:
                await self.close()
                raise ipc.RpcError("timeout", f"timed out waiting for '{method}' reply") from exc
            except ipc._SendFailed as exc:
                await self.close()
                if method == "shutdown":
                    raise ipc.DaemonUnavailable(f"daemon connection failed: {exc}") from exc
                await self.connect()
                return await self._final_attempt(method, params, timeout)
            except (ConnectionResetError, OSError) as exc:
                # The request may have EXECUTED and only the reply was lost —
                # only read-only methods are safe to replay.
                await self.close()
                if method not in ipc._RETRYABLE_AFTER_SEND:
                    raise ipc.RpcError(
                        "connection_lost",
                        f"connection lost waiting for the '{method}' reply",
                    ) from exc
                await self.connect()
                return await self._final_attempt(method, params, timeout)

    async def _final_attempt(self, method: str, params: dict[str, Any], timeout: float) -> Any:
        try:
            return await self._roundtrip(method, params, timeout)
        except (TimeoutError, asyncio.TimeoutError) as exc:
            await self.close()
            raise ipc.RpcError("timeout", f"timed out waiting for '{method}' reply") from exc
        except (ipc._SendFailed, ConnectionResetError, OSError) as exc:
            await self.close()
            raise ipc.DaemonUnavailable(f"daemon connection failed: {exc}") from exc

    async def _roundtrip(self, method: str, params: dict[str, Any], timeout: float) -> Any:
        assert self._reader is not None and self._writer is not None
        self._next_id += 1
        expected_id = self._next_id
        deadline = time.monotonic() + timeout
        await self._write_request(expected_id, method, params, deadline)
        line = await self._read_reply_line(deadline)
        return await self._parse_reply(line, expected_id)

    async def _write_request(
        self,
        request_id: int,
        method: str,
        params: dict[str, Any],
        deadline: float,
    ) -> None:
        assert self._writer is not None
        sent = False
        try:
            self._writer.write(ipc.encode_request(request_id, method, params))
            sent = True
            await asyncio.wait_for(self._writer.drain(), timeout=max(0.01, deadline - time.monotonic()))
        except (TimeoutError, asyncio.TimeoutError):
            self._drop_connection()
            raise
        except OSError as exc:
            self._drop_connection()
            raise ipc._SendFailed(str(exc)) from exc
        except BaseException:
            if sent:
                self._drop_connection()
            raise

    async def _read_reply_line(self, deadline: float) -> bytes:
        assert self._reader is not None
        try:
            line = await asyncio.wait_for(
                self._reader.readline(),
                timeout=max(0.01, deadline - time.monotonic()),
            )
        except (asyncio.LimitOverrunError, ValueError) as exc:
            # Reply line exceeded MAX_MESSAGE — drop connection to avoid desync.
            await self.close()
            raise ipc.RpcError(
                "oversized",
                f"daemon reply exceeded {ipc.MAX_MESSAGE // 1024**2} MiB",
            ) from exc
        except (TimeoutError, asyncio.TimeoutError):
            self._drop_connection()
            raise
        except BaseException:
            # Includes CancelledError: an unread reply in flight would desync
            # the very next call on this connection.
            self._drop_connection()
            raise
        if not line or not line.endswith(b"\n"):
            raise ConnectionResetError("daemon closed the connection")
        return line

    async def _parse_reply(self, line: bytes, expected_id: int) -> Any:
        try:
            response = ipc.decode_message(line)
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
            await self.close()
            raise
        if response.get("id") != expected_id:
            await self.close()
            raise ipc.RpcError("protocol_error", "mismatched response id")
        return ipc._raise_on_error(response)

    async def __aenter__(self) -> AsyncClient:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()
