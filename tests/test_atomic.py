"""Atomic writes: the guarantees every persisted torsh file leans on."""

from __future__ import annotations

import os
import stat

import pytest

from torsh import atomic


def test_write_creates_parents_and_content(tmp_path):
    target = tmp_path / "deep" / "nested" / "state.json"
    atomic.write_text(target, "hello ✓")
    assert target.read_text(encoding="utf-8") == "hello ✓"


def test_files_are_private_by_default(tmp_path):
    """Resume data says what you are downloading; the endpoint file holds a
    token. Neither is anyone else's business, whatever the umask says."""
    target = tmp_path / "secret"
    atomic.write_bytes(target, b"x")
    assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_shared_mode_is_opt_in(tmp_path):
    target = tmp_path / "public.torrent"
    atomic.write_bytes(target, b"x", mode=atomic.SHARED)
    assert stat.S_IMODE(target.stat().st_mode) == 0o644


def test_overwrite_replaces_in_place(tmp_path):
    target = tmp_path / "state"
    atomic.write_bytes(target, b"first")
    atomic.write_bytes(target, b"second")
    assert target.read_bytes() == b"second"
    assert list(tmp_path.iterdir()) == [target], "staging files must not survive"


def test_a_failed_write_leaves_the_previous_version_intact(tmp_path, monkeypatch):
    """The whole point of staging: a crash mid-write must not destroy data."""
    target = tmp_path / "state"
    atomic.write_bytes(target, b"good")

    def boom(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(atomic.os, "replace", boom)
    with pytest.raises(OSError, match="disk full"):
        atomic.write_bytes(target, b"truncated")

    assert target.read_bytes() == b"good"
    assert list(tmp_path.iterdir()) == [target], "the staging file must be cleaned up"


def test_concurrent_writers_do_not_share_a_staging_name(tmp_path, monkeypatch):
    """Two processes saving the same file must not corrupt each other.

    The old `path.with_suffix('.tmp')` scheme gave both the identical staging
    path — one would write while the other renamed it away.
    """
    target = tmp_path / "config.toml"
    staged: list[str] = []
    real_replace = atomic.os.replace

    def spy(src, dst):
        staged.append(os.path.basename(src))
        return real_replace(src, dst)

    monkeypatch.setattr(atomic.os, "replace", spy)
    atomic.write_text(target, "a = 1")
    atomic.write_text(target, "a = 2")

    assert len(set(staged)) == 2, staged
    assert target.read_text(encoding="utf-8") == "a = 2"


def test_sweep_stale_removes_only_leftovers(tmp_path):
    keeper = tmp_path / "abc.resume"
    keeper.write_bytes(b"keep me")
    (tmp_path / ".abc.resume.1234.tmp").write_bytes(b"interrupted")
    (tmp_path / ".hidden-but-not-ours").write_bytes(b"keep me too")

    assert atomic.sweep_stale(tmp_path) == 1
    assert keeper.exists()
    assert (tmp_path / ".hidden-but-not-ours").exists()
    assert atomic.sweep_stale(tmp_path) == 0


def test_sweep_stale_tolerates_a_missing_directory(tmp_path):
    assert atomic.sweep_stale(tmp_path / "gone") == 0


def test_sweep_stale_skips_live_pid_and_removes_dead_pid(tmp_path, monkeypatch):
    live = tmp_path / f".config.toml.{os.getpid()}.abcd1234.tmp"
    dead = tmp_path / ".config.toml.999999.efgh5678.tmp"
    foreign = tmp_path / ".config.toml.424242.ijkl9012.tmp"
    live.write_bytes(b"in flight")
    dead.write_bytes(b"crashed")
    foreign.write_bytes(b"other user")

    real_kill = os.kill

    def fake_kill(pid, sig):
        if pid == 999999:
            raise ProcessLookupError
        if pid == 424242:
            raise PermissionError
        return real_kill(pid, sig)

    monkeypatch.setattr(atomic.os, "kill", fake_kill)

    assert atomic.sweep_stale(tmp_path) == 1
    assert live.exists()
    assert foreign.exists()
    assert not dead.exists()


def test_fdopen_failure_closes_fd_and_unlinks_staging(tmp_path, monkeypatch):
    target = tmp_path / "state"
    closed: list[int] = []
    real_close = os.close

    def spy_close(fd):
        closed.append(fd)
        return real_close(fd)

    def boom_fdopen(fd, *args, **kwargs):
        raise OSError("fdopen failed")

    monkeypatch.setattr(atomic.os, "close", spy_close)
    monkeypatch.setattr(atomic.os, "fdopen", boom_fdopen)

    with pytest.raises(OSError, match="fdopen failed"):
        atomic.write_bytes(target, b"payload")

    assert len(closed) == 1
    assert list(tmp_path.iterdir()) == []


def test_fchmod_runs_before_fsync_and_chmod_fallback(tmp_path, monkeypatch):
    events: list[str] = []
    real_fchmod = getattr(os, "fchmod", None)

    if real_fchmod is not None:

        def spy_fchmod(fd, mode):
            events.append("fchmod")
            return real_fchmod(fd, mode)

        def spy_fsync(fd):
            events.append("fsync")

        monkeypatch.setattr(atomic.os, "fchmod", spy_fchmod)
        monkeypatch.setattr(atomic, "_fsync_fd", spy_fsync)

        target = tmp_path / "shared.txt"
        atomic.write_bytes(target, b"hi", mode=atomic.SHARED)
        assert events == ["fchmod", "fsync"]
        assert stat.S_IMODE(target.stat().st_mode) == 0o644

    # Fallback when os.fchmod is unavailable (e.g. Windows).
    monkeypatch.delattr(atomic.os, "fchmod", raising=False)
    fallback = tmp_path / "fallback.txt"
    atomic.write_bytes(fallback, b"hi", mode=atomic.SHARED)
    assert stat.S_IMODE(fallback.stat().st_mode) == 0o644


def test_fsync_fd_darwin_fullfsync_and_fallback(tmp_path, monkeypatch):
    f = tmp_path / "probe"
    f.write_bytes(b"data")
    calls: list[str] = []

    class FakeFcntl:
        F_FULLFSYNC = 51

        @staticmethod
        def fcntl(fd, op):
            calls.append(f"fcntl:{op}")
            return 0

    monkeypatch.setattr(atomic.sys, "platform", "darwin")
    monkeypatch.setattr(atomic, "fcntl", FakeFcntl)
    monkeypatch.setattr(atomic.os, "fsync", lambda fd: calls.append("fsync"))

    with f.open("rb") as handle:
        atomic._fsync_fd(handle.fileno())
    assert calls == ["fcntl:51"]

    # Fallback to os.fsync when F_FULLFSYNC raises OSError (e.g. virtual FS).
    calls.clear()

    class FailingFcntl:
        F_FULLFSYNC = 51

        @staticmethod
        def fcntl(fd, op):
            raise OSError("not supported")

    monkeypatch.setattr(atomic, "fcntl", FailingFcntl)
    with f.open("rb") as handle:
        atomic._fsync_fd(handle.fileno())
    assert calls == ["fsync"]


def test_write_replaces_symlink_by_default_and_follows_when_opted_in(tmp_path):
    dotfiles = tmp_path / "dotfiles"
    dotfiles.mkdir()
    real_file = dotfiles / "config.toml"
    real_file.write_text("old = 1\n", encoding="utf-8")

    # Default follow_symlinks=False must replace the symlink itself without clobbering target.
    untouched_link = tmp_path / "export.torrent"
    untouched_link.symlink_to(real_file)
    atomic.write_text(untouched_link, "replaced\n")
    assert not untouched_link.is_symlink()
    assert real_file.read_text(encoding="utf-8") == "old = 1\n"

    # Opt-in follow_symlinks=True preserves dotfile symlink and updates target.
    link = tmp_path / "config.toml"
    link.symlink_to(real_file)
    atomic.write_text(link, "new = 2\n", follow_symlinks=True)
    assert link.is_symlink()
    assert link.resolve() == real_file.resolve()
    assert real_file.read_text(encoding="utf-8") == "new = 2\n"


def test_write_replaces_broken_symlink_with_missing_parent(tmp_path):
    link = tmp_path / "dangling.toml"
    link.symlink_to(tmp_path / "missing_dir" / "target.toml")

    atomic.write_text(link, "ok = true\n", follow_symlinks=True)
    assert not link.is_symlink()
    assert link.read_text(encoding="utf-8") == "ok = true\n"
