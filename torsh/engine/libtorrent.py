"""Embedded libtorrent 2.0 backend implementing :class:`EngineBackend`."""

from __future__ import annotations

import contextlib
import os
import threading
import time
import warnings
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

import libtorrent as lt

from .. import atomic, log, paths
from ..config import Config
from .fetch import _safe_filename, build_params, fetch_url
from .protocol import MAX_RATE, PRIORITY_LABELS, QUEUE_MOVES, EngineError, norm_priority
from .store import PersistenceStore

LOG = log.get(__name__)

_STOP_SAVE_TIMEOUT = 10.0
_EXPORT_WAIT_TIMEOUT = 3.0
_PIECES_MAP_BUCKETS = 60
# libtorrent status_flags_t bits for name (1<<6) and save_path (1<<7), avoiding
# copying the piece bitfield or expensive counters when caching metadata.
_QUERY_NAME_AND_PATH = 0x40 | 0x80

_DHT_BOOTSTRAP_NODES = (
    "dht.libtorrent.org:25401",
    "router.bittorrent.com:6881",
    "router.utorrent.com:6881",
    "dht.transmissionbt.com:6881",
)

_lt_states = lt.torrent_status.states


def _hash_str(info_hashes: Any) -> str:
    return str(info_hashes.get_best()).lower()


def _all_hashes(info_hashes: Any) -> list[str]:
    """Return every canonical/v1/v2/truncated-v2 identifier for *info_hashes*."""
    found: list[str] = []
    best = _hash_str(info_hashes)
    if best and best != "0" * len(best):
        found.append(best)
    has_v1 = getattr(info_hashes, "has_v1", None)
    if callable(has_v1) and has_v1():
        v1 = str(info_hashes.v1).lower()
        if v1 and v1 not in found:
            found.append(v1)
    has_v2 = getattr(info_hashes, "has_v2", None)
    if callable(has_v2) and has_v2():
        v2 = str(info_hashes.v2).lower()
        for candidate in (v2, v2[:40]):
            if candidate and candidate not in found:
                found.append(candidate)
    return found


def _alert_hash(alert: Any) -> str:
    """Infohash of a save-resume alert (success carries params, failure a handle)."""
    try:
        params = getattr(alert, "params", None)
        if params is not None:
            return _hash_str(params.info_hashes)
        return _hash_str(alert.handle.info_hashes())
    except Exception:  # noqa: BLE001 - shutdown path, stay forgiving
        return ""


def _ratio_of(st: lt.torrent_status) -> float:
    denominator = st.all_time_download or st.total_done
    return (st.all_time_upload / denominator) if denominator else 0.0


def _clamp_rate(rate: int) -> int:
    return min(MAX_RATE, max(0, int(rate)))


def _mkdir(path: Path, *, what: str) -> None:
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise EngineError(f"can't use {what} {path}: {exc.strerror or exc}", code="io") from exc


def _downsample_pieces(pieces: Sequence[bool], buckets: int = _PIECES_MAP_BUCKETS) -> list[float]:
    total = len(pieces)
    if total == 0:
        return []
    if total <= buckets:
        return [1.0 if p else 0.0 for p in pieces]
    result: list[float] = []
    for idx in range(buckets):
        start = (idx * total) // buckets
        end = ((idx + 1) * total) // buckets
        chunk = pieces[start:end]
        have = sum(1 for p in chunk if p)
        result.append(round(have / len(chunk), 3) if chunk else 0.0)
    return result


def _format_peer_address(ip: str, port: int) -> str:
    if ":" in ip and not ip.startswith("["):
        return f"[{ip}]:{port}"
    return f"{ip}:{port}"


def _format_tracker_message(entry: Mapping[str, Any], last_error: Mapping[str, Any]) -> str:
    message = str(entry.get("message", "") or "")
    if message:
        return message
    err_val = int(last_error.get("value") or 0)
    if not err_val:
        return ""
    category = str(last_error.get("category") or "")
    if category in ("", "system", "generic"):
        with contextlib.suppress(ValueError, OverflowError):
            text = os.strerror(err_val)
            if text and not text.lower().startswith("unknown error"):
                return text
    return f"{category}:{err_val}" if category else str(err_val)


def _serialize_torrent_params(params: lt.add_torrent_params) -> bytes:
    """Serialize resume params into a ``.torrent`` file (supports v1, v2, hybrid)."""
    try:
        return bytes(lt.write_torrent_file_buf(params))
    except (TypeError, AttributeError):
        # Some Boost.Python builds lack a vector<char> converter for _buf; fall
        # back to the entry dict + bencode which handles v1/v2/hybrid identically.
        return bytes(lt.bencode(lt.write_torrent_file(params)))  # type: ignore[arg-type]


def _encryption_settings(mode: str) -> dict[str, Any]:
    if mode == "require":
        return {
            "out_enc_policy": int(lt.enc_policy.forced),
            "in_enc_policy": int(lt.enc_policy.forced),
            "allowed_enc_level": int(lt.enc_level.rc4),
            "prefer_rc4": True,
        }
    if mode == "allow":
        return {
            "out_enc_policy": int(lt.enc_policy.enabled),
            "in_enc_policy": int(lt.enc_policy.enabled),
            "allowed_enc_level": int(lt.enc_level.pe_both),
            "prefer_rc4": False,
        }
    return {
        "out_enc_policy": int(lt.enc_policy.enabled),
        "in_enc_policy": int(lt.enc_policy.enabled),
        "allowed_enc_level": int(lt.enc_level.pe_both),
        "prefer_rc4": True,
    }


def _validate_tracker_url(url: str) -> str:
    cleaned = url.strip()
    if not cleaned or not cleaned.lower().startswith(("http://", "https://", "udp://")):
        raise EngineError(f"tracker URL must start with http://, https://, or udp://: {url!r}", code="invalid")
    return cleaned


def _validate_peer_endpoint(host: str, port: int) -> tuple[str, int]:
    if not isinstance(host, str) or not host.strip():
        raise EngineError("peer host must be a non-empty string", code="invalid")
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise EngineError(f"peer port must be an integer in 1..65535, got {port!r}", code="invalid")
    return host.strip(), port


class Engine:
    """Embedded libtorrent session with torsh's persistence and id scheme."""

    def __init__(self, config: Config) -> None:
        self.config = config
        self._session: lt.session | None = None
        self._lifecycle_lock = threading.RLock()
        self._lock = threading.RLock()
        self._store = PersistenceStore()
        self._handles: dict[str, lt.torrent_handle] = {}
        self._status: dict[str, lt.torrent_status] = {}
        self._names: dict[str, str] = {}
        self._save_paths: dict[str, str] = {}
        self._gen: dict[str, int] = {}
        self._next_gen = 1
        self._removed: set[tuple[str, int]] = set()
        self._stopping = False
        self._hash_aliases: dict[str, str] = {}
        self._in_flight_adds: set[str] = set()
        self._pending_resume_adds: set[str] = set()
        self._prio_locks: dict[str, threading.Lock] = {}
        self._export_waiters: dict[str, list[tuple[threading.Event, list[Any]]]] = {}
        self._ratio_handled: set[str] = set()
        self._counters: dict[str, int] = {}
        self._alert_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._started_at = 0.0
        self._add_failures = 0
        self._rev = 0
        self._portmap_ok: bool | None = None
        self._listen_error = ""
        self._dispatch: dict[type, Callable[[Any], None]] = {}

    @staticmethod
    def _fetch_url(url: str) -> bytes:
        return fetch_url(url)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self) -> None:
        with self._lifecycle_lock:
            if self._session is not None:
                raise EngineError("engine is already running", code="running")
            paths.ensure_dirs()
            self._reset_state()
            try:
                params = self._load_session_state()
                self._session = lt.session(params)
                self._store.load_ids()
                self._store.start()
                self._dispatch = self._build_dispatch()
                issued = self._load_resume_files()
                self._started_at = time.monotonic()
                self._stop_event.clear()
                self._alert_thread = threading.Thread(target=self._alert_loop, name="torsh-alerts", daemon=True)
                self._alert_thread.start()
                completed = self._wait_for_registration(issued)
                if completed:
                    with self._lock:
                        live = set(self._handles)
                    self._store.prune_ids(live)
            except BaseException:
                self.stop()
                raise
            LOG.info("engine started: %d torrent(s), listen port %s", len(self._handles), self.listen_port())

    def _build_dispatch(self) -> dict[type, Callable[[Any], None]]:
        return {
            lt.add_torrent_alert: self._on_add_torrent,
            lt.state_update_alert: self._on_state_update,
            lt.session_stats_alert: self._on_session_stats,
            lt.save_resume_data_alert: self._on_save_resume,
            lt.save_resume_data_failed_alert: self._on_save_resume_failed,
            lt.metadata_received_alert: self._on_metadata,
            lt.torrent_finished_alert: self._on_finished,
            lt.storage_moved_alert: self._on_storage_moved,
            lt.storage_moved_failed_alert: self._on_storage_moved_failed,
            lt.listen_failed_alert: self._on_listen_failed,
            lt.portmap_alert: self._on_portmap,
            lt.portmap_error_alert: self._on_portmap_error,
            lt.file_error_alert: self._on_file_error,
            lt.torrent_error_alert: self._on_torrent_error,
            lt.fastresume_rejected_alert: self._on_fastresume_rejected,
            lt.metadata_failed_alert: self._on_metadata_failed,
            lt.alerts_dropped_alert: self._on_alerts_dropped,
        }

    def _reset_state(self, *, preserve_stopping: bool = False) -> None:
        with self._lock:
            self._handles.clear()
            self._status.clear()
            self._names.clear()
            self._save_paths.clear()
            self._gen.clear()
            self._next_gen = 1
            if not preserve_stopping:
                self._removed.clear()
                self._stopping = False
            self._hash_aliases.clear()
            self._in_flight_adds.clear()
            self._pending_resume_adds.clear()
            self._prio_locks.clear()
            self._wake_all_export_waiters()
            self._ratio_handled.clear()
            self._counters.clear()
            self._add_failures = 0
            self._started_at = 0.0
            self._rev = 0
            self._portmap_ok = None
            self._listen_error = ""
        self._store.reset()

    def stop(self) -> None:
        with self._lifecycle_lock:
            with self._lock:
                self._stopping = True
            session = self._session
            if session is None:
                self._store.drain_and_stop(timeout=5.0)
                return
            self._stop_event.set()
            pump_stopped = self._join_alert_thread()
            with self._lock:
                self._wake_all_export_waiters()

            session.pause()
            if pump_stopped:
                self._flush_shutdown_resumes(session)

            self._store.drain_and_stop(timeout=5.0)
            self._save_session_state()
            self._store.save_ids()
            self._session = None
            self._reset_state(preserve_stopping=self._store.is_alive())
            LOG.info("engine stopped")

    def _join_alert_thread(self) -> bool:
        thread = self._alert_thread
        if thread is None:
            return True
        thread.join(timeout=5.0)
        stopped = not thread.is_alive()
        self._alert_thread = None
        return stopped

    def _flush_shutdown_resumes(self, session: lt.session) -> None:
        pending = self._request_shutdown_resumes()
        deadline = time.monotonic() + _STOP_SAVE_TIMEOUT
        while pending and time.monotonic() < deadline:
            session.wait_for_alert(250)
            for alert in session.pop_alerts():
                if isinstance(alert, (lt.save_resume_data_alert, lt.save_resume_data_failed_alert)):
                    pending.discard(_alert_hash(alert))
                self._handle_alert(alert)
        if pending:
            LOG.warning("shutdown resume sweep incomplete for %d torrent(s)", len(pending))

    def _request_shutdown_resumes(self) -> set[str]:
        flags = lt.save_resume_flags_t.save_info_dict | lt.save_resume_flags_t.flush_disk_cache
        pending: set[str] = set()
        with self._lock:
            handles = list(self._handles.items())
        for info_hash, handle in handles:
            try:
                if handle.is_valid():
                    handle.save_resume_data(flags)
                    pending.add(info_hash)
            except Exception:  # noqa: BLE001 - a dying handle must not block shutdown
                continue
        return pending

    def _settings_pack(self) -> dict[str, Any]:
        from .. import __version__

        net, limits = self.config.network, self.config.limits
        port = net.port or 0
        iface = str(getattr(net, "interface", "") or "").strip()
        listen_iface = f"[{iface}]" if ":" in iface and not iface.startswith("[") else iface
        pack: dict[str, Any] = {
            "user_agent": f"torsh/{__version__}",
            "listen_interfaces": f"{listen_iface}:{port}" if iface else f"0.0.0.0:{port},[::]:{port}",
            "alert_mask": (
                lt.alert.category_t.error_notification
                | lt.alert.category_t.status_notification
                | lt.alert.category_t.storage_notification
            ),
            "enable_dht": net.dht,
            "enable_upnp": net.upnp,
            "enable_natpmp": net.natpmp,
            "enable_lsd": net.lsd,
            "enable_outgoing_utp": net.utp,
            "enable_incoming_utp": net.utp,
            **_encryption_settings(net.encryption),
            "connections_limit": net.max_connections,
            "download_rate_limit": _clamp_rate(limits.download),
            "upload_rate_limit": _clamp_rate(limits.upload),
            "active_downloads": limits.active_downloads,
            "active_seeds": limits.active_seeds,
            "active_limit": limits.active_downloads + limits.active_seeds + 4,
            "alert_queue_size": 20_000,
            "dht_bootstrap_nodes": ",".join(_DHT_BOOTSTRAP_NODES),
        }
        if iface:
            pack["outgoing_interfaces"] = iface
        return pack

    def apply_config(self, config: Config) -> None:
        """Apply a freshly loaded config to the live session."""
        with self._lifecycle_lock:
            session = self._require_session()
            with self._lock:
                ratio_changed = config.limits.ratio != self.config.limits.ratio
                self.config = config
                if ratio_changed:
                    self._ratio_handled.clear()
            pack = self._settings_pack()
            pack.pop("listen_interfaces", None)
            pack.pop("outgoing_interfaces", None)
            session.apply_settings(pack)  # type: ignore[arg-type]

    # ------------------------------------------------------------------
    # Adding torrents
    # ------------------------------------------------------------------

    def add(
        self,
        uri: str,
        *,
        download_dir: str | None = None,
        paused: bool | None = None,
        sequential: bool | None = None,
    ) -> dict[str, Any]:
        """Add a magnet link, ``.torrent`` path/URL or raw infohash."""
        self._require_session()
        atp = build_params(uri.strip())
        save_dir = self._prepare_download_dir(download_dir)
        atp.save_path = str(save_dir)
        self._apply_add_flags(atp, paused=paused, sequential=sequential)

        info_hashes = atp.ti.info_hashes() if atp.ti is not None else atp.info_hashes
        candidates = _all_hashes(info_hashes)
        primary = _hash_str(info_hashes)

        with self._lifecycle_lock:
            session = self._require_session()
            self._reserve_add(candidates, primary)
            try:
                handle = self._commit_add(session, atp, candidates, primary)
                canonical = self._register(handle, persist_id=True)
            finally:
                with self._lock:
                    self._in_flight_adds.difference_update(candidates)

        handle.save_resume_data(lt.save_resume_flags_t.save_info_dict)
        view = self._view(handle.status(0))
        LOG.info("added torrent %s (%s)", view["name"], (canonical or primary)[:12])
        return view

    def _prepare_download_dir(self, download_dir: str | None) -> Path:
        save_dir = Path(download_dir).expanduser() if download_dir else self.config.downloads.resolved_dir()
        if not save_dir.is_absolute():
            raise EngineError(f"download dir must be absolute: {save_dir}", code="invalid")
        _mkdir(save_dir, what="download dir")
        return save_dir

    def _apply_add_flags(
        self,
        atp: lt.add_torrent_params,
        *,
        paused: bool | None,
        sequential: bool | None,
    ) -> None:
        seq = self.config.downloads.sequential if sequential is None else bool(sequential)
        start_paused = self.config.downloads.start_paused if paused is None else bool(paused)
        atp.flags |= lt.torrent_flags.duplicate_is_error
        if seq:
            atp.flags |= lt.torrent_flags.sequential_download
        if start_paused:
            atp.flags |= lt.torrent_flags.paused
            atp.flags &= ~lt.torrent_flags.auto_managed
        else:
            atp.flags |= lt.torrent_flags.auto_managed
            atp.flags &= ~lt.torrent_flags.paused

    def _reserve_add(self, candidates: list[str], primary: str) -> None:
        with self._lock:
            for candidate in candidates:
                existing_hash = self._hash_aliases.get(candidate)
                if existing_hash is None and candidate in self._handles:
                    existing_hash = candidate
                if existing_hash is not None:
                    name = self._names.get(existing_hash) or existing_hash[:12]
                    raise EngineError(f"already added: {name}", code="duplicate", data={"hash": existing_hash})
                if candidate in self._in_flight_adds:
                    raise EngineError(
                        f"already added: {primary[:12]}", code="duplicate", data={"hash": primary}
                    )
            self._in_flight_adds.update(candidates)

    def _commit_add(
        self,
        session: lt.session,
        atp: lt.add_torrent_params,
        candidates: list[str],
        primary: str,
    ) -> lt.torrent_handle:
        try:
            return session.add_torrent(atp)
        except RuntimeError as exc:
            with self._lock:
                for candidate in candidates:
                    found = self._hash_aliases.get(candidate)
                    if found is not None or candidate in self._handles:
                        dup_hash = found or candidate
                        raise EngineError(
                            f"already added: {dup_hash[:12]}", code="duplicate", data={"hash": dup_hash}
                        ) from exc
            raise EngineError(f"libtorrent rejected the torrent: {exc}", code="invalid") from exc

    # ------------------------------------------------------------------
    # Torrent operations
    # ------------------------------------------------------------------

    def pause(self, hashes: Iterable[str]) -> int:
        count = 0
        for canonical, handle in self._resolve_pairs(hashes):
            handle.unset_flags(lt.torrent_flags.auto_managed)
            handle.pause()
            self._refresh_status(canonical, handle)
            count += 1
        return count

    def resume(self, hashes: Iterable[str]) -> int:
        count = 0
        for canonical, handle in self._resolve_pairs(hashes):
            handle.clear_error()
            handle.set_flags(lt.torrent_flags.auto_managed)
            handle.resume()
            self._refresh_status(canonical, handle)
            count += 1
        return count

    def recheck(self, hashes: Iterable[str]) -> int:
        count = 0
        for canonical, handle in self._resolve_pairs(hashes):
            handle.force_recheck()
            self._refresh_status(canonical, handle)
            count += 1
        return count

    def reannounce(self, hashes: Iterable[str]) -> int:
        count = 0
        for _, handle in self._resolve_pairs(hashes):
            handle.force_reannounce()
            handle.force_dht_announce()
            count += 1
        return count

    def remove(self, hashes: Iterable[str], *, delete_data: bool = False) -> int:
        with self._lifecycle_lock:
            session = self._require_session()
            pairs = self._resolve_pairs(hashes)
            count = 0
            try:
                for canonical, handle in pairs:
                    flags = lt.session.delete_files if delete_data else 0
                    try:
                        session.remove_torrent(handle, flags)
                    except RuntimeError as exc:
                        LOG.debug("remove_torrent on stale handle %s: %s", canonical[:12], exc)
                    self._unregister(canonical)
                    self._store.remove_id(canonical)
                    self._store.delete_resume(canonical)
                    count += 1
            finally:
                if count > 0:
                    self._store.save_ids()
            return count

    def move(self, info_hash: str, new_dir: str) -> None:
        canonical, handle = self._resolve_pair(info_hash)
        target = Path(new_dir).expanduser()
        if not target.is_absolute():
            raise EngineError(f"path must be absolute: {new_dir}", code="invalid")
        _mkdir(target, what="target dir")
        handle.move_storage(str(target), lt.move_flags_t.dont_replace)
        self._refresh_status(canonical, handle)

    def set_queue_position(self, info_hash: str, move: str) -> int:
        canonical, handle = self._resolve_pair(info_hash)
        action = {
            "up": handle.queue_position_up,
            "down": handle.queue_position_down,
            "top": handle.queue_position_top,
            "bottom": handle.queue_position_bottom,
        }.get(move)
        if action is None:
            raise EngineError(f"unknown queue move {move!r} ({'/'.join(QUEUE_MOVES)})", code="invalid")
        status = handle.status(0)
        if status.queue_position < 0:
            name = self._name_for(canonical, status)
            raise EngineError(
                f"{name} is not in the download queue — it has finished",
                code="invalid",
            )
        action()
        self._refresh_status(canonical, handle)
        return int(handle.status(0).queue_position)

    def export(self, info_hash: str, target: str) -> str:
        """Write a torrent's metadata back out as a ``.torrent`` file."""
        canonical, handle = self._resolve_pair(info_hash)
        status = handle.status(0)
        ti = handle.torrent_file()
        if ti is None or not status.has_metadata:
            raise EngineError("metadata not downloaded yet", code="pending")

        path = self._resolve_export_path(target, self._name_for(canonical, status, fallback=canonical))
        data = self._build_export_bytes(canonical, handle, ti)
        try:
            atomic.write_bytes(path, data, mode=atomic.SHARED)
        except OSError as exc:
            raise EngineError(f"can't write {path}: {exc.strerror or exc}", code="io") from exc
        LOG.info("exported %s → %s", canonical[:12], path)
        return str(path)

    @staticmethod
    def _resolve_export_path(target: str, fallback_name: str) -> Path:
        path = Path(target).expanduser()
        if not path.is_absolute():
            raise EngineError(f"path must be absolute: {target}", code="invalid")
        is_dir_target = target.endswith(("/", os.sep)) or path.is_dir() or not path.suffix
        if is_dir_target:
            _mkdir(path, what="export dir")
            return path / f"{_safe_filename(fallback_name)}.torrent"
        _mkdir(path.parent, what="export dir")
        return path

    def _build_export_bytes(
        self,
        canonical: str,
        handle: lt.torrent_handle,
        ti: lt.torrent_info,
    ) -> bytes:
        params = self._await_resume_params(canonical, handle)
        if params is not None:
            try:
                return _serialize_torrent_params(params)
            except Exception as exc:  # noqa: BLE001 - fall back to torrent_info
                LOG.debug("resume-based export failed for %s: %s", canonical[:12], exc)
        return bytes(lt.bencode(lt.create_torrent(ti).generate()))

    def _await_resume_params(
        self,
        canonical: str,
        handle: lt.torrent_handle,
    ) -> lt.add_torrent_params | None:
        event = threading.Event()
        box: list[Any] = []
        waiter = (event, box)
        with self._lock:
            self._export_waiters.setdefault(canonical, []).append(waiter)
        try:
            handle.save_resume_data(lt.save_resume_flags_t.save_info_dict)
            event.wait(timeout=_EXPORT_WAIT_TIMEOUT)
            return box[0] if box else None
        finally:
            with self._lock:
                waiters = self._export_waiters.get(canonical)
                if waiters and waiter in waiters:
                    waiters.remove(waiter)
                    if not waiters:
                        self._export_waiters.pop(canonical, None)

    def magnet(self, info_hash: str) -> str:
        _, handle = self._resolve_pair(info_hash)
        return str(lt.make_magnet_uri(handle))

    def set_sequential(self, info_hash: str, enabled: bool) -> None:
        canonical, handle = self._resolve_pair(info_hash)
        if enabled:
            handle.set_flags(lt.torrent_flags.sequential_download)
        else:
            handle.unset_flags(lt.torrent_flags.sequential_download)
        self._refresh_status(canonical, handle)

    def set_torrent_limits(self, info_hash: str, down: int | None, up: int | None) -> None:
        _, handle = self._resolve_pair(info_hash)
        if down is not None:
            handle.set_download_limit(_clamp_rate(down) if down > 0 else -1)
        if up is not None:
            handle.set_upload_limit(_clamp_rate(up) if up > 0 else -1)

    def get_torrent_limits(self, info_hash: str) -> dict[str, int]:
        _, handle = self._resolve_pair(info_hash)
        return {
            "down": max(0, handle.download_limit()),
            "up": max(0, handle.upload_limit()),
        }

    def set_global_limits(self, down: int | None, up: int | None) -> None:
        with self._lifecycle_lock:
            session = self._require_session()
            pack: dict[str, Any] = {}
            with self._lock:
                if down is not None:
                    clamped_down = _clamp_rate(down)
                    pack["download_rate_limit"] = clamped_down
                    self.config.limits.download = clamped_down
                if up is not None:
                    clamped_up = _clamp_rate(up)
                    pack["upload_rate_limit"] = clamped_up
                    self.config.limits.upload = clamped_up
            if pack:
                session.apply_settings(pack)  # type: ignore[arg-type]

    def set_file_priorities(self, info_hash: str, priorities: Mapping[Any, Any]) -> list[int]:
        canonical, handle = self._resolve_pair(info_hash)
        if not handle.status(0).has_metadata:
            raise EngineError("metadata not downloaded yet", code="pending")
        prio_lock = self._prio_lock_for(canonical)
        with prio_lock:
            current = list(handle.get_file_priorities())
            for raw_index, raw_priority in priorities.items():
                index = self._parse_file_index(raw_index, len(current))
                current[index] = norm_priority(raw_priority)
            handle.prioritize_files(current)
            if not self._await_priorities(handle, current):
                handle.prioritize_files(current)
                if not self._await_priorities(handle, current):
                    LOG.warning("file priorities not confirmed for %s", canonical[:12])
        handle.save_resume_data(lt.save_resume_flags_t.save_info_dict)
        self._refresh_status(canonical, handle)
        return current

    def _prio_lock_for(self, canonical: str) -> threading.Lock:
        with self._lock:
            lock = self._prio_locks.get(canonical)
            if lock is None:
                lock = threading.Lock()
                self._prio_locks[canonical] = lock
            return lock

    @staticmethod
    def _parse_file_index(raw_index: Any, file_count: int) -> int:
        if isinstance(raw_index, bool):
            raise EngineError(f"invalid file index: {raw_index!r}", code="invalid")
        try:
            index = int(raw_index)
        except (TypeError, ValueError) as exc:
            raise EngineError(f"invalid file index: {raw_index!r}", code="invalid") from exc
        if not 0 <= index < file_count:
            raise EngineError(f"no file #{index}", code="invalid")
        return index

    @staticmethod
    def _await_priorities(handle: lt.torrent_handle, wanted: list[int], timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if list(handle.get_file_priorities()) == wanted:
                    return True
            except Exception:  # noqa: BLE001 - handle may be mid-removal
                return False
            time.sleep(0.05)
        return False

    def add_tracker(self, info_hash: str, url: str, tier: int = 0) -> list[dict[str, Any]]:
        canonical, handle = self._resolve_pair(info_hash)
        cleaned = _validate_tracker_url(url)
        if isinstance(tier, bool) or not isinstance(tier, int) or tier < 0:
            raise EngineError(f"tracker tier must be a non-negative integer, got {tier!r}", code="invalid")
        if any(entry.get("url") == cleaned for entry in handle.trackers()):
            raise EngineError(f"tracker already exists: {cleaned}", code="duplicate")
        handle.add_tracker({"url": cleaned, "tier": tier})
        handle.save_resume_data(lt.save_resume_flags_t.save_info_dict)
        return self.trackers(canonical)

    def remove_tracker(self, info_hash: str, url: str) -> list[dict[str, Any]]:
        canonical, handle = self._resolve_pair(info_hash)
        cleaned = url.strip()
        existing = list(handle.trackers())
        remaining = [entry for entry in existing if entry.get("url") != cleaned]
        if len(remaining) == len(existing):
            raise EngineError(f"tracker not found: {cleaned}", code="not_found")
        handle.replace_trackers(remaining)  # type: ignore[arg-type]
        handle.save_resume_data(lt.save_resume_flags_t.save_info_dict)
        return self.trackers(canonical)

    # ------------------------------------------------------------------
    # Introspection
    # ------------------------------------------------------------------

    def _refresh_status(self, info_hash: str, handle: lt.torrent_handle) -> None:
        try:
            status = handle.status(0)
        except Exception:  # noqa: BLE001 - handle may be mid-removal
            return
        with self._lock:
            if info_hash in self._status:
                self._status[info_hash] = status
                self._rev += 1

    def torrents(self) -> list[dict[str, Any]]:
        with self._lock:
            statuses = list(self._status.values())
        return [self._view(st) for st in statuses]

    def get(self, info_hash: str) -> dict[str, Any]:
        canonical, handle = self._resolve_pair(info_hash)
        status = handle.status(lt.torrent_handle.query_pieces)
        with self._lock:
            if canonical in self._status:
                self._status[canonical] = status
        view = self._view(status)
        ih = status.info_hashes
        view.update(
            {
                "pieces_have": status.num_pieces,
                "pieces_map": _downsample_pieces(status.pieces) if status.has_metadata else [],
                "info_hash_v1": str(ih.v1) if ih.has_v1() else "",
                "info_hash_v2": str(ih.v2) if ih.has_v2() else "",
                "next_announce": _seconds_or_none(status.next_announce),
                "current_tracker": status.current_tracker,
                "total_size": status.total,
                "active_for": _duration_seconds(status.active_duration),
            }
        )
        ti = handle.torrent_file()
        if ti is not None:
            view.update(
                {
                    "piece_count": ti.num_pieces(),
                    "piece_size": ti.piece_length(),
                    "file_count": ti.files().num_files(),
                    "comment": ti.comment(),
                    "creator": ti.creator(),
                    "private": bool(ti.priv()),
                }
            )
        return view

    def files(self, info_hash: str) -> list[dict[str, Any]]:
        _, handle = self._resolve_pair(info_hash)
        ti = handle.torrent_file()
        if ti is None:
            return []
        storage = ti.files()
        progress = handle.file_progress(lt.torrent_handle.piece_granularity)
        prios = handle.get_file_priorities()
        result: list[dict[str, Any]] = []
        for index in range(storage.num_files()):
            size = storage.file_size(index)
            done = progress[index] if index < len(progress) else 0
            priority = prios[index] if index < len(prios) else 4
            result.append(
                {
                    "index": index,
                    "path": storage.file_path(index),
                    "size": size,
                    "done": done,
                    "progress": (done / size) if size else 1.0,
                    "priority": priority,
                    "priority_label": PRIORITY_LABELS.get(priority, str(priority)),
                }
            )
        return result

    def peers(self, info_hash: str) -> list[dict[str, Any]]:
        _, handle = self._resolve_pair(info_hash)
        utp_flag = getattr(lt.peer_info, "utp_socket", 0)
        result: list[dict[str, Any]] = []
        for peer in handle.get_peer_info():
            raw_client = peer.client
            client = (
                raw_client.decode("utf-8", errors="replace") if isinstance(raw_client, bytes) else raw_client
            )
            result.append(
                {
                    "address": _format_peer_address(peer.ip[0], peer.ip[1]),
                    "client": client or "—",
                    "down_rate": peer.down_speed,
                    "up_rate": peer.up_speed,
                    "progress": peer.progress,
                    "connection": "uTP" if (utp_flag and peer.flags & utp_flag) else "TCP",
                }
            )
        return result

    def trackers(self, info_hash: str) -> list[dict[str, Any]]:
        _, handle = self._resolve_pair(info_hash)
        result: list[dict[str, Any]] = []
        for entry in handle.trackers():
            last_error: Any = entry.get("last_error") or {}
            failed = bool(last_error.get("value"))
            result.append(
                {
                    "url": entry.get("url", ""),
                    "tier": entry.get("tier", 0),
                    "working": not failed and bool(entry.get("verified")),
                    "message": _format_tracker_message(entry, last_error),
                    "fails": entry.get("fails", 0),
                    "seeds": max(0, entry.get("scrape_complete", 0) or 0),
                    "leeches": max(0, entry.get("scrape_incomplete", 0) or 0),
                }
            )
        return result

    def session_info(self) -> dict[str, Any]:
        with self._lock:
            statuses = list(self._status.values())
            counters = dict(self._counters)
            down_limit = self.config.limits.download
            up_limit = self.config.limits.upload
            started_at = self._started_at
            rev = self._rev
            portmap_ok = self._portmap_ok
            listen_error = self._listen_error
        active = sum(
            1
            for st in statuses
            if not st.paused and st.state not in (_lt_states.checking_files, _lt_states.checking_resume_data)
        )
        return {
            "torrents": len(statuses),
            "active": active,
            "paused": sum(1 for st in statuses if st.paused),
            "down_rate": sum(st.download_payload_rate for st in statuses),
            "up_rate": sum(st.upload_payload_rate for st in statuses),
            "downloaded": sum(st.all_time_download for st in statuses),
            "uploaded": sum(st.all_time_upload for st in statuses),
            "dht_nodes": counters.get("dht.dht_nodes", 0),
            "listen_port": self.listen_port(),
            "limits": {"down": down_limit, "up": up_limit},
            "uptime": int(time.monotonic() - started_at) if started_at else 0,
            "engine": f"libtorrent {lt.version}",
            "rev": rev,
            "portmap_ok": portmap_ok,
            "listen_error": listen_error,
        }

    def listen_port(self) -> int:
        session = self._session
        if session is None:
            return 0
        try:
            return int(session.listen_port())
        except Exception:  # noqa: BLE001
            return 0

    def connect_peer(self, info_hash: str, host: str, port: int) -> None:
        """Manually introduce a peer (useful when DHT/trackers are off)."""
        clean_host, clean_port = _validate_peer_endpoint(host, port)
        _, handle = self._resolve_pair(info_hash)
        try:
            handle.connect_peer((clean_host, clean_port))
        except (RuntimeError, TypeError, ValueError, OSError) as exc:
            raise EngineError(f"can't connect peer {clean_host}:{clean_port}: {exc}", code="invalid") from exc

    # ------------------------------------------------------------------
    # View building
    # ------------------------------------------------------------------

    def _view(self, st: lt.torrent_status) -> dict[str, Any]:
        info_hash = _hash_str(st.info_hashes)
        torrent_id = self._store.get_id(info_hash)
        with self._lock:
            cached_name = self._names.get(info_hash, "")
            cached_save_path = self._save_paths.get(info_hash, "")
        rate = st.download_payload_rate
        remaining = max(0, st.total_wanted - st.total_wanted_done)
        if st.is_finished:
            eta = 0
        elif rate > 0:
            eta = int(remaining / rate)
        else:
            eta = -1
        return {
            "id": torrent_id,
            "hash": info_hash,
            "name": st.name or cached_name or info_hash[:12],
            "status": self._derive_status(st),
            "progress": max(0.0, min(1.0, st.progress)),
            "size": st.total_wanted,
            "done": st.total_wanted_done,
            "downloaded": st.all_time_download,
            "uploaded": st.all_time_upload,
            "down_rate": st.download_payload_rate,
            "up_rate": st.upload_payload_rate,
            "eta": eta,
            "ratio": round(_ratio_of(st), 3),
            "peers": st.num_peers,
            "seeds": st.num_seeds,
            "added": st.added_time,
            "save_path": st.save_path or cached_save_path,
            "sequential": bool(st.flags & lt.torrent_flags.sequential_download),
            "has_metadata": st.has_metadata,
            "queue": st.queue_position,
            "error": st.errc.message() if st.errc.value() else "",
        }

    def _name_for(self, canonical: str, status: lt.torrent_status, *, fallback: str | None = None) -> str:
        if status.name:
            return str(status.name)
        with self._lock:
            cached = self._names.get(canonical, "")
        return cached or (canonical[:12] if fallback is None else fallback)

    @staticmethod
    def _derive_status(st: lt.torrent_status) -> str:
        if st.errc.value():
            return "error"
        if st.moving_storage:
            return "moving"
        if st.state in (_lt_states.checking_files, _lt_states.checking_resume_data):
            return "checking"
        if st.paused:
            return "queued" if st.auto_managed else "paused"
        if not st.has_metadata or st.state == _lt_states.downloading_metadata:
            return "metadata"
        if st.is_finished:
            return "seeding"
        return "downloading"

    # ------------------------------------------------------------------
    # Alert pump
    # ------------------------------------------------------------------

    def _alert_loop(self) -> None:
        session = self._session
        assert session is not None
        last_post = 0.0
        last_resume = time.monotonic()
        while not self._stop_event.is_set():
            try:
                session.wait_for_alert(400)
                for alert in session.pop_alerts():
                    self._handle_alert(alert)
                now = time.monotonic()
                if now - last_post >= 1.0:
                    session.post_torrent_updates(0)
                    session.post_session_stats()
                    last_post = now
                if now - last_resume >= self.config.daemon.resume_save_minutes * 60:
                    self._request_resume_saves()
                    last_resume = now
            except Exception:
                LOG.exception("alert loop error")
                time.sleep(0.5)

    def _handle_alert(self, alert: Any) -> None:
        handler = self._dispatch.get(type(alert))
        if handler is None:
            return
        try:
            handler(alert)
        except Exception:
            LOG.exception("alert handler failed for %s", type(alert).__name__)

    def _on_add_torrent(self, alert: lt.add_torrent_alert) -> None:
        if alert.error.value():
            LOG.warning("add torrent failed: %s", alert.error.message())
            with self._lock:
                self._add_failures += 1
            return
        handle = alert.handle
        if not handle.is_valid():
            with self._lock:
                self._add_failures += 1
            return
        info_hash = _hash_str(handle.info_hashes())
        with self._lock:
            if info_hash not in self._pending_resume_adds:
                return
            self._pending_resume_adds.discard(info_hash)
        self._register(handle, persist_id=False)

    def _on_state_update(self, alert: lt.state_update_alert) -> None:
        ratio_limit = self.config.limits.ratio
        with self._lock:
            updated = False
            for st in alert.status:
                h = _hash_str(st.info_hashes)
                if h in self._handles:
                    self._status[h] = st
                    updated = True
            if updated:
                self._rev += 1
        if ratio_limit > 0:
            self._enforce_ratio(alert.status, ratio_limit)

    def _on_session_stats(self, alert: lt.session_stats_alert) -> None:
        with self._lock:
            self._counters = dict(alert.values)

    def _on_save_resume(self, alert: lt.save_resume_data_alert) -> None:
        info_hash = _hash_str(alert.params.info_hashes)
        self._notify_export_waiters(info_hash, alert.params)
        with self._lock:
            gen = self._gen.get(info_hash)
            if gen is None or info_hash not in self._handles:
                return
        payload = bytes(lt.write_resume_data_buf(alert.params))
        self._store.schedule_resume(info_hash, gen, payload, self._is_current_gen)

    def _on_save_resume_failed(self, alert: Any) -> None:
        info_hash = _alert_hash(alert)
        if info_hash:
            self._notify_export_waiters(info_hash, None)
        LOG.debug("resume save skipped: %s", getattr(alert, "message", lambda: "?")())

    def _on_metadata(self, alert: lt.metadata_received_alert) -> None:
        handle = alert.handle
        if not handle.is_valid():
            with self._lock:
                self._add_failures += 1
            return
        info_hash = _hash_str(handle.info_hashes())
        self._index_aliases(info_hash, handle.info_hashes())
        self._refresh_meta(info_hash, handle)
        handle.save_resume_data(lt.save_resume_flags_t.save_info_dict)

    def _on_finished(self, alert: lt.torrent_finished_alert) -> None:
        handle = alert.handle
        handle.save_resume_data(lt.save_resume_flags_t.save_info_dict)
        try:
            info_hash = _hash_str(handle.info_hashes())
            name = self._name_for(info_hash, handle.status(0))
        except Exception:  # noqa: BLE001
            name = "?"
        LOG.info("finished: %s", name)

    def _on_storage_moved(self, alert: lt.storage_moved_alert) -> None:
        handle = alert.handle
        if not handle.is_valid():
            with self._lock:
                self._add_failures += 1
            return
        info_hash = _hash_str(handle.info_hashes())
        self._refresh_meta(info_hash, handle)
        handle.save_resume_data(lt.save_resume_flags_t.save_info_dict)

    def _on_storage_moved_failed(self, alert: lt.storage_moved_failed_alert) -> None:
        LOG.warning("storage move failed: %s", alert.message())
        handle = alert.handle
        if handle.is_valid():
            self._refresh_status(_hash_str(handle.info_hashes()), handle)

    def _on_listen_failed(self, alert: lt.listen_failed_alert) -> None:
        msg = alert.message()
        LOG.warning("listen failed: %s", msg)
        with self._lock:
            self._listen_error = msg

    def _on_portmap(self, _alert: lt.portmap_alert) -> None:
        with self._lock:
            self._portmap_ok = True

    def _on_portmap_error(self, alert: lt.portmap_error_alert) -> None:
        LOG.debug("portmap error: %s", alert.message())
        with self._lock:
            self._portmap_ok = False

    def _on_file_error(self, alert: lt.file_error_alert) -> None:
        LOG.warning("file error: %s", alert.message())

    def _on_torrent_error(self, alert: lt.torrent_error_alert) -> None:
        LOG.warning("torrent error: %s", alert.message())

    def _on_fastresume_rejected(self, alert: lt.fastresume_rejected_alert) -> None:
        LOG.warning("fastresume rejected: %s", alert.message())

    def _on_metadata_failed(self, alert: lt.metadata_failed_alert) -> None:
        LOG.debug("metadata failed: %s", alert.message())

    def _on_alerts_dropped(self, alert: lt.alerts_dropped_alert) -> None:
        LOG.warning("libtorrent alerts dropped: %s", alert.message())

    def _notify_export_waiters(self, info_hash: str, params: Any) -> None:
        with self._lock:
            waiters = self._export_waiters.pop(info_hash, [])
        for event, box in waiters:
            if not box:
                box.append(params)
            event.set()

    def _wake_all_export_waiters(self) -> None:
        for waiters in self._export_waiters.values():
            for event, box in waiters:
                if not box:
                    box.append(None)
                event.set()
        self._export_waiters.clear()

    def _enforce_ratio(self, statuses: Iterable[lt.torrent_status], limit: float) -> None:
        """Pause well-seeded torrents once; a manual resume wins over us."""
        for st in statuses:
            if not st.is_finished or st.paused:
                continue
            ratio = _ratio_of(st)
            if ratio < limit:
                continue
            info_hash = _hash_str(st.info_hashes)
            with self._lock:
                if info_hash in self._ratio_handled:
                    continue
                self._ratio_handled.add(info_hash)
                handle = self._handles.get(info_hash)
            if handle is not None:
                LOG.info("ratio %.2f ≥ %.2f, pausing %s", ratio, limit, st.name)
                handle.unset_flags(lt.torrent_flags.auto_managed)
                handle.pause()

    def _request_resume_saves(self) -> None:
        with self._lock:
            handles = list(self._handles.values())
        flags = lt.save_resume_flags_t.save_info_dict | lt.save_resume_flags_t.only_if_modified
        for handle in handles:
            try:
                if handle.is_valid() and handle.status(0).need_save_resume:
                    handle.save_resume_data(flags)
            except Exception:  # noqa: BLE001
                continue

    # ------------------------------------------------------------------
    # Registration & persistence
    # ------------------------------------------------------------------

    def _is_current_gen(self, info_hash: str, gen: int) -> bool:
        with self._lock:
            if (info_hash, gen) in self._removed:
                return False
            if self._stopping:
                return True
            return self._gen.get(info_hash) == gen and info_hash in self._handles

    def _index_aliases(self, canonical: str, info_hashes: Any) -> None:
        aliases = _all_hashes(info_hashes)
        with self._lock:
            self._hash_aliases[canonical] = canonical
            for alias in aliases:
                self._hash_aliases[alias] = canonical

    def _refresh_meta(self, info_hash: str, handle: lt.torrent_handle) -> None:
        """Refresh status plus cached name/save_path after metadata or storage move."""
        try:
            status = handle.status(_QUERY_NAME_AND_PATH)
        except Exception:  # noqa: BLE001 - handle may be mid-removal
            return
        with self._lock:
            if info_hash in self._status:
                self._status[info_hash] = status
                if status.name:
                    self._names[info_hash] = status.name
                if status.save_path:
                    self._save_paths[info_hash] = status.save_path
                self._rev += 1

    def _register(self, handle: lt.torrent_handle, *, persist_id: bool = True) -> str:
        if not handle.is_valid():
            return ""
        status = handle.status(_QUERY_NAME_AND_PATH)
        info_hash = _hash_str(status.info_hashes)
        aliases = _all_hashes(status.info_hashes)
        with self._lock:
            self._handles[info_hash] = handle
            self._status[info_hash] = status
            if status.name:
                self._names[info_hash] = status.name
            if status.save_path:
                self._save_paths[info_hash] = status.save_path
            self._gen[info_hash] = self._next_gen
            self._next_gen += 1
            self._hash_aliases[info_hash] = info_hash
            for alias in aliases:
                self._hash_aliases[alias] = info_hash
            self._rev += 1
        self._store.assign_id(info_hash, persist=persist_id)
        return info_hash

    def _unregister(self, canonical: str) -> None:
        with self._lock:
            self._handles.pop(canonical, None)
            self._status.pop(canonical, None)
            self._names.pop(canonical, None)
            self._save_paths.pop(canonical, None)
            old_gen = self._gen.pop(canonical, None)
            if old_gen is not None:
                self._removed.add((canonical, old_gen))
            self._prio_locks.pop(canonical, None)
            self._ratio_handled.discard(canonical)
            self._pending_resume_adds.discard(canonical)
            stale_aliases = [k for k, v in self._hash_aliases.items() if v == canonical]
            for alias in stale_aliases:
                self._hash_aliases.pop(alias, None)
            self._rev += 1

    def _wait_for_registration(self, expected: int, timeout: float = 8.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                settled = len(self._handles) + self._add_failures
                if settled >= expected:
                    return True
            time.sleep(0.05)
        LOG.warning("resume load incomplete: %d/%d registered", len(self._handles), expected)
        return False

    def _load_resume_files(self) -> int:
        session = self._require_session()
        issued = 0
        dropped = atomic.sweep_stale(paths.resume_dir())
        if dropped:
            LOG.debug("swept %d interrupted resume write(s)", dropped)
        for file in sorted(paths.resume_dir().glob("*.resume")):
            try:
                atp = lt.read_resume_data(file.read_bytes())
            except (RuntimeError, OSError) as exc:
                LOG.warning("corrupt resume file %s: %s", file.name, exc)
                self._quarantine_corrupt(file)
                continue
            info_hash = _hash_str(atp.ti.info_hashes() if atp.ti is not None else atp.info_hashes)
            with self._lock:
                if info_hash in self._pending_resume_adds:
                    LOG.warning("skipping duplicate resume file %s (%s)", file.name, info_hash[:12])
                    continue
                self._pending_resume_adds.add(info_hash)
            session.async_add_torrent(atp)
            issued += 1
        return issued

    @staticmethod
    def _quarantine_corrupt(file: Path) -> None:
        try:
            file.replace(file.with_suffix(".corrupt"))
        except OSError as exc:
            LOG.warning("couldn't quarantine corrupt resume file %s: %s", file.name, exc)

    def _load_session_state(self) -> lt.session_params:
        file = paths.session_state_file()
        params = lt.session_params()
        if file.exists():
            try:
                params = lt.read_session_params(file.read_bytes(), lt.save_state_flags_t.save_dht_state)
            except Exception as exc:  # noqa: BLE001 - corrupt/legacy state falls back cleanly
                LOG.debug("session state not loaded: %s", exc)
                params = lt.session_params()
        # Always override settings from current config.toml so config changes
        # survive restarts rather than being clobbered by state.dat.
        params.settings = self._settings_pack()  # type: ignore[assignment]
        return params

    def _save_session_state(self) -> None:
        session = self._session
        if session is None:
            return
        try:
            dht_flag = lt.save_state_flags_t.save_dht_state
            session_state_fn = getattr(session, "session_state", None)
            if callable(session_state_fn):
                dht_params = session_state_fn(dht_flag)
            else:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", DeprecationWarning)
                    raw = session.save_state(dht_flag)
                dht_params = lt.read_session_params(raw, dht_flag)
            data = bytes(lt.write_session_params_buf(dht_params, dht_flag))
            atomic.write_bytes(paths.session_state_file(), data)
        except Exception as exc:  # noqa: BLE001
            LOG.debug("session state not saved: %s", exc)

    # ------------------------------------------------------------------
    # Handle resolution
    # ------------------------------------------------------------------

    def _require_session(self) -> lt.session:
        if self._session is None:
            raise EngineError("engine is not running", code="stopped")
        return self._session

    def _resolve_pair(self, info_hash: str) -> tuple[str, lt.torrent_handle]:
        key = info_hash.strip().lower()
        with self._lock:
            canonical = self._hash_aliases.get(key, key)
            handle = self._handles.get(canonical)
        if handle is None or not handle.is_valid():
            raise EngineError(f"no torrent with hash {info_hash[:12]}…", code="not_found")
        return canonical, handle

    def _handle_for(self, info_hash: str) -> lt.torrent_handle:
        return self._resolve_pair(info_hash)[1]

    def _resolve_pairs(self, hashes: Iterable[str]) -> list[tuple[str, lt.torrent_handle]]:
        return [self._resolve_pair(h) for h in hashes]


def _duration_seconds(value: Any) -> int:
    if hasattr(value, "total_seconds"):
        return int(value.total_seconds())
    return int(value)


def _seconds_or_none(value: Any) -> int | None:
    if value is None:
        return None
    if hasattr(value, "total_seconds"):
        return max(0, int(value.total_seconds()))
    if hasattr(value, "timestamp"):
        return max(0, int(value.timestamp() - time.time()))
    return None
