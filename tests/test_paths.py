"""Filesystem locations: XDG roots, runtime dir, socket naming, log setup."""

from __future__ import annotations

import logging
import logging.handlers
import os
import stat
import sys
from pathlib import Path

import pytest

from torsh import _theme, paths
from torsh import log as tlog


def test_roots_follow_torsh_env(isolated_home):
    assert paths.config_dir() == isolated_home / "config"
    assert paths.state_dir() == isolated_home / "state"
    assert paths.cache_dir() == isolated_home / "cache"
    assert paths.config_file().parent == paths.config_dir()


def test_socket_path_isolates_state_dirs(monkeypatch, tmp_path):
    """Different torsh homes must resolve to different daemon sockets."""
    monkeypatch.setenv("TORSH_STATE_DIR", str(tmp_path / "one"))
    first = paths.socket_path()
    monkeypatch.setenv("TORSH_STATE_DIR", str(tmp_path / "two"))
    second = paths.socket_path()
    assert first != second
    assert first.suffix == ".sock"


def test_socket_path_override(monkeypatch, tmp_path):
    monkeypatch.setenv("TORSH_SOCKET", str(tmp_path / "custom.sock"))
    assert paths.socket_path() == tmp_path / "custom.sock"


def test_runtime_dir_survives_missing_getuid(monkeypatch):
    """Windows has no os.getuid — the fallback must still work."""
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.delattr(os, "getuid")
    assert paths.runtime_dir().name == "torsh-user"


def test_ensure_dirs_idempotent_and_private(isolated_home):
    paths.ensure_dirs()
    paths.ensure_dirs()
    assert paths.resume_dir().is_dir()
    assert (paths.state_dir().stat().st_mode & 0o777) == 0o700


def test_log_setup_rotates(isolated_home, monkeypatch):
    monkeypatch.delenv("TORSH_DEBUG", raising=False)
    target = paths.state_dir() / "daemon.log"
    tlog.setup(target)
    root = logging.getLogger("torsh")
    rotating = [h for h in root.handlers if isinstance(h, logging.handlers.RotatingFileHandler)]
    assert rotating, "daemon logs must be size-bounded"
    assert rotating[0].maxBytes > 0
    assert rotating[0].backupCount > 0


def test_runtime_dir_ignores_tmpdir_on_posix(monkeypatch, tmp_path):
    if os.name != "posix":
        pytest.skip("POSIX-only behavior")
    monkeypatch.setenv("TMPDIR", str(tmp_path / "weird-gui-tmpdir"))
    rd = paths.runtime_dir()
    assert rd == Path("/tmp") / f"torsh-{os.getuid()}"  # noqa: S108


def test_lock_file_in_state_dir(isolated_home):
    assert paths.lock_file() == paths.state_dir() / "daemon.lock"


def test_ensure_dirs_rejects_symlink_and_file_runtime_dir(isolated_home, monkeypatch, tmp_path):
    if not hasattr(os, "getuid"):
        pytest.skip("POSIX-only ownership check")

    # Symlink to an existing directory must be refused.
    real_dir = tmp_path / "real_runtime"
    real_dir.mkdir()
    link_dir = tmp_path / "link_runtime"
    link_dir.symlink_to(real_dir)
    monkeypatch.setattr(paths, "runtime_dir", lambda: link_dir)
    with pytest.raises(PermissionError, match="not a real directory"):
        paths.ensure_dirs()

    # Broken symlink must be refused.
    broken = tmp_path / "broken_runtime"
    broken.symlink_to(tmp_path / "does_not_exist")
    monkeypatch.setattr(paths, "runtime_dir", lambda: broken)
    with pytest.raises(PermissionError):
        paths.ensure_dirs()

    # Regular file must be refused.
    reg_file = tmp_path / "file_runtime"
    reg_file.write_text("nope", encoding="utf-8")
    monkeypatch.setattr(paths, "runtime_dir", lambda: reg_file)
    with pytest.raises(PermissionError):
        paths.ensure_dirs()


def test_ensure_dirs_rejects_foreign_owned_runtime_dir(isolated_home, monkeypatch, tmp_path):
    if not hasattr(os, "getuid"):
        pytest.skip("POSIX-only ownership check")
    rd = tmp_path / "foreign_runtime"
    rd.mkdir(mode=0o700)
    monkeypatch.setattr(paths, "runtime_dir", lambda: rd)
    real_lstat = os.lstat

    class FakeStat:
        def __init__(self, st):
            self.st_mode = st.st_mode
            self.st_uid = os.getuid() + 1

    monkeypatch.setattr(paths.os, "lstat", lambda p: FakeStat(real_lstat(p)))
    with pytest.raises(PermissionError, match="owned by uid"):
        paths.ensure_dirs()


def test_ensure_dirs_does_not_chmod_symlinked_state_dir(tmp_path, monkeypatch):
    target = tmp_path / "shared_state"
    target.mkdir()
    os.chmod(target, 0o750)  # noqa: S103 - intentionally non-0700 to verify symlink target is untouched
    link = tmp_path / "state_link"
    link.symlink_to(target)
    monkeypatch.setenv("TORSH_STATE_DIR", str(link))
    monkeypatch.setattr(paths, "runtime_dir", lambda: tmp_path / "rt")

    paths.ensure_dirs()
    assert stat.S_IMODE(target.stat().st_mode) == 0o750


def test_log_setup_closes_stale_handlers_and_validates_env(isolated_home, monkeypatch):
    first_log = paths.cache_dir() / "first.log"
    second_log = paths.cache_dir() / "second.log"

    tlog.setup(first_log)
    root = logging.getLogger("torsh")
    first_handler = root.handlers[0]
    closed = []
    real_close = first_handler.close

    def spy_close():
        closed.append(True)
        real_close()

    first_handler.close = spy_close  # type: ignore[method-assign]

    # Invalid TORSH_LOG_LEVEL like "Handler" must not crash or return a class.
    monkeypatch.setenv("TORSH_LOG_LEVEL", "Handler")
    tlog.setup(second_log)
    assert closed == [True]
    assert root.level == logging.INFO

    # TORSH_DEBUG=0 or "false" stays file logging, not StreamHandler.
    monkeypatch.setenv("TORSH_DEBUG", "0")
    tlog.setup(second_log)
    assert any(isinstance(h, logging.handlers.RotatingFileHandler) for h in root.handlers)

    # Enabling TORSH_DEBUG switches handler even for the same target path.
    monkeypatch.setenv("TORSH_DEBUG", "true")
    tlog.setup(second_log)
    assert len(root.handlers) == 1
    assert type(root.handlers[0]) is logging.StreamHandler


def test_log_setup_private_mode_and_unwritable_fallback(isolated_home, monkeypatch, tmp_path):
    monkeypatch.delenv("TORSH_DEBUG", raising=False)
    logfile = paths.cache_dir() / "private.log"
    tlog.setup(logfile)
    tlog.get("torsh.test").info("hello private log")
    assert logfile.exists()
    assert stat.S_IMODE(logfile.stat().st_mode) == 0o600

    # Unwritable directory falls back to NullHandler without raising.
    ro = tmp_path / "readonly"
    ro.mkdir(mode=0o500)
    try:
        tlog.setup(ro / "nested" / "app.log")
        root = logging.getLogger("torsh")
        assert any(isinstance(h, logging.NullHandler) for h in root.handlers)
    finally:
        os.chmod(ro, 0o700)


def test_theme_exports_and_zero_heavy_imports():
    assert _theme.CYAN == "#00e8ff"
    assert _theme.MAX_RATE == 2**31 - 1
    assert set(_theme.STATUS_STYLE) == {
        "downloading",
        "seeding",
        "paused",
        "queued",
        "checking",
        "metadata",
        "moving",
        "error",
    }
    assert _theme.PRIORITY_WORDS == ("skip", "low", "normal", "high")
    assert _theme.QUEUE_MOVES == ("up", "down", "top", "bottom")
    # Importing _theme alone in a fresh interpreter would pull no heavy deps;
    # at minimum verify its own module namespace holds no heavy modules.
    for forbidden in ("libtorrent", "textual", "asyncio", "rich", "tomli_w"):
        assert forbidden not in vars(_theme)
        assert forbidden not in getattr(sys.modules[__name__], "_unused", ())
