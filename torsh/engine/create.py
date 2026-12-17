"""Standalone ``.torrent`` creation and inspection (no live session needed)."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

import libtorrent as lt

from .. import atomic
from .protocol import EngineError

_MIN_PIECE_SIZE = 16 * 1024
_MAX_PIECE_SIZE = 128 * 1024 * 1024


def _validate_piece_size(piece_size: int) -> int:
    if isinstance(piece_size, bool) or not isinstance(piece_size, int):
        raise EngineError(f"piece_size must be an integer, got {piece_size!r}", code="invalid")
    if piece_size == 0:
        return 0
    is_pow2 = _MIN_PIECE_SIZE <= piece_size <= _MAX_PIECE_SIZE and (piece_size & (piece_size - 1)) == 0
    if not is_pow2:
        raise EngineError(
            f"piece_size must be 0 or a power of 2 in {_MIN_PIECE_SIZE}..{_MAX_PIECE_SIZE}, got {piece_size}",
            code="invalid",
        )
    return piece_size


def _extract_files(ti: lt.torrent_info) -> list[dict[str, Any]]:
    storage = ti.files()
    pad_flag = getattr(lt.file_storage, "flag_pad_file", 0)
    result: list[dict[str, Any]] = []
    for index in range(storage.num_files()):
        if pad_flag and (storage.file_flags(index) & pad_flag):
            continue
        result.append({"path": storage.file_path(index), "size": storage.file_size(index)})
    return result


def _hashes_dict(info_hashes: Any) -> dict[str, str]:
    v1 = str(info_hashes.v1) if info_hashes.has_v1() else ""
    v2 = str(info_hashes.v2) if info_hashes.has_v2() else ""
    return {
        "hash": str(info_hashes.get_best()),
        "info_hash_v1": v1,
        "info_hash_v2": v2,
    }


def _prepare_torrent(
    src: Path,
    piece_size: int,
    trackers: Iterable[str],
    comment: str,
    private: bool,
) -> tuple[lt.file_storage, lt.create_torrent]:
    from .. import __version__

    fs = lt.file_storage()
    try:
        lt.add_files(fs, str(src))
    except (RuntimeError, OSError) as exc:
        raise EngineError(f"couldn't read {src}: {exc}", code="io") from exc
    if fs.num_files() == 0 or fs.total_size() == 0:
        raise EngineError(f"source has no data to hash: {src}", code="invalid")

    try:
        ct = lt.create_torrent(fs, piece_size)
    except (RuntimeError, OverflowError) as exc:
        raise EngineError(f"invalid torrent parameters: {exc}", code="invalid") from exc
    for raw_url in trackers:
        url = raw_url.strip()
        if url:
            ct.add_tracker(url)
    if comment:
        ct.set_comment(comment)
    if private:
        ct.set_priv(True)
    ct.set_creator(f"torsh/{__version__}")
    # Return `fs` alongside `ct`: libtorrent's create_torrent holds a non-owning
    # reference to file_storage, so GC'ing `fs` early empties the torrent.
    return fs, ct


def create_torrent(
    source: Path,
    output: Path,
    *,
    trackers: Iterable[str] = (),
    comment: str = "",
    private: bool = False,
    piece_size: int = 0,
    on_progress: Callable[[int, int], None] | None = None,
) -> dict[str, Any]:
    """Build a ``.torrent`` file from a local file or directory."""
    src = Path(source).expanduser()
    if not src.exists():
        raise EngineError(f"source path does not exist: {src}", code="invalid")
    _fs, ct = _prepare_torrent(src, _validate_piece_size(piece_size), trackers, comment, private)

    total_pieces = ct.num_pieces()
    parent = str(src.parent)
    try:
        if on_progress is not None:
            lt.set_piece_hashes(ct, parent, lambda idx: on_progress(idx + 1, total_pieces))
        else:
            lt.set_piece_hashes(ct, parent)
        raw = lt.bencode(ct.generate())
    except RuntimeError as exc:
        raise EngineError(f"couldn't create torrent from {src}: {exc}", code="io") from exc

    out = Path(output).expanduser()
    try:
        atomic.write_bytes(out, raw, mode=atomic.SHARED)
    except OSError as exc:
        raise EngineError(f"can't write {out}: {exc.strerror or exc}", code="io") from exc

    ti = lt.torrent_info(lt.bdecode(raw))  # type: ignore[arg-type]
    return {
        "path": str(out),
        "hash": str(ti.info_hashes().get_best()),
        "name": ti.name(),
        "size": ti.total_size(),
        "piece_count": ti.num_pieces(),
        "piece_size": ti.piece_length(),
        "files": _extract_files(ti),
        "private": bool(ti.priv()),
    }


def _inspect_magnet(uri: str) -> dict[str, Any]:
    try:
        atp = lt.parse_magnet_uri(uri)
    except RuntimeError as exc:
        raise EngineError(f"not a valid magnet URI: {exc}", code="invalid") from exc
    hashes = _hashes_dict(atp.info_hashes)
    return {
        "name": atp.name or hashes["hash"][:12],
        **hashes,
        "size": 0,
        "piece_count": 0,
        "piece_size": 0,
        "private": False,
        "comment": "",
        "creator": "",
        "trackers": list(atp.trackers),
        "files": [],
    }


def inspect_torrent(source: str) -> dict[str, Any]:
    """Inspect a local ``.torrent`` file or ``magnet:`` URI without starting a session."""
    cleaned = source.strip()
    if cleaned.lower().startswith("magnet:"):
        return _inspect_magnet(cleaned)
    path = Path(cleaned).expanduser()
    if path.is_dir():
        raise EngineError(f"expected a .torrent file, got a directory: {path}", code="invalid")
    if not path.exists():
        raise EngineError(f"torrent file not found: {path}", code="invalid")
    try:
        ti = lt.torrent_info(str(path))
    except RuntimeError as exc:
        raise EngineError(f"not a valid torrent: {exc}", code="invalid") from exc
    hashes = _hashes_dict(ti.info_hashes())
    return {
        "name": ti.name(),
        **hashes,
        "size": ti.total_size(),
        "piece_count": ti.num_pieces(),
        "piece_size": ti.piece_length(),
        "private": bool(ti.priv()),
        "comment": ti.comment(),
        "creator": ti.creator(),
        "trackers": [t.url for t in ti.trackers()],
        "files": _extract_files(ti),
    }
