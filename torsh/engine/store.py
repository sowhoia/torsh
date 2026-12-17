"""Durable persistence for torrent integer IDs and fast-resume blobs.

Fast-resume writes are offloaded to a single background worker thread with a
coalescing queue so the libtorrent alert loop never blocks on ``fsync``.  Each
queued write carries a generation token checked both before and after the
atomic rename, eliminating the ABA race between a delayed resume save and a
``remove()`` (or remove-then-readd).
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from pathlib import Path

from .. import atomic, log, paths

LOG = log.get(__name__)

_ResumeCheck = Callable[[str, int], bool]
_PendingItem = tuple[int, bytes, _ResumeCheck]


class PersistenceStore:
    """Owns ``ids.json`` bookkeeping and coalesced async ``.resume`` writes."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        # Always acquired *before* _lock to serialise disk writes of ids.json.
        self._persist_lock = threading.Lock()
        self._ids: dict[str, int] = {}
        self._next_id = 1
        self._ids_loaded = False
        self._ids_dirty = False

        self._queue_cond = threading.Condition()
        self._pending: dict[str, _PendingItem] = {}
        self._stopping = False
        self._worker: threading.Thread | None = None

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def reset(self) -> None:
        """Clear in-memory ID state so start-after-stop begins clean."""
        with self._lock:
            self._ids.clear()
            self._next_id = 1
            self._ids_loaded = False
            self._ids_dirty = False
        with self._queue_cond:
            self._pending.clear()
            self._stopping = False

    def start(self) -> None:
        """Start the single background resume-writer thread."""
        with self._queue_cond:
            if self._worker is not None and self._worker.is_alive():
                return
            self._stopping = False
            self._worker = threading.Thread(target=self._worker_loop, name="torsh-store", daemon=True)
            self._worker.start()

    def is_alive(self) -> bool:
        """Return whether the background resume-writer thread is currently alive."""
        with self._queue_cond:
            return self._worker is not None and self._worker.is_alive()

    def drain_and_stop(self, timeout: float = 5.0) -> None:
        """Flush every queued resume write and join the worker thread."""
        with self._queue_cond:
            self._stopping = True
            self._queue_cond.notify_all()
            worker = self._worker
        if worker is not None:
            worker.join(timeout=timeout)
            if worker.is_alive():
                LOG.warning("store worker did not drain within %.1fs", timeout)
        with self._queue_cond:
            self._worker = None

    # ------------------------------------------------------------------
    # ID map persistence
    # ------------------------------------------------------------------

    def load_ids(self) -> None:
        """Load ``ids.json``; a corrupt file resets numbering without failing startup."""
        with self._lock:
            self._ids, self._next_id, self._ids_dirty = {}, 1, False
        file = paths.ids_file()
        try:
            raw = file.read_text(encoding="utf-8")
        except OSError:
            with self._lock:
                self._ids_loaded = True
            return
        try:
            data = json.loads(raw)
            parsed = {str(k): int(v) for k, v in data["map"].items()}
            next_id = max(int(data.get("next", 1)), max(parsed.values(), default=0) + 1)
        except (ValueError, TypeError, AttributeError, KeyError) as exc:
            LOG.warning("id map %s is damaged (%s) — renumbering from 1", file.name, exc)
            parsed, next_id = {}, 1
        with self._lock:
            self._ids = parsed
            self._next_id = next_id
            self._ids_loaded = True

    def get_id(self, info_hash: str) -> int:
        with self._lock:
            return self._ids.get(info_hash, 0)

    def assign_id(self, info_hash: str, *, persist: bool = True) -> int:
        """Return the torrent's integer ID, allocating a new one if needed."""
        with self._lock:
            existing = self._ids.get(info_hash)
            if existing is not None:
                return existing
            assigned = self._next_id
            self._ids[info_hash] = assigned
            self._next_id += 1
            self._ids_dirty = True
        if persist:
            self.save_ids()
        return assigned

    def remove_id(self, info_hash: str) -> None:
        with self._lock:
            if self._ids.pop(info_hash, None) is not None:
                self._ids_dirty = True

    def prune_ids(self, live_hashes: set[str]) -> bool:
        """Drop stale IDs for removed ``.resume`` files and persist once if changed."""
        with self._lock:
            stale = [h for h in self._ids if h not in live_hashes]
            for h in stale:
                self._ids.pop(h, None)
            if stale:
                self._ids_dirty = True
            should_save = self._ids_dirty
        if should_save:
            self.save_ids()
        return bool(stale)

    def save_ids(self) -> None:
        """Atomically persist ``ids.json`` if it was previously loaded."""
        with self._persist_lock:
            with self._lock:
                if not self._ids_loaded:
                    return
                payload = json.dumps({"next": self._next_id, "map": self._ids})
                self._ids_dirty = False
            try:
                atomic.write_text(paths.ids_file(), payload)
            except OSError as exc:
                LOG.warning("couldn't persist ids: %s", exc)

    # ------------------------------------------------------------------
    # Fast-resume persistence
    # ------------------------------------------------------------------

    @staticmethod
    def resume_file(info_hash: str) -> Path:
        return paths.resume_dir() / f"{info_hash}.resume"

    def delete_resume(self, info_hash: str) -> None:
        """Drop any queued write and unlink the on-disk ``.resume`` blob."""
        with self._queue_cond:
            self._pending.pop(info_hash, None)
        self.resume_file(info_hash).unlink(missing_ok=True)

    def schedule_resume(
        self,
        info_hash: str,
        gen: int,
        payload_bytes: bytes,
        is_current_fn: _ResumeCheck,
    ) -> None:
        """Queue/coalesce an atomic ``.resume`` write on the background worker."""
        with self._queue_cond:
            worker_active = self._worker is not None and self._worker.is_alive() and not self._stopping
            if worker_active:
                existing = self._pending.get(info_hash)
                if existing is not None and existing[0] > gen:
                    return
                self._pending[info_hash] = (gen, payload_bytes, is_current_fn)
                self._queue_cond.notify()
                return
        # Fallback when called without an active worker (e.g. during teardown).
        self._write_one(info_hash, gen, payload_bytes, is_current_fn)

    def _worker_loop(self) -> None:
        while True:
            item = self._pop_next()
            if item is None:
                return
            info_hash, gen, payload, is_current_fn = item
            self._write_one(info_hash, gen, payload, is_current_fn)

    def _pop_next(self) -> tuple[str, int, bytes, _ResumeCheck] | None:
        with self._queue_cond:
            while not self._pending and not self._stopping:
                self._queue_cond.wait()
            if not self._pending:
                return None
            info_hash = next(iter(self._pending))
            gen, payload, is_current_fn = self._pending.pop(info_hash)
            return info_hash, gen, payload, is_current_fn

    def _write_one(
        self,
        info_hash: str,
        gen: int,
        payload: bytes,
        is_current_fn: _ResumeCheck,
    ) -> None:
        if not is_current_fn(info_hash, gen):
            return
        target = self.resume_file(info_hash)
        try:
            atomic.write_bytes(target, payload)
        except OSError as exc:
            LOG.warning("couldn't write resume file %s: %s", target.name, exc)
            return
        # Single-writer invariant: if our generation became stale while we were
        # writing, no newer generation could have written yet, so sweeping the
        # file we just placed is always safe.
        if not is_current_fn(info_hash, gen):
            target.unlink(missing_ok=True)
