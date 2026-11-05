"""
Filesystem helpers that keep gitbit's data private and never write through symlinks.

gitbit stores complete repository contents (mirrors), whole GitLab projects
(export archives), verification reports, logs and its state file in
directories it creates. Three rules hold for all of them:

Owner-only permissions
----------------------
  Directories gitbit creates are mode 0700 (secure_mkdir) and files it
  creates are mode 0600 (open_nofollow, atomic_write). The CLI additionally
  sets umask 077 when it starts (cli.main), so every file and directory git
  and git-lfs create inside a mirror is owner-only as well.

No directory other users can write to
-------------------------------------
  A mirrors or work directory that other users can write to would let them
  add or swap mirror contents that gitbit then pushes, or replace a file
  gitbit is about to read. secure_mkdir refuses (UnsafePathError) a final
  directory — and every directory it creates on the way — that is
  group/world-writable or owned by another user. It never chmod-s a
  directory the user configured; the message says how to fix it. Existing
  ancestors gitbit did not create (/tmp, /srv, $HOME) only have to be real
  directories owned by the user or root at the component gitbit opens.

No writing through symbolic links
---------------------------------
  Someone able to create a link where gitbit is about to write could
  redirect the write to any file the gitbit user can modify. So:

    secure_mkdir    opens the deepest existing directory with O_NOFOLLOW,
                    then creates and opens each missing component RELATIVE
                    TO ITS PARENT'S DESCRIPTOR (mkdirat/openat with
                    O_NOFOLLOW) and checks it with fstat() before descending.
                    A link or file planted at any component — before or
                    during the call — is refused; no path is re-resolved.
    atomic_write    opens the parent directory once (O_NOFOLLOW), checks it,
                    refuses a link at the target name (fstatat without
                    following), creates the temp file with openat(O_EXCL |
                    O_NOFOLLOW, 0600), and renames it with renameat() on the
                    same descriptor. rename never follows the last component,
                    so even a link planted after the check is replaced, not
                    written through; and swapping the parent path for a link
                    after it was opened changes nothing.
    open_nofollow   O_NOFOLLOW: the kernel refuses a link at open() time
                    (errno ELOOP on Linux and macOS; FreeBSD uses EMLINK).
    remove_stale_file
                    lstat() first; only a regular file owned by the user is
                    removed (unlink(2) never follows a link either).
    restrict_file   open with O_NOFOLLOW and change the mode with fchmod() on
                    that descriptor. Linux has no lchmod(), so
                    os.chmod(follow_symlinks=False) is not available there;
                    fchmod on an O_NOFOLLOW descriptor works on every POSIX
                    system and cannot be redirected between check and use.

  The *at() calls (Python's dir_fd= arguments) exist on Linux and macOS
  (POSIX.1-2008). Where Python reports them missing (_DIR_FD_SUPPORTED),
  secure_mkdir and atomic_write refuse to run instead of falling back to
  path-based calls. Components ABOVE the deepest existing directory are
  resolved by the kernel as usual, so a link there (a data disk mounted via
  a link) keeps working; but the deepest existing component itself must not
  be a link: on macOS, /tmp/new is refused (/tmp is a link) — use
  /private/tmp/new, or create the directory first.
"""

from __future__ import annotations

import contextlib
import errno
import logging
import os
import secrets
import stat
from typing import Optional, Union

from .exceptions import UnsafePathError

logger = logging.getLogger(__name__)

StrPath = Union[str, "os.PathLike[str]"]

# errno values open(2) reports for O_NOFOLLOW on a symbolic link.
_NOFOLLOW_ERRNOS = frozenset({errno.ELOOP, errno.EMLINK})

# Flags for opening a directory gitbit is about to use.
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC

# The *at() system calls secure_mkdir and atomic_write rely on. os.replace
# uses the same renameat() as os.rename, but only os.rename is listed in
# os.supports_dir_fd.
_DIR_FD_SUPPORTED = {
    os.open,
    os.mkdir,
    os.stat,
    os.rename,
    os.unlink,
} <= os.supports_dir_fd and os.stat in os.supports_follow_symlinks


def _require_dir_fd() -> None:
    if not _DIR_FD_SUPPORTED:
        raise UnsafePathError(
            "This platform's Python lacks dir_fd support (openat/mkdirat/renameat); "
            "gitbit cannot create its files without following symbolic links here"
        )


def _lstat(name: str, dir_fd: Optional[int]) -> os.stat_result:
    return os.stat(name, dir_fd=dir_fd, follow_symlinks=False)


def _is_symlink_at(name: str, dir_fd: int) -> bool:
    """True if `name` in the directory `dir_fd` is a symbolic link."""
    try:
        return stat.S_ISLNK(_lstat(name, dir_fd).st_mode)
    except FileNotFoundError:
        return False


def _open_dir(path: str, shown: str, dir_fd: Optional[int] = None) -> int:
    """Open a directory without following a link at its last component.

    Args:
        path:   Name relative to dir_fd, or a full path when dir_fd is None.
        shown:  Full path used in error messages.
        dir_fd: Descriptor of the parent directory, or None.

    Raises:
        UnsafePathError: If the entry is a symlink or not a directory.
        OSError:         For any other failure (permission denied, ...).
    """
    try:
        return os.open(path, _DIR_FLAGS, dir_fd=dir_fd)
    except OSError as e:
        # Classify by what is there rather than by errno: Linux and macOS do
        # not agree on the errno for O_DIRECTORY|O_NOFOLLOW on a link.
        try:
            st = _lstat(path, dir_fd)
        except OSError:
            raise e from None
        if stat.S_ISLNK(st.st_mode):
            raise UnsafePathError(
                f"Refusing to use {shown}: it is a symbolic link; gitbit never creates or "
                "writes files through a link — configure the real path instead"
            ) from e
        if not stat.S_ISDIR(st.st_mode):
            raise UnsafePathError(f"Refusing to use {shown}: it is not a directory") from e
        raise


def _check_dir(fd: int, shown: str, *, ours: bool, private: bool = False) -> None:
    """Check an open directory.

    Args:
        ours:    gitbit stores data in it (the final directory, a directory it
                 created, the parent of a file it writes): it must be owned by
                 the current user and not group/world-writable. Otherwise it
                 is an existing ancestor and must be owned by the user or root.
        private: Tighten an owned directory to 0700 first (gitbit's own
                 directories, never user-configured ones).

    Raises:
        UnsafePathError: If a check fails.
    """
    st = os.fstat(fd)
    uid = os.geteuid()
    if not ours:
        if st.st_uid not in (uid, 0):
            raise UnsafePathError(
                f"Refusing to use {shown}: it is owned neither by the current user nor by "
                f"root (owner uid {st.st_uid}), so its owner could replace what gitbit creates"
            )
        return
    if st.st_uid != uid:
        raise UnsafePathError(
            f"Refusing to use {shown}: it is not owned by the current user "
            f"(owner uid {st.st_uid}, current uid {uid})"
        )
    mode = stat.S_IMODE(st.st_mode)
    if private and mode & 0o077:
        os.fchmod(fd, 0o700)
    elif mode & 0o022:
        raise UnsafePathError(
            f"Refusing to use {shown}: it is group/world-writable (mode {mode:o}), so other "
            f"users could add or replace data gitbit stores or pushes; run 'chmod go-w {shown}'"
        )


def secure_mkdir(path: StrPath, *, private: bool = False) -> str:
    """Create a directory (and missing parents) with mode 0700 and check it is safe.

    The deepest existing component is opened with O_NOFOLLOW; each missing
    component is then created (mode 0700) and opened relative to its
    parent's descriptor, and checked before descending (see module docstring).

    Args:
        path:    The directory gitbit is about to use.
        private: The directory belongs to gitbit itself (~/.gitbit, its logs
                 directory): tighten an existing one to 0700 instead of
                 refusing it. Leave False for user-configured directories.

    Returns:
        `path` as a string.

    Raises:
        UnsafePathError: If a component is a symlink (even a dangling one) or
                         not a directory; if the final directory or one gitbit
                         created is not owned by the current user or is
                         group/world-writable; if the deepest existing ancestor
                         is owned by someone other than the user or root; or if
                         the platform lacks dir_fd support.
    """
    _require_dir_fd()
    target = os.path.abspath(path)
    base, missing = target, []
    while not os.path.lexists(base):  # lexists: a dangling link counts as present
        parent, name = os.path.split(base)
        if parent == base:  # pragma: no cover - "/" always exists
            break
        missing.append(name)
        base = parent
    missing.reverse()

    fd = _open_dir(base, base)
    try:
        _check_dir(fd, base, ours=not missing, private=private and not missing)
        shown = base
        for name in missing:
            shown = os.path.join(shown, name)
            try:
                os.mkdir(name, 0o700, dir_fd=fd)  # the umask can only remove bits from 0700
            except FileExistsError:
                pass  # Created concurrently: checked exactly like our own below.
            child = _open_dir(name, shown, dir_fd=fd)
            os.close(fd)
            fd = child
            _check_dir(fd, shown, ours=True, private=private)
    finally:
        os.close(fd)
    return os.fspath(path)


def open_nofollow(path: StrPath, flags: int, mode: int = 0o600) -> int:
    """os.open() that refuses a symlink at `path` and is not inherited by children.

    Adds O_NOFOLLOW and O_CLOEXEC to `flags`. New files are created with
    `mode` (default 0600; the umask can only remove bits).

    Returns:
        The open file descriptor.

    Raises:
        UnsafePathError: If `path` is a symbolic link.
        OSError:         For every other failure (missing directory, ...).
    """
    try:
        return os.open(path, flags | os.O_NOFOLLOW | os.O_CLOEXEC, mode)
    except OSError as e:
        if e.errno in _NOFOLLOW_ERRNOS and os.path.islink(path):
            raise UnsafePathError(
                f"Refusing to open {os.fspath(path)}: it is a symbolic link"
            ) from e
        raise


def _fsync_dir(fd: int, shown: str) -> None:
    """Flush a directory entry change (a rename) to disk."""
    try:
        os.fsync(fd)
    except OSError as e:
        # POSIX allows EINVAL when the file system cannot synchronise this kind
        # of file. The new file is already in place; only durability is weaker.
        if e.errno != errno.EINVAL:
            raise
        logger.debug("fsync of directory %s not supported: %s", shown, e)


def atomic_write(path: StrPath, data: Union[bytes, str]) -> None:
    """Replace the file at `path` with `data` atomically; the result is mode 0600.

    The parent directory is opened once (O_NOFOLLOW) and must be owned by the
    current user and not group/world-writable. The data goes to a new file
    '.<name>.<random>' created in it with O_EXCL|O_NOFOLLOW (mode 0600), is
    flushed and fsync-ed, then renamed over `name` on the same directory
    descriptor, and the directory is fsync-ed. Readers see either the old or
    the new content, never a partial file. str data is encoded as UTF-8.

    Raises:
        UnsafePathError: If `path` or its parent is a symbolic link, or the
                         parent is shared or owned by someone else. (A link
                         planted at `path` after the check is replaced by the
                         rename, never written through.)
        OSError:         If writing fails; the temporary file is removed.
    """
    _require_dir_fd()
    target = os.path.abspath(path)
    parent, name = os.path.split(target)
    payload = data.encode("utf-8") if isinstance(data, str) else data
    pfd = _open_dir(parent, parent)
    try:
        _check_dir(pfd, parent, ours=True)
        if _is_symlink_at(name, pfd):
            raise UnsafePathError(
                f"Refusing to write {target}: it is a symbolic link; remove it and re-run"
            )
        tmp = f".{name}.{secrets.token_hex(8)}"
        fd = os.open(
            tmp,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
            dir_fd=pfd,
        )
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, name, src_dir_fd=pfd, dst_dir_fd=pfd)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp, dir_fd=pfd)
            raise
        _fsync_dir(pfd, parent)
    finally:
        os.close(pfd)


def remove_stale_file(path: StrPath) -> None:
    """Remove a leftover file gitbit wrote earlier, if it is safe to do so.

    Nothing happens if `path` does not exist.

    Raises:
        UnsafePathError: If `path` is not a regular file (a symlink, directory,
                         ...) or is owned by another user; it is left alone.
    """
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if not stat.S_ISREG(st.st_mode):
        raise UnsafePathError(
            f"Refusing to remove {os.fspath(path)}: it is not a regular file "
            "(symlink, directory or device); remove it yourself"
        )
    if st.st_uid != os.geteuid():
        raise UnsafePathError(
            f"Refusing to remove {os.fspath(path)}: it is not owned by the current user "
            f"(owner uid {st.st_uid}, current uid {os.geteuid()})"
        )
    os.unlink(path)


def restrict_file(path: StrPath) -> bool:
    """Make an existing regular file owned by the user mode 0600; never follow a link.

    Used for files older gitbit versions created with the default umask.

    Returns:
        True if `path` is now an owner-only regular file. False (and nothing
        changed) if it is missing, a symlink, not a regular file, unreadable,
        or owned by someone else.
    """
    try:
        # O_NONBLOCK: opening a FIFO must not wait for a writer.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return False
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid():
            return False
        if stat.S_IMODE(st.st_mode) != 0o600:
            os.fchmod(fd, 0o600)
        return True
    finally:
        os.close(fd)
