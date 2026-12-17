"""Pure in-memory :class:`EngineBackend` implementation for fast unit tests."""

from __future__ import annotations

import hashlib
import os
import time
import urllib.parse
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .. import atomic
from ..config import Config
from .protocol import MAX_RATE, PRIORITY_LABELS, QUEUE_MOVES, EngineError, norm_priority


def _clamp_rate(rate: int) -> int:
    return min(MAX_RATE, max(0, int(rate)))


def _parse_fake_uri(uri: str) -> tuple[str, str, bool, list[str]]:
    """Derive ``(info_hash, name, has_metadata, trackers)`` from *uri*."""
    cleaned = uri.strip()
    if not cleaned:
        raise EngineError("empty torrent URI", code="invalid")
    lower = cleaned.lower()
    if lower.startswith("magnet:"):
        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(cleaned).query)
        xts = qs.get("xt", [])
        info_hash = ""
        for xt in xts:
            low_xt = xt.lower()
            if low_xt.startswith("urn:btih:"):
                info_hash = low_xt.removeprefix("urn:btih:")
                break
            if low_xt.startswith("urn:btmh:1220"):
                info_hash = low_xt.removeprefix("urn:btmh:1220")[:40]
                break
        if not info_hash:
            info_hash = hashlib.sha1(cleaned.encode(), usedforsecurity=False).hexdigest()
        name = (qs.get("dn") or [info_hash[:12]])[0]
        return info_hash, name, False, list(qs.get("tr", []))
    if len(cleaned) in (40, 64) and all(c in "0123456789abcdef" for c in lower):
        info_hash = lower[:40]
        return info_hash, info_hash[:12], False, []
    digest = hashlib.sha1(cleaned.encode(), usedforsecurity=False).hexdigest()
    name = Path(cleaned).name or digest[:12]
    return digest, name, True, []


@dataclass
class _FakeTorrent:
    id: int
    hash: str
    name: str
    save_path: str
    paused: bool = False
    sequential: bool = False
    has_metadata: bool = True
    progress: float = 0.0
    size: int = 1024 * 1024
    down_limit: int = 0
    up_limit: int = 0
    queue: int = 0
    added: int = field(default_factory=lambda: int(time.time()))
    error: str = ""
    trackers: list[dict[str, Any]] = field(default_factory=list)
    files: list[dict[str, Any]] = field(default_factory=list)
    peers: list[dict[str, Any]] = field(default_factory=list)
    pieces_map: list[float] = field(default_factory=list)


class FakeEngine:
    """In-memory implementation of :class:`EngineBackend` (no libtorrent)."""

    def __init__(self, config: Config | None = None, *, listen_port: int = 51413) -> None:
        self.config = config or Config()
        self._running = False
        self._port = listen_port
        self._started_at = 0.0
        self._next_id = 1
        self._rev = 0
        self._torrents: dict[str, _FakeTorrent] = {}

    def start(self) -> None:
        if self._running:
            raise EngineError("engine is already running", code="running")
        self._running = True
        self._started_at = time.monotonic()

    def stop(self) -> None:
        if not self._running:
            return
        self._running = False
        self._torrents.clear()
        self._next_id = 1
        self._started_at = 0.0
        self._rev = 0

    def apply_config(self, config: Config) -> None:
        self._require_running()
        self.config = config
        self._rev += 1

    def add(
        self,
        uri: str,
        *,
        download_dir: str | None = None,
        paused: bool | None = None,
        sequential: bool | None = None,
    ) -> dict[str, Any]:
        self._require_running()
        save_dir = Path(download_dir).expanduser() if download_dir else self.config.downloads.resolved_dir()
        if not save_dir.is_absolute():
            raise EngineError(f"download dir must be absolute: {save_dir}", code="invalid")

        info_hash, name, has_meta, tr_urls = _parse_fake_uri(uri)
        if info_hash in self._torrents:
            existing = self._torrents[info_hash]
            raise EngineError(f"already added: {existing.name}", code="duplicate", data={"hash": info_hash})

        start_paused = self.config.downloads.start_paused if paused is None else bool(paused)
        seq = self.config.downloads.sequential if sequential is None else bool(sequential)
        queue_pos = sum(1 for t in self._torrents.values() if t.queue >= 0)
        files = (
            [
                {
                    "index": 0,
                    "path": name,
                    "size": 1024 * 1024,
                    "done": 0,
                    "progress": 0.0,
                    "priority": 4,
                    "priority_label": "normal",
                }
            ]
            if has_meta
            else []
        )
        trackers = [
            {"url": url, "tier": 0, "working": True, "message": "", "fails": 0, "seeds": 0, "leeches": 0}
            for url in tr_urls
        ]
        item = _FakeTorrent(
            id=self._next_id,
            hash=info_hash,
            name=name,
            save_path=str(save_dir),
            paused=start_paused,
            sequential=seq,
            has_metadata=has_meta,
            queue=queue_pos,
            trackers=trackers,
            files=files,
            pieces_map=[0.0, 0.0, 0.0, 0.0] if has_meta else [],
        )
        self._next_id += 1
        self._torrents[info_hash] = item
        self._rev += 1
        return self._view(item)

    def pause(self, hashes: Iterable[str]) -> int:
        count = 0
        for item in self._resolve(hashes):
            item.paused = True
            count += 1
        self._rev += 1
        return count

    def resume(self, hashes: Iterable[str]) -> int:
        count = 0
        for item in self._resolve(hashes):
            item.error = ""
            item.paused = False
            count += 1
        self._rev += 1
        return count

    def recheck(self, hashes: Iterable[str]) -> int:
        return len(self._resolve(hashes))

    def reannounce(self, hashes: Iterable[str]) -> int:
        return len(self._resolve(hashes))

    def remove(self, hashes: Iterable[str], *, delete_data: bool = False) -> int:
        self._require_running()
        items = self._resolve(hashes)
        for item in items:
            self._torrents.pop(item.hash, None)
        self._reindex_queue()
        self._rev += 1
        return len(items)

    def move(self, info_hash: str, new_dir: str) -> None:
        item = self._get_item(info_hash)
        target = Path(new_dir).expanduser()
        if not target.is_absolute():
            raise EngineError(f"path must be absolute: {new_dir}", code="invalid")
        item.save_path = str(target)
        self._rev += 1

    def set_queue_position(self, info_hash: str, move: str) -> int:
        item = self._get_item(info_hash)
        if move not in QUEUE_MOVES:
            raise EngineError(f"unknown queue move {move!r} ({'/'.join(QUEUE_MOVES)})", code="invalid")
        if item.queue < 0:
            raise EngineError(f"{item.name} is not in the download queue — it has finished", code="invalid")
        ordered = sorted((t for t in self._torrents.values() if t.queue >= 0), key=lambda t: t.queue)
        idx = ordered.index(item)
        ordered.pop(idx)
        targets = {
            "up": max(0, idx - 1),
            "down": min(len(ordered), idx + 1),
            "top": 0,
            "bottom": len(ordered),
        }
        ordered.insert(targets[move], item)
        for pos, entry in enumerate(ordered):
            entry.queue = pos
        self._rev += 1
        return item.queue

    def export(self, info_hash: str, target: str) -> str:
        item = self._get_item(info_hash)
        if not item.has_metadata:
            raise EngineError("metadata not downloaded yet", code="pending")
        path = Path(target).expanduser()
        if not path.is_absolute():
            raise EngineError(f"path must be absolute: {target}", code="invalid")
        if target.endswith(("/", os.sep)) or path.is_dir() or not path.suffix:
            path = path / f"{item.name}.torrent"
        atomic.write_bytes(path, f"fake-torrent:{item.hash}".encode(), mode=atomic.SHARED)
        return str(path)

    def magnet(self, info_hash: str) -> str:
        item = self._get_item(info_hash)
        qs = urllib.parse.urlencode([("dn", item.name), *(("tr", t["url"]) for t in item.trackers)])
        return f"magnet:?xt=urn:btih:{item.hash}&{qs}" if qs else f"magnet:?xt=urn:btih:{item.hash}"

    def set_sequential(self, info_hash: str, enabled: bool) -> None:
        item = self._get_item(info_hash)
        item.sequential = bool(enabled)
        self._rev += 1

    def set_torrent_limits(self, info_hash: str, down: int | None, up: int | None) -> None:
        item = self._get_item(info_hash)
        if down is not None:
            item.down_limit = _clamp_rate(down) if down > 0 else 0
        if up is not None:
            item.up_limit = _clamp_rate(up) if up > 0 else 0

    def get_torrent_limits(self, info_hash: str) -> dict[str, int]:
        item = self._get_item(info_hash)
        return {"down": item.down_limit, "up": item.up_limit}

    def set_global_limits(self, down: int | None, up: int | None) -> None:
        self._require_running()
        if down is not None:
            self.config.limits.download = _clamp_rate(down)
        if up is not None:
            self.config.limits.upload = _clamp_rate(up)

    def set_file_priorities(self, info_hash: str, priorities: Mapping[Any, Any]) -> list[int]:
        item = self._get_item(info_hash)
        if not item.has_metadata:
            raise EngineError("metadata not downloaded yet", code="pending")
        updated = [int(f["priority"]) for f in item.files]
        for raw_index, raw_priority in priorities.items():
            if isinstance(raw_index, bool):
                raise EngineError(f"invalid file index: {raw_index!r}", code="invalid")
            try:
                idx = int(raw_index)
            except (TypeError, ValueError) as exc:
                raise EngineError(f"invalid file index: {raw_index!r}", code="invalid") from exc
            if not 0 <= idx < len(updated):
                raise EngineError(f"no file #{idx}", code="invalid")
            updated[idx] = norm_priority(raw_priority)
        for idx, prio in enumerate(updated):
            item.files[idx]["priority"] = prio
            item.files[idx]["priority_label"] = PRIORITY_LABELS.get(prio, str(prio))
        self._rev += 1
        return updated

    def add_tracker(self, info_hash: str, url: str, tier: int = 0) -> list[dict[str, Any]]:
        item = self._get_item(info_hash)
        cleaned = url.strip()
        if not cleaned or not cleaned.lower().startswith(("http://", "https://", "udp://")):
            raise EngineError(f"invalid tracker URL: {url!r}", code="invalid")
        if any(t["url"] == cleaned for t in item.trackers):
            raise EngineError(f"tracker already exists: {cleaned}", code="duplicate")
        item.trackers.append(
            {
                "url": cleaned,
                "tier": int(tier),
                "working": True,
                "message": "",
                "fails": 0,
                "seeds": 0,
                "leeches": 0,
            }
        )
        return self.trackers(info_hash)

    def remove_tracker(self, info_hash: str, url: str) -> list[dict[str, Any]]:
        item = self._get_item(info_hash)
        cleaned = url.strip()
        remaining = [t for t in item.trackers if t["url"] != cleaned]
        if len(remaining) == len(item.trackers):
            raise EngineError(f"tracker not found: {cleaned}", code="not_found")
        item.trackers = remaining
        return self.trackers(info_hash)

    def torrents(self) -> list[dict[str, Any]]:
        return [self._view(item) for item in self._torrents.values()]

    def get(self, info_hash: str) -> dict[str, Any]:
        item = self._get_item(info_hash)
        view = self._view(item)
        view.update(
            {
                "pieces_have": sum(1 for p in item.pieces_map if p >= 1.0),
                "pieces_map": list(item.pieces_map),
                "info_hash_v1": item.hash,
                "info_hash_v2": "",
                "next_announce": 0,
                "current_tracker": item.trackers[0]["url"] if item.trackers else "",
                "total_size": item.size,
                "active_for": 0,
                "piece_count": len(item.pieces_map),
                "piece_size": 16384,
                "file_count": len(item.files),
                "comment": "",
                "creator": "torsh-fake",
                "private": False,
            }
        )
        return view

    def files(self, info_hash: str) -> list[dict[str, Any]]:
        return [dict(f) for f in self._get_item(info_hash).files]

    def peers(self, info_hash: str) -> list[dict[str, Any]]:
        return [dict(p) for p in self._get_item(info_hash).peers]

    def trackers(self, info_hash: str) -> list[dict[str, Any]]:
        return [dict(t) for t in self._get_item(info_hash).trackers]

    def session_info(self) -> dict[str, Any]:
        items = list(self._torrents.values())
        return {
            "torrents": len(items),
            "active": sum(1 for i in items if not i.paused),
            "paused": sum(1 for i in items if i.paused),
            "down_rate": 0,
            "up_rate": 0,
            "downloaded": 0,
            "uploaded": 0,
            "dht_nodes": 0,
            "listen_port": self.listen_port(),
            "limits": {"down": self.config.limits.download, "up": self.config.limits.upload},
            "uptime": int(time.monotonic() - self._started_at) if self._started_at else 0,
            "engine": "fake",
            "rev": self._rev,
            "portmap_ok": None,
            "listen_error": "",
        }

    def listen_port(self) -> int:
        return self._port if self._running else 0

    def connect_peer(self, info_hash: str, host: str, port: int) -> None:
        if not isinstance(host, str) or not host.strip():
            raise EngineError("peer host must be a non-empty string", code="invalid")
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            raise EngineError(f"peer port must be an integer in 1..65535, got {port!r}", code="invalid")
        item = self._get_item(info_hash)
        addr = f"[{host.strip()}]:{port}" if ":" in host else f"{host.strip()}:{port}"
        item.peers.append(
            {
                "address": addr,
                "client": "fake",
                "down_rate": 0,
                "up_rate": 0,
                "progress": 0.0,
                "connection": "TCP",
            }
        )

    def _require_running(self) -> None:
        if not self._running:
            raise EngineError("engine is not running", code="stopped")

    def _get_item(self, info_hash: str) -> _FakeTorrent:
        self._require_running()
        item = self._torrents.get(info_hash.strip().lower())
        if item is None:
            raise EngineError(f"no torrent with hash {info_hash[:12]}…", code="not_found")
        return item

    def _resolve(self, hashes: Iterable[str]) -> list[_FakeTorrent]:
        return [self._get_item(h) for h in hashes]

    def _reindex_queue(self) -> None:
        queued = sorted((t for t in self._torrents.values() if t.queue >= 0), key=lambda t: t.queue)
        for pos, entry in enumerate(queued):
            entry.queue = pos

    @staticmethod
    def _view(item: _FakeTorrent) -> dict[str, Any]:
        if item.error:
            status = "error"
        elif item.paused:
            status = "paused"
        elif not item.has_metadata:
            status = "metadata"
        elif item.progress >= 1.0:
            status = "seeding"
        else:
            status = "downloading"
        done = int(item.size * item.progress)
        return {
            "id": item.id,
            "hash": item.hash,
            "name": item.name,
            "status": status,
            "progress": item.progress,
            "size": item.size,
            "done": done,
            "downloaded": done,
            "uploaded": 0,
            "down_rate": 0,
            "up_rate": 0,
            "eta": 0 if item.progress >= 1.0 else -1,
            "ratio": 0.0,
            "peers": len(item.peers),
            "seeds": 0,
            "added": item.added,
            "save_path": item.save_path,
            "sequential": item.sequential,
            "has_metadata": item.has_metadata,
            "queue": item.queue,
            "error": item.error,
        }
