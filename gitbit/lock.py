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
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from typing import Iterator

from .exceptions import LockError
from .fsutil import open_nofollow, secure_mkdir

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows has no fcntl
    fcntl = None  # type: ignore[assignment]

LOCK_FILE_NAME = ".gitbit.lock"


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
    fd = open_nofollow(path, os.O_RDWR | os.O_CREAT, 0o600)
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
