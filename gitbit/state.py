"""
Persistent sync state for gitbit.

This module manages a JSON state file that records the outcome of every
sync/import/export operation. The state file is stored at:

    ~/.gitbit/state.json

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

Concurrent runs
---------------
The run lock (lock.run_lock) is per mirrors_dir / work_dir, so two runs with
different configs, or migrate next to sync-all, can save at the same time.
save_state() therefore writes only the entries it is given: under an
exclusive lock on the sibling 'state.lock' (lock.wait_lock: 0600, never
through a symlink) it re-reads the file, merges those entries and writes the
result. Neither run loses the other's results (before, the last writer won).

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
import os
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .exceptions import GitMirrorError
from .fsutil import atomic_write, resolve_trusted, secure_mkdir
from .lock import wait_lock
from .redact import clean

if TYPE_CHECKING:
    from .sync import RepoResult

logger = logging.getLogger(__name__)

# Default location for the persistent state file.
STATE_FILE = Path.home() / ".gitbit" / "state.json"

# Seconds save_state() waits for another gitbit process to finish its own save
# (which takes milliseconds) before giving up and logging an error.
_LOCK_TIMEOUT = 30.0


def load_state(path: Path = STATE_FILE) -> dict[str, Any]:
    """Load the gitbit state file from disk.

    Returns an empty state skeleton if the file does not exist or its
    contents cannot be parsed as valid JSON. This makes the function safe
    to call on a fresh system where no state has been recorded yet.

    Every stored ``last_error`` string is passed through ``redact.clean()``:
    entries written by older versions may contain credentials.

    Args:
        path: Filesystem path to the state JSON file. Defaults to STATE_FILE.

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


def save_state(update: dict[str, Any], path: Path = STATE_FILE) -> None:
    """Merge the repo entries of `update` into the state file (mode 0600).

    `update` holds only the entries this run produced ({"repos": {name: entry}},
    e.g. built with record_results() on an empty dict). Under an exclusive lock
    on '<dir>/<stem>.lock' (state.lock; lock.wait_lock, at most _LOCK_TIMEOUT
    seconds) the current file is read again (load_state), the entries are
    merged in and the result is written with fsutil.atomic_write(), so a crash
    during the write can never leave the file partially written, a symlink at
    `path` is refused, and entries other runs saved in the meantime are kept.
    The parent directory is created (0700) if it does not yet exist.

    A failure is logged, not raised: the batch has already run, and its
    results are still shown in the summary.

    Args:
        update: {"repos": {...}} with the entries to write. JSON-serialisable.
        path:   Destination path. Defaults to STATE_FILE.
    """
    try:
        # The directory is resolved once ($HOME may be a trusted link); the
        # file names themselves are never followed.
        parent = secure_mkdir(resolve_trusted(path.parent))
        target = Path(parent) / path.name
        with wait_lock(os.path.join(parent, f"{path.stem}.lock"), _LOCK_TIMEOUT):
            state = load_state(target)
            state["repos"].update(update.get("repos", {}))
            # 0600: the state file holds repo names and error details.
            atomic_write(target, json.dumps(state, indent=2))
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
