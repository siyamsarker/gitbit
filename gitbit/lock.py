"""
Exclusive run lock for a gitbit working directory.

Two gitbit processes working on the same mirrors_dir (for example a cron job
overlapping a manual run) would fetch and push the same bare repositories at
the same time, which causes git lock failures and can corrupt mirrors.
run_lock() takes an exclusive, non-blocking flock on '<directory>/.gitbit.lock'
for the duration of a command. The lock is released automatically when the
process exits, even if it crashes, so a stale lock file never blocks a run.

The directory is created with fsutil.secure_mkdir() (0700; a symlink or a
directory owned by someone else is refused) and the lock file is opened with
O_NOFOLLOW, so a planted symlink can never make gitbit truncate or write
another file. The file is only truncated (to record the holder's PID) after
the lock is held, so a refused run never clobbers the running one's PID.

wait_lock() is the waiting variant for short critical sections that runs on
different directories still share: the save of ~/.gitbit/state.json
(state.save_state). It waits (polling) up to a timeout instead of refusing.
"""

from __future__ import annotations

import os
import time
from contextlib import contextmanager
from typing import Iterator

from .exceptions import LockError, UnsafePathError
from .fsutil import open_nofollow, secure_mkdir

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows has no fcntl
    fcntl = None  # type: ignore[assignment]

LOCK_FILE_NAME = ".gitbit.lock"

# Seconds run_lock keeps retrying the lock file's open after ENOENT (_open_lock_file).
_OPEN_RETRY_SECONDS = 2.0


def _open_lock_file(path: str, deadline: float) -> int:
    """open_nofollow(path, O_RDWR|O_CREAT, 0600), retried on ENOENT until `deadline`.

    On macOS, open(O_CREAT) of a name another process is creating at the same
    moment sometimes fails with ENOENT (review: 6 processes x 150 state saves
    into a fresh directory lost 2 of them). The file is created by the next
    attempt or by the other process. Any other failure (a symlink, ...) is
    raised at once.
    """
    while True:
        try:
            return open_nofollow(path, os.O_RDWR | os.O_CREAT, 0o600)
        except UnsafePathError as e:
            if not isinstance(e.__cause__, FileNotFoundError) or time.monotonic() >= deadline:
                raise
            time.sleep(0.01)


@contextmanager
def run_lock(directory: str) -> Iterator[None]:
    """Hold an exclusive lock on `directory` while the with-block runs.

    Args:
        directory: The mirrors (or work) directory to lock. Created (0700) if missing.

    Raises:
        LockError:       If another process already holds the lock.
        UnsafePathError: If the directory or the lock file is a symlink, or the
                         directory is owned by another user.
    """
    secure_mkdir(directory)
    path = os.path.join(directory, LOCK_FILE_NAME)
    # No O_TRUNC: the file is truncated only once the lock is ours (below).
    fd = _open_lock_file(path, time.monotonic() + _OPEN_RETRY_SECONDS)
    try:
        if fcntl is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as e:
                raise LockError(
                    f"Another gitbit run is using {directory} (lock file {path}); "
                    "wait for it to finish"
                ) from e
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
        yield
    finally:
        os.close(fd)  # Closing the descriptor releases the flock.


@contextmanager
def wait_lock(path: str, timeout: float) -> Iterator[None]:
    """Hold an exclusive flock on the file `path`, waiting up to `timeout` seconds for it.

    The file is created 0600 if missing and opened with O_NOFOLLOW
    (fsutil.open_nofollow), so a planted symlink is refused, never followed.
    Its directory must already exist. An ENOENT from the open (macOS create
    race, _open_lock_file) is retried within the same `timeout`.

    Raises:
        LockError:       If another process still holds the lock after `timeout`.
        UnsafePathError: If `path` (or a directory above it) is a symbolic link.
    """
    deadline = time.monotonic() + timeout
    fd = _open_lock_file(path, deadline)
    try:
        while fcntl is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as e:
                if time.monotonic() >= deadline:
                    raise LockError(
                        f"{path} is still locked by another gitbit process after {timeout:g}s"
                    ) from e
                time.sleep(0.05)
        yield
    finally:
        os.close(fd)  # Closing the descriptor releases the flock.
