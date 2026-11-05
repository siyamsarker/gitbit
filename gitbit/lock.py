"""
Exclusive run lock for a gitbit working directory.

Two gitbit processes working on the same mirrors_dir (for example a cron job
overlapping a manual run) would fetch and push the same bare repositories at
the same time, which causes git lock failures and can corrupt mirrors.
run_lock() takes an exclusive, non-blocking flock on '<directory>/.gitbit.lock'
for the duration of a command. The lock is released automatically when the
process exits, even if it crashes, so a stale lock file never blocks a run.
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from .exceptions import LockError

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows has no fcntl
    fcntl = None  # type: ignore[assignment]

LOCK_FILE_NAME = ".gitbit.lock"


@contextmanager
def run_lock(directory: str) -> Iterator[None]:
    """Hold an exclusive lock on `directory` while the with-block runs.

    Args:
        directory: The mirrors (or work) directory to lock. Created if missing.

    Raises:
        LockError: If another process already holds the lock.
    """
    Path(directory).mkdir(parents=True, exist_ok=True)
    path = os.path.join(directory, LOCK_FILE_NAME)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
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
