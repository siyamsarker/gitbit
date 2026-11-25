"""
Per-project migration journal: what `gitbit migrate` has done for a project.

One file per project, '<work_dir>/journal/<name>.json' (mode 0600, written
with fsutil.atomic_write; the directory is 0700). It is written at every
stage boundary, so a failed or interrupted run leaves an exact record:

  {
    "version": 1,
    "name": "group__app", "source_path": "group/app", "target_path": "group/app",
    "status": "failed",                  # running | failed | interrupted | succeeded
    "stages": ["snapshot", "export", "import_started", "import"],
    "failed_stage": "verify",
    "error": "verification failed: ...",
    "snapshot": {"repo_refs": {...}, "wiki_refs": {...}, "last_event_id": 812},
    "archive": "/.../exports/group__app-20261125T101500.tar.gz",
    "archive_sha256": "9f2c...",
    "dest_precreated": true,             # the destination existed before gitbit imported
    "imported": {"4711": "2026-11-25T10:20:01.000Z"},   # project id -> created_at
    "updated_at": "2026-11-25T10:31:09"
  }

`imported` holds every destination project ID gitbit's import created or
finished as (the upload's and the final one; GitLab may finish an overwrite
under another ID), each with its created_at. A destination project at the
target path whose ID and created_at are listed there is gitbit's own import
(owns()); migrate may then re-run the project without --force-overwrite,
unless the journal says the migration succeeded (the project may be in use).

Stages, in order: snapshot, export, import_started (the archive was
uploaded), import (GitLab finished it without failed relations), parity,
verify, freeze. Error text is passed through redact.clean() before it is
stored.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime
from typing import Any, Optional

from .fsutil import atomic_write
from .redact import clean

logger = logging.getLogger(__name__)

JOURNAL_DIR = "journal"
_VERSION = 1

STAGES = ("snapshot", "export", "import_started", "import", "parity", "verify", "freeze")


@dataclass
class Journal:
    """The journal of one project (see the module docstring)."""

    name: str
    source_path: str
    target_path: str
    status: str = "running"
    stages: list[str] = field(default_factory=list)
    failed_stage: Optional[str] = None
    error: Optional[str] = None
    snapshot: Optional[dict[str, Any]] = None
    archive: Optional[str] = None
    archive_sha256: Optional[str] = None
    dest_precreated: Optional[bool] = None
    imported: dict[str, Optional[str]] = field(default_factory=dict)
    updated_at: str = ""

    def done(self, stage: str) -> bool:
        """True if `stage` was completed."""
        return stage in self.stages

    def complete(self, stage: str) -> None:
        """Record `stage` as completed."""
        if stage not in self.stages:
            self.stages.append(stage)

    def restart(self) -> None:
        """Forget the completed stages (a new export is needed); keep ownership."""
        self.stages = []
        self.snapshot = None
        self.archive = self.archive_sha256 = None

    def record_import(self, project: dict[str, Any]) -> None:
        """Remember a destination project gitbit's import created (ID, created_at)."""
        self.imported[str(project["id"])] = project.get("created_at")

    def owns(self, dest: Optional[dict[str, Any]]) -> bool:
        """True if `dest` is a project gitbit's own import created (same ID and created_at)."""
        if not dest or str(dest.get("id")) not in self.imported:
            return False
        created = self.imported[str(dest["id"])]
        return created is None or created == dest.get("created_at")


def journal_path(work_dir: str, name: str) -> str:
    """'<work_dir>/journal/<name>.json'."""
    return os.path.join(work_dir, JOURNAL_DIR, f"{name}.json")


def load_journal(work_dir: str, name: str) -> Optional[Journal]:
    """Read a project's journal; None if there is none or it cannot be used.

    A file that is not valid JSON or has the wrong shape is ignored with a
    warning (gitbit then behaves as if it had never run the project, so it
    refuses to overwrite a destination with data).
    """
    path = journal_path(work_dir, name)
    if os.path.islink(path) or not os.path.isfile(path):
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict) or data.get("version") != _VERSION:
            raise ValueError("unexpected format")
        known = {f.name for f in fields(Journal)}
        journal = Journal(**{k: v for k, v in data.items() if k in known})
        if not isinstance(journal.stages, list) or not isinstance(journal.imported, dict):
            raise ValueError("unexpected format")
        return journal
    except (OSError, ValueError, TypeError) as e:
        logger.warning("Ignoring unreadable migration journal %s (%s)", path, e)
        return None


def save_journal(journal_dir: str, journal: Journal) -> None:
    """Write a journal into journal_dir (an existing private directory), mode 0600.

    Raises:
        UnsafePathError: If the file is a symbolic link or cannot be written.
    """
    journal.updated_at = datetime.now().isoformat(timespec="seconds")
    if journal.error is not None:
        journal.error = clean(journal.error)
    payload = dict(asdict(journal), version=_VERSION)
    atomic_write(os.path.join(journal_dir, f"{journal.name}.json"), json.dumps(payload, indent=2))
