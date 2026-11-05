"""Tests for gitbit.lock."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from gitbit.exceptions import LockError, UnsafePathError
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

    def test_refused_attempt_never_truncates_the_holders_pid(self, tmp_path: Path) -> None:
        lock = tmp_path / LOCK_FILE_NAME
        with run_lock(str(tmp_path)):
            held = lock.read_text()
            assert held == f"{os.getpid()}\n"
            with pytest.raises(LockError):
                with run_lock(str(tmp_path)):
                    pass  # pragma: no cover - never entered
            assert lock.read_text() == held

    def test_new_directories_are_owner_only(self, tmp_path: Path) -> None:
        target = tmp_path / "a" / "mirrors"
        old = os.umask(0o022)
        try:
            with run_lock(str(target)):
                pass
        finally:
            os.umask(old)
        assert stat.S_IMODE(target.stat().st_mode) == 0o700
        assert stat.S_IMODE(target.parent.stat().st_mode) == 0o700

    def test_symlinked_lock_file_refused_and_target_unchanged(self, tmp_path: Path) -> None:
        victim = tmp_path / "victim.txt"
        victim.write_text("original")
        mirrors = tmp_path / "mirrors"
        mirrors.mkdir()
        (mirrors / LOCK_FILE_NAME).symlink_to(victim)
        with pytest.raises(UnsafePathError, match="symbolic link"):
            with run_lock(str(mirrors)):
                pass  # pragma: no cover - never entered
        assert victim.read_text() == "original"

    def test_symlinked_directory_refused(self, tmp_path: Path) -> None:
        outside = tmp_path / "outside"
        outside.mkdir()
        link = tmp_path / "mirrors"
        link.symlink_to(outside, target_is_directory=True)
        with pytest.raises(UnsafePathError, match="symbolic link"):
            with run_lock(str(link)):
                pass  # pragma: no cover - never entered
        assert list(outside.iterdir()) == []
