"""
Filesystem helpers that keep gitbit's data private and never write through symlinks.

gitbit stores complete repository contents (mirrors), whole GitLab projects
(export archives), verification reports, logs and its state file in
directories it creates. Two rules hold for all of them:

Owner-only permissions
----------------------
  Directories gitbit creates are mode 0700 (secure_mkdir) and files it
  creates are mode 0600 (open_nofollow, atomic_write). The CLI additionally
  sets umask 077 when it starts (cli.main), so every file and directory git
  and git-lfs create inside a mirror is owner-only as well. Existing
  directories the user configured (mirrors_dir, work_dir) are never
  chmod-ed; one that is group- or world-writable is reported once with a
  warning, because other users could then add or replace entries in it.

No writing through symbolic links
---------------------------------
  Someone able to create a link where gitbit is about to write could
  redirect the write to any file the gitbit user can modify. Every path
  gitbit writes is therefore checked or opened so that a link at the LAST
  component is refused:

    secure_mkdir    lstat() the directory: refuse a link, a non-directory,
                    or a directory owned by another user.
    open_nofollow   O_NOFOLLOW: the kernel refuses a link at open() time
                    (errno ELOOP on Linux and macOS; FreeBSD uses EMLINK).
    atomic_write    refuse an existing link, write a fresh mkstemp() file
                    (O_EXCL, 0600, in the same directory) and rename(2) it
                    over the target. rename never follows the last component,
                    so a link planted after the check is replaced by the new
                    file — the link's target is never written.
    remove_stale_file
                    lstat() first; only a regular file owned by the user is
                    removed (unlink(2) never follows a link either).
    restrict_file   open with O_NOFOLLOW and change the mode with fchmod() on
                    that descriptor. Linux has no lchmod(), so
                    os.chmod(follow_symlinks=False) is not available there;
                    fchmod on an O_NOFOLLOW descriptor works on every POSIX
                    system and cannot be redirected between check and use.

  Earlier components of a path are not checked: links such as /tmp ->
  /private/tmp on macOS, or a mirrors disk mounted through a link, are the
  user's choice. Only the final component is something gitbit creates.
"""

from __future__ import annotations

import contextlib
import errno
import logging
import os
import stat
import tempfile
import threading
from typing import Union

from .exceptions import UnsafePathError

logger = logging.getLogger(__name__)

StrPath = Union[str, "os.PathLike[str]"]

# errno values open(2) reports for O_NOFOLLOW on a symbolic link.
_NOFOLLOW_ERRNOS = frozenset({errno.ELOOP, errno.EMLINK})

# Directories already reported as group/world-writable (warn once per process;
# secure_mkdir runs for every repository of a batch).
_warned: set[str] = set()
_warned_lock = threading.Lock()


def _is_symlink(path: str) -> bool:
    """os.path.islink, kept separate so tests can simulate a link planted after a check."""
    return os.path.islink(path)


def _not_owned(path: str, uid: int) -> UnsafePathError:
    return UnsafePathError(
        f"Refusing to use {path}: it is not owned by the current user "
        f"(owner uid {uid}, current uid {os.geteuid()})"
    )


def secure_mkdir(path: StrPath, *, private: bool = False) -> str:
    """Create a directory (and missing parents) with mode 0700 and check it is safe.

    Every component that does not exist yet is created with mode 0700. The
    final directory — new or existing — must be a real directory (not a
    symlink) owned by the current user.

    Args:
        path:    The directory gitbit is about to use.
        private: The directory belongs to gitbit itself (~/.gitbit, its logs
                 directory): tighten an existing one to 0700. Leave False
                 for user-configured directories, which are never chmod-ed;
                 those are only reported if group/world-writable.

    Returns:
        `path` as a string.

    Raises:
        UnsafePathError: If the final path is a symlink (even a dangling one),
                         not a directory, or not owned by the current user.
    """
    target = os.path.abspath(path)
    missing: list[str] = []
    current = target
    while not os.path.lexists(current):  # lexists: a dangling link counts as present
        missing.append(current)
        current = os.path.dirname(current)  # "/" always exists, so this ends
    for directory in reversed(missing):
        try:
            os.mkdir(directory, 0o700)  # the umask can only remove bits from 0700
        except FileExistsError:
            pass  # Created concurrently (another worker thread); checked below.

    st = os.lstat(target)
    if stat.S_ISLNK(st.st_mode):
        raise UnsafePathError(
            f"Refusing to use {target}: it is a symbolic link (to "
            f"{os.path.realpath(target)}); gitbit never writes through a link — "
            "configure the real path instead"
        )
    if not stat.S_ISDIR(st.st_mode):
        raise UnsafePathError(f"Refusing to use {target}: it exists but is not a directory")
    if st.st_uid != os.geteuid():
        raise _not_owned(target, st.st_uid)

    mode = stat.S_IMODE(st.st_mode)
    if private and mode & 0o077:
        # fchmod on an O_NOFOLLOW descriptor: a link swapped in after the
        # lstat() above makes open() fail instead of chmod-ing its target.
        fd = os.open(target, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            os.fchmod(fd, 0o700)
        finally:
            os.close(fd)
    elif mode & 0o022:
        with _warned_lock:
            first = target not in _warned
            _warned.add(target)
        if first:
            logger.warning(
                "Directory %s is group/world-writable (mode %o): other users can add or "
                "replace files in it. gitbit does not change directories it did not create; "
                "run 'chmod go-w %s'",
                target,
                mode,
                target,
            )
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


def _fsync_dir(directory: str) -> None:
    """Flush a directory entry change (a rename) to disk."""
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(fd)
    except OSError as e:
        # POSIX allows EINVAL when the file system cannot synchronise this kind
        # of file. The new file is already in place; only durability is weaker.
        if e.errno != errno.EINVAL:
            raise
        logger.debug("fsync of directory %s not supported: %s", directory, e)
    finally:
        os.close(fd)


def atomic_write(path: StrPath, data: Union[bytes, str]) -> None:
    """Replace the file at `path` with `data` atomically; the result is mode 0600.

    The data goes to a new temporary file in the same directory (mkstemp:
    O_EXCL, mode 0600, named '.<name>.XXXXXXXX'), is flushed and fsync-ed,
    then renamed over `path`, and the directory is fsync-ed. Readers see
    either the old or the new content, never a partial file. str data is
    encoded as UTF-8.

    Raises:
        UnsafePathError: If `path` is a symbolic link. (A link planted after
                         this check is replaced by the rename, never written
                         through.)
        OSError:         If writing fails; the temporary file is removed.
    """
    target = os.path.abspath(path)
    if _is_symlink(target):
        raise UnsafePathError(
            f"Refusing to write {target}: it is a symbolic link; remove it and re-run"
        )
    parent, name = os.path.split(target)
    payload = data.encode("utf-8") if isinstance(data, str) else data
    fd, tmp = tempfile.mkstemp(dir=parent, prefix="." + name + ".")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise
    _fsync_dir(parent)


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
        raise _not_owned(os.fspath(path), st.st_uid)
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
