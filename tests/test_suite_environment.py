"""The suite's own environment does not depend on the runner's (tests/conftest.py)."""

from __future__ import annotations

import os
from pathlib import Path


def test_the_suite_runs_under_umask_022(tmp_path: Path) -> None:
    """Review I1: under Debian's umask 002 (useradd / su) 46 tests failed because the
    directories they created were group-writable."""
    current = os.umask(0o022)
    os.umask(current)
    assert current == 0o022
    made = tmp_path / "d"
    made.mkdir()
    assert made.stat().st_mode & 0o022 == 0
