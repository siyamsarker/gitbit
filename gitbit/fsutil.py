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

    secure_mkdir    opens EVERY component from '/' relative to its parent's
                    descriptor (openat with O_DIRECTORY|O_NOFOLLOW), then
                    creates and opens each missing component the same way
                    (mkdirat/openat) and checks it with fstat() before
                    descending. A link or file at any component — planted
                    before or during the call, or swapped in after
                    resolve_trusted() — is refused; no path is re-resolved.
    atomic_write    opens the parent directory once, component by component
                    like secure_mkdir, checks it,
                    refuses a link at the target name (fstatat without
                    following), creates the temp file with openat(O_EXCL |
                    O_NOFOLLOW, 0600), and renames it with renameat() on the
                    same descriptor. rename never follows the last component,
                    so even a link planted after the check is replaced, not
                    written through; and swapping the parent path for a link
                    after it was opened changes nothing.
    open_nofollow   opens the directory like atomic_write does, then the
                    file with O_NOFOLLOW: the kernel refuses a link at open()
                    time (errno ELOOP on Linux and macOS; FreeBSD uses EMLINK).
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
  path-based calls. Both refuse '..' components: after a link, '..' means
  something else to the kernel than to a lexical normalisation.

Trusted symbolic links in configured paths (resolve_trusted)
------------------------------------------------------------
  Users legitimately reach their data through links ($HOME -> /data/home,
  /tmp -> /private/tmp on macOS, a mirrors disk mounted via a link). Every
  configured or user-supplied path is therefore canonicalised ONCE, when it
  is loaded, by resolve_trusted(), and only the resulting link-free path is
  used from then on (secure_mkdir, git, rename), so the path that was
  checked is the path that is used. A link is followed only when
    - it is owned by the current user or root, and
    - the directory containing it is not group/world-writable, or has the
      sticky bit (modelled on Linux fs.protected_symlinks: in a sticky
      directory others cannot replace a link they do not own).
  Anything else raises UnsafePathError, as does any existing component in
  a directory others can write to without the sticky bit (it could be
  swapped for a link after the check) and any component that cannot be
  examined. '..' is applied to the physical directory reached so far (after
  following links), never lexically.
  Components that do not exist yet are allowed: they are created later.
"""

from __future__ import annotations

import contextlib
import errno
import logging
import math
import os
import secrets
import stat
from typing import Iterator, Optional, Union

from .exceptions import UnsafePathError

logger = logging.getLogger(__name__)

StrPath = Union[str, "os.PathLike[str]"]

# errno values open(2) reports for O_NOFOLLOW on a symbolic link.
_NOFOLLOW_ERRNOS = frozenset({errno.ELOOP, errno.EMLINK})

# Maximum number of links resolve_trusted follows (Linux MAXSYMLINKS is 40).
_MAX_LINKS = 40

# Flags for opening a directory gitbit is about to use.
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC

# Ancestors are only traversed, so they are opened "search-only": a
# directory the user may search but not read (e.g. a root-owned 0711 /home)
# must not stop gitbit, just as it does not stop path lookup.
#   Linux:  O_PATH — "the file itself is not opened ... the file descriptor
#           can be used as the dirfd argument of openat() and the other
#           system calls that take a dirfd argument"; fstat() works on it
#           since Linux 3.6 (open(2), https://man7.org/linux/man-pages/man2/
#           open.2.html). Untested here (macOS).
#   macOS:  O_SEARCH (= O_EXEC | O_DIRECTORY), POSIX.1-2008 search-only open;
#           exposed by Python 3.12+ (verified by tests/test_fsutil.py::
#           TestSearchOnlyAncestor: 0311 ancestor traversed, links refused).
#   Else:   O_RDONLY (such an ancestor then fails with a clean UnsafePathError).
_SEARCH_FLAG = getattr(os, "O_PATH", 0) or getattr(os, "O_SEARCH", 0) or os.O_RDONLY
_SEARCH_DIR_FLAGS = _SEARCH_FLAG | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC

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


def _lstat_path(path: str) -> os.stat_result:
    """os.lstat, kept separate so tests can simulate files owned by other users."""
    return os.lstat(path)


def _shared(mode: int) -> bool:
    """Group/world-writable without the sticky bit: others can replace entries."""
    return bool(mode & 0o022) and not mode & stat.S_ISVTX


def _cannot_examine(path: str, error: OSError) -> UnsafePathError:
    return UnsafePathError(f"Cannot examine {path}: {error.strerror or error}")


def resolve_trusted(path: StrPath) -> str:
    """Canonicalise a configured path, following only trusted symbolic links.

    Walks `path` from the root one component at a time (see the module
    docstring for the rule a link must satisfy). '..' goes to the physical
    parent of the directory reached so far. Missing trailing components are
    kept as given.

    Args:
        path: Absolute, or relative to the current directory. '~' and $VARS
              must already be expanded.

    Returns:
        An absolute path without symbolic links, '.' or '..' components in
        its existing part.

    Raises:
        UnsafePathError: If a link is untrusted, links loop (more than 40), an
                         existing component is not a directory or lies in a
                         directory others can write to without the sticky bit,
                         or a component cannot be examined (permission denied).
    """
    pending = os.fspath(path).split("/")
    if not os.path.isabs(os.fspath(path)):
        pending = os.getcwd().split("/") + pending
    pending.reverse()  # a stack: the next component is pending[-1]
    resolved = "/"
    missing = False
    links = 0
    while pending:
        name = pending.pop()
        if name in ("", "."):
            continue
        if name == "..":
            resolved = os.path.dirname(resolved)  # physical: `resolved` has no links
            missing = False  # look again: the parent may exist (and hold links)
            continue
        candidate = os.path.join(resolved, name)
        if missing:
            resolved = candidate
            continue
        try:
            st = _lstat_path(candidate)
        except FileNotFoundError:
            missing = True  # everything from here on is created by gitbit later
            resolved = candidate
            continue
        except OSError as e:
            raise _cannot_examine(candidate, e) from e
        # Defence in depth: an entry in a directory others can write to (and
        # that is not sticky) could be swapped for a link after this check.
        if _shared(_lstat_path(resolved).st_mode):
            raise UnsafePathError(
                f"Refusing to use {candidate}: {resolved} is writable by other users and has "
                f"no sticky bit, so '{name}' could be replaced; configure a private path"
            )
        # (A non-directory is refused below before anything is looked up in it.)
        if stat.S_ISLNK(st.st_mode):
            links += 1
            if links > _MAX_LINKS:
                raise UnsafePathError(
                    f"Refusing to use {os.fspath(path)}: too many symbolic links (loop?)"
                )
            if st.st_uid not in (os.geteuid(), 0):
                raise UnsafePathError(
                    f"Refusing to follow symbolic link {candidate}: it is owned by uid "
                    f"{st.st_uid}, neither the current user nor root; configure the real path"
                )
            try:
                target = os.readlink(candidate)
            except OSError as e:
                raise _cannot_examine(candidate, e) from e
            if os.path.isabs(target):
                resolved = "/"
            pending.extend(reversed(target.split("/")))
            continue
        if not stat.S_ISDIR(st.st_mode) and pending:
            raise UnsafePathError(f"Refusing to use {candidate}: it is not a directory")
        resolved = candidate
    return resolved


def _reject_dot_dot(path: str) -> None:
    if ".." in path.split("/"):
        raise UnsafePathError(
            f"Refusing to use {path}: it contains '..'; pass a path resolved with "
            "resolve_trusted()"
        )


def _lstat(name: str, dir_fd: Optional[int]) -> os.stat_result:
    return os.stat(name, dir_fd=dir_fd, follow_symlinks=False)


def _is_symlink_at(name: str, dir_fd: int) -> bool:
    """True if `name` in the directory `dir_fd` is a symbolic link."""
    try:
        return stat.S_ISLNK(_lstat(name, dir_fd).st_mode)
    except FileNotFoundError:
        return False


def _refuse_entry(path: str, shown: str, dir_fd: Optional[int], error: OSError) -> None:
    """Raise UnsafePathError if `path` is a link or a non-directory, else return."""
    try:
        st = _lstat(path, dir_fd)
    except OSError:
        raise error from None
    if stat.S_ISLNK(st.st_mode):
        raise UnsafePathError(
            f"Refusing to use {shown}: it is a symbolic link; gitbit never creates or "
            "writes files through a link — configure the real path instead"
        ) from error
    if not stat.S_ISDIR(st.st_mode):
        raise UnsafePathError(f"Refusing to use {shown}: it is not a directory") from error


def _open_dir(path: str, shown: str, dir_fd: Optional[int] = None, flags: int = _DIR_FLAGS) -> int:
    """Open a directory without following a link at its last component.

    Args:
        path:   Name relative to dir_fd, or a full path when dir_fd is None.
        shown:  Full path used in error messages.
        dir_fd: Descriptor of the parent directory, or None.
        flags:  _DIR_FLAGS (readable) or _SEARCH_DIR_FLAGS (traverse only).

    Raises:
        UnsafePathError: If the entry is a symlink or not a directory.
        OSError:         For any other failure (permission denied, ...).
    """
    try:
        fd = os.open(path, flags, dir_fd=dir_fd)
    except OSError as e:
        # Classify by what is there rather than by errno: Linux and macOS do
        # not agree on the errno for O_DIRECTORY|O_NOFOLLOW on a link.
        _refuse_entry(path, shown, dir_fd, e)
        raise
    # Defensive: with O_PATH, Linux can return a descriptor for a link itself;
    # whatever was opened must be a directory.
    if not stat.S_ISDIR(os.fstat(fd).st_mode):
        os.close(fd)
        error = OSError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), shown)
        _refuse_entry(path, shown, dir_fd, error)
        raise error  # pragma: no cover - only if the entry changed in between
    return fd


def _reopen_readable(fd: int) -> int:
    """Re-open a (search-only) directory descriptor for reading; closes `fd`.

    Opens '.' relative to `fd`: the same directory, no name is looked up again.
    """
    try:
        return os.open(".", _DIR_FLAGS, dir_fd=fd)
    finally:
        os.close(fd)


@contextlib.contextmanager
def _path_errors(shown: str, *, keep_exists: bool = False) -> Iterator[None]:
    """Turn an OSError into UnsafePathError('Cannot use <path>: <reason>').

    With keep_exists, FileExistsError passes through unchanged (open_nofollow:
    callers rely on it to detect an O_EXCL race).
    """
    try:
        yield
    except FileExistsError:
        if keep_exists:
            raise
        raise UnsafePathError(f"Cannot use {shown}: {os.strerror(errno.EEXIST)}") from None
    except OSError as e:
        raise UnsafePathError(f"Cannot use {shown}: {e.strerror or e}") from e


def _walk(path: str) -> tuple[int, str, list[str]]:
    """Open the deepest existing directory of an absolute path, one component at a time.

    Every component, starting at '/', is opened search-only (_SEARCH_FLAG)
    with O_DIRECTORY|O_NOFOLLOW relative to its parent's descriptor, so a
    symbolic link ANYWHERE in the existing part of `path` is refused (the
    kernel would otherwise follow links in all but the last component of a
    path), while directories the user may search but not read still work.

    Returns:
        (search-only descriptor of the deepest existing directory, its path,
        the names of the missing components below it). The caller closes the
        fd; use _reopen_readable() where the directory itself is read or
        changed.

    Raises:
        UnsafePathError: If an existing component is a link or not a directory.
    """
    fd = os.open("/", _SEARCH_DIR_FLAGS)
    base = "/"
    names = [name for name in path.split("/") if name]
    try:
        for index, name in enumerate(names):
            shown = os.path.join(base, name)
            try:
                child = _open_dir(name, shown, dir_fd=fd, flags=_SEARCH_DIR_FLAGS)
            except FileNotFoundError:
                return fd, base, names[index:]
            os.close(fd)
            fd, base = child, shown
        return fd, base, []
    except BaseException:
        os.close(fd)
        raise


def _walk_existing(path: str) -> int:
    """Like _walk, for a directory that must exist; returns its descriptor."""
    fd, _, missing = _walk(path)
    if missing:
        os.close(fd)
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), path)
    return fd


def _check_dir(fd: int, shown: str, *, ours: bool, private: bool = False) -> None:
    """Check an open directory.

    Args:
        ours:    gitbit stores data in it (the final directory, a directory it
                 created, the parent of a file it writes): it must be owned by
                 the current user and not group/world-writable. Otherwise it
                 is the existing ancestor gitbit creates into: owned by the
                 user or root, and not writable by others unless sticky.
        private: Remove group/other permissions of an owned directory first
                 (directories gitbit owns, never user-configured ones).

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
        if _shared(st.st_mode):
            raise UnsafePathError(
                f"Refusing to create a directory in {shown}: it is writable by other users "
                "and has no sticky bit, so they could replace what gitbit creates there"
            )
        return
    if st.st_uid != uid:
        raise UnsafePathError(
            f"Refusing to use {shown}: it is not owned by the current user "
            f"(owner uid {st.st_uid}, current uid {uid})"
        )
    mode = stat.S_IMODE(st.st_mode)
    if private and mode & 0o077:
        os.fchmod(fd, mode & ~0o077)  # chmod go-rwx; ownership was checked above
    elif mode & 0o022:
        raise UnsafePathError(
            f"Refusing to use {shown}: it is group/world-writable (mode {mode:o}), so other "
            f"users could add or replace data gitbit stores or pushes; run 'chmod go-w {shown}'"
        )


def secure_mkdir(path: StrPath, *, private: bool = False) -> str:
    """Create a directory (and missing parents) with mode 0700 and check it is safe.

    Every existing component from '/' is opened with O_NOFOLLOW relative to
    its parent (_walk); each missing component is then created (mode 0700)
    and opened the same way, and checked before descending (see module
    docstring). `path` should come from resolve_trusted(): any link in it is
    refused.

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
    _reject_dot_dot(os.fspath(path))
    target = os.path.abspath(path)
    with _path_errors(target):
        _secure_mkdir(target, private)
    return os.fspath(path)


def _secure_mkdir(target: str, private: bool) -> None:
    fd, base, missing = _walk(target)
    if not missing:
        fd = _reopen_readable(fd)  # the final directory: checked and maybe chmod-ed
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


def open_nofollow(path: StrPath, flags: int, mode: int = 0o600) -> int:
    """os.open() that refuses a symlink anywhere in `path`; not inherited by children.

    The directory is opened component by component from '/' with O_NOFOLLOW
    (_walk); the file is then opened relative to it with O_NOFOLLOW and
    O_CLOEXEC added to `flags`. New files are created with `mode` (default
    0600; the umask can only remove bits).

    Returns:
        The open file descriptor.

    Raises:
        UnsafePathError: If `path` or one of its directories is a symbolic link,
                         it contains '..', or it cannot be used ('Cannot use
                         <path>: <reason>' for any other OSError).
        FileExistsError: For O_CREAT|O_EXCL on an existing entry (kept as is so
                         callers can tell a race from other failures).
    """
    _require_dir_fd()
    _reject_dot_dot(os.fspath(path))
    parent, name = os.path.split(os.path.abspath(path))
    with _path_errors(os.fspath(path), keep_exists=True):
        pfd = _walk_existing(parent)  # search-only is enough for openat()
        try:
            try:
                return os.open(name, flags | os.O_NOFOLLOW | os.O_CLOEXEC, mode, dir_fd=pfd)
            except OSError as e:
                if e.errno in _NOFOLLOW_ERRNOS and _is_symlink_at(name, pfd):
                    raise UnsafePathError(
                        f"Refusing to open {os.fspath(path)}: it is a symbolic link"
                    ) from e
                raise
        finally:
            os.close(pfd)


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

    The parent directory is opened once, component by component from '/'
    with O_NOFOLLOW (_walk), and must be owned by the current user and not
    group/world-writable. The data goes to a new file
    '.<name>.<random>' created in it with O_EXCL|O_NOFOLLOW (mode 0600), is
    flushed and fsync-ed, then renamed over `name` on the same directory
    descriptor, and the directory is fsync-ed. Readers see either the old or
    the new content, never a partial file. str data is encoded as UTF-8.

    Raises:
        UnsafePathError: If `path` or its parent is a symbolic link, or the
                         parent is shared or owned by someone else. (A link
                         planted at `path` after the check is replaced by the
                         rename, never written through.) Also for every
                         OSError ('Cannot use <path>: <reason>'); the
                         temporary file is removed.
    """
    _require_dir_fd()
    _reject_dot_dot(os.fspath(path))
    if os.fspath(path).endswith("/"):
        raise UnsafePathError(f"Refusing to write {os.fspath(path)}: not a file path")
    target = os.path.abspath(path)
    parent, name = os.path.split(target)
    payload = data.encode("utf-8") if isinstance(data, str) else data
    with _path_errors(target):
        _atomic_write(parent, name, target, payload)


def _atomic_write(parent: str, name: str, target: str, payload: bytes) -> None:
    pfd = _reopen_readable(_walk_existing(parent))  # fsync needs a real descriptor
    try:
        _check_dir(pfd, parent, ours=True)
        if _is_symlink_at(name, pfd):
            raise UnsafePathError(
                f"Refusing to write {target}: it is a symbolic link; remove it and re-run"
            )
        with contextlib.suppress(FileNotFoundError):
            if stat.S_ISDIR(_lstat(name, pfd).st_mode):
                raise UnsafePathError(f"Refusing to write {target}: it is a directory")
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


def size_text(size: float, *, up: bool = False) -> str:
    """A byte count as gitbit shows sizes: decimal units, 1 MB = 10**6 and
    1 GB = 10**9 bytes. '2.5 MB' below 1 GB, '2.34 GB' from 1 GB up.

    Every size in a message, log line or finding goes through here, so they
    all use one convention (the disk checks compare in the same units). The
    one exception is preflight's max_import_size warning, which uses MiB, the
    unit of GitLab's own setting.
    Rounded down by default, so a size is never shown larger than it is
    (999,999,999 bytes is '999.9 MB', not '1000.0 MB'); `up` rounds up, for
    a size that is needed, so it never looks smaller than it is. A refusal
    then never reads '1.00 GB free, need 1.00 GB'.
    """
    rounding = math.ceil if up else math.floor
    if size < 10**9:
        mb = rounding(size / 10**5) / 10
        if mb < 1000:
            return f"{mb:.1f} MB"
    return f"{rounding(size / 10**7) / 100:.2f} GB"
