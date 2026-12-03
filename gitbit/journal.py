"""
Per-project migration journal: what `gitbit migrate` has done for a project.

One file per project, '<work_dir>/journal/<name>.json' (mode 0600, written
with fsutil.atomic_write; the directory is 0700). It is written at every
stage boundary, so a failed or interrupted run leaves an exact record:

  {
    "version": 1,
    "name": "group__app", "source_path": "group/app", "target_path": "group/app",
    "source_url": "https://old.example.com", "dest_url": "https://new.example.com",
    "status": "failed",                  # running | failed | interrupted | succeeded
    "stages": ["snapshot", "export", "import_started", "import"],
    "failed_stage": "verify",
    "error": "verification failed: ...",
    "snapshot": {"repo_refs": {...}, "wiki_refs": {...}, "last_event_id": 812},
    "archive": "/.../exports/group__app-20261125T101500.tar.gz",
    "archive_sha256": "9f2c...",
    "archive_time": 1795682100.5,        # when it was downloaded (Unix time)
    "dest_precreated": true,             # the destination existed before gitbit imported
    "dest_name": "App",                  # the name it must keep (null: gitbit created it)
    "imported": {"4711": "2026-11-25T10:20:01.000Z"},   # project id -> created_at
    "uploads": [4711],                   # uploads whose import is not confirmed ended
    "dest_refs": {"repo": {...}, "wiki": {...}},   # the destination right after the import
    "updated_at": "2026-11-25T10:31:09"
  }

`imported` holds the destination project gitbit's last completed import
created and every upload since, each with its created_at (the upload's,
which the finished project keeps). A destination project at the target path
whose ID AND created_at are listed there is gitbit's own import (owns());
migrate may then re-run the project without --force-overwrite, unless the
journal says the migration succeeded (the project may be in use).
--force-overwrite keeps that entry until a new import has replaced the
project, so an interrupted forced run can be finished with --retry-failed.
`uploads` lists the uploads whose import was not seen to end: a rerun first
waits for each of them (an overwrite import runs in a new project at a
temporary path, so the target path does not show it yet) and never uploads
again while one may still be running; a failed one is deleted if it is
provably gitbit's own (migrate._discard_failed_upload).

`dest_refs` holds the destination's refs that the git parity step can change
(outside exclude_refs), listed right after gitbit's import finished, for the
repository ("repo") and the wiki ("wiki") the parity step pushes. A rerun
that resumes at the parity step pushes without the deletion guard only while
every destination ref still holds a value gitbit wrote (migrate.
_check_destination_unchanged). A rerun that would export and import again
over that import (the source changed) first needs the same, deleted refs
included (migrate.check_before_reimport); once that check passed, `dest_refs`
holds what it found, through the new upload, so a rerun after a new export or
import that did not finish checks again; if only a later run sees that import
finish, it checks against this record plus the new snapshot. The listing right
after a finished import replaces it. None: not recorded (a first or forced
import was finished by a later run's wait or is still pending, listing the
destination right after the import failed, or the journal is older than this
field); the parity push then keeps the deletion guard, and a new export over a
finished import is refused.

A journal is only used for the migration it was written for: its source and
target paths and both server URLs must match the configuration (mismatch()),
and its name is the file's, never the content's. migrate, preflight and
verify all read it through load_journal_for(), which applies that rule.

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

from .exceptions import ForeignJournalError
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
    archive_time: Optional[float] = None
    dest_precreated: Optional[bool] = None
    dest_name: Optional[str] = None
    imported: dict[str, Optional[str]] = field(default_factory=dict)
    uploads: list[int] = field(default_factory=list)
    dest_refs: Optional[dict[str, dict[str, str]]] = None
    source_url: str = ""
    dest_url: str = ""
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
        self.archive_time = None
        self.dest_refs = None

    def record_import(self, project: dict[str, Any]) -> None:
        """Remember a destination project gitbit's import created (ID, created_at)."""
        self.imported[str(project["id"])] = project.get("created_at")

    def owns(self, dest: Optional[dict[str, Any]]) -> bool:
        """True if `dest` is a project gitbit's own import created: the same ID AND
        the same created_at (a missing created_at on either side is not a match)."""
        if not dest:
            return False
        created = self.imported.get(str(dest.get("id")))
        return created is not None and created == dest.get("created_at")

    def mismatch(
        self, source_path: str, target_path: str, source_url: str, dest_url: str
    ) -> list[str]:
        """How this journal differs from the migration it is about to be used for."""
        expected = {
            "source_path": source_path,
            "target_path": target_path,
            "source_url": source_url,
            "dest_url": dest_url,
        }
        return [
            f"{key} {getattr(self, key)!r} (config: {value!r})"
            for key, value in expected.items()
            if getattr(self, key) != value
        ]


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
        if journal.dest_name is not None and not isinstance(journal.dest_name, str):
            raise ValueError("unexpected format")
        if not isinstance(journal.uploads, list) or not all(
            isinstance(u, int) and not isinstance(u, bool) for u in journal.uploads
        ):
            raise ValueError("unexpected format")
        if journal.dest_refs is not None and not _valid_dest_refs(journal.dest_refs):
            raise ValueError("unexpected format")
        journal.name = name  # the file's name, never the content's
        return journal
    except (OSError, ValueError, TypeError) as e:
        logger.warning("Ignoring unreadable migration journal %s (%s)", path, e)
        return None


def load_journal_for(
    work_dir: str,
    name: str,
    *,
    source_path: str,
    target_path: str,
    source_url: str,
    dest_url: str,
) -> Optional[Journal]:
    """Read a project's journal for the migration it is about to be used for.

    The one rule migrate, preflight and verify share: a journal counts only
    for the migration it was written for (mismatch()). One written for other
    paths or servers is never gitbit's record of this migration, whatever
    the destination holds.

    Returns:
        The journal, or None if there is none or it cannot be read (load_journal).

    Raises:
        ForeignJournalError: The journal belongs to another migration; the
                             message names its path and every difference.
    """
    journal = load_journal(work_dir, name)
    if journal is None:
        return None
    differences = journal.mismatch(source_path, target_path, source_url, dest_url)
    if differences:
        raise ForeignJournalError(
            f"the journal {journal_path(work_dir, name)} belongs to another migration "
            f"({'; '.join(differences)}); move it away to migrate {source_path} from scratch"
        )
    return journal


def _valid_dest_refs(value: object) -> bool:
    """True for {kind: {ref: sha}}, every key and value a string."""
    return isinstance(value, dict) and all(
        isinstance(kind, str)
        and isinstance(refs, dict)
        and all(isinstance(r, str) and isinstance(s, str) for r, s in refs.items())
        for kind, refs in value.items()
    )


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
