"""Run `gitbit migrate` against in-memory GitLab servers whose exports never finish.

Used by tests/test_interrupt_real.py as a real process that receives SIGINT /
SIGTERM:  python -m tests.interrupt_harness <directory>

Two projects, --parallel 1. The export of the first project stays 'started'
forever and writes <directory>/exporting while it is polled, so the test knows
when to send the signal. Nothing here talks to a network.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Any

from gitbit import cli, migrate
from gitbit.gitlab_api import Version
from tests.fake_gitlab import FakeGitLab


def main(directory: str) -> None:
    base = Path(directory)
    os.environ["OLD_T"] = "glpat-harness-old"
    os.environ["NEW_T"] = "glpat-harness-new"
    config = base / "migrate.json"
    config.write_text(
        json.dumps(
            {
                "global": {"work_dir": str(base / "work"), "poll_interval": 1, "parallel": 1},
                "gitlab": {
                    "source": {"url": "https://old.example.com", "token_env": "OLD_T"},
                    "dest": {"url": "https://new.example.com", "token_env": "NEW_T"},
                },
                "projects": [{"source_path": "g/one"}, {"source_path": "g/two"}],
            }
        )
    )
    src, dst = FakeGitLab("19.4.10"), FakeGitLab("19.6.1")
    for path in ("g/one", "g/two"):
        src.set(src.add_project(path), "wikis", [])
    dst.namespaces.add("g")
    marker = base / "exporting"

    def export_status(project_id: int) -> str:
        marker.write_text(str(project_id))
        return "started"  # never finishes

    src.export_status = export_status  # type: ignore[method-assign]
    migrate._ls = lambda url, auth, timeout, **kw: {"refs/heads/main": "a" * 40}  # type: ignore

    def build_context(cfg: Any, **kwargs: Any) -> migrate.MigrationContext:
        versions = Version(19, 4, 10), Version(19, 6, 1)
        return migrate.MigrationContext(
            cfg, src, dst, *versions, clock=time.monotonic  # type: ignore[arg-type]
        )

    cli.build_context = build_context  # type: ignore[assignment]
    cli.main(["migrate", "-c", str(config), "--yes", "--parallel", "1"])


if __name__ == "__main__":
    main(sys.argv[1])
