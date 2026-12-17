"""Native BitTorrent engine package.

Re-exports the public engine API, protocol, standalone creation/inspection
helpers, and the in-memory :class:`FakeEngine`.
"""

from __future__ import annotations

from .create import create_torrent, inspect_torrent
from .fake import FakeEngine
from .fetch import _TORRENT_URL_MAX_BYTES, _looks_like_hash, _safe_filename, build_params, fetch_url
from .libtorrent import Engine
from .protocol import (
    MAX_RATE,
    PRIORITY_LABELS,
    PRIORITY_NAMES,
    QUEUE_MOVES,
    EngineBackend,
    EngineError,
    norm_priority,
)
from .store import PersistenceStore

__all__ = [
    "MAX_RATE",
    "PRIORITY_LABELS",
    "PRIORITY_NAMES",
    "QUEUE_MOVES",
    "_TORRENT_URL_MAX_BYTES",
    "Engine",
    "EngineBackend",
    "EngineError",
    "FakeEngine",
    "PersistenceStore",
    "_looks_like_hash",
    "_safe_filename",
    "build_params",
    "create_torrent",
    "fetch_url",
    "inspect_torrent",
    "norm_priority",
]
