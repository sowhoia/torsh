"""Fetching and parsing torrent inputs (magnets, URLs, infohashes, files)."""

from __future__ import annotations

import binascii
import contextlib
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from pathlib import Path
from typing import Any

import libtorrent as lt

from .protocol import EngineError

_TORRENT_URL_MAX_BYTES = 8 * 1024 * 1024
_CHUNK_SIZE = 64 * 1024
_SAFE_NAME_MAX_BYTES = 180

_BASE32_ALPHABET = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZ234567")
_WINDOWS_RESERVED = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)


def _active_url_cap(max_bytes: int | None) -> int:
    """Resolve the active byte cap, honoring monkeypatches on ``torsh.engine``."""
    if max_bytes is not None:
        return max_bytes
    pkg = sys.modules.get("torsh.engine")
    if pkg is not None and hasattr(pkg, "_TORRENT_URL_MAX_BYTES"):
        return int(pkg._TORRENT_URL_MAX_BYTES)
    return _TORRENT_URL_MAX_BYTES


def _safe_filename(name: str) -> str:
    """Sanitise an untrusted torrent name into a safe single path component."""
    cleaned = "".join("_" if c in '/\\:*?"<>|' or ord(c) < 32 or ord(c) == 0x7F else c for c in name).strip(
        " ."
    )
    if not cleaned:
        return "torrent"
    stem = cleaned.split(".", 1)[0].upper()
    if stem in _WINDOWS_RESERVED:
        cleaned = f"_{cleaned}"
    encoded = cleaned.encode("utf-8")
    if len(encoded) > _SAFE_NAME_MAX_BYTES:
        cleaned = encoded[:_SAFE_NAME_MAX_BYTES].decode("utf-8", errors="ignore").rstrip(" .") or "torrent"
    return cleaned


def _looks_like_hash(text: str) -> bool:
    """Check whether *text* is a bare v1 (40-hex / 32-base32) or v2 (64-hex) infohash."""
    text = text.strip()
    if len(text) in (40, 64):
        try:
            binascii.unhexlify(text)
            return True
        except (binascii.Error, ValueError):
            return False
    return len(text) == 32 and _BASE32_ALPHABET.issuperset(text.upper())


class _MagnetRedirect(Exception):
    """Raised when an HTTP(S) torrent URL redirects to a ``magnet:`` URI."""

    def __init__(self, uri: str) -> None:
        super().__init__(uri)
        self.uri = uri


class _HttpOnlyRedirects(urllib.request.HTTPRedirectHandler):
    """Allow HTTP(S) redirects and hand off ``magnet:`` redirects cleanly."""

    def http_error_302(self, req: Any, fp: Any, code: int, msg: str, headers: Any) -> Any:
        raw_target = headers.get("location") or headers.get("uri")
        if raw_target:
            target = raw_target.strip()
            scheme = urllib.parse.urlsplit(target).scheme.lower()
            if scheme == "magnet":
                with contextlib.suppress(OSError):
                    fp.close()
                raise _MagnetRedirect(target)
            if scheme not in ("", "http", "https"):
                raise urllib.error.HTTPError(target, code, f"refusing redirect to {target}", headers, fp)
        return super().http_error_302(req, fp, code, msg, headers)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        lower = newurl.lower()
        if lower.startswith("magnet:"):
            raise _MagnetRedirect(newurl)
        if not lower.startswith(("http://", "https://")):
            raise urllib.error.HTTPError(newurl, code, f"refusing redirect to {newurl}", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _check_oversized(url: str, size: int, cap: int) -> None:
    if size > cap:
        cap_label = f"{cap // 1024**2} MiB" if cap >= 1024**2 else f"{cap} bytes"
        raise EngineError(f"{url} is larger than {cap_label} — not a .torrent file", code="invalid")


def _set_response_timeout(response: Any, remaining: float) -> None:
    """Best-effort tighten the underlying socket timeout to the remaining wall-clock budget."""
    with contextlib.suppress(AttributeError, OSError):
        raw = getattr(response.fp, "raw", None)
        sock = getattr(raw, "_sock", None)
        if sock is not None:
            sock.settimeout(max(0.05, remaining))


def _check_content_length(response: Any, url: str, cap: int) -> None:
    header = response.headers.get("Content-Length") if response.headers is not None else None
    if not header:
        return
    with contextlib.suppress(ValueError, TypeError):
        declared = int(header.strip())
        if declared > cap:
            _check_oversized(url, declared, cap)


def _read_plain(response: Any, *, url: str, cap: int, deadline: float) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise EngineError(f"timed out fetching {url}", code="io")
        _set_response_timeout(response, remaining)
        chunk = response.read(min(_CHUNK_SIZE, cap + 1 - total))
        if not chunk:
            break
        total += len(chunk)
        _check_oversized(url, total, cap)
        chunks.append(chunk)
    return b"".join(chunks)


def _read_gzip(response: Any, *, url: str, cap: int, deadline: float) -> bytes:
    decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
    chunks: list[bytes] = []
    raw_total = 0
    out_total = 0
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise EngineError(f"timed out fetching {url}", code="io")
            _set_response_timeout(response, remaining)
            chunk = response.read(_CHUNK_SIZE)
            if not chunk:
                break
            raw_total += len(chunk)
            _check_oversized(url, raw_total, cap)
            out = decompressor.decompress(chunk, cap + 1 - out_total)
            out_total += len(out)
            _check_oversized(url, out_total, cap)
            if decompressor.unconsumed_tail:
                _check_oversized(url, cap + 1, cap)
            chunks.append(out)
        tail = decompressor.flush()
        out_total += len(tail)
        _check_oversized(url, out_total, cap)
        if tail:
            chunks.append(tail)
    except zlib.error as exc:
        raise EngineError(f"corrupt gzip response from {url}: {exc}", code="io") from exc
    return b"".join(chunks)


def fetch_url(url: str, *, max_bytes: int | None = None, total_timeout: float = 30.0) -> bytes:
    """Download a ``.torrent`` payload from an HTTP(S) URL with strict bounds."""
    if not url.lower().startswith(("http://", "https://")):
        raise EngineError(f"unsupported URL scheme: {url}", code="invalid")
    cap = _active_url_cap(max_bytes)
    deadline = time.monotonic() + total_timeout
    request = urllib.request.Request(  # noqa: S310 - scheme validated above
        url,
        headers={"User-Agent": "torsh", "Accept-Encoding": "gzip"},
    )
    opener = urllib.request.build_opener(_HttpOnlyRedirects)
    try:
        with opener.open(request, timeout=max(0.1, total_timeout)) as response:
            _check_content_length(response, url, cap)
            encoding = (response.headers.get("Content-Encoding") or "").lower()
            is_gzip = "gzip" in encoding
            if is_gzip:
                return _read_gzip(response, url=url, cap=cap, deadline=deadline)
            return _read_plain(response, url=url, cap=cap, deadline=deadline)
    except _MagnetRedirect:
        raise
    except EngineError:
        raise
    except OSError as exc:
        if isinstance(exc, urllib.error.HTTPError):
            with contextlib.suppress(OSError):
                exc.close()
        raise EngineError(f"couldn't fetch {url}: {exc}", code="io") from exc


def _params_from_local_path(uri: str) -> lt.add_torrent_params:
    path = Path(uri).expanduser()
    if path.is_dir():
        raise EngineError(f"expected a .torrent file, got a directory: {path}", code="invalid")
    if path.exists():
        return lt.load_torrent_file(str(path))
    looks_like_path = (
        uri.lower().endswith(".torrent") or "/" in uri or "\\" in uri or uri.startswith((".", "~"))
    )
    if looks_like_path:
        raise EngineError(f"torrent file not found: {path}", code="invalid")
    raise EngineError(
        f"can't make sense of {uri!r} — pass a magnet link, .torrent file/URL or infohash",
        code="invalid",
    )


def build_params(uri: str) -> lt.add_torrent_params:
    """Parse a magnet link, HTTP(S) URL, bare infohash, or local ``.torrent`` path."""
    cleaned = uri.strip()
    lower = cleaned.lower()
    try:
        if lower.startswith("magnet:"):
            return lt.parse_magnet_uri(cleaned)
        if lower.startswith(("http://", "https://")):
            try:
                return lt.load_torrent_buffer(fetch_url(cleaned))
            except _MagnetRedirect as redirect:
                return lt.parse_magnet_uri(redirect.uri)
        if _looks_like_hash(cleaned):
            if len(cleaned) == 64:
                return lt.parse_magnet_uri(f"magnet:?xt=urn:btmh:1220{cleaned.lower()}")
            return lt.parse_magnet_uri(f"magnet:?xt=urn:btih:{cleaned.lower()}")
        return _params_from_local_path(cleaned)
    except EngineError:
        raise
    except RuntimeError as exc:
        raise EngineError(f"not a valid torrent: {exc}", code="invalid") from exc
