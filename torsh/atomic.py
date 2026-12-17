"""Durable, atomic file writes.

Everything torsh persists — the config, the id map, libtorrent's session
state and above all the fast-resume blobs — is written the same way: into a
unique temporary file beside the target, flushed all the way down to the
disk, then renamed over it.

Both halves matter, and they guard different failures:

* ``os.replace`` is atomic, so no reader ever observes a half-written file
  and a crash mid-write leaves the *previous* version intact;
* the ``fsync`` before it is what makes the new contents survive a power
  cut rather than just a crashed process — without it, a rename can land
  on disk ahead of the data it points at, and the file comes back empty.
  "Crash-safe resume" is a promise about exactly that.

The temporary name carries the pid, so two processes racing to save the same
file (the daemon persisting speed limits while the TUI persists its sort
order) can never scribble over each other's staging file.

Files are created private (0600) by default: resume data says what you are
downloading and the endpoint file holds an auth token.  Callers writing
something the user is meant to share — ``torsh export`` — ask for 0644.
"""

from __future__ import annotations

import contextlib
import os
import re
import sys
import tempfile
from pathlib import Path

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

PRIVATE = 0o600
SHARED = 0o644

# Staging files are hidden and suffixed so a reader that globs for real names
# (``*.resume``) skips them, and a sweep can recognise its own leftovers.
_TMP_PREFIX = "."
_TMP_SUFFIX = ".tmp"
# Matches `.{name}.{pid}.{rand}.tmp` created by `write_bytes()`.
_TMP_PID_RE = re.compile(r"^\..+\.(\d+)\.[^.]+\.tmp$")


def _fsync_fd(fd: int) -> None:
    """Flush file data all the way to persistent media."""
    if sys.platform == "darwin" and fcntl is not None and hasattr(fcntl, "F_FULLFSYNC"):
        try:
            fcntl.fcntl(fd, fcntl.F_FULLFSYNC)
            return
        except OSError:
            pass
    os.fsync(fd)


def _resolve_target(path: Path) -> Path:
    """Preserve user dotfile symlinks by writing atomically onto their target."""
    if path.is_symlink():
        resolved = path.resolve()
        if resolved.parent.is_dir():
            return resolved
    return path


def write_bytes(path: Path, data: bytes, *, mode: int = PRIVATE, follow_symlinks: bool = False) -> None:
    """Write *data* to *path* atomically and durably.

    Creates the parent directory if needed.  Raises :class:`OSError` — the
    same failures a plain write would produce, on the same call.  Symlinks at
    *path* are atomically replaced unless *follow_symlinks* is true.
    """
    target = _resolve_target(path) if follow_symlinks else path
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(
        dir=target.parent, prefix=f"{_TMP_PREFIX}{target.name}.{os.getpid()}.", suffix=_TMP_SUFFIX
    )
    fd_owned = True
    try:
        tmp = Path(name)
        with os.fdopen(fd, "wb") as handle:
            fd_owned = False
            handle.write(data)
            handle.flush()
            # mkstemp already created it 0600; widen before fsync when asked.
            if mode != PRIVATE and hasattr(os, "fchmod"):
                os.fchmod(handle.fileno(), mode)
            _fsync_fd(handle.fileno())
        if mode != PRIVATE and not hasattr(os, "fchmod"):
            os.chmod(tmp, mode)
        os.replace(tmp, target)
    except BaseException:
        # Includes KeyboardInterrupt/SystemExit: never leak fd or staging litter.
        if fd_owned:
            with contextlib.suppress(OSError):
                os.close(fd)
        with contextlib.suppress(OSError):
            os.unlink(name)
        raise
    _sync_dir(target.parent)


def write_text(path: Path, text: str, *, mode: int = PRIVATE, follow_symlinks: bool = False) -> None:
    """UTF-8 flavour of :func:`write_bytes`."""
    write_bytes(path, text.encode("utf-8"), mode=mode, follow_symlinks=follow_symlinks)


def _parse_tmp_pid(name: str) -> int | None:
    match = _TMP_PID_RE.match(name)
    if not match:
        return None
    return int(match.group(1))


def _pid_alive(pid: int) -> bool:
    if pid <= 0 or os.name != "posix":
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def sweep_stale(directory: Path) -> int:
    """Delete staging files a hard kill left behind; returns how many.

    :func:`write_bytes` cleans up after itself on any exception, so this only
    ever finds litter from SIGKILL or a power cut.  Files belonging to a
    still-running PID are left untouched so concurrent writers are never raced.
    """
    removed = 0
    with contextlib.suppress(OSError):
        for leftover in directory.glob(f"{_TMP_PREFIX}*{_TMP_SUFFIX}"):
            pid = _parse_tmp_pid(leftover.name)
            if pid is not None and _pid_alive(pid):
                continue
            with contextlib.suppress(OSError):
                leftover.unlink()
                removed += 1
    return removed


def _sync_dir(directory: Path) -> None:
    """Persist the rename itself, best effort.

    A durable file inside a directory entry that never reached disk is still
    a lost file.  Directory fsync is a no-op or an error on some platforms
    (Windows, a few network filesystems), and failing there must not turn a
    successful write into an exception.
    """
    with contextlib.suppress(OSError, AttributeError):
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
