"""Tests for gitbit.fsutil — run against the real filesystem (no mocking of os).

Symlink tests plant a link at the path gitbit is about to use, pointing to a
file or directory OUTSIDE the area gitbit writes to, and prove that the
outside target is unchanged and gitbit refused (or, for atomic_write after a
race, replaced the link itself without ever writing through it).
"""

from __future__ import annotations

import errno
import logging
import os
import stat
from pathlib import Path

import pytest

from gitbit import fsutil
from gitbit.exceptions import GitMirrorError, UnsafePathError


def _mode(path: Path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


@pytest.fixture()
def outside(tmp_path: Path) -> Path:
    """A directory standing in for 'somewhere else' (another user's data)."""
    d = tmp_path / "outside"
    d.mkdir()
    (d / "victim.txt").write_text("original")
    return d


class TestUnsafePathError:
    def test_is_a_gitbit_error(self) -> None:
        assert issubclass(UnsafePathError, GitMirrorError)


class TestSecureMkdir:
    def test_creates_every_missing_component_0700_despite_umask(self, tmp_path: Path) -> None:
        old = os.umask(0o022)
        try:
            target = tmp_path / "a" / "b" / "c"
            assert fsutil.secure_mkdir(target) == str(target)
        finally:
            os.umask(old)
        for d in (tmp_path / "a", tmp_path / "a" / "b", target):
            assert d.is_dir() and _mode(d) == 0o700

    def test_existing_directory_left_as_is(self, tmp_path: Path, caplog) -> None:
        d = tmp_path / "existing"
        d.mkdir(mode=0o755)
        d.chmod(0o755)
        with caplog.at_level(logging.WARNING, logger="gitbit.fsutil"):
            fsutil.secure_mkdir(d)
        assert _mode(d) == 0o755  # user-provided directories are never chmod-ed
        assert caplog.text == ""

    def test_group_or_world_writable_existing_directory_warns_once(
        self, tmp_path: Path, caplog
    ) -> None:
        d = tmp_path / "shared"
        d.mkdir()
        d.chmod(0o777)
        with caplog.at_level(logging.WARNING, logger="gitbit.fsutil"):
            fsutil.secure_mkdir(d)
            fsutil.secure_mkdir(d)
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert str(d) in warnings[0].getMessage()
        assert "group/world-writable" in caplog.text
        assert _mode(d) == 0o777

    def test_private_tightens_existing_directory(self, tmp_path: Path) -> None:
        d = tmp_path / "home-gitbit"
        d.mkdir()
        d.chmod(0o755)
        fsutil.secure_mkdir(d, private=True)
        assert _mode(d) == 0o700

    def test_symlink_to_outside_directory_refused(self, tmp_path: Path, outside: Path) -> None:
        link = tmp_path / "mirrors"
        link.symlink_to(outside, target_is_directory=True)
        before = sorted(os.listdir(outside))
        with pytest.raises(UnsafePathError, match="symbolic link"):
            fsutil.secure_mkdir(link)
        with pytest.raises(UnsafePathError, match="symbolic link"):
            fsutil.secure_mkdir(link, private=True)
        assert sorted(os.listdir(outside)) == before
        assert (outside / "victim.txt").read_text() == "original"

    def test_symlink_private_never_chmods_target(self, tmp_path: Path, outside: Path) -> None:
        outside.chmod(0o755)
        link = tmp_path / "gitbit-home"
        link.symlink_to(outside, target_is_directory=True)
        with pytest.raises(UnsafePathError):
            fsutil.secure_mkdir(link, private=True)
        assert _mode(outside) == 0o755

    def test_dangling_symlink_refused_and_nothing_created(self, tmp_path: Path) -> None:
        missing = tmp_path / "elsewhere" / "never"
        link = tmp_path / "dangling"
        link.symlink_to(missing)
        with pytest.raises(UnsafePathError, match="symbolic link"):
            fsutil.secure_mkdir(link)
        assert not (tmp_path / "elsewhere").exists()

    def test_regular_file_refused(self, tmp_path: Path) -> None:
        f = tmp_path / "file"
        f.write_text("x")
        with pytest.raises(UnsafePathError, match="not a directory"):
            fsutil.secure_mkdir(f)

    def test_directory_owned_by_someone_else_refused(self, tmp_path: Path, mocker) -> None:
        # Creating a directory owned by another user needs root; pretend to be
        # a different user instead (the check compares st_uid to geteuid()).
        d = tmp_path / "theirs"
        d.mkdir()
        mocker.patch("gitbit.fsutil.os.geteuid", return_value=os.geteuid() + 1)
        with pytest.raises(UnsafePathError, match="not owned by"):
            fsutil.secure_mkdir(d)

    def test_concurrent_creation_is_tolerated(self, tmp_path: Path, mocker) -> None:
        target = tmp_path / "raced"
        real_mkdir = os.mkdir

        def racing_mkdir(path: str, mode: int = 0o777) -> None:
            real_mkdir(path, mode)  # "another process" wins the race...
            raise FileExistsError(path)  # ...so ours reports EEXIST

        mocker.patch("gitbit.fsutil.os.mkdir", side_effect=racing_mkdir)
        fsutil.secure_mkdir(target)
        assert target.is_dir()

    def test_relative_path(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        fsutil.secure_mkdir("rel/dir")
        assert _mode(tmp_path / "rel" / "dir") == 0o700


def _umask() -> int:
    old = os.umask(0)
    os.umask(old)
    return old


class TestOpenNofollow:
    def test_creates_file_0600(self, tmp_path: Path) -> None:
        old = os.umask(0o022)
        try:
            fd = fsutil.open_nofollow(tmp_path / "f", os.O_WRONLY | os.O_CREAT)
        finally:
            os.umask(old)
        try:
            assert os.get_inheritable(fd) is False  # O_CLOEXEC
        finally:
            os.close(fd)
        assert _mode(tmp_path / "f") == 0o600

    def test_symlink_refused_and_target_unchanged(self, tmp_path: Path, outside: Path) -> None:
        link = tmp_path / "f"
        link.symlink_to(outside / "victim.txt")
        with pytest.raises(UnsafePathError, match="symbolic link"):
            fsutil.open_nofollow(link, os.O_RDWR | os.O_CREAT | os.O_TRUNC)
        assert (outside / "victim.txt").read_text() == "original"

    def test_other_errors_propagate(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError):
            fsutil.open_nofollow(tmp_path / "missing" / "f", os.O_WRONLY | os.O_CREAT)


class TestAtomicWrite:
    def test_writes_bytes_and_text_0600(self, tmp_path: Path) -> None:
        old = os.umask(0o022)
        try:
            fsutil.atomic_write(tmp_path / "b", b"\x00bytes")
            fsutil.atomic_write(str(tmp_path / "t"), "text é")
        finally:
            os.umask(old)
        assert (tmp_path / "b").read_bytes() == b"\x00bytes"
        assert (tmp_path / "t").read_text(encoding="utf-8") == "text é"
        assert _mode(tmp_path / "b") == _mode(tmp_path / "t") == 0o600
        assert sorted(p.name for p in tmp_path.iterdir()) == ["b", "t"]  # no temp left

    def test_replaces_existing_file_and_its_mode(self, tmp_path: Path) -> None:
        target = tmp_path / "state.json"
        target.write_text("old")
        target.chmod(0o644)
        fsutil.atomic_write(target, "new")
        assert target.read_text() == "new"
        assert _mode(target) == 0o600

    def test_parent_directory_is_fsynced(self, tmp_path: Path, mocker) -> None:
        fsync = mocker.spy(fsutil.os, "fsync")
        fsutil.atomic_write(tmp_path / "f", "x")
        assert fsync.call_count == 2  # the data, then the directory entry

    def test_directory_fsync_einval_tolerated(self, tmp_path: Path, mocker) -> None:
        real_fsync = os.fsync
        calls: list[int] = []

        def fsync(fd: int) -> None:
            calls.append(fd)
            if len(calls) == 2:  # the directory
                raise OSError(errno.EINVAL, "Invalid argument")
            real_fsync(fd)

        mocker.patch("gitbit.fsutil.os.fsync", side_effect=fsync)
        fsutil.atomic_write(tmp_path / "f", "x")
        assert (tmp_path / "f").read_text() == "x"

    def test_directory_fsync_other_error_raised(self, tmp_path: Path, mocker) -> None:
        real_fsync = os.fsync
        calls: list[int] = []

        def fsync(fd: int) -> None:
            calls.append(fd)
            if len(calls) == 2:
                raise OSError(errno.EIO, "I/O error")
            real_fsync(fd)

        mocker.patch("gitbit.fsutil.os.fsync", side_effect=fsync)
        with pytest.raises(OSError, match="I/O error"):
            fsutil.atomic_write(tmp_path / "f", "x")

    def test_symlink_target_refused_and_unchanged(self, tmp_path: Path, outside: Path) -> None:
        link = tmp_path / "state.json"
        link.symlink_to(outside / "victim.txt")
        with pytest.raises(UnsafePathError, match="symbolic link"):
            fsutil.atomic_write(link, "attacker-controlled write")
        assert (outside / "victim.txt").read_text() == "original"
        assert link.is_symlink()
        assert sorted(p.name for p in tmp_path.iterdir()) == ["outside", "state.json"]

    def test_link_planted_after_check_is_replaced_never_written_through(
        self, tmp_path: Path, outside: Path, mocker
    ) -> None:
        # Simulate the race: the link appears after the symlink check. The
        # data goes to a fresh temp file and os.replace() renames it over the
        # link itself (rename(2) never follows the last component).
        link = tmp_path / "state.json"
        link.symlink_to(outside / "victim.txt")
        mocker.patch("gitbit.fsutil._is_symlink", return_value=False)
        fsutil.atomic_write(link, "new")
        assert (outside / "victim.txt").read_text() == "original"
        assert not link.is_symlink() and link.read_text() == "new"

    def test_failure_removes_temp_file(self, tmp_path: Path, mocker) -> None:
        mocker.patch("gitbit.fsutil.os.replace", side_effect=OSError("disk full"))
        with pytest.raises(OSError, match="disk full"):
            fsutil.atomic_write(tmp_path / "f", "x")
        assert list(tmp_path.iterdir()) == []


class TestRemoveStaleFile:
    def test_missing_is_fine(self, tmp_path: Path) -> None:
        fsutil.remove_stale_file(tmp_path / "nothing")

    def test_own_regular_file_removed(self, tmp_path: Path) -> None:
        f = tmp_path / "x.part"
        f.write_text("stale")
        fsutil.remove_stale_file(f)
        assert not f.exists()

    def test_symlink_refused_and_target_unchanged(self, tmp_path: Path, outside: Path) -> None:
        link = tmp_path / "x.part"
        link.symlink_to(outside / "victim.txt")
        with pytest.raises(UnsafePathError, match="not a regular file"):
            fsutil.remove_stale_file(link)
        assert link.is_symlink()
        assert (outside / "victim.txt").read_text() == "original"

    def test_directory_refused(self, tmp_path: Path) -> None:
        (tmp_path / "x.part").mkdir()
        with pytest.raises(UnsafePathError, match="not a regular file"):
            fsutil.remove_stale_file(tmp_path / "x.part")

    def test_file_of_another_user_refused(self, tmp_path: Path, mocker) -> None:
        f = tmp_path / "x.part"
        f.write_text("theirs")
        mocker.patch("gitbit.fsutil.os.geteuid", return_value=os.geteuid() + 1)
        with pytest.raises(UnsafePathError, match="not owned by"):
            fsutil.remove_stale_file(f)
        assert f.exists()


class TestRestrictFile:
    def test_tightens_own_regular_file(self, tmp_path: Path) -> None:
        f = tmp_path / "gitbit.log"
        f.write_text("old log")
        f.chmod(0o644)
        assert fsutil.restrict_file(f) is True
        assert _mode(f) == 0o600
        assert f.read_text() == "old log"

    def test_missing_file_skipped(self, tmp_path: Path) -> None:
        assert fsutil.restrict_file(tmp_path / "gitbit.log.3") is False

    def test_symlink_skipped_and_target_mode_unchanged(self, tmp_path: Path, outside: Path) -> None:
        victim = outside / "victim.txt"
        victim.chmod(0o644)
        link = tmp_path / "gitbit.log"
        link.symlink_to(victim)
        assert fsutil.restrict_file(link) is False
        assert _mode(victim) == 0o644

    def test_non_regular_file_skipped(self, tmp_path: Path) -> None:
        fifo = tmp_path / "gitbit.log"
        os.mkfifo(fifo, 0o644)
        # O_NONBLOCK: opening a FIFO with no writer must not hang.
        assert fsutil.restrict_file(fifo) is False
        assert _mode(fifo) == 0o644 & ~_umask()

    def test_file_of_another_user_skipped(self, tmp_path: Path, mocker) -> None:
        f = tmp_path / "gitbit.log"
        f.write_text("x")
        f.chmod(0o644)
        mocker.patch("gitbit.fsutil.os.geteuid", return_value=os.geteuid() + 1)
        assert fsutil.restrict_file(f) is False
        assert _mode(f) == 0o644
