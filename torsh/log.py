"""Logging setup.

Frontends (CLI/TUI) log to ``~/.cache/torsh/torsh.log``; the daemon logs to
``<state>/daemon.log``.  Nothing ever logs to stdout — that belongs to the
user — and stderr is only used when ``TORSH_DEBUG=1`` asks for it explicitly.
"""

from __future__ import annotations

import contextlib
import logging
import logging.handlers
import os
from pathlib import Path
from typing import Any

from . import paths

_FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"
_MAX_BYTES = 2 * 1024 * 1024  # rotate at 2 MiB, keep 3 old files
_BACKUPS = 3
_LEVELS: dict[str, int] = {
    "CRITICAL": logging.CRITICAL,
    "ERROR": logging.ERROR,
    "WARNING": logging.WARNING,
    "WARN": logging.WARNING,
    "INFO": logging.INFO,
    "DEBUG": logging.DEBUG,
    "NOTSET": logging.NOTSET,
}
_configured_key: tuple[Path, bool] | None = None


class _PrivateRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """RotatingFileHandler that keeps log files private (0600), best-effort."""

    def _open(self) -> Any:
        stream = super()._open()
        with contextlib.suppress(OSError):
            os.chmod(self.baseFilename, 0o600)
        return stream


def _level() -> int:
    name = os.environ.get("TORSH_LOG_LEVEL", "INFO").strip().upper()
    return _LEVELS.get(name, logging.INFO)


def _debug_enabled() -> bool:
    return os.environ.get("TORSH_DEBUG", "").strip().lower() in {"1", "true", "yes", "on"}


def _build_file_handler(target: Path) -> logging.Handler:
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        if not os.access(target.parent, os.W_OK):
            raise PermissionError(f"{target.parent} is not writable")
        if target.exists() and not target.is_symlink():
            with contextlib.suppress(OSError):
                os.chmod(target, 0o600)
        # Rotation keeps a long-lived daemon's log bounded (~8 MiB worst case);
        # delay=True skips the file open for CLI runs that never log a line.
        return _PrivateRotatingFileHandler(
            target, maxBytes=_MAX_BYTES, backupCount=_BACKUPS, encoding="utf-8", delay=True
        )
    except OSError:
        return logging.NullHandler()


def setup(logfile: Path | None = None) -> None:
    """Route the ``torsh`` logger tree to *logfile* (defaults to the cache log)."""
    global _configured_key
    root = logging.getLogger("torsh")
    root.setLevel(_level())
    root.propagate = False

    debug = _debug_enabled()
    target = logfile or (paths.cache_dir() / "torsh.log")
    key = (target, debug)
    if _configured_key == key and root.handlers:
        return
    for stale in list(root.handlers):
        with contextlib.suppress(OSError):
            stale.close()
        root.removeHandler(stale)

    handler = logging.StreamHandler() if debug else _build_file_handler(target)
    handler.setFormatter(logging.Formatter(_FORMAT))
    root.addHandler(handler)
    _configured_key = key


def get(name: str) -> logging.Logger:
    """Logger factory: ``log.get(__name__)``."""
    if not logging.getLogger("torsh").handlers:
        setup()
    if name.startswith("torsh"):
        return logging.getLogger(name)
    return logging.getLogger(f"torsh.{name}")
