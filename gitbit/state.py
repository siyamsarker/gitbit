"""
Persistent sync state for gitbit.

This module manages a JSON state file that records the outcome of every
sync/import/export operation. There is one per data directory
(state_path()):

    <mirrors_dir>/.gitbit-state.json   sync-all, import-all, export-all
    <work_dir>/.gitbit-state.json      migrate

so two configs with a repository of the same name never mix their results.
Earlier releases (0.5.0 and before) kept one ~/.gitbit/state.json for every
config and command; it is no longer read. Repository and project names cannot start with '.'
(config.py), so the file never collides with a mirror.

It is read before each batch command to support --retry-failed (which re-runs
only repos that failed last time), and updated as each repository (or migrate
project) finishes, so a crash (SIGKILL, OOM, reboot) loses only the results of
the ones still running; the never-started ones are recorded at the end.

State file format
-----------------
{
  "repos": {
    "ProjectA": {
      "last_sync_at": "2026-05-08T10:30:12",
      "last_sync_status": "success",
      "last_error": null,
      "last_command": "sync-all"
    },
    "RepoB": {
      "last_sync_at": "2026-05-08T10:31:05",
      "last_sync_status": "failed",
      "last_error": "Connection timed out after 300s",
      "last_command": "sync-all"
    }
  }
}

last_sync_status is "success", "failed" or "interrupted" (Ctrl-C / SIGTERM
stopped the run before the repo finished, or before it started);
--retry-failed selects the failed and the interrupted ones.

Atomic, private writes
----------------------
save_state() uses fsutil.atomic_write(): a new temporary file (unique name,
mode 0600) is written and fsync-ed, then renamed over the real file, so a
crash mid-write never leaves a corrupt state file and a symlink at the state
path is never written through. The directory is resolved once with
fsutil.resolve_trusted() and created with fsutil.secure_mkdir() (0700).

One writer per file
-------------------
Every command that writes a state file (sync-all, import-all, export-all,
migrate) loads it, runs and saves it while holding that directory's run
lock (lock.run_lock on mirrors_dir / work_dir). No other process can write
the same file meanwhile, so save_state() simply writes the whole state the
command holds; nothing needs to be re-read or merged.

Credentials in old entries
--------------------------
gitbit 0.3.x stored raw error output in last_error, which could include
credentials embedded in a remote URL. load_state() passes every stored
last_error through redact.clean() (terminal control sequences removed, then
URL credentials and registered secrets masked), and the cleaned value is
persisted by the next save_state(). record_results() applies clean() to new
errors too: error text may come from a server.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .exceptions import GitMirrorError
from .fsutil import atomic_write, resolve_trusted, secure_mkdir
from .redact import clean

if TYPE_CHECKING:
    from .sync import RepoResult

logger = logging.getLogger(__name__)

# Name of the state file inside a data directory (mirrors_dir or work_dir).
STATE_FILE_NAME = ".gitbit-state.json"


def state_path(directory: str) -> Path:
    """The state file of a data directory: '<directory>/.gitbit-state.json'."""
    return Path(directory) / STATE_FILE_NAME


def load_state(path: Path) -> dict[str, Any]:
    """Load the gitbit state file from disk.

    Returns an empty state skeleton if the file does not exist or its
    contents cannot be parsed as valid JSON. This makes the function safe
    to call on a fresh system where no state has been recorded yet.

    Every stored ``last_error`` string is passed through ``redact.clean()``:
    entries written by older versions may contain credentials.

    Args:
        path: Filesystem path to the state JSON file (state_path()).

    Returns:
        A dict with at least a ``"repos"`` key mapping repo names to their
        last-sync metadata. If the file is absent or corrupt, returns
        ``{"repos": {}}``.
    """
    empty: dict[str, Any] = {"repos": {}}
    if not path.exists():
        return empty
    try:
        with path.open(encoding="utf-8") as fh:
            data = json.load(fh)
        # Guard against a file that is valid JSON but has the wrong shape.
        if not isinstance(data, dict) or not isinstance(data.get("repos"), dict):
            logger.warning("State file at %s has unexpected format; resetting.", path)
            return empty
        for info in data["repos"].values():
            if isinstance(info, dict) and isinstance(info.get("last_error"), str):
                info["last_error"] = clean(info["last_error"])
        return data
    except (json.JSONDecodeError, OSError) as exc:
        logger.warning("Could not read state file %s (%s); starting fresh.", path, exc)
        return empty


def save_state(state: dict[str, Any], path: Path) -> None:
    """Write `state` to the state file (mode 0600), replacing it atomically.

    The caller holds the directory's run lock (see "One writer per file"), so
    `state` - the file as loaded at the start, plus this run's results - is
    the whole truth. fsutil.atomic_write() writes a new file, fsyncs it and
    renames it into place, so a crash during the write can never leave the
    file partially written, and a symlink at `path` is refused. The parent
    directory is created (0700) if it does not yet exist.

    A failure is logged, not raised: the batch has already run, and its
    results are still shown in the summary.

    Args:
        state: {"repos": {...}}. JSON-serialisable.
        path:  Destination path (state_path()).
    """
    try:
        # The directory is resolved once (it may be reached through a trusted
        # link); the file name itself is never followed.
        parent = secure_mkdir(resolve_trusted(path.parent))
        # 0600: the state file holds repo names and error details.
        atomic_write(Path(parent) / path.name, json.dumps(state, indent=2))
    except (OSError, GitMirrorError) as exc:
        logger.error("Failed to save state file %s: %s", path, exc)


def record_results(state: dict[str, Any], results: list["RepoResult"], command: str) -> None:
    """Update the state dict in-place with the results of the latest batch run.

    For each RepoResult in ``results``, writes (or overwrites) the entry for
    that repo under ``state["repos"]``. The timestamp is set to the current
    local time in ISO-8601 format (seconds precision, no timezone suffix).

    This function mutates ``state`` directly; call ``save_state()`` afterwards
    to persist the changes to disk.

    Args:
        state:   The state dict as returned by ``load_state()``. Modified in-place.
        results: List of RepoResult objects from ``run_parallel()`` or a direct
                 sync/import/export call.
        command: The CLI command name that produced these results
                 (e.g. ``"sync-all"``). Stored verbatim in the state entry.
    """
    repos = state.setdefault("repos", {})
    now = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    for result in results:
        status = "success" if result.success else "failed"
        if not result.success and getattr(result, "interrupted", False):
            status = "interrupted"
        repos[result.name] = {
            "last_sync_at": now,
            "last_sync_status": status,
            "last_error": None if result.success else clean(result.message),
            "last_command": command,
        }


def get_failed_repos(state: dict[str, Any]) -> list[str]:
    """Return the names of all repos whose last sync ended in failure.

    Reads ``state["repos"]`` and collects every repo name where
    ``last_sync_status`` is ``"failed"`` or ``"interrupted"`` (the run was
    stopped with Ctrl-C / SIGTERM before the repo finished or started), in
    the order the keys appear in the state dict.

    Args:
        state: The state dict as returned by ``load_state()``.

    Returns:
        A list of repo name strings. Returns an empty list if no repos have
        a recorded failure or if the state has no entries at all.
    """
    return [
        name
        for name, info in state.get("repos", {}).items()
        if isinstance(info, dict) and info.get("last_sync_status") in ("failed", "interrupted")
    ]
