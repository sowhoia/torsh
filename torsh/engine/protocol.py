"""Engine protocol, constants, and shared validation helpers."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any, Protocol, runtime_checkable

from ..config import Config

# File priority vocabulary (libtorrent values).
PRIORITY_NAMES: dict[str, int] = {"skip": 0, "low": 1, "normal": 4, "high": 7}
PRIORITY_LABELS: dict[int, str] = {0: "skip", 1: "low", 4: "normal", 7: "high"}

# Where a torrent can be moved inside the queue (`torsh queue`).
QUEUE_MOVES: tuple[str, ...] = ("up", "down", "top", "bottom")

# libtorrent rate limits are signed 32-bit integers (INT32_MAX).
MAX_RATE: int = 2**31 - 1


class EngineError(Exception):
    """A user-facing engine failure with a machine-readable code.

    ``data`` carries structured context (e.g. the colliding infohash for
    ``duplicate``) so frontends never have to parse the message text.
    """

    def __init__(self, message: str, *, code: str = "engine", data: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.data = data or {}


def norm_priority(value: int | str) -> int:
    """Validate and normalize a file priority to libtorrent's integer scale."""
    if isinstance(value, bool):
        raise EngineError(f"priority must be one of 0/1/4/7, got {value!r}", code="invalid")
    if isinstance(value, str):
        try:
            return PRIORITY_NAMES[value.lower()]
        except KeyError:
            raise EngineError(f"unknown priority {value!r} (skip/low/normal/high)", code="invalid") from None
    if isinstance(value, int) and value in PRIORITY_LABELS:
        return int(value)
    raise EngineError(f"priority must be one of 0/1/4/7, got {value!r}", code="invalid")


@runtime_checkable
class EngineBackend(Protocol):
    """Structural contract satisfied by the libtorrent engine and test fakes."""

    config: Config

    def start(self) -> None: ...

    def stop(self) -> None: ...

    def apply_config(self, config: Config) -> None: ...

    def add(
        self,
        uri: str,
        *,
        download_dir: str | None = None,
        paused: bool | None = None,
        sequential: bool | None = None,
    ) -> dict[str, Any]: ...

    def pause(self, hashes: Iterable[str]) -> int: ...

    def resume(self, hashes: Iterable[str]) -> int: ...

    def recheck(self, hashes: Iterable[str]) -> int: ...

    def reannounce(self, hashes: Iterable[str]) -> int: ...

    def remove(self, hashes: Iterable[str], *, delete_data: bool = False) -> int: ...

    def move(self, info_hash: str, new_dir: str) -> None: ...

    def set_queue_position(self, info_hash: str, move: str) -> int: ...

    def export(self, info_hash: str, target: str) -> str: ...

    def magnet(self, info_hash: str) -> str: ...

    def set_sequential(self, info_hash: str, enabled: bool) -> None: ...

    def set_torrent_limits(self, info_hash: str, down: int | None, up: int | None) -> None: ...

    def get_torrent_limits(self, info_hash: str) -> dict[str, int]: ...

    def set_global_limits(self, down: int | None, up: int | None) -> None: ...

    def set_file_priorities(self, info_hash: str, priorities: Mapping[Any, Any]) -> list[int]: ...

    def add_tracker(self, info_hash: str, url: str, tier: int = 0) -> list[dict[str, Any]]: ...

    def remove_tracker(self, info_hash: str, url: str) -> list[dict[str, Any]]: ...

    def torrents(self) -> list[dict[str, Any]]: ...

    def get(self, info_hash: str) -> dict[str, Any]: ...

    def files(self, info_hash: str) -> list[dict[str, Any]]: ...

    def peers(self, info_hash: str) -> list[dict[str, Any]]: ...

    def trackers(self, info_hash: str) -> list[dict[str, Any]]: ...

    def session_info(self) -> dict[str, Any]: ...

    def listen_port(self) -> int: ...

    def connect_peer(self, info_hash: str, host: str, port: int) -> None: ...
