"""Tests for gitbit.lock."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from gitbit.exceptions import LockError
from gitbit.lock import LOCK_FILE_NAME, run_lock


class TestRunLock:
    def test_creates_directory_and_lock_file(self, tmp_path: Path) -> None:
        target = tmp_path / "new" / "mirrors"
        with run_lock(str(target)):
            lock = target / LOCK_FILE_NAME
            assert lock.exists()
            assert oct(lock.stat().st_mode & 0o777) == "0o600"

    def test_lock_is_reentrant_after_release(self, tmp_path: Path) -> None:
        with run_lock(str(tmp_path)):
            pass
        with run_lock(str(tmp_path)):
            pass

    def test_second_process_is_refused(self, tmp_path: Path) -> None:
        code = (
            "import sys; sys.path.insert(0, sys.argv[2]);"
            "from gitbit.lock import run_lock; from gitbit.exceptions import LockError\n"
            "try:\n"
            "    with run_lock(sys.argv[1]): print('acquired')\n"
            "except LockError: print('locked')\n"
        )
        repo_root = str(Path(__file__).resolve().parents[1])
        with run_lock(str(tmp_path)):
            out = subprocess.run(
                [sys.executable, "-c", code, str(tmp_path), repo_root],
                capture_output=True,
                text=True,
                check=True,
                env={"PYTHONDONTWRITEBYTECODE": "1"},
            ).stdout.strip()
        assert out == "locked"

    def test_same_process_second_lock_raises(self, tmp_path: Path) -> None:
        # flock locks belong to the open file description, so a second open()
        # in the same process is refused too.
        with run_lock(str(tmp_path)):
            with pytest.raises(LockError, match="Another gitbit run"):
                with run_lock(str(tmp_path)):
                    pass
