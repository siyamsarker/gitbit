"""Tests for gitbit.fsutil — run against the real filesystem.

Symlink tests plant a link at the path gitbit is about to use, pointing to a
file or directory OUTSIDE the area gitbit writes to, and prove that the
outside target is unchanged and gitbit refused (or, for atomic_write after a
race, replaced the link itself without ever writing through it).
"""

from __future__ import annotations

import errno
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

    def test_existing_private_enough_directory_left_as_is(self, tmp_path: Path) -> None:
        d = tmp_path / "existing"
        d.mkdir()
        d.chmod(0o755)
        fsutil.secure_mkdir(d)
        assert _mode(d) == 0o755  # user-provided directories are never chmod-ed

    @pytest.mark.parametrize("mode", [0o775, 0o757, 0o777, 0o1777])
    def test_group_or_world_writable_existing_directory_refused(
        self, tmp_path: Path, mode: int
    ) -> None:
        # Others could add or swap mirror contents that gitbit then pushes.
        d = tmp_path / "shared"
        d.mkdir()
        d.chmod(mode)
        with pytest.raises(UnsafePathError, match=r"group/world-writable.*chmod go-w"):
            fsutil.secure_mkdir(d)
        assert _mode(d) == mode  # reported, never changed
        assert list(d.iterdir()) == []

    def test_sticky_writable_ancestor_not_created_by_gitbit_is_accepted(
        self, tmp_path: Path
    ) -> None:
        # Like /tmp (sticky, world-writable): others cannot rename or delete
        # what gitbit creates there; only the part gitbit creates must be private.
        shared = tmp_path / "shared"
        shared.mkdir()
        shared.chmod(0o1777)
        fsutil.secure_mkdir(shared / "mine" / "mirrors")
        assert _mode(shared / "mine") == _mode(shared / "mine" / "mirrors") == 0o700

    @pytest.mark.parametrize("mode", [0o777, 0o775, 0o757])
    def test_new_directory_in_shared_non_sticky_ancestor_refused(
        self, tmp_path: Path, mode: int
    ) -> None:
        # Without the sticky bit other users could rename gitbit's new
        # directory away and put their own in its place.
        shared = tmp_path / "shared"
        shared.mkdir()
        shared.chmod(mode)
        with pytest.raises(UnsafePathError, match=r"writable by other users.*sticky"):
            fsutil.secure_mkdir(shared / "mine")
        assert list(shared.iterdir()) == []

    @pytest.mark.parametrize("path", ["a/../b", "a/b/..", "../x"])
    def test_dot_dot_components_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
    ) -> None:
        # '..' after a link means something else to the kernel than to a
        # lexical normalisation; callers pass resolve_trusted() output.
        monkeypatch.chdir(tmp_path)
        with pytest.raises(UnsafePathError, match=r"'\.\.'"):
            fsutil.secure_mkdir(path)
        with pytest.raises(UnsafePathError, match=r"'\.\.'"):
            fsutil.atomic_write(path + "/f", "x")
        assert list(tmp_path.iterdir()) == []

    def test_private_tightens_existing_directory(self, tmp_path: Path) -> None:
        d = tmp_path / "home-gitbit"
        d.mkdir()
        d.chmod(0o775)
        fsutil.secure_mkdir(d, private=True)
        assert _mode(d) == 0o700

    def test_private_new_directory(self, tmp_path: Path) -> None:
        fsutil.secure_mkdir(tmp_path / "new", private=True)
        assert _mode(tmp_path / "new") == 0o700

    def test_symlink_to_outside_directory_refused(self, tmp_path: Path, outside: Path) -> None:
        link = tmp_path / "mirrors"
        link.symlink_to(outside, target_is_directory=True)
        for private in (False, True):
            with pytest.raises(UnsafePathError, match="symbolic link"):
                fsutil.secure_mkdir(link, private=private)
        assert sorted(os.listdir(outside)) == ["victim.txt"]
        assert (outside / "victim.txt").read_text() == "original"

    def test_symlink_private_never_chmods_target(self, tmp_path: Path, outside: Path) -> None:
        outside.chmod(0o755)
        link = tmp_path / "gitbit-home"
        link.symlink_to(outside, target_is_directory=True)
        with pytest.raises(UnsafePathError):
            fsutil.secure_mkdir(link, private=True)
        assert _mode(outside) == 0o755

    def test_existing_intermediate_symlink_refused(self, tmp_path: Path, outside: Path) -> None:
        # <tmp>/link -> outside; creating <tmp>/link/new/mirrors would create
        # directories inside 'outside'.
        (tmp_path / "link").symlink_to(outside, target_is_directory=True)
        with pytest.raises(UnsafePathError, match="symbolic link"):
            fsutil.secure_mkdir(tmp_path / "link" / "new" / "mirrors")
        assert sorted(os.listdir(outside)) == ["victim.txt"]

    def test_symlink_planted_at_component_being_created_refused(
        self, tmp_path: Path, outside: Path, mocker
    ) -> None:
        # The race: <tmp>/mid did not exist when gitbit looked, but before
        # gitbit's mkdir an attacker puts a link there. gitbit opens what is
        # there with O_NOFOLLOW relative to the parent's descriptor.
        real_mkdir = os.mkdir

        def mkdir(name: str, mode: int = 0o777, *, dir_fd: int | None = None) -> None:
            if name == "mid":
                os.symlink(str(outside), name, dir_fd=dir_fd)
                raise FileExistsError(name)
            real_mkdir(name, mode, dir_fd=dir_fd)

        mocker.patch("gitbit.fsutil.os.mkdir", side_effect=mkdir)
        with pytest.raises(UnsafePathError, match="symbolic link"):
            fsutil.secure_mkdir(tmp_path / "mid" / "mirrors")
        assert sorted(os.listdir(outside)) == ["victim.txt"]

    def test_concurrent_creation_of_a_private_directory_is_tolerated(
        self, tmp_path: Path, mocker
    ) -> None:
        real_mkdir = os.mkdir

        def racing_mkdir(name: str, mode: int = 0o777, *, dir_fd: int | None = None) -> None:
            real_mkdir(name, 0o700, dir_fd=dir_fd)  # "another worker" wins the race...
            raise FileExistsError(name)  # ...so ours reports EEXIST

        mocker.patch("gitbit.fsutil.os.mkdir", side_effect=racing_mkdir)
        fsutil.secure_mkdir(tmp_path / "raced" / "mirrors")
        assert (tmp_path / "raced" / "mirrors").is_dir()

    def test_concurrently_created_writable_directory_refused(self, tmp_path: Path, mocker) -> None:
        real_mkdir = os.mkdir

        def racing_mkdir(name: str, mode: int = 0o777, *, dir_fd: int | None = None) -> None:
            real_mkdir(name, 0o700, dir_fd=dir_fd)
            os.chmod(name, 0o777, dir_fd=dir_fd)
            raise FileExistsError(name)

        mocker.patch("gitbit.fsutil.os.mkdir", side_effect=racing_mkdir)
        with pytest.raises(UnsafePathError, match="group/world-writable"):
            fsutil.secure_mkdir(tmp_path / "raced")

    def test_dangling_symlink_refused_and_nothing_created(self, tmp_path: Path) -> None:
        missing = tmp_path / "elsewhere" / "never"
        link = tmp_path / "dangling"
        link.symlink_to(missing)
        with pytest.raises(UnsafePathError, match="symbolic link"):
            fsutil.secure_mkdir(link)
        with pytest.raises(UnsafePathError, match="symbolic link"):
            fsutil.secure_mkdir(link / "below")
        assert not (tmp_path / "elsewhere").exists()

    def test_regular_file_refused(self, tmp_path: Path) -> None:
        f = tmp_path / "file"
        f.write_text("x")
        with pytest.raises(UnsafePathError, match="not a directory"):
            fsutil.secure_mkdir(f)
        with pytest.raises(UnsafePathError, match="not a directory"):
            fsutil.secure_mkdir(f / "below")

    def test_regular_file_planted_at_component_being_created_refused(
        self, tmp_path: Path, mocker
    ) -> None:
        def mkdir(name: str, mode: int = 0o777, *, dir_fd: int | None = None) -> None:
            os.close(os.open(name, os.O_WRONLY | os.O_CREAT, 0o600, dir_fd=dir_fd))
            raise FileExistsError(name)

        mocker.patch("gitbit.fsutil.os.mkdir", side_effect=mkdir)
        with pytest.raises(UnsafePathError, match="not a directory"):
            fsutil.secure_mkdir(tmp_path / "x")

    def test_other_open_errors_propagate(self, tmp_path: Path) -> None:
        d = tmp_path / "unreadable"
        d.mkdir()
        d.chmod(0o300)  # gitbit must be able to open the directory it uses
        try:
            with pytest.raises(PermissionError):
                fsutil.secure_mkdir(d)
        finally:
            d.chmod(0o700)

    def test_entry_gone_after_failed_open_propagates_open_error(
        self, tmp_path: Path, mocker
    ) -> None:
        # The entry vanished between the failed open and its classification:
        # the open error itself is raised.
        link = tmp_path / "link"
        link.symlink_to(tmp_path)
        mocker.patch("gitbit.fsutil._lstat", side_effect=FileNotFoundError("gone"))
        with pytest.raises(OSError) as info:
            fsutil.secure_mkdir(link)
        assert not isinstance(info.value, FileNotFoundError)
        # macOS reports ENOTDIR for O_DIRECTORY|O_NOFOLLOW on a link (observed
        # here); ELOOP/EMLINK elsewhere. fsutil classifies by lstat, not errno.
        assert info.value.errno in (errno.ELOOP, errno.EMLINK, errno.ENOTDIR)

    # Creating files owned by another user needs root; these tests pretend to
    # be another user (os.geteuid) or fake the owner in os.fstat instead.

    def test_directory_owned_by_someone_else_refused(self, tmp_path: Path, mocker) -> None:
        d = tmp_path / "theirs"
        d.mkdir()
        mocker.patch("gitbit.fsutil.os.geteuid", return_value=os.geteuid() + 1)
        with pytest.raises(UnsafePathError, match="not owned by"):
            fsutil.secure_mkdir(d)

    def test_ancestor_owned_by_another_non_root_user_refused(self, tmp_path: Path, mocker) -> None:
        mocker.patch("gitbit.fsutil.os.geteuid", return_value=os.geteuid() + 1)
        with pytest.raises(UnsafePathError, match="neither by the current user nor by root"):
            fsutil.secure_mkdir(tmp_path / "new")
        assert not (tmp_path / "new").exists()

    def _fake_owner(self, mocker, call: int, uid: int) -> None:
        real_fstat = os.fstat
        calls: list[int] = []

        def fstat(fd: int) -> os.stat_result:
            st = real_fstat(fd)
            calls.append(fd)
            if len(calls) == call:
                fields = list(st)
                fields[stat.ST_UID] = uid
                return os.stat_result(fields)
            return st

        mocker.patch("gitbit.fsutil.os.fstat", side_effect=fstat)

    def test_concurrently_created_directory_of_another_user_refused(
        self, tmp_path: Path, mocker
    ) -> None:
        self._fake_owner(mocker, call=2, uid=os.geteuid() + 1)  # the new component
        with pytest.raises(UnsafePathError, match="not owned by"):
            fsutil.secure_mkdir(tmp_path / "new")

    def test_root_owned_ancestor_accepted(self, tmp_path: Path, mocker) -> None:
        self._fake_owner(mocker, call=1, uid=0)  # the existing ancestor, like /srv
        fsutil.secure_mkdir(tmp_path / "new")
        assert _mode(tmp_path / "new") == 0o700

    def test_relative_path(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        fsutil.secure_mkdir("rel/dir")
        assert _mode(tmp_path / "rel" / "dir") == 0o700

    def test_platform_support_is_present_here(self) -> None:
        # macOS and Linux both provide mkdirat/openat/renameat/fstatat/unlinkat.
        assert fsutil._DIR_FD_SUPPORTED is True

    def test_fails_closed_without_dir_fd_support(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(fsutil, "_DIR_FD_SUPPORTED", False)
        with pytest.raises(UnsafePathError, match="dir_fd"):
            fsutil.secure_mkdir(tmp_path / "new")
        with pytest.raises(UnsafePathError, match="dir_fd"):
            fsutil.atomic_write(tmp_path / "f", "x")
        assert sorted(os.listdir(tmp_path)) == []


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
        (tmp_path / "f").write_text("x")
        with pytest.raises(FileExistsError):
            fsutil.open_nofollow(tmp_path / "f", os.O_WRONLY | os.O_CREAT | os.O_EXCL)

    def test_dot_dot_refused(self, tmp_path: Path) -> None:
        with pytest.raises(UnsafePathError, match=r"'\.\.'"):
            fsutil.open_nofollow(f"{tmp_path}/a/../f", os.O_WRONLY | os.O_CREAT)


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

    def test_data_and_parent_directory_are_fsynced(self, tmp_path: Path, mocker) -> None:
        fsync = mocker.spy(fsutil.os, "fsync")
        fsutil.atomic_write(tmp_path / "f", "x")
        assert fsync.call_count == 2  # the data, then the directory entry

    def _fsync_failing_second(self, mocker, err: OSError) -> None:
        real_fsync = os.fsync
        calls: list[int] = []

        def fsync(fd: int) -> None:
            calls.append(fd)
            if len(calls) == 2:  # the directory
                raise err
            real_fsync(fd)

        mocker.patch("gitbit.fsutil.os.fsync", side_effect=fsync)

    def test_directory_fsync_einval_tolerated(self, tmp_path: Path, mocker) -> None:
        self._fsync_failing_second(mocker, OSError(errno.EINVAL, "Invalid argument"))
        fsutil.atomic_write(tmp_path / "f", "x")
        assert (tmp_path / "f").read_text() == "x"

    def test_directory_fsync_other_error_raised(self, tmp_path: Path, mocker) -> None:
        self._fsync_failing_second(mocker, OSError(errno.EIO, "I/O error"))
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
        # data goes to a fresh temp file and rename(2) replaces the link
        # itself (rename never follows the last component).
        link = tmp_path / "state.json"
        link.symlink_to(outside / "victim.txt")
        mocker.patch("gitbit.fsutil._is_symlink_at", return_value=False)
        fsutil.atomic_write(link, "new")
        assert (outside / "victim.txt").read_text() == "original"
        assert not link.is_symlink() and link.read_text() == "new"

    def test_symlinked_parent_refused(self, tmp_path: Path, outside: Path) -> None:
        (tmp_path / "reports").symlink_to(outside, target_is_directory=True)
        with pytest.raises(UnsafePathError, match="symbolic link"):
            fsutil.atomic_write(tmp_path / "reports" / "r.json", "x")
        assert sorted(os.listdir(outside)) == ["victim.txt"]

    def test_parent_swapped_for_symlink_after_open_never_redirects(
        self, tmp_path: Path, outside: Path, mocker
    ) -> None:
        # Everything after the parent is opened happens relative to its
        # descriptor, so replacing the parent path with a link changes nothing.
        parent = tmp_path / "reports"
        parent.mkdir(mode=0o700)
        moved = tmp_path / "reports-original"
        real_open_dir = fsutil._open_dir

        def open_then_swap(path: str, shown: str, dir_fd: int | None = None) -> int:
            fd = real_open_dir(path, shown, dir_fd=dir_fd)
            if shown == str(parent):  # right after the parent itself was opened
                parent.rename(moved)
                parent.symlink_to(outside, target_is_directory=True)
            return fd

        mocker.patch("gitbit.fsutil._open_dir", side_effect=open_then_swap)
        fsutil.atomic_write(parent / "r.json", "data")
        assert sorted(os.listdir(outside)) == ["victim.txt"]
        assert (moved / "r.json").read_text() == "data"
        assert sorted(os.listdir(moved)) == ["r.json"]

    @pytest.mark.parametrize("mode", [0o770, 0o707, 0o1777])
    def test_shared_parent_refused(self, tmp_path: Path, mode: int) -> None:
        parent = tmp_path / "shared"
        parent.mkdir()
        parent.chmod(mode)
        with pytest.raises(UnsafePathError, match="group/world-writable"):
            fsutil.atomic_write(parent / "r.json", "x")
        assert list(parent.iterdir()) == []

    def test_parent_owned_by_someone_else_refused(self, tmp_path: Path, mocker) -> None:
        mocker.patch("gitbit.fsutil.os.geteuid", return_value=os.geteuid() + 1)
        with pytest.raises(UnsafePathError, match="not owned by"):
            fsutil.atomic_write(tmp_path / "r.json", "x")
        assert list(tmp_path.iterdir()) == []

    def test_directory_path_refused(self, tmp_path: Path) -> None:
        (tmp_path / "adir").mkdir()
        with pytest.raises(UnsafePathError, match="is a directory"):
            fsutil.atomic_write(tmp_path / "adir", "x")
        with pytest.raises(UnsafePathError, match="not a file path"):
            fsutil.atomic_write(str(tmp_path / "real") + "/", "x")
        assert sorted(p.name for p in tmp_path.iterdir()) == ["adir"]

    def test_missing_parent_raises(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError):
            fsutil.atomic_write(tmp_path / "missing" / "f", "x")
        assert list(tmp_path.iterdir()) == []

    def test_failed_replace_removes_temp_file(self, tmp_path: Path, mocker) -> None:
        mocker.patch("gitbit.fsutil.os.replace", side_effect=OSError("disk full"))
        with pytest.raises(OSError, match="disk full"):
            fsutil.atomic_write(tmp_path / "f", "x")
        assert list(tmp_path.iterdir()) == []

    def test_failed_write_removes_temp_file_and_keeps_old_content(
        self, tmp_path: Path, mocker
    ) -> None:
        (tmp_path / "f").write_text("old")
        mocker.patch("gitbit.fsutil.os.fsync", side_effect=OSError(errno.ENOSPC, "No space"))
        with pytest.raises(OSError, match="No space"):
            fsutil.atomic_write(tmp_path / "f", "new")
        assert [p.name for p in tmp_path.iterdir()] == ["f"]
        assert (tmp_path / "f").read_text() == "old"

    def test_temp_name_collision_fails_safe(self, tmp_path: Path, mocker) -> None:
        # O_EXCL|O_NOFOLLOW: an entry already at the temp name (here a link) is never opened.
        victim = tmp_path / "victim"
        victim.write_text("original")
        mocker.patch("gitbit.fsutil.secrets.token_hex", return_value="fixed")
        (tmp_path / ".f.fixed").symlink_to(victim)
        with pytest.raises(FileExistsError):
            fsutil.atomic_write(tmp_path / "f", "x")
        assert victim.read_text() == "original"
        assert not (tmp_path / "f").exists()


def _fake_lstat(mocker, overrides: dict[str, dict[int, int]]) -> None:
    """Make fsutil see other owners/modes for some paths (creating them needs root)."""
    real = fsutil._lstat_path

    def lstat(path: str) -> os.stat_result:
        st = real(path)
        fields = overrides.get(str(path))
        if not fields:
            return st
        values = list(st)
        for index, value in fields.items():
            values[index] = value
        return os.stat_result(values)

    mocker.patch("gitbit.fsutil._lstat_path", side_effect=lstat)


class TestResolveTrusted:
    def test_plain_path_unchanged(self, tmp_path: Path) -> None:
        assert fsutil.resolve_trusted(tmp_path) == str(tmp_path)

    def test_missing_trailing_components_allowed(self, tmp_path: Path) -> None:
        assert fsutil.resolve_trusted(tmp_path / "a" / "b") == str(tmp_path / "a" / "b")
        assert fsutil.resolve_trusted(str(tmp_path / "a" / "b") + "/") == str(tmp_path / "a" / "b")

    def test_relative_path_and_dot(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        assert fsutil.resolve_trusted("./x/./y") == str(tmp_path / "x" / "y")

    def test_own_link_in_private_directory_is_followed(self, tmp_path: Path) -> None:
        (tmp_path / "real").mkdir()
        (tmp_path / "link").symlink_to(tmp_path / "real", target_is_directory=True)
        (tmp_path / "rel").symlink_to("real", target_is_directory=True)
        assert fsutil.resolve_trusted(tmp_path / "link" / "new") == str(tmp_path / "real" / "new")
        assert fsutil.resolve_trusted(tmp_path / "rel" / "new") == str(tmp_path / "real" / "new")

    def test_symlinked_home_first_run(self, tmp_path: Path) -> None:
        # Reviewer D1: $HOME is a link; ~/.gitbit/logs does not exist yet.
        (tmp_path / "real-home").mkdir()
        (tmp_path / "home").symlink_to(tmp_path / "real-home", target_is_directory=True)
        resolved = fsutil.resolve_trusted(tmp_path / "home" / ".gitbit" / "logs")
        assert resolved == str(tmp_path / "real-home" / ".gitbit" / "logs")
        fsutil.secure_mkdir(resolved, private=True)
        assert _mode(tmp_path / "real-home" / ".gitbit" / "logs") == 0o700

    def test_dot_dot_after_link_is_physical(self, tmp_path: Path) -> None:
        # real/existing/lk -> other/deep; 'lk/..' is 'other', not 'real/existing'.
        (tmp_path / "real" / "existing").mkdir(parents=True)
        (tmp_path / "other" / "deep").mkdir(parents=True)
        (tmp_path / "real" / "existing" / "lk").symlink_to(tmp_path / "other" / "deep")
        given = tmp_path / "real" / "existing" / "lk" / ".." / "mirrors"
        resolved = fsutil.resolve_trusted(given)
        assert resolved == str(tmp_path / "other" / "mirrors")
        assert resolved == os.path.join(
            os.path.realpath(given.parent), "mirrors"
        )  # the kernel's view
        fsutil.secure_mkdir(resolved)
        assert (tmp_path / "other" / "mirrors").is_dir()
        assert not (tmp_path / "real" / "existing" / "mirrors").exists()

    def test_dot_dot_above_root_stays_at_root(self) -> None:
        assert fsutil.resolve_trusted("/../..") == "/"

    def test_dangling_own_link_resolves_to_its_target(self, tmp_path: Path) -> None:
        (tmp_path / "data").symlink_to(tmp_path / "disk" / "gitbit")
        assert fsutil.resolve_trusted(tmp_path / "data" / "m") == str(
            tmp_path / "disk" / "gitbit" / "m"
        )

    def test_tmp_on_this_system(self) -> None:
        # macOS: /tmp -> private/tmp, a root-owned link in root-owned '/'.
        # Linux: /tmp is a directory. Either way the result has no links.
        name = f"gitbit-test-{os.getpid()}-{id(self)}"
        resolved = fsutil.resolve_trusted(f"/tmp/{name}")
        assert resolved == os.path.join(os.path.realpath("/tmp"), name)
        try:
            fsutil.secure_mkdir(resolved)  # sticky /tmp: accepted as an ancestor
            assert _mode(Path(resolved)) == 0o700
        finally:
            if os.path.isdir(resolved):
                os.rmdir(resolved)

    def test_link_owned_by_another_user_refused(self, tmp_path: Path, mocker) -> None:
        (tmp_path / "real").mkdir()
        link = tmp_path / "link"
        link.symlink_to(tmp_path / "real", target_is_directory=True)
        _fake_lstat(mocker, {str(link): {stat.ST_UID: os.geteuid() + 1}})
        with pytest.raises(UnsafePathError, match="owned by uid"):
            fsutil.resolve_trusted(link / "mirrors")

    def test_root_owned_link_followed(self, tmp_path: Path, mocker) -> None:
        (tmp_path / "real").mkdir()
        link = tmp_path / "link"
        link.symlink_to(tmp_path / "real", target_is_directory=True)
        _fake_lstat(mocker, {str(link): {stat.ST_UID: 0}})
        assert fsutil.resolve_trusted(link / "m") == str(tmp_path / "real" / "m")

    @pytest.mark.parametrize("mode", [0o777, 0o770, 0o707])
    def test_link_in_shared_non_sticky_directory_refused(
        self, tmp_path: Path, outside: Path, mode: int
    ) -> None:
        # Even a link of our own: another user could have replaced it.
        shared = tmp_path / "shared"
        shared.mkdir()
        (shared / "link").symlink_to(outside, target_is_directory=True)
        shared.chmod(mode)
        with pytest.raises(UnsafePathError, match="writable by other users"):
            fsutil.resolve_trusted(shared / "link" / "mirrors")
        assert sorted(os.listdir(outside)) == ["victim.txt"]

    def test_link_of_another_user_in_sticky_directory_refused(
        self, tmp_path: Path, outside: Path, mocker
    ) -> None:
        sticky = tmp_path / "sticky"
        sticky.mkdir()
        link = sticky / "link"
        link.symlink_to(outside, target_is_directory=True)
        sticky.chmod(0o1777)
        _fake_lstat(mocker, {str(link): {stat.ST_UID: os.geteuid() + 1}})
        with pytest.raises(UnsafePathError, match="owned by uid"):
            fsutil.resolve_trusted(link / "mirrors")

    def test_own_link_in_sticky_directory_followed(self, tmp_path: Path) -> None:
        sticky = tmp_path / "sticky"
        sticky.mkdir()
        (tmp_path / "real").mkdir()
        (sticky / "link").symlink_to(tmp_path / "real", target_is_directory=True)
        sticky.chmod(0o1777)
        assert fsutil.resolve_trusted(sticky / "link" / "m") == str(tmp_path / "real" / "m")

    def test_link_loop_refused(self, tmp_path: Path) -> None:
        (tmp_path / "a").symlink_to(tmp_path / "b")
        (tmp_path / "b").symlink_to(tmp_path / "a")
        with pytest.raises(UnsafePathError, match="too many symbolic links"):
            fsutil.resolve_trusted(tmp_path / "a" / "x")

    def test_file_in_the_middle_refused(self, tmp_path: Path) -> None:
        (tmp_path / "f").write_text("x")
        with pytest.raises(UnsafePathError, match="not a directory"):
            fsutil.resolve_trusted(tmp_path / "f" / "x")

    def test_unreadable_component_is_a_clean_error(self, tmp_path: Path) -> None:
        locked = tmp_path / "locked"
        locked.mkdir()
        locked.chmod(0o000)
        try:
            with pytest.raises(UnsafePathError, match=r"Cannot examine .*locked/x.*ermission"):
                fsutil.resolve_trusted(locked / "x" / "y")
        finally:
            locked.chmod(0o700)

    def test_unreadable_link_is_a_clean_error(self, tmp_path: Path, mocker) -> None:
        (tmp_path / "link").symlink_to(tmp_path)
        mocker.patch("gitbit.fsutil.os.readlink", side_effect=PermissionError(13, "denied"))
        with pytest.raises(UnsafePathError, match="Cannot examine"):
            fsutil.resolve_trusted(tmp_path / "link" / "x")

    @pytest.mark.parametrize("mode", [0o777, 0o775])
    def test_existing_component_in_shared_non_sticky_directory_refused(
        self, tmp_path: Path, mode: int
    ) -> None:
        # Defence in depth: others could swap 'x' for a link after resolution.
        shared = tmp_path / "gw"
        (shared / "x" / "mirrors").mkdir(parents=True)
        shared.chmod(mode)
        try:
            with pytest.raises(UnsafePathError, match="writable by other users"):
                fsutil.resolve_trusted(shared / "x" / "mirrors")
        finally:
            shared.chmod(0o700)

    def test_existing_component_in_sticky_directory_accepted(self, tmp_path: Path) -> None:
        sticky = tmp_path / "st"
        (sticky / "x").mkdir(parents=True)
        sticky.chmod(0o1777)
        assert fsutil.resolve_trusted(sticky / "x" / "m") == str(sticky / "x" / "m")


class TestSwappedAfterResolution:
    """Reviewer exp5: an intermediate component replaced by a link between resolve and use."""

    def _swap(self, tmp_path: Path, outside: Path) -> str:
        (tmp_path / "x" / "mirrors").mkdir(parents=True, mode=0o700)
        resolved = fsutil.resolve_trusted(tmp_path / "x" / "mirrors")
        (outside / "mirrors").mkdir(mode=0o700)
        (tmp_path / "x").rename(tmp_path / "x.old")
        (tmp_path / "x").symlink_to(outside, target_is_directory=True)  # the "attacker"
        return resolved

    def test_secure_mkdir_refuses(self, tmp_path: Path, outside: Path) -> None:
        resolved = self._swap(tmp_path, outside)
        with pytest.raises(UnsafePathError, match="symbolic link"):
            fsutil.secure_mkdir(resolved)
        with pytest.raises(UnsafePathError, match="symbolic link"):
            fsutil.secure_mkdir(os.path.join(resolved, "new"))
        assert list((outside / "mirrors").iterdir()) == []

    def test_atomic_write_refuses(self, tmp_path: Path, outside: Path) -> None:
        resolved = self._swap(tmp_path, outside)
        with pytest.raises(UnsafePathError, match="symbolic link"):
            fsutil.atomic_write(os.path.join(resolved, "state.json"), "x")
        assert list((outside / "mirrors").iterdir()) == []

    def test_open_nofollow_refuses(self, tmp_path: Path, outside: Path) -> None:
        resolved = self._swap(tmp_path, outside)
        with pytest.raises(UnsafePathError, match="symbolic link"):
            fsutil.open_nofollow(os.path.join(resolved, ".gitbit.lock"), os.O_RDWR | os.O_CREAT)
        assert list((outside / "mirrors").iterdir()) == []

    def test_link_anywhere_in_an_existing_path_refused(self, tmp_path: Path, outside: Path) -> None:
        # Not only the deepest existing component: every component is opened
        # with O_NOFOLLOW relative to its parent.
        (outside / "existing").mkdir()
        (tmp_path / "link").symlink_to(outside, target_is_directory=True)
        with pytest.raises(UnsafePathError, match="symbolic link"):
            fsutil.secure_mkdir(tmp_path / "link" / "existing" / "new")
        with pytest.raises(UnsafePathError, match="symbolic link"):
            fsutil.secure_mkdir(tmp_path / "link" / "existing")
        assert sorted(os.listdir(outside)) == ["existing", "victim.txt"]
        assert list((outside / "existing").iterdir()) == []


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
