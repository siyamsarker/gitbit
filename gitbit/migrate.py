"""
GitLab → GitLab project migration orchestration.

For each project, migrate_project() runs these steps and stops at the first
failure (the failure is recorded; nothing is assumed to have worked):

  1. Resolve   — source project exists; destination group exists; LFS usage
                 on the source matches the project's 'lfs' setting.
  2. Snapshot  — every source ref (repo and wiki) and the newest project event
                 (every push, comment, issue/MR action creates an event).
  3. Guard     — an existing destination project is only overwritten when it
                 is empty (no refs in its repository or wiki, no issues
                 or merge requests; e.g. created by the user beforehand
                 with the same name and path), when
                 the project's journal shows it is gitbit's own unfinished
                 import, or with --force-overwrite.
  4. Export    — schedule, wait, stream the archive to disk (kept as a
                 backup), check its integrity, and check its git bundle has
                 exactly the source branches and tags from the snapshot. An
                 export still running on the source (e.g. from an
                 interrupted run) is waited for and never used; this run's
                 own export is scheduled after it ends (_schedule_export).
  5. Import    — upload; overwrite=true only over the existing project the
                 guard approved, after looking it up again
                 (_check_target_unchanged), with a unique temporary name (see
                 temporary_name(): the finished project takes the existing
                 project's name). A new project is uploaded with
                 overwrite=false, so GitLab refuses a path someone took
                 meanwhile. Then wait, and fail on any
                 failed relation reported by GitLab. A failed upload that is
                 provably gitbit's own is deleted (_discard_failed_upload).
  6. Parity    — mirror the repo (and wiki) from source to destination with
                 the git engine (LFS first, forced refs, prune, hidden refs
                 excluded); a repository or wiki without refs is skipped.
                 During a freeze this changes nothing. The destination's
                 refs right after the import are recorded in the journal; a
                 rerun that resumes here stops if any of them was added or
                 moved since (_check_destination_unchanged).
  7. Verify    — verify.api_checks() plus SHA-by-SHA ref comparison.
  8. Freeze    — take the snapshot again; any new ref change or new event on
                 the source fails the project ("source modified during migration").

Every completed step is recorded in the project's journal (journal.py). A
rerun of a failed or interrupted project resumes where it is safe: at the
parity step when gitbit's import finished and the source is unchanged, by
waiting for an import GitLab is still running, by re-using the export
archive when its SHA-256 matches (and it is younger than max_archive_age),
or by exporting again when the source changed. Exporting and importing
again over gitbit's own finished import replaces everything done on the
destination since, so it first needs the destination's refs unchanged
since that import (check_before_reimport; without a record it refuses). An
upload whose import was not seen to end is always waited for first
(_settle_uploads): a second import never starts while one may run.
--force-overwrite restarts the
project from the export, keeping gitbit's ownership of the destination
recorded until a new import replaced it. Every failure message names the
exact command to run.

Ctrl-C / SIGTERM (cancel.py) stops a project at the next stage or status
poll; it is recorded as interrupted.

Local layout (work_dir, every directory 0700 via fsutil.secure_mkdir):

  exports/<name>-<time>.tar.gz   export archives (0600); after a project's success
                                 keep_exports decides which stay (_prune_exports)
  reports/<name>.json            verification reports (0600)
  journal/<name>.json            per-project journal (0600, journal.py)
  mirrors/<name>                 repository mirror used by the parity step
  mirrors/.wikis/<name>          wiki mirror; gitbit < 0.5 used
                                 mirrors/<name>__wiki, which is also the
                                 mirror directory of a project named
                                 '<path>__wiki'. Names never start with '.',
                                 so '.wikis' cannot collide. A legacy wiki
                                 mirror is moved once (_adopt_legacy_wiki).
"""

from __future__ import annotations

import hashlib
import logging
import math
import os
import re
import secrets
import shlex
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, Callable, Iterable, Optional

from pydantic import ValidationError

from . import cancel, git_ops
from .archive import check_archive
from .auth import build_auth_env, child_env, safe_url
from .config import (
    MigrationConfig,
    MigrationProject,
    RepoConfig,
    format_validation_error,
    is_gitbit_owned,
)
from .exceptions import (
    ForeignJournalError,
    GitLabAPIError,
    GitMirrorError,
    GitOperationError,
    MigrationError,
    OperationCancelled,
    RemoteNotFoundError,
    UnsafePathError,
)
from .fsutil import remove_stale_file, restrict_file, secure_mkdir, size_text
from .gitlab_api import MAX_SIZE, GitLabClient, Version
from .journal import JOURNAL_DIR, Journal, load_journal_for, save_journal
from .redact import clean, truncate
from .sync import RepoResult, sync_repo
from .verify import (
    Check,
    VerifyReport,
    api_checks,
    compare_refs,
    fsck_check,
    is_excluded,
    write_report,
)

logger = logging.getLogger(__name__)

# While an older export file exists GitLab reports it as 'finished' until the
# new export is picked up; poll quickly for this long to observe the switch.
_EXPORT_SWITCH_WINDOW = 30.0

# An export that has not started after this long is treated as failed.
_EXPORT_START_TIMEOUT = 600.0

# Allowed clock difference between the GitLab API node and the node that
# writes export files when judging whether an archive is fresh.
_CLOCK_SKEW = 120.0

# export_status values (GET /projects/:id/export; docs.gitlab.com/api/
# project_import_export, and app/models/project.rb export_status, which also
# returns 'failed'): none, queued, started, finished, failed,
# regeneration_in_progress. These mean an export job is queued or running.
_EXPORT_RUNNING = ("queued", "started", "regeneration_in_progress")

# GitLab refuses POST /projects/:id/export while an export of the project by
# the same user is queued or started: HTTP 400 "An export is already running
# or queued for this project. Please try again once it's done."
# (lib/api/project_export.rb rescues Project::ExportAlreadyInProgress, raised
# by app/models/project.rb check_duplicate_export!; lab: 18.11 -> 19.1).
_EXPORT_ALREADY_RUNNING = "an export is already running or queued"

# Download attempts for a finished export archive.
_DOWNLOAD_ATTEMPTS = 3

# Directory inside mirrors_dir that holds wiki mirrors ('<mirrors>/.wikis/<name>').
WIKI_DIR = ".wikis"

# Suffix gitbit < 0.5 used for wiki mirrors ('<mirrors>/<name>__wiki').
_LEGACY_WIKI_SUFFIX = "__wiki"

# The unique name an overwrite upload is sent with (temporary_name()).
_TEMPORARY_NAME_PREFIX = "gitbit-import-"
_TEMPORARY_NAME_RE = re.compile(r"gitbit-import-[0-9a-f]{16}(?: |$)")
# GitLab's limit on a project name (app/models/project.rb: length maximum 255).
_PROJECT_NAME_MAX = 255

# An export archive's name after the project's name: '-<YYYYmmddTHHMMSS>.tar.gz'
# (export_project). ASCII digits only ([0-9], not \d, which matches any Unicode digit).
ARCHIVE_SUFFIX = r"-[0-9]{8}T[0-9]{6}\.tar\.gz"

# Where GitLab puts an overwrite import until it finishes: '<target path>-<32 hex>'.
_UPLOAD_SUFFIX_RE = r"-[0-9a-f]{32}"


def temporary_name(path: str) -> str:
    """A unique project name for an overwrite upload: 'gitbit-import-<16 hex> <path>'.

    GitLab before 19.6 (lab: 19.1.10) fails an overwrite import sent without
    a name whenever the archive's project name is the existing project's
    ("Validation failed: Project namespace name has already been taken"), and
    refuses one sent with that name at once (HTTP 400); a unique name imports
    on 19.1 and 19.6, and the finished project takes the existing project's
    name. GitLab's project name rules (docs.gitlab.com/user/reserved_names,
    lib/gitlab/regex.rb project_name_regex): letters, digits, emoji, '_',
    '.', '+', '-' and spaces, starting with a letter, digit, emoji or '_' -
    no parentheses - and at most 255 characters. A project path only holds
    letters, digits, '_', '.' and '-', so the name is valid for any path.
    """
    token = secrets.token_hex(8)
    return f"{_TEMPORARY_NAME_PREFIX}{token} {path}"[:_PROJECT_NAME_MAX]


def is_temporary_name(name: str) -> bool:
    """True if `name` is one temporary_name() makes."""
    return bool(_TEMPORARY_NAME_RE.match(name))


def is_upload_path(target_path: str, path: str) -> bool:
    """True if `path` is where GitLab puts an overwrite import of `target_path`
    until it finishes: '<target path>-<32 lowercase hex digits>' (lab, 19.1 and
    19.6), in the same namespace.

    The target part is compared ignoring ASCII case (same_path); the suffix
    must be exactly GitLab's lowercase hex.
    """
    head, suffix = path[: len(target_path)], path[len(target_path) :]
    return same_path(head, target_path) and re.fullmatch(_UPLOAD_SUFFIX_RE, suffix) is not None


# A-Z -> a-z only: GitLab paths are ASCII (letters, digits, '_', '.', '-').
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def same_path(a: str, b: str) -> bool:
    """True if two GitLab project paths name the same project.

    GitLab's paths are case-insensitive and ASCII, so only A-Z are folded:
    str.casefold() would also equate e.g. the Kelvin sign (U+212A) with 'k'
    or 'ß' with 'ss', which no GitLab path can contain.
    """
    return a.translate(_ASCII_LOWER) == b.translate(_ASCII_LOWER)


@dataclass
class MigrationContext:
    """Everything a migration step needs, shared by all worker threads."""

    cfg: MigrationConfig
    src: GitLabClient
    dst: GitLabClient
    src_version: Version
    dst_version: Version
    force_overwrite: bool = False
    sleep: Callable[[float], None] = cancel.sleep  # stops at Ctrl-C / SIGTERM
    clock: Callable[[], float] = time.monotonic
    # The config file as the user named it, for the exact commands in messages.
    config_path: str = "migrate.json"
    # False: work_dir did not exist when the command checked it (preflight and
    # verify never create it), so no journal there is gitbit's: project_journal
    # reads none, even one that appears later. migrate creates and checks
    # work_dir first and keeps the default.
    read_journals: bool = True

    @property
    def work_dir(self) -> str:
        return self.cfg.global_config.work_dir

    def subdir(self, *parts: str) -> str:
        """Create (or check) a directory gitbit owns inside work_dir; return its path.

        work_dir itself is checked strictly — refused if it is shared with
        other users or owned by someone else — unless it lies in ~/.gitbit
        (the default), which gitbit owns and tightens. The subdirectories
        (exports, reports, mirrors, mirrors/.wikis) are gitbit's own: created
        0700, or tightened to owner-only if an older version or a umask-002
        system left them open; a symlink is refused (fsutil.secure_mkdir).
        """
        secure_mkdir(self.work_dir, private=is_gitbit_owned(self.work_dir))
        return secure_mkdir(os.path.join(self.work_dir, *parts), private=True)

    def path(self, *parts: str) -> str:
        """Return a path inside work_dir, creating its parent with subdir()."""
        return os.path.join(self.subdir(*parts[:-1]), parts[-1])


@dataclass
class Snapshot:
    """Source state captured before (and re-captured after) a migration."""

    repo_refs: dict[str, str]
    wiki_refs: dict[str, str]
    last_event_id: Optional[int]


@dataclass
class ProjectPlan:
    """Result of the read-only resolve step for one project."""

    source: dict[str, Any]
    dest: Optional[dict[str, Any]]
    namespace: str
    path: str
    dest_is_empty: Optional[bool] = None
    notes: list[str] = field(default_factory=list)
    # The destination namespace as GET /namespaces/:path returned it.
    dest_namespace: dict[str, Any] = field(default_factory=dict)


def _server_text(value: object) -> str:
    """Text a GitLab server sent (statuses, import_error, failed_relations), made safe
    for messages: secrets masked and terminal control sequences removed, then
    capped at redact.MAX_UNTRUSTED_TEXT (cleaned first, so the cut cannot split
    a secret into unrecognisable pieces)."""
    return truncate(clean(str(value)))


def _heads_and_tags(refs: dict[str, str]) -> dict[str, str]:
    return {r: s for r, s in refs.items() if r.startswith(("refs/heads/", "refs/tags/"))}


def _ls(
    url: str,
    auth: Any,
    timeout: int,
    *,
    exclude: Iterable[str] = (),
    follow_redirects: bool = False,
) -> dict[str, str]:
    """git ls-remote with an allowlisted environment (see auth.child_env).

    `exclude` names token variables never passed to git: both servers'
    token_env, so this process only receives `auth`'s token as GITBIT_GIT_TOKEN.
    `follow_redirects` is MigrationGlobal.git_follow_redirects.
    """
    env = build_auth_env(
        auth, child_env(exclude=exclude), url=url, follow_redirects=follow_redirects
    )
    return git_ops.ls_remote(url, env=env, timeout=timeout)


def _token_vars(ctx: MigrationContext) -> tuple[str, str]:
    """Names of both servers' token variables (excluded from every git environment)."""
    return ctx.cfg.gitlab.source.token_env, ctx.cfg.gitlab.dest.token_env


def dest_is_empty(ctx: MigrationContext, target: MigrationProject, project: dict[str, Any]) -> bool:
    """True if a destination project provably holds nothing: no refs in its
    repository or wiki (branches, tags or other refs outside exclude_refs), no
    issues and no merge requests. `project` is the destination project at
    target.target_path.

    It decides whether the project may be overwritten without --force-overwrite,
    so it fails closed: a list that cannot be read (count() None: HTTP 404)
    is not an empty list, and the project then counts as holding data.
    GitLab's empty_repo only means "no branches", so the repository and then
    the wiki are listed with git ls-remote as the parity step lists them
    (_destination_refs, strict: a repository GitLab has not created has no
    refs, but its ambiguous not-found answer counts only when the API confirms
    it), and only for a project the API already calls empty: two requests
    (more after that answer). Any ref is data, whatever the project's 'wiki'
    setting: an import replaces the wiki too. A side that cannot be read
    counts as holding data.
    """
    if not project.get("empty_repo"):
        return False
    pid = project["id"]
    where = _server_text(project.get("path_with_namespace", pid))
    for resource in ("issues", "merge_requests"):
        count = ctx.dst.count(f"/projects/{pid}/{resource}", {"state": "all", "scope": "all"})
        if count is None:
            logger.warning(
                "gitbit cannot list the %s of destination project %s (HTTP 404), so it "
                "cannot tell whether the project is empty; it counts as holding data",
                resource.replace("_", " "),
                where,
            )
            return False
        if count:
            return False
    for kind in ("repo", "wiki"):
        try:
            refs = _destination_refs(ctx, target, kind, strict=True)
        except OperationCancelled:
            raise
        except GitMirrorError as e:
            logger.warning(
                "gitbit cannot read the %s of destination project %s (%s), so it cannot "
                "tell whether the project is empty; it counts as holding data",
                "wiki" if kind == "wiki" else "repository",
                where,
                _server_text(e),
            )
            return False
        if refs:
            return False
    return True


def project_journal(ctx: MigrationContext, project: MigrationProject) -> Optional[Journal]:
    """The project's journal if it was written for this migration (its paths and
    the configured server URLs: journal.load_journal_for); None if there is none,
    or if the command found no work_dir when it checked it (ctx.read_journals).

    Raises:
        ForeignJournalError: It belongs to another migration (migrate refuses
                             the project; preflight reports it as an error).
    """
    if not ctx.read_journals:
        return None  # no work_dir at the check: nothing in it is gitbit's
    return load_journal_for(
        ctx.work_dir,
        project.name,
        source_path=project.source_path,
        target_path=project.target_path,
        source_url=ctx.cfg.gitlab.source.url,
        dest_url=ctx.cfg.gitlab.dest.url,
    )


def resolve(ctx: MigrationContext, project: MigrationProject) -> ProjectPlan:
    """Read-only checks for one project; raises MigrationError if it cannot proceed."""
    source = ctx.src.project(project.source_path, statistics=True)
    if source is None:
        raise MigrationError(f"source project '{project.source_path}' not found")
    lfs_size = (source.get("statistics") or {}).get("lfs_objects_size") or 0
    if lfs_size and not project.lfs:
        raise MigrationError(
            f"source project stores {lfs_size} bytes of Git LFS objects but lfs=false; "
            'set "lfs": true for this project'
        )
    namespace, _, path = project.target_path.rpartition("/")
    dest_namespace = ctx.dst.namespace(namespace)
    if dest_namespace is None:
        raise MigrationError(
            f"destination group '{namespace}' does not exist; create it on the new server first"
        )
    dest = ctx.dst.project(project.target_path)
    plan = ProjectPlan(
        source=source, dest=dest, namespace=namespace, path=path, dest_namespace=dest_namespace
    )
    if dest is not None:
        plan.dest_is_empty = dest_is_empty(ctx, project, dest)
    return plan


def snapshot(ctx: MigrationContext, project: MigrationProject) -> Snapshot:
    """Capture the source refs (repo and wiki) and the newest project event.

    Events are used rather than last_activity_at because GitLab updates
    last_activity_at at most about once an hour, so it can miss changes.
    """
    gl = ctx.cfg.gitlab.source
    timeout = ctx.cfg.global_config.timeout
    secrets = _token_vars(ctx)
    follow = ctx.cfg.global_config.git_follow_redirects
    repo_refs = _ls(
        gl.git_url(project.source_path),
        gl.auth(),
        timeout,
        exclude=secrets,
        follow_redirects=follow,
    )
    wiki_refs: dict[str, str] = {}
    if project.wiki:
        try:
            wiki_refs = _ls(
                gl.git_url(project.source_path, wiki=True),
                gl.auth(),
                timeout,
                exclude=secrets,
                follow_redirects=follow,
            )
        except (RemoteNotFoundError, GitOperationError):
            # GitLab has no wiki repository until the first page is created.
            # Only accept that if the API confirms the wiki has no pages.
            source = ctx.src.project(project.source_path)
            if source is None or not wiki_confirmed_empty(ctx.src, source):
                raise
    source = ctx.src.project(project.source_path)
    if source is None:
        raise MigrationError(f"source project '{project.source_path}' disappeared")
    events = ctx.src.get(f"/projects/{source['id']}/events", {"per_page": 1, "sort": "desc"})
    return Snapshot(repo_refs, wiki_refs, int(events[0]["id"]) if events else None)


class _StillRunning(MigrationError):
    """A GitLab export or import did not finish within stage_timeout (it may still run)."""


class _ImportFailed(MigrationError):
    """GitLab reported import_status 'failed' for an upload (its import ended)."""


def _wait(
    ctx: MigrationContext,
    label: str,
    poll: Callable[[], str],
    done: Callable[[str, float], bool],
    failed: Callable[[str, float], Optional[str]],
    error: type[MigrationError] = MigrationError,
) -> None:
    """Poll until done() is true; raise `error` when failed() names a reason,
    _StillRunning after stage_timeout."""
    start = ctx.clock()
    interval = ctx.cfg.global_config.poll_interval
    while True:
        cancel.check(f"while waiting for the {label}")
        status = poll()
        elapsed = ctx.clock() - start
        reason = failed(status, elapsed)
        if reason:
            raise error(f"{label} failed: {_server_text(reason)}")
        if done(status, elapsed):
            return
        if elapsed > ctx.cfg.global_config.stage_timeout:
            raise _StillRunning(
                f"{label} did not finish within {ctx.cfg.global_config.stage_timeout}s "
                f"(last status: {_server_text(status)})"
            )
        ctx.sleep(1.0 if elapsed < _EXPORT_SWITCH_WINDOW else interval)


def _export_already_running(error: GitLabAPIError, source_id: int) -> bool:
    """True only for GitLab's own refusal to schedule this project's export
    while one is queued or running: HTTP 400 to POST /projects/<source_id>/export
    whose JSON body's "message" string STARTS WITH _EXPORT_ALREADY_RUNNING
    (ignoring case).

    Matched on GitLabAPIError's structured fields (request, server_message),
    never on the exception text, which also echoes the request path and the
    whole body (another field, or a path, could contain the phrase). A body
    that is not a JSON object with a string message never matches.
    """
    message = error.server_message
    return (
        error.status == 400
        and error.request == f"POST /projects/{source_id}/export"
        and message is not None
        and message.lower().startswith(_EXPORT_ALREADY_RUNNING)
    )


def _schedule_export(
    ctx: MigrationContext, project: MigrationProject, source_id: int
) -> tuple[str, Optional[float]]:
    """Schedule this run's own export; return (export_status read just before
    scheduling it, server time of the scheduling or None).

    An export still queued or running on the source - e.g. one an
    interrupted run scheduled - makes GitLab refuse the request (HTTP 400,
    _export_already_running). gitbit then polls GET /projects/:id/export
    until that export ends (status finished, failed or none), and schedules
    its own export again (repeated if yet another export started meanwhile).
    It never downloads that earlier export: it may have started before this
    run's source snapshot, and a change between its start and the snapshot
    (an issue or comment, which the archive's bundle check cannot see) would
    be missing from the destination although the freeze check passes.
    POST /projects/:id/export first removes the user's previous export file
    (lib/api/project_export.rb remove_export_for_user), so the earlier
    export's archive is gone once this run's is scheduled; check_export()
    still rejects an archive older than the scheduling.

    The wait is bounded by stage_timeout from the first refusal and stops at
    Ctrl-C / SIGTERM (OperationCancelled). Any other API error is raised.

    Raises:
        MigrationError:     The earlier export did not end within stage_timeout.
        OperationCancelled: Interrupted while waiting.
        GitLabAPIError:     Any other failure to read the status or schedule.
    """
    g = ctx.cfg.global_config
    start: Optional[float] = None
    while True:
        before = ctx.src.export_status(source_id)
        if start is None or before not in _EXPORT_RUNNING:
            try:
                return before, ctx.src.schedule_export(source_id)
            except GitLabAPIError as e:
                if not _export_already_running(e, source_id):
                    raise
            if start is None:
                start = ctx.clock()
                logger.warning(
                    "[%s] GitLab is still running an earlier export of %s (%s); waiting for it "
                    "to end before exporting (an export that may have started before this "
                    "run's source snapshot is never used)",
                    project.name,
                    project.source_path,
                    _server_text(before),
                )
        elapsed = ctx.clock() - start
        if elapsed > g.stage_timeout:
            raise MigrationError(
                f"an export of {project.source_path} that was already queued or running on the "
                "source (e.g. started by an interrupted run) did not end within "
                f"{g.stage_timeout}s (last status: {_server_text(before)}); gitbit schedules "
                "its own export only after it ends and never uses that one (it may predate "
                "this run's source snapshot) - if it is stuck, check the source server's "
                "Sidekiq logs"
            )
        cancel.check(f"while waiting for an earlier export of {project.source_path} to end")
        ctx.sleep(1.0 if elapsed < _EXPORT_SWITCH_WINDOW else g.poll_interval)


# Project statistics (GET /projects/:id?statistics=true, sizes in bytes; see
# https://docs.gitlab.com/api/projects/) of what GitLab's export carries. Job
# artifacts, packages and the container registry are not exported, so
# storage_size, which counts them, would overstate the archive.
_EXPORTED_SIZES = (
    "repository_size",
    "wiki_size",
    "lfs_objects_size",
    "uploads_size",
    "snippets_size",
)


def statistics_size(source: dict[str, Any], keys: Iterable[str]) -> Optional[int]:
    """The sum of the `keys` of a project's statistics, in bytes; None if unknown.

    The values are server data. Only ints from 0 to gitlab_api.MAX_SIZE count;
    any other sent value (a bool, a negative or absurdly large number such as
    10**400, a string, a float) is skipped with a warning
    naming its key. The sum is then a lower bound of the real size, still
    better than no disk check at all; a sum above MAX_SIZE is MAX_SIZE (no
    disk holds it either way). null counts as not sent. None only
    when there is no statistics object or no valid value at all.
    """
    stats = source.get("statistics")
    if not isinstance(stats, dict):
        return None
    total, found, invalid = 0, False, []
    for key in keys:
        value = stats.get(key)
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_SIZE:
            invalid.append(key)
            continue
        total, found = total + value, True
    if invalid:
        logger.warning(
            "invalid project statistics ignored: %s (sizes must be whole numbers from 0 to "
            "2**63 - 1); "
            "the size estimate is a lower bound",
            ", ".join(invalid),
        )
    return min(total, MAX_SIZE) if found else None


def export_estimate(source: dict[str, Any]) -> Optional[int]:
    """The export archive's expected size in bytes from the source project's
    statistics (statistics_size of _EXPORTED_SIZES), or None if unknown.

    An estimate: the archive is compressed, but bundles and LFS objects
    hardly compress, so the sum is close to (and usually above) its size.
    """
    return statistics_size(source, _EXPORTED_SIZES)


def export_project(
    ctx: MigrationContext,
    project: MigrationProject,
    source_id: int,
    estimate: Optional[int] = None,
) -> tuple[str, Optional[float]]:
    """Export a source project and download the archive.

    `estimate` (export_estimate) is used for the free-space check before the
    download when the server sends no Content-Length.

    Returns:
        (archive path, server time when the export was scheduled or None).
    """
    before, scheduled_at = _schedule_export(ctx, project, source_id)
    saw_running = False

    def done(status: str, elapsed: float) -> bool:
        nonlocal saw_running
        if status in _EXPORT_RUNNING:
            saw_running = True
            return False
        if status != "finished":
            return False
        # With an older export present, 'finished' may still describe the old
        # file until the new job is picked up. Accept it once the new job was
        # seen running, or after the switch window; check_export() then rejects
        # the archive if its files predate scheduled_at.
        return saw_running or before != "finished" or elapsed >= _EXPORT_SWITCH_WINDOW

    def failed(status: str, elapsed: float) -> Optional[str]:
        # Like 'none', 'failed' may still describe an earlier export until this
        # run's job is seen queued or running (or the start timeout passed).
        if status == "failed" and (saw_running or elapsed > _EXPORT_START_TIMEOUT):
            return (
                "GitLab reports the export failed (check the source server's Sidekiq logs "
                "and the project's export errors)"
            )
        if status == "none" and (saw_running or elapsed > _EXPORT_START_TIMEOUT):
            return (
                "GitLab reports no export (the export job failed or never started; "
                "check the source server's Sidekiq logs)"
            )
        return None

    _wait(
        ctx,
        f"export of {project.source_path}",
        lambda: ctx.src.export_status(source_id),
        done,
        failed,
    )
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")  # ARCHIVE_SUFFIX
    archive = ctx.path("exports", f"{project.name}-{stamp}.tar.gz")
    # Archives downloaded by older versions were created with the default umask.
    exports = os.path.dirname(archive)
    for entry in os.listdir(exports):
        restrict_file(os.path.join(exports, entry))
    for attempt in range(1, _DOWNLOAD_ATTEMPTS + 1):
        try:
            size = ctx.src.download_export(source_id, archive, estimate=estimate)
            break
        except GitLabAPIError as e:
            # The finished export stays on the server, so downloading again is safe.
            if attempt == _DOWNLOAD_ATTEMPTS:
                raise
            logger.warning("[%s] Export download failed (%s); retrying", project.name, e)
            ctx.sleep(10.0 * attempt)
    logger.info("[%s] Export downloaded: %s (%s)", project.name, archive, size_text(size))
    return archive, scheduled_at


def check_export(archive: str, snap: Snapshot, scheduled_at: Optional[float]) -> None:
    """Verify archive integrity, freshness, and that its bundles match the snapshot."""
    info = check_archive(archive)
    if scheduled_at is None:
        logger.warning("Server sent no Date header; archive freshness relies on content checks")
    elif info.newest_mtime < scheduled_at - _CLOCK_SKEW:
        raise MigrationError(
            "export archive predates the export request (newest file "
            f"{datetime.fromtimestamp(info.newest_mtime).isoformat()}); GitLab returned an "
            "older export, so the new export probably failed — check the source Sidekiq logs"
        )
    for label, bundle_refs, live_refs in (
        ("repository", info.repo_refs, snap.repo_refs),
        ("wiki", info.wiki_refs, snap.wiki_refs),
    ):
        check = compare_refs(label, _heads_and_tags(live_refs), _heads_and_tags(bundle_refs), [])
        if not check.ok:
            raise MigrationError(
                f"export archive {label} does not match the source ({check.detail}); "
                "the archive is stale or incomplete"
            )


def _check_target_unchanged(
    ctx: MigrationContext, project: MigrationProject, plan: ProjectPlan
) -> None:
    """Right before an overwrite upload: the project at the target path must still
    be the one the overwrite guard approved at resolve time (plan.dest), and an
    empty one must still be empty. The export can take hours; a project another
    user or tool put there meanwhile is never replaced implicitly. This narrows
    the window to the upload itself; it cannot close it.

    Raises:
        MigrationError: The target path now holds another project or none, or the
                        approved empty project now holds data.
    """
    now = ctx.dst.project(project.target_path)
    approved = plan.dest or {}
    if now is None:
        change = "it no longer exists"
    elif str(now.get("id")) != str(approved.get("id")):
        change = f"it is now project ID {now.get('id')}, not {approved.get('id')}"
    elif plan.dest_is_empty and not dest_is_empty(ctx, project, now):
        change = "it now holds data (branches, tags, wiki pages, issues or merge requests)"
    else:
        return
    raise MigrationError(
        f"'{project.target_path}' changed on the destination while gitbit exported the "
        f"project ({_server_text(change)}); nothing was imported. A rerun checks it again"
    )


def import_project(
    ctx: MigrationContext,
    project: MigrationProject,
    plan: ProjectPlan,
    archive: str,
    journal: Journal,
) -> dict[str, Any]:
    """Import the archive into the destination and wait; return the new project.

    A new project is given the source project's name and sent with
    overwrite=false: if someone created a project at the target path after
    resolve(), GitLab refuses the upload (an HTTP 4xx answer; tests/
    fake_gitlab.py models it as HTTP 400), and the error says so. An
    existing destination project (e.g. created empty by the user beforehand,
    or gitbit's own earlier import) is looked up again first
    (_check_target_unchanged), then overwritten with a unique temporary
    name (temporary_name()): GitLab refuses the existing project's own name,
    and before 19.6 fails an upload without a name in its import job (see
    GitLabClient.import_project). The finished project takes the existing
    project's name (_restore_name() covers a GitLab that leaves the
    temporary one). The temporary name is logged (info) before the upload.

    Once the upload is accepted, the journal records the new
    project's ID and created_at, so a failed or interrupted wait leaves the
    destination recognisable as gitbit's own import. journal.dest_refs is left
    as it is: the result of check_before_reimport for the project this upload
    replaces, or None (a new or empty destination, or --force-overwrite). A
    failed import leaves that project as it was, and a later run that sees the
    import finish checks the destination against it plus the new snapshot,
    whose values the new import wrote (_check_destination_unchanged). If GitLab's import of
    the upload failed, the upload - a project at '<target path>-<hex>'
    holding a copy of the repository - is deleted when it is provably
    gitbit's own (_discard_failed_upload); what happened is added to the
    error.
    """
    if plan.dest is not None:
        _check_target_unchanged(ctx, project, plan)
        name = temporary_name(plan.path)
        # Logged so a project GitLab leaves under this name can be traced to this run.
        logger.info(
            "[%s] Importing into existing %s as temporary name %r",
            project.name,
            project.target_path,
            name,
        )
    else:
        name = str(plan.source.get("name") or plan.path)
    try:
        created = ctx.dst.import_project(
            archive,
            namespace=plan.namespace,
            path=plan.path,
            name=name,
            # Only over the project the guard approved: on the create path GitLab
            # itself refuses a path someone took after resolve().
            overwrite=plan.dest is not None,
            server_version=ctx.dst_version,
        )
    except GitLabAPIError as e:
        force = force_overwrite_command(ctx, project.source_path)
        refused = e.status is not None and 400 <= e.status < 500  # nothing was imported
        if plan.dest is None and refused and ctx.dst.project(project.target_path):
            raise MigrationError(
                f"'{project.target_path}' was created on the destination while gitbit "
                f"exported the project (it did not exist when this run checked it), so "
                f"GitLab refused the import ({e}); nothing was imported. Check that project: "
                "a rerun refuses it if it holds data"
            ) from e
        if plan.dest is None:
            raise MigrationError(
                f"import upload failed: {e}. The server may still have started the import: "
                f"check '{project.target_path}' on the destination. If it now holds a partial "
                f"import, re-run with: {force} (this destroys what is there); otherwise: "
                f"{_command(ctx, '--retry-failed')}"
            ) from e
        # An overwrite imports into a new project at '<target>-<32 hex>'; the
        # target is only replaced when that import finishes.
        preflight = " ".join(shlex.quote(a) for a in ("gitbit", "preflight", "-c", ctx.config_path))
        raise MigrationError(
            f"import upload failed: {e}. The server may still have started the import, into "
            f"a new project at '{project.target_path}-<32 hex digits>' ({preflight} lists "
            "such a project; gitbit did not record it, so delete it by hand if it is there). "
            f"Then: {_command(ctx, '--retry-failed')}. If that import finished meanwhile and "
            f"replaced '{project.target_path}', re-run with: {force} (this destroys what is "
            "there)"
        ) from e
    pid = int(created["id"])
    journal.record_import(created)
    journal.uploads.append(pid)
    journal.complete("import_started")
    _save(ctx, journal)
    try:
        dest = await_import(ctx, project, pid)
    except _ImportFailed as e:
        found: list[str] = []
        _discard_failed_upload(ctx, project, journal, pid, found)
        raise MigrationError("; ".join([str(e), *found])) from e
    journal.uploads.remove(pid)
    return dest


def await_import(ctx: MigrationContext, project: MigrationProject, pid: int) -> dict[str, Any]:
    """Wait for the import into project `pid` (an upload); return the destination project.

    With overwrite=true GitLab imports into a new project and puts it at the
    target path when the import finishes, keeping the upload's project ID. A
    different project at the target path afterwards is not gitbit's import.

    Raises:
        _ImportFailed:  GitLab reports the import failed.
        _StillRunning:  It did not finish within stage_timeout.
        MigrationError: It finished with failed relations, or the target
                        path holds no project or another project than the
                        upload.
    """
    last: dict[str, Any] = {}

    def poll() -> str:
        nonlocal last
        last = ctx.dst.import_status(pid)
        return str(last.get("import_status"))

    _wait(
        ctx,
        f"import of {project.target_path}",
        poll,
        lambda status, _: status == "finished",
        lambda status, _: (
            (last.get("import_error") or "unknown error") if status == "failed" else None
        ),
        error=_ImportFailed,
    )
    relations = last.get("failed_relations") or []
    if relations:
        detail = _server_text(
            "; ".join(
                f"{r.get('relation_name')}: {r.get('exception_class')}: "
                f"{r.get('exception_message')}"
                for r in relations[:20]
            )
        )
        raise MigrationError(
            f"import finished with {len(relations)} failed relation(s) — data was NOT fully "
            f"imported: {detail}"
        )
    # Look the result up by path: that is what users (and verify) see.
    dest = ctx.dst.project(project.target_path, statistics=True)
    if dest is None:
        raise MigrationError(
            f"import reported success but no project exists at '{project.target_path}'"
        )
    if int(dest["id"]) != pid:
        raise MigrationError(
            f"the import (project ID {pid}) finished, but '{project.target_path}' is project "
            f"ID {dest['id']}, which gitbit did not import; check the destination (another "
            "import or a user may have replaced it)"
        )
    return dest


def _discard_failed_upload(
    ctx: MigrationContext,
    project: MigrationProject,
    journal: Journal,
    pid: int,
    notes: list[str],
    upload: Optional[dict[str, Any]] = None,
) -> None:
    """Delete gitbit's own upload `pid` whose import GitLab reported 'failed'.

    The caller has seen import_status 'failed' for `pid` (lab, 19.1: the
    failed upload stays as a project at '<target path>-<32 hex>' holding a
    full repository copy). It is deleted only if provably gitbit's own
    failed upload:

      - `pid` is in the journal's uploads (gitbit uploaded it and has not
        seen its import end before),
      - its created_at is the one recorded at upload time,
      - its path is exactly '<target path>-<32 lowercase hex>', i.e. in the
        target namespace (an overwrite's temporary path; the target part
        ignoring case, like GitLab - safe because the ID, created_at and
        'failed' guards still apply).

    Otherwise it is only reported. DELETE marks a project for deletion: since
    GitLab 18.0 it stays (marked_for_deletion_on / _at) until the instance's
    retention period ends; before, a background job deletes it shortly after
    the answer. The project is looked up again to report which: gone,
    marked for deletion, or (found, not marked) deletion in progress.
    The upload leaves the journal's uploads (its import ended) and, once
    deleted, its imported entry. Every outcome is logged and added to
    `notes`. A missing project is simply forgotten.
    """
    if pid not in journal.uploads:
        return
    if upload is None:
        try:
            upload = ctx.dst.project(pid)
        except GitLabAPIError as e:
            _note(
                notes,
                project,
                f"cannot look up gitbit's failed upload (project ID {pid}): {e}; it stays "
                "recorded and is checked again by the next run",
            )
            return
    journal.uploads.remove(pid)
    if upload is None:
        return
    path = str(upload.get("path_with_namespace") or "")
    if same_path(path, project.target_path):
        # A new project (create path) is imported at the target path itself:
        # it is the destination, gitbit's own (imported), which the next run
        # overwrites. Not a leftover.
        return
    problems = []
    recorded = journal.imported.get(str(pid))
    if recorded is None or upload.get("created_at") != recorded:
        problems.append(f"its created_at {upload.get('created_at')} is not the recorded {recorded}")
    if not is_upload_path(project.target_path, path):
        problems.append(f"its path is not {project.target_path}-<32 hex digits>")
    where = f"{_server_text(path)} (project ID {pid})"
    if problems:
        _note(
            notes,
            project,
            f"GitLab left {where} after a failed import; gitbit did NOT delete it "
            f"({'; '.join(problems)}) — check it and delete it by hand if it is not needed",
        )
        return
    try:
        ctx.dst.delete_project(pid)
    except GitLabAPIError as e:
        _note(
            notes,
            project,
            f"could not delete gitbit's failed upload {where}: {e} — delete it by hand",
        )
        return
    journal.imported.pop(str(pid), None)
    try:
        after = ctx.dst.project(pid)
    except GitLabAPIError as e:
        _note(notes, project, f"deletion of gitbit's failed upload {where} requested ({e})")
        return
    if after is None:
        _note(notes, project, f"deleted gitbit's failed upload {where}")
    elif after.get("marked_for_deletion_on") or after.get("marked_for_deletion_at"):
        _note(
            notes,
            project,
            f"gitbit's failed upload {where} is marked for deletion; GitLab removes it at the "
            "end of the instance's deletion retention period (an administrator can delete it "
            "permanently earlier)",
        )
    else:
        # GitLab < 18.0 (CE): DELETE removes the project in a background job.
        _note(
            notes,
            project,
            f"deletion of gitbit's failed upload {where} was requested and is in progress "
            "(GitLab deletes it in a background job)",
        )


def _note(notes: list[str], project: MigrationProject, text: str) -> None:
    """Log a note about a project (warning) and keep it for its result message."""
    logger.warning("[%s] %s", project.name, text)
    notes.append(text)


def _restore_name(
    ctx: MigrationContext,
    project: MigrationProject,
    journal: Journal,
    dest: dict[str, Any],
    notes: list[str],
) -> dict[str, Any]:
    """Give the destination back its name if GitLab left gitbit's temporary one.

    Lab (19.1, 19.6): a finished overwrite takes the existing project's name.
    Should GitLab ever keep the upload's temporary name instead, it is
    renamed to journal.dest_name (PUT /projects/:id) and reported. Any other
    name is left alone (verify reports a difference).

    Raises:
        MigrationError: If the rename fails (the message names the name to set).
    """
    current = str(dest.get("name") or "")
    expected = journal.dest_name
    if not expected or current == expected or not is_temporary_name(current):
        return dest
    try:
        updated = ctx.dst.update_project(int(dest["id"]), name=expected)
    except GitLabAPIError as e:
        raise MigrationError(
            f"GitLab left the temporary import name {current!r} on {project.target_path}, "
            f"and renaming it failed: {e}; rename it to {expected!r} by hand"
        ) from e
    _note(
        notes,
        project,
        f"GitLab left the temporary import name {current!r}; gitbit renamed it back to "
        f"{expected!r}",
    )
    return dict(dest, name=updated.get("name", expected))


def _expected_name(plan: ProjectPlan) -> Optional[str]:
    """The name the destination must have after an overwrite: the existing
    project's (a leftover temporary name counts as the source's), None when
    gitbit creates the project (it is sent the source's name)."""
    if plan.dest is None:
        return None
    name = str(plan.dest.get("name") or "")
    if not name or is_temporary_name(name):
        return str(plan.source.get("name") or plan.path)
    return name


def _refreshed_name(journal: Journal, plan: ProjectPlan) -> Optional[str]:
    """journal.dest_name for a rerun on gitbit's own destination.

    The destination's current name, when it is a real name - the user may
    have renamed it since the last run, and a temporary name GitLab leaves
    must then be replaced by that name, not the old one. A temporary name
    (a rename back that failed) or gitbit's in-flight upload keeps the
    recorded name; a journal without one (gitbit < 0.5.x) gets
    _expected_name().
    """
    dest = plan.dest or {}
    current = str(dest.get("name") or "")
    in_flight = dest.get("id") in journal.uploads
    if current and not is_temporary_name(current) and not in_flight:
        return current
    return journal.dest_name or _expected_name(plan)


def _settle_uploads(
    ctx: MigrationContext, project: MigrationProject, journal: Journal, notes: list[str]
) -> None:
    """Resolve every upload of an earlier run whose import was not seen to end.

    Each recorded upload is looked up by its project ID, and adopted only if
    that project's created_at is the one recorded at upload time (an ID that
    now names another project is dropped; the destination is then not
    gitbit's). Gone, or its import finished but was rejected -> dropped.
    Failed -> dropped, and deleted if provably gitbit's own failed upload
    (_discard_failed_upload; reported in `notes`). Still running -> waited
    for; if it is still running after stage_timeout, it stays in the journal
    and the project fails ("retry later"), so a second import is never
    started while one may run. A finished import becomes the journal's
    completed import.

    Raises:
        MigrationError:     GitLab is still importing an earlier upload.
        OperationCancelled: Interrupted while waiting (the upload stays recorded).
    """
    name = project.name
    for pid in list(journal.uploads):
        upload = ctx.dst.project(pid)
        if upload is None:
            logger.warning(
                "[%s] gitbit's earlier upload (project ID %s) no longer exists", name, pid
            )
            journal.uploads.remove(pid)
            continue
        recorded = journal.imported.get(str(pid))
        if recorded is None or upload.get("created_at") != recorded:
            logger.warning(
                "[%s] project ID %s is not gitbit's earlier upload any more (created %s, "
                "recorded %s); not adopting it",
                name,
                pid,
                upload.get("created_at"),
                recorded,
            )
            journal.uploads.remove(pid)
            journal.imported.pop(str(pid), None)
            continue
        status = str(ctx.dst.import_status(pid).get("import_status"))
        if status == "failed":
            logger.warning("[%s] gitbit's earlier import (project ID %s) failed", name, pid)
            _discard_failed_upload(ctx, project, journal, pid, notes, upload)
            continue
        if status == "none":
            logger.warning("[%s] gitbit's earlier import (project ID %s) none", name, pid)
            journal.uploads.remove(pid)
            continue
        logger.info(
            "[%s] Waiting for gitbit's earlier import (project ID %s, %s)", name, pid, status
        )
        try:
            dest = await_import(ctx, project, pid)
        except _StillRunning as e:
            _save(ctx, journal)
            raise MigrationError(
                f"GitLab is still importing {project.target_path} (upload project ID {pid}); "
                f"gitbit will not start a second import. Retry later: "
                f"{_command(ctx, '--retry-failed')}"
            ) from e
        except _ImportFailed as e:
            logger.warning("[%s] gitbit's earlier import did not succeed: %s", name, e)
            _discard_failed_upload(ctx, project, journal, pid, notes)
            continue
        except MigrationError as e:
            logger.warning("[%s] gitbit's earlier import did not succeed: %s", name, e)
            journal.uploads.remove(pid)
            continue
        journal.uploads.remove(pid)
        journal.record_import(dest)
        journal.complete("import_started")
        journal.complete("import")
    _save(ctx, journal)


def _legacy_wiki_mirror(ctx: MigrationContext, project: MigrationProject) -> Optional[str]:
    """Return '<mirrors>/<name>__wiki' if it is this project's wiki mirror from gitbit < 0.5.

    That directory name is ambiguous: it is also the repository mirror of a
    project named '<path>__wiki' (in this or another config sharing the
    work_dir). It is accepted only when it is a real directory (not a
    symlink), no configured project has that name ignoring case (on a
    case-insensitive file system 'x__WIKI' is the same directory), and its
    origin URL (credentials removed) is exactly this project's source wiki
    URL. Otherwise a warning is logged and None returned.
    """
    mirrors = ctx.cfg.global_config.mirrors_dir
    legacy_name = project.name + _LEGACY_WIKI_SUFFIX
    legacy = os.path.join(mirrors, legacy_name)
    if os.path.islink(legacy) or not os.path.isdir(legacy):
        return None
    owner = next((p for p in ctx.cfg.projects if p.name.casefold() == legacy_name.casefold()), None)
    if owner is not None:
        logger.warning(
            "[%s] %s not moved: it is the repository mirror of project '%s'",
            project.name,
            legacy,
            owner.source_path,
        )
        return None
    expected = ctx.cfg.gitlab.source.git_url(project.source_path, wiki=True)
    origin = git_ops.mirror_origin_url(legacy)
    if origin is None or safe_url(origin) != expected:
        logger.warning(
            "[%s] %s not moved: its origin is %s, not this project's wiki %s",
            project.name,
            legacy,
            safe_url(origin) if origin else "unset",
            expected,
        )
        return None
    return legacy


def _adopt_legacy_wiki(ctx: MigrationContext, project: MigrationProject) -> None:
    """Move this project's wiki mirror from '<mirrors>/<name>__wiki' to '.wikis/<name>'.

    See _legacy_wiki_mirror for when the old directory counts as this wiki.
    os.rename stays on one file system, so nothing is copied. If both the old
    and the new location exist, nothing is moved and a warning names both.
    """
    mirrors = ctx.cfg.global_config.mirrors_dir
    legacy = os.path.join(mirrors, project.name + _LEGACY_WIKI_SUFFIX)
    new = os.path.join(mirrors, WIKI_DIR, project.name)
    if os.path.lexists(new):
        if os.path.isdir(legacy) and not os.path.islink(legacy):
            logger.warning(
                "[%s] Wiki mirror exists in both %s (gitbit < 0.5) and %s; the old one is "
                "not used — delete it once you have checked it",
                project.name,
                legacy,
                new,
            )
        return
    if _legacy_wiki_mirror(ctx, project) is None:
        return
    os.rename(legacy, os.path.join(ctx.subdir("mirrors", WIKI_DIR), project.name))
    logger.info("[%s] Moved legacy wiki mirror %s to %s", project.name, legacy, new)


# Project statistics (bytes) of what the parity step's mirrors hold.
_MIRRORED_SIZES = ("repository_size", "wiki_size", "lfs_objects_size")


def _parity_space_gb(source: dict[str, Any]) -> float:
    """Free space (decimal GB, 10**9 bytes) the parity step needs before it clones:
    max(git_ops.MIN_FREE_GB, 1.1 x the mirrored sizes from the source project's
    statistics), rounded up to 0.01 GB. Invalid sizes are skipped
    (statistics_size); with no valid one, MIN_FREE_GB applies."""
    size = statistics_size(source, _MIRRORED_SIZES) or 0
    return max(git_ops.MIN_FREE_GB, math.ceil(size * 1.1 / 10**9 * 100) / 100)


def _pushed(snap: Snapshot) -> list[tuple[str, dict[str, str]]]:
    """What the parity step pushes: ('repo', refs) and ('wiki', refs) for each
    side of the source snapshot that has refs (parity_sync skips the others)."""
    return [
        (kind, refs) for kind, refs in (("repo", snap.repo_refs), ("wiki", snap.wiki_refs)) if refs
    ]


def _pushable(ctx: MigrationContext, refs: dict[str, str]) -> dict[str, str]:
    """The refs the parity push can change: every 'refs/...' outside exclude_refs
    (what verify compares; HEAD is not a ref the push writes)."""
    exclude = ctx.cfg.global_config.exclude_refs
    return {r: s for r, s in refs.items() if r.startswith("refs/") and not is_excluded(r, exclude)}


class _Unconfirmed(MigrationError):
    """_destination_refs(strict=True): GitLab's ambiguous not-found answer, which
    the destination API does not confirm."""


def _destination_refs(
    ctx: MigrationContext, project: MigrationProject, kind: str, *, strict: bool = False
) -> dict[str, str]:
    """_pushable() refs of the destination repository ('repo') or wiki ('wiki');
    a repository that does not exist (RemoteNotFoundError, or GitLab's ambiguous
    not-found answer: git_ops.is_gitlab_not_found) has none.

    strict: for the decisions that destination refs may be replaced or pruned
    (dest_is_empty, check_before_reimport, _check_destination_unchanged).
    GitLab gives its ambiguous answer ("could not be found or you don't have
    permission") also for a repository the token cannot read, and a proxy or
    a passing server error can give it too, so it means "none" only when the
    destination API confirms it (_confirmed_none). The record path
    (_record_destination, right after gitbit's import) keeps the permissive
    reading: a wiki the import made none of has no refs to keep.

    Raises:
        _Unconfirmed: strict, and the API does not confirm the ambiguous answer.
    """
    gl, g = ctx.cfg.gitlab.dest, ctx.cfg.global_config
    try:
        refs = _ls(
            gl.git_url(project.target_path, wiki=kind == "wiki"),
            gl.auth(),
            g.timeout,
            exclude=_token_vars(ctx),
            follow_redirects=g.git_follow_redirects,
        )
    except RemoteNotFoundError:
        refs = {}
    except GitOperationError as e:
        # GitLab's ambiguous answer for a repository it has not created yet
        # (e.g. a wiki whose import made none): the parity push will create it.
        if not git_ops.is_gitlab_not_found(e):
            raise
        if strict and not _confirmed_none(ctx, project, kind):
            what = "wiki" if kind == "wiki" else "repository"
            raise _Unconfirmed(
                f"GitLab answered 'not found' for the destination {what} of "
                f"'{project.target_path}', and its API does not confirm that it has none "
                "(the token may lack access, or a proxy answered), so gitbit cannot tell "
                "what is there"
            ) from e
        refs = {}
    return _pushable(ctx, refs)


def _confirmed_none(ctx: MigrationContext, project: MigrationProject, kind: str) -> bool:
    """True if the destination API confirms that the project's wiki ('wiki') or
    repository ('repo') holds nothing.

    Wiki: GET /projects/:id/wikis lists no pages; or it answers 404 because the
    wiki feature is disabled and the project statistics give a wiki_size of 0.
    Repository: no branches (empty_repo, _repo_confirmed_empty) and, since a
    repository with tags only has no branches either, a repository_size of 0.
    The statistics are read with _statistic_is_zero."""
    dest = ctx.dst.project(project.target_path, statistics=True)
    if dest is None:
        return False
    if kind == "wiki":
        pages = ctx.dst.get_or_none(f"/projects/{dest['id']}/wikis")
        if pages is not None:
            return isinstance(pages, list) and not pages
        # GET /wikis answers 404 when the wiki feature is disabled, which keeps an
        # existing wiki repository; so the statistics must show no wiki data too
        # (wiki_confirmed_empty, for the source, accepts the disabled feature).
        return _wiki_disabled(dest) and _statistic_is_zero(dest, "wiki_size")
    return _repo_confirmed_empty(dest) and _statistic_is_zero(dest, "repository_size")


def _statistic_is_zero(dest: dict[str, Any], key: str) -> bool:
    """True if the destination project's statistics give `key` as 0 bytes. Missing
    statistics (they need an administrator's token), an invalid value
    (statistics_size) or a size above 0 do not confirm anything; logged.
    GitLab updates statistics asynchronously, so a just-changed project can
    still show its old size."""
    size = statistics_size(dest, (key,))
    if size == 0:
        return True
    logger.warning(
        "destination project %s: %s, so its API does not confirm that it is empty",
        _server_text(dest.get("path_with_namespace", dest.get("id"))),
        f"{key} is {size} bytes" if size is not None else f"no valid {key} in its statistics",
    )
    return False


def _record_destination(
    ctx: MigrationContext, project: MigrationProject, snap: Snapshot, journal: Journal
) -> None:
    """Record in the journal the destination refs gitbit's import just wrote, for
    each side the parity step pushes (a source without commits has no
    destination repository: GitLab creates none). The record kept through the
    upload is dropped first, so a listing that fails leaves no record."""
    journal.dest_refs = None
    journal.dest_refs = {kind: _destination_refs(ctx, project, kind) for kind, _ in _pushed(snap)}
    _save(ctx, journal)


class _DestinationChanged(MigrationError):
    """A resume at the parity step found refs added or moved on the destination."""


class _GuardRefused(MigrationError):
    """The deletion guard refused a resumed parity push that could not be checked
    against the import (no recorded refs); the message names --force-overwrite."""


class ReimportRefused(MigrationError):
    """check_before_reimport() refused to export and import again over gitbit's own
    import: refs changed on the destination since, or the journal has no record
    to tell. The message names --force-overwrite."""


def _snapshot_refs(snap: Optional[dict[str, Any]], kind: str) -> dict[str, str]:
    """The 'repo' or 'wiki' refs of a snapshot as the journal stores it (asdict(Snapshot))."""
    refs = (snap or {}).get("wiki_refs" if kind == "wiki" else "repo_refs")
    return refs if isinstance(refs, dict) else {}


def _destination_changes(
    ctx: MigrationContext,
    project: MigrationProject,
    journal: Journal,
    kinds: Iterable[str],
    snapshots: Iterable[Optional[dict[str, Any]]],
    *,
    deletions: bool,
    strict: bool = False,
) -> tuple[list[str], dict[str, dict[str, str]]]:
    """Compare the destination's refs with what gitbit wrote there (the check shared
    by _check_destination_unchanged and check_before_reimport).

    For each kind ('repo', 'wiki'), every destination ref the parity push can
    change (_destination_refs) must hold a value gitbit wrote: the recorded one
    (journal.dest_refs) or one of the source `snapshots` (a parity push writes
    the source's values). With `deletions`, a recorded ref missing on the
    destination counts too, unless a snapshot has no such ref (the parity push
    prunes refs the source no longer has). `strict` is _destination_refs's.

    Returns the changed refs as named in messages ('wiki ' prefix for the wiki,
    ' (deleted)' suffix), and the destination's refs as listed, per kind.
    """
    snaps = list(snapshots)
    record = journal.dest_refs or {}
    changed: list[str] = []
    found: dict[str, dict[str, str]] = {}
    for kind in kinds:
        recorded = record.get(kind) or {}
        expected = [_pushable(ctx, _snapshot_refs(s, kind)) for s in snaps]
        now = found[kind] = _destination_refs(ctx, project, kind, strict=strict)
        prefix = "wiki " if kind == "wiki" else ""
        changed += [
            prefix + ref
            for ref, sha in sorted(now.items())
            if sha != recorded.get(ref) and all(sha != e.get(ref) for e in expected)
        ]
        if deletions:
            changed += [
                f"{prefix}{ref} (deleted)"
                for ref in sorted(recorded)
                if ref not in now and all(ref in e for e in expected)
            ]
    return changed, found


def _shown(changed: list[str]) -> str:
    """The first five changed refs for a message, made safe (server text)."""
    return _server_text(", ".join(changed[:5]) + (" ..." if len(changed) > 5 else ""))


def _check_destination_unchanged(
    ctx: MigrationContext, project: MigrationProject, snap: Snapshot, journal: Journal
) -> bool:
    """Before a resumed parity push (no import in this run): whether it may run
    without the deletion guard.

    The push forces and prunes, so it would delete every destination ref added
    since gitbit's import and reset every one moved since. Each destination
    ref the push can change must hold a value gitbit wrote: the one recorded
    right after the import (journal.dest_refs), or the source snapshot's (a
    parity push cut off halfway) (_destination_changes). A ref deleted on the
    destination is pushed again, which loses nothing.

    Returns False (keep the deletion guard) for a journal without recorded
    refs (older than this check, an import finished by a later run's wait, or a
    destination listing that failed right after the import), with a warning.

    Raises:
        _DestinationChanged: A ref was added or moved on the destination, or a side
                             cannot be read for sure (_destination_refs, strict:
                             GitLab's ambiguous not-found answer, also a proxy's or
                             a passing server error's, which the API does not
                             confirm; the push could work a moment later).
    """
    if journal.dest_refs is None:
        logger.warning(
            "[%s] The journal has no record of the destination's refs after gitbit's import; "
            "the resumed git parity push keeps the deletion guard (it can still delete or "
            "reset a few refs changed on the destination since the import)",
            project.name,
        )
        return False
    kinds = [kind for kind, _ in _pushed(snap)]
    force = force_overwrite_command(ctx, project.source_path)
    try:
        changed, _ = _destination_changes(
            ctx, project, journal, kinds, [asdict(snap)], deletions=False, strict=True
        )
    except _Unconfirmed as e:
        raise _DestinationChanged(
            f"{e}. Resuming the git parity step could delete or reset refs changed there "
            "since gitbit's import, so gitbit stops. Check the destination project. To "
            "replace it with the source project anyway (this discards whatever is there; it "
            f"exports and imports again): {force}"
        ) from e
    if changed:
        raise _DestinationChanged(
            f"'{project.target_path}' changed on the destination since gitbit's import: "
            f"{len(changed)} ref(s) added or moved there ({_shown(changed)}). Resuming "
            "the git parity step would delete or reset them, so gitbit stops. Find out who "
            "changed the project. To replace it with the source project anyway (this "
            f"discards those changes; it exports and imports again): {force}"
        )
    return True


def check_before_reimport(
    ctx: MigrationContext, project: MigrationProject, current: Snapshot, journal: Journal
) -> Optional[dict[str, dict[str, str]]]:
    """Before exporting and importing again over a destination that `journal` says is
    gitbit's own import (the caller checked journal.owns(), and that
    --force-overwrite was not given). Also for a destination that counts as
    empty (dest_is_empty): one whose recorded refs were all deleted since
    (say, its wiki) still differs from what gitbit's import left there.

    A new import replaces the whole project, so every change made on the
    destination since gitbit's import would be lost. Only refs are compared
    (_destination_changes, with deletions): issues, merge requests and other
    data cannot be checked this way. Allowed for each ref: the value recorded
    after the import (journal.dest_refs), the journal's snapshot's (a parity
    push cut off halfway) or the current source's `current` (a parity push
    that copied a newer source, after which the freeze check failed; the new
    export writes that value too). The repository is always listed, and the
    wiki when the project has one ('wiki': true): an empty side has no record
    but can have gained refs. GitLab's ambiguous not-found answer for either
    means "no refs" only when its API confirms it (_destination_refs, strict);
    otherwise the check refuses.

    Returns:
        None when there is nothing to compare: no import finished (an import
        that never did, or a forced run's continuation; the journal has no
        refs). Otherwise the destination's refs as listed: they hold only
        values gitbit wrote, so the caller records them (journal.dest_refs)
        for the next run, should the new export or import not finish.

    Raises:
        ReimportRefused: A ref was added, moved or deleted on the destination,
                         the import finished but its refs were not recorded, or
                         a side of the destination cannot be read for sure.
    """
    force = force_overwrite_command(ctx, project.source_path)
    if journal.dest_refs is None:
        if not journal.done("import"):
            return None
        raise ReimportRefused(
            f"'{project.target_path}' is gitbit's own import, and the source changed since, "
            "so the rerun would export and import the project again, which replaces the "
            "destination's data. The journal has no record of the destination's refs right "
            "after that import (for example, gitbit 0.6.0 or older wrote it, only a later run "
            "saw that import finish, or the destination could not be listed right after it), "
            "so gitbit cannot tell whether anyone changed the project on the destination "
            "since then, and stops before exporting. Check the destination project. To "
            f"replace it with the source project (this discards any changes made there): {force}"
        )
    kinds = ["repo", "wiki"] if project.wiki else ["repo"]
    try:
        changed, found = _destination_changes(
            ctx,
            project,
            journal,
            kinds,
            [journal.snapshot, asdict(current)],
            deletions=True,
            strict=True,
        )
    except _Unconfirmed as e:
        raise ReimportRefused(
            f"{e}. Exporting and importing the project again would replace it, so gitbit "
            "stops before exporting. Check the destination project. To replace it with the "
            f"source project anyway (this discards whatever is there): {force}"
        ) from e
    if changed:
        raise ReimportRefused(
            f"'{project.target_path}' changed on the destination since gitbit's import: "
            f"{len(changed)} ref(s) added, moved or deleted there ({_shown(changed)}). The "
            "source changed too, so the rerun would export and import the project again, "
            "which replaces the destination's data, those changes included; gitbit stops "
            "before exporting. Find out who changed the project. To replace it with the "
            f"source project anyway (this discards those changes): {force}"
        )
    return found


def parity_sync(
    ctx: MigrationContext,
    project: MigrationProject,
    snap: Snapshot,
    source: Optional[dict[str, Any]] = None,
    *,
    unguarded: bool = True,
) -> None:
    """Mirror repo (and wiki) from source to destination with the git engine.

    The repository mirror is '<mirrors>/<name>', the wiki mirror
    '<mirrors>/.wikis/<name>' (see the module docstring). A repository or
    wiki without any ref on the source is skipped (no git or LFS step).

    When a mirror has to be cloned, the free space at the mirrors folder must
    first be at least _parity_space_gb(source) (`source`: the source project
    with its statistics, from resolve()); git_ops.clone_mirror's own check
    only asks for MIN_FREE_GB. A fetch into an existing mirror is not checked.

    unguarded: push without the deletion guard (allow_deletions). Only for a
    destination gitbit's import just wrote, or one a resume checked
    (_check_destination_unchanged); False keeps the guard.

    Raises:
        DiskSpaceError: Too little free space for the clone.
    """
    g = ctx.cfg.global_config
    src, dst = ctx.cfg.gitlab.source, ctx.cfg.gitlab.dest
    targets = []
    if snap.repo_refs:
        targets.append((project.name, False, ctx.subdir("mirrors")))
    else:
        # A project without commits: GitLab creates no repository on import,
        # and pushing an empty mirror fails ("A repository for this project
        # does not exist yet"). There is nothing to copy; verify checks that
        # both sides are empty.
        logger.info("[%s] Source repository has no refs; nothing to push", project.name)
    if snap.wiki_refs:
        _adopt_legacy_wiki(ctx, project)
        targets.append((f"{project.name} (wiki)", True, ctx.subdir("mirrors", WIKI_DIR)))
    if any(not os.path.lexists(os.path.join(d, project.name)) for _, _, d in targets):
        git_ops.check_disk_space(g.mirrors_dir, _parity_space_gb(source or {}))
    for label, wiki, mirrors_dir in targets:
        try:
            repo = RepoConfig(
                name=project.name,
                source=src.git_url(project.source_path, wiki=wiki),
                dest=dst.git_url(project.target_path, wiki=wiki),
                source_auth=src.auth(),
                dest_auth=dst.auth(),
                lfs=project.lfs and not wiki,
                # Each server URL was already checked by GitLabServerConfig, so a
                # server allowed over http stays allowed here (git still gets no
                # token over http; the https server is unaffected).
                allow_insecure_http=src.allow_insecure_http or dst.allow_insecure_http,
            )
        except ValidationError as e:
            raise MigrationError(
                f"cannot build the git parity config for {label}: {format_validation_error(e)}"
            ) from e
        result = sync_repo(
            repo,
            mirrors_dir,
            timeout=g.timeout,
            dry_run=False,
            exclude_refs=g.exclude_refs,
            # No deletion guard when unguarded: the destination was just
            # overwritten by the import of this source's export (or a resume
            # found it as gitbit left it), and verify compares it with the source
            # ref by ref. A guard could only refuse falsely here (e.g. a mirror
            # left by a run long ago, before the project's branches were cleaned
            # up). An empty source is never synced (see above).
            allow_deletions=unguarded,
            git_follow_redirects=g.git_follow_redirects,
            stage_names=("Git parity fetch", "Git parity push"),
            guard_advice=False,  # migrate has no --allow-deletions (see below)
        )
        if not result.success:
            if result.interrupted:
                raise OperationCancelled(f"git parity sync of {label}: {result.message}")
            if result.deletion_guard:
                # Only a guarded push can be refused: a resume whose journal has no
                # record of the destination's refs (_check_destination_unchanged).
                # git_ops advises --allow-deletions, which migrate does not have.
                reason = result.message.removesuffix(git_ops.ALLOW_DELETIONS_ADVICE)
                raise _GuardRefused(
                    f"git parity sync of {label} stopped by the deletion guard: {reason}. "
                    "The journal has no record of the destination's refs right after "
                    "gitbit's import (for example, gitbit 0.6.0 or older wrote it, only a "
                    "later run saw that import finish, or the destination could not be "
                    "listed right after it), so gitbit cannot tell whether they "
                    "were changed on the destination since then, and the decision is yours. "
                    "To replace the destination with the source project (this discards any "
                    "such changes; it exports and imports again): "
                    f"{force_overwrite_command(ctx, project.source_path)}"
                )
            raise MigrationError(f"git parity sync of {label} failed: {result.message}")


def verify_project(
    ctx: MigrationContext,
    project: MigrationProject,
    source: Optional[dict[str, Any]] = None,
    dest: Optional[dict[str, Any]] = None,
    *,
    dest_precreated: Optional[bool] = None,
) -> VerifyReport:
    """Compare the source and destination projects; never raises for mismatches.

    dest_precreated: the destination project existed before gitbit imported
    into it, so GitLab kept its name; a different name is then a warning.
    None: taken from the project's journal when the destination is gitbit's
    own import (False otherwise, also when the journal belongs to another
    migration: project_journal).
    """
    report = VerifyReport(project.name, project.source_path, project.target_path)
    g = ctx.cfg.global_config
    source = source or ctx.src.project(project.source_path, statistics=True)
    dest = dest or ctx.dst.project(project.target_path, statistics=True)
    if source is None or dest is None:
        missing = "source" if source is None else "destination"
        report.checks.append(Check("exists", False, f"{missing} project not found"))
        return report
    if dest_precreated is None:
        try:
            journal = project_journal(ctx, project)
        except ForeignJournalError as e:
            # Another migration's record says nothing about this one.
            logger.warning(
                "[%s] %s; verify does not use it",
                project.name,
                e,
            )
            journal = None
        dest_precreated = bool(journal and journal.owns(dest) and journal.dest_precreated)

    report.checks.append(_refs_check(ctx, project, "repo_refs", False, source))
    if project.wiki:
        report.checks.append(_refs_check(ctx, project, "wiki_refs", True, source))

    report.checks.extend(
        api_checks(
            ctx.src,
            ctx.dst,
            source,
            dest,
            dest_precreated=dest_precreated,
            issue_link_limit=g.preflight_author_scan_limit,
        )
    )
    wiki_mirror, wiki_label = os.path.join(g.mirrors_dir, WIKI_DIR, project.name), "wiki"
    if not os.path.lexists(wiki_mirror):
        # Not adopted yet (adoption happens at the next migrate of the wiki).
        legacy = _legacy_wiki_mirror(ctx, project)
        if legacy:
            wiki_mirror, wiki_label = legacy, "wiki, legacy location"
    for mirror, label in (
        (os.path.join(g.mirrors_dir, project.name), project.name),
        (wiki_mirror, f"{project.name} ({wiki_label})"),
    ):
        check = fsck_check(mirror, timeout=g.timeout, label=label)
        if check:
            report.checks.append(check)
    return report


def wiki_confirmed_empty(client: GitLabClient, project: dict[str, Any]) -> bool:
    """True if the API confirms a project's wiki has no pages.

    GET /projects/:id/wikis returns [] for an enabled wiki without pages; a
    404 (None) counts only when the project says its wiki is disabled.
    """
    pages = client.get_or_none(f"/projects/{project['id']}/wikis")
    if pages is None:
        return _wiki_disabled(project)
    return isinstance(pages, list) and not pages


def _wiki_disabled(project: dict[str, Any]) -> bool:
    """True if the project says its wiki feature is disabled."""
    disabled = project.get("wiki_access_level") == "disabled"
    return project.get("wiki_enabled") is False or disabled


def _repo_confirmed_empty(project: dict[str, Any]) -> bool:
    """True if the API says a project's repository has no commits.

    empty_repo decides when the server sends it; only an older server without
    the field is judged by a missing default branch.
    """
    if "empty_repo" in project:
        return project["empty_repo"] is True
    return not project.get("default_branch")


def _refs_check(
    ctx: MigrationContext,
    project: MigrationProject,
    label: str,
    wiki: bool,
    source: dict[str, Any],
) -> Check:
    """Compare the refs of the source and destination repository (or wiki).

    A verification never passes because an error was read as "empty":

      - the source must be listed: a git error fails the check, except a
        missing source wiki repository whose emptiness the API confirms
        (GitLab creates it with the first page);
      - a destination repository that does not exist (RemoteNotFoundError)
        counts as empty only when the source has no refs AND the API
        confirms it is empty (repository: empty_repo / no default branch;
        wiki: no pages) - GitLab creates no repository on importing a
        project without commits;
      - any other destination error fails the check.
    """
    g = ctx.cfg.global_config
    gl_src, gl_dst = ctx.cfg.gitlab.source, ctx.cfg.gitlab.dest
    secrets = _token_vars(ctx)

    def confirmed_empty() -> bool:
        if wiki:
            return wiki_confirmed_empty(ctx.src, source)
        return _repo_confirmed_empty(source)

    try:
        src_refs = _ls(
            gl_src.git_url(project.source_path, wiki=wiki),
            gl_src.auth(),
            g.timeout,
            exclude=secrets,
            follow_redirects=g.git_follow_redirects,
        )
    except OperationCancelled:
        raise  # interrupted: the project is unverified, not failed
    except RemoteNotFoundError as e:
        if not (wiki and confirmed_empty()):
            return Check(label, False, f"cannot list the source refs: {e}")
        src_refs = {}  # no wiki repository until the first page exists
    except GitMirrorError as e:
        return Check(label, False, f"cannot list the source refs: {e}")
    try:
        dst_refs = _ls(
            gl_dst.git_url(project.target_path, wiki=wiki),
            gl_dst.auth(),
            g.timeout,
            exclude=secrets,
            follow_redirects=g.git_follow_redirects,
        )
    except RemoteNotFoundError as e:
        if src_refs:
            return Check(
                label,
                False,
                f"destination repository does not exist (source has {len(src_refs)} refs)",
            )
        if not confirmed_empty():
            return Check(
                label,
                False,
                "destination repository does not exist and the source is not confirmed "
                f"empty by the API: {e}",
            )
        dst_refs = {}
    except OperationCancelled:
        raise
    except GitMirrorError as e:
        return Check(label, False, f"cannot list the destination refs: {e}")
    return compare_refs(label, src_refs, dst_refs, g.exclude_refs)


def freeze_check(before: Snapshot, after: Snapshot) -> None:
    """Raise MigrationError if the source changed while the migration ran."""
    changes = []
    for label, a, b in (
        ("repository", before.repo_refs, after.repo_refs),
        ("wiki", before.wiki_refs, after.wiki_refs),
    ):
        if a != b:
            changes.append(f"{label} refs changed")
    if before.last_event_id != after.last_event_id:
        changes.append(
            f"new project activity (event {before.last_event_id} -> {after.last_event_id})"
        )
    if changes:
        raise MigrationError(
            "source modified during migration (" + ", ".join(changes) + "); enforce the "
            "freeze, then migrate it again"
        )


def _command(ctx: MigrationContext, *args: str) -> str:
    """'gitbit migrate -c <config> <args>' with every argument shell-quoted."""
    return " ".join(shlex.quote(a) for a in ("gitbit", "migrate", "-c", ctx.config_path, *args))


def force_overwrite_command(ctx: MigrationContext, source_path: str) -> str:
    """'gitbit migrate -c <config> --only <source path> --force-overwrite', shell-quoted:
    the command that replaces one destination project's data (named by every refusal)."""
    return f"{_command(ctx, '--only', source_path)} --force-overwrite"


def _save(ctx: MigrationContext, journal: Journal) -> None:
    save_journal(ctx.subdir(JOURNAL_DIR), journal)


def _sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _archive_reusable(ctx: MigrationContext, journal: Journal) -> bool:
    """True if the journal's export archive is still there, unchanged, in exports/,
    and younger than max_archive_age (the snapshot was compared before)."""
    archive = journal.archive
    if not (journal.done("export") and archive and journal.archive_sha256):
        return False
    age = time.time() - (journal.archive_time or 0.0)
    if not 0 <= age <= ctx.cfg.global_config.max_archive_age:
        return False
    if os.path.dirname(archive) != ctx.subdir("exports"):
        return False
    if os.path.islink(archive) or not os.path.isfile(archive):
        return False
    return _sha256(archive) == journal.archive_sha256


def _resume_point(
    ctx: MigrationContext,
    project: MigrationProject,
    journal: Journal,
    current: Optional[dict[str, Any]],
) -> tuple[str, dict[str, Any]]:
    """Where to (re)start: 'export', 'import' or 'parity' (with the destination).

    Called after the earlier uploads were settled (_settle_uploads) and the
    journal's snapshot was compared with the source's current one (restart()
    if it changed), so completed stages are only left when the source is
    unchanged:
      - gitbit's own import finished: resume at the parity step;
      - the export archive is still there with the same SHA-256 and younger
        than max_archive_age: import it;
      - otherwise: export again.
    """
    name = project.name
    if current is not None and journal.owns(current) and journal.done("import"):
        logger.info("[%s] Resuming at the git parity step (gitbit's import is complete)", name)
        return "parity", ctx.dst.project(project.target_path, statistics=True) or current
    if _archive_reusable(ctx, journal):
        logger.info("[%s] Re-using the export archive %s", name, journal.archive)
        return "import", {}
    return "export", {}


def project_archives(exports: str, name: str) -> list[str]:
    """Names of the regular files in `exports` that are export archives of the
    project `name`: exactly '<name>-<YYYYmmddTHHMMSS>.tar.gz' (re.fullmatch on
    re.escape(name) + ARCHIVE_SUFFIX), oldest first. A project 'app' never
    matches 'app-2-<time>.tar.gz' (nor 'app-2' 'app-<time>.tar.gz'). Symbolic
    links and anything else that is not a regular file are left out."""
    pattern = re.compile(re.escape(name) + ARCHIVE_SUFFIX)
    with os.scandir(exports) as entries:
        return sorted(
            entry.name
            for entry in entries
            if pattern.fullmatch(entry.name) and entry.is_file(follow_symlinks=False)
        )


def _prune_exports(ctx: MigrationContext, project: MigrationProject, journal: Journal) -> None:
    """Delete a successfully migrated project's export archives (keep_exports).

    "all": nothing. "last": every archive of the project (project_archives)
    except the one this run imported (journal.archive; the newest if the
    journal names none of them). "none": all of them, and the journal (saved
    again) no longer names an archive. Called only once the journal says
    "succeeded" on disk (imported, parity synced, verified, freeze
    checked): a failed or interrupted project keeps everything, and a dry
    run never gets here.

    Each file is deleted with fsutil.remove_stale_file: only a regular file
    owned by the user, never through a symbolic link. Each deletion and the
    space freed are logged. Nothing here can change the project's result:
    any error (the exports folder check, listing it, a deletion, saving the
    journal) is logged as a warning and the project stays succeeded.
    """
    mode = ctx.cfg.global_config.keep_exports
    if mode == "all":
        return
    try:
        _delete_archives(ctx, project, journal, mode)
    except (GitMirrorError, OSError) as e:
        logger.warning(
            "[%s] keep_exports: could not delete old export archives: %s (the migration "
            "succeeded; delete them by hand if you need the space)",
            project.name,
            e,
        )


def _delete_archives(
    ctx: MigrationContext, project: MigrationProject, journal: Journal, mode: str
) -> None:
    """The deletions of _prune_exports (mode "last" or "none"); errors propagate."""
    exports = ctx.subdir("exports")
    names = project_archives(exports, project.name)
    keep: set[str] = set()
    if mode == "last" and names:
        current = journal.archive or ""
        imported = os.path.dirname(current) == exports and os.path.basename(current) in names
        keep.add(os.path.basename(current) if imported else names[-1])
    freed, deleted, forgot = 0, 0, False
    for name in names:
        if name in keep:
            continue
        path = os.path.join(exports, name)
        try:
            size = os.lstat(path).st_size
            remove_stale_file(path)
        except (OSError, UnsafePathError) as e:
            logger.warning("[%s] Could not delete old export archive %s: %s", project.name, path, e)
            continue
        freed, deleted = freed + size, deleted + 1
        logger.info("[%s] Deleted old export archive %s (%s)", project.name, path, size_text(size))
        if journal.archive == path:
            journal.archive = journal.archive_sha256 = None
            journal.archive_time = None
            forgot = True
    if deleted:
        logger.info(
            '[%s] Freed %s in %s (keep_exports = "%s")',
            project.name,
            size_text(freed),
            exports,
            mode,
        )
    if forgot:
        _save(ctx, journal)


def _retry_hint(ctx: MigrationContext, journal: Journal, stage: str, needs_force: bool) -> str:
    """What to run after a failure, and what that run will do.

    needs_force: the destination at the target path holds data that is not
    gitbit's own import, so a plain rerun would refuse it.
    """
    verb = "resume" if journal.status == "interrupted" else "retry"
    force = force_overwrite_command(ctx, journal.source_path)
    if journal.uploads:
        what = (
            "it waits for the import GitLab may still be running (or imports again if it " "failed)"
        )
    elif stage == "freeze":
        what = "it exports and imports the project again (the source changed)"
    elif journal.done("import"):
        what = (
            "it resumes at the git parity step if the source is unchanged, else exports and "
            "imports again"
        )
    elif journal.done("export"):
        what = (
            "it imports the export archive again if it is unchanged and recent, else exports "
            "and imports the project again"
        )
    else:
        what = "it exports and imports the project again"
    if needs_force and not journal.uploads:
        return (
            f"; to {verb}: {force} - the destination still holds data gitbit did not import, "
            "so --retry-failed alone would refuse it; this destroys that data and "
            f"{what.removeprefix('it ')}"
        )
    hint = f"; to {verb}: {_command(ctx, '--retry-failed')} - {what}"
    if needs_force:
        return hint + (
            ". If that import failed, the destination still holds data gitbit did not import; "
            f"then run: {force}"
        )
    own = ". The destination is gitbit's own import (journal)"
    no_record = (
        f"{own}, but the journal has no record of its refs after that import, so "
        if journal.imported and journal.dest_refs is None
        else ""
    )
    guard = (
        "the deletion guard on (if the guard stops it, the message names the "
        "--force-overwrite command)"
    )
    if no_record and journal.uploads:
        # An upload's import may finish before the next run sees it (_settle_uploads):
        # then neither check has a record (_check_destination_unchanged keeps the
        # guard on; check_before_reimport refuses).
        hint += (
            f"{no_record}if that import finished, the rerun may push with {guard}, or, if the "
            "source changed, stop before exporting again and name that command"
        )
    elif journal.imported and journal.uploads:
        # The upload followed a passed check_before_reimport, whose record was kept.
        hint += (
            f"{own}, so --force-overwrite is not needed; the rerun stops before the git parity "
            "step if refs were added or moved on the destination since gitbit last checked "
            "them, or before exporting or importing again if refs were added, moved or "
            "deleted there"
        )
    elif no_record and stage == "freeze":
        hint += (
            f"{no_record}the rerun stops before exporting again and names the "
            "--force-overwrite command"
        )
    elif no_record and journal.done("import"):
        hint += (
            f"{no_record}if the source is unchanged, the rerun pushes with {guard}, and if the "
            "source changed, it stops before exporting again and names that command"
        )
    elif journal.imported and journal.done("import"):
        parity = (
            ""
            if stage == "freeze"
            else "before the git parity step if refs were added or moved on the destination "
            "since that import, or "
        )
        hint += (
            f"{own}, so --force-overwrite is not needed; the rerun stops {parity}before "
            "exporting again if refs were added, moved or deleted "
            + ("there" if parity else "on the destination since that import")
        )
    elif journal.imported and journal.dest_refs is not None:
        # check_before_reimport passed, then the new export or import did not finish.
        hint += (
            f"{own}, so --force-overwrite is not needed; the rerun stops before exporting or "
            "importing again if refs were added, moved or deleted on the destination since "
            "gitbit checked them"
        )
    elif journal.imported:
        # No import finished (or a forced run's did not yet): nothing to compare with.
        hint += f"{own}, so --force-overwrite is not needed; the new import replaces its data"
    if stage == "verify" and journal.status != "interrupted":
        # A failed verification may mean the import lost data; an interruption
        # says nothing about the data, so it never points at the destructive option.
        hint += (
            ". If the import itself lost data, export and import again instead (this "
            f"replaces the destination's data): {force}"
        )
    return hint


def migrate_project(
    project: MigrationProject,
    mirrors_dir: str,
    *,
    timeout: int,
    dry_run: bool,
    ctx: MigrationContext,
) -> RepoResult:
    """Run every migration step for one project (signature fits run_parallel).

    The project's journal (journal.py) records each completed stage. A
    destination that already holds data is overwritten only with
    --force-overwrite, or when the journal shows it is gitbit's own,
    unfinished import; the run then resumes where it is safe
    (_resume_point), and exports and imports again over gitbit's own import
    only while the destination's refs are as gitbit left them
    (check_before_reimport). --force-overwrite keeps gitbit's ownership of the
    current destination recorded until a new import has replaced it, so a
    failed or interrupted forced run is finished by --retry-failed.
    """
    name = project.name
    journal: Optional[Journal] = None
    plan: Optional[ProjectPlan] = None
    current: Optional[dict[str, Any]] = None  # the project at the target path
    notes: list[str] = []
    stage = "resolve"
    try:
        logger.info("[%s] Resolving %s -> %s", name, project.source_path, project.target_path)
        plan = resolve(ctx, project)
        current = plan.dest
        urls = (ctx.cfg.gitlab.source.url, ctx.cfg.gitlab.dest.url)
        previous = project_journal(ctx, project)  # refuses another migration's journal
        if previous is not None:
            if previous.uploads and not dry_run:
                # Never start an import while an earlier one may still run.
                journal, stage = previous, "import"  # a failure here is recorded
                _settle_uploads(ctx, project, previous, notes)
                journal, stage = None, "resolve"
                plan = resolve(ctx, project)
                current = plan.dest
        owned = previous is not None and previous.owns(plan.dest)
        if plan.dest is not None and not plan.dest_is_empty and not ctx.force_overwrite:
            force = force_overwrite_command(ctx, project.source_path)
            if not owned:
                raise MigrationError(
                    f"destination project '{project.target_path}' already contains data that "
                    "gitbit did not import (no matching journal); refusing to overwrite it. "
                    f"Only if that data may be destroyed: {force}"
                )
            if previous is not None and previous.status == "succeeded":
                raise MigrationError(
                    f"'{project.target_path}' was already migrated by gitbit "
                    f"({previous.updated_at}) and may be in use; refusing to overwrite it. "
                    f"To migrate it again, destroying the destination's data: {force}"
                )
        action = "overwrite existing" if plan.dest is not None else "create"
        if dry_run:
            resume = " (resuming gitbit's earlier, unfinished import)" if owned else ""
            if previous is not None and previous.uploads:
                resume = " (after waiting for gitbit's earlier import, which may still run)"
            return RepoResult(
                name,
                True,
                f"dry-run: would export {project.source_path} and import it into "
                f"{project.target_path} ({action}){resume}, then mirror git refs and verify",
            )

        # Check (or create) the local directories before the servers do any work.
        for sub in ("exports", "reports", JOURNAL_DIR):
            ctx.subdir(sub)
        journal = previous or Journal(
            name, project.source_path, project.target_path, source_url=urls[0], dest_url=urls[1]
        )
        if not owned:
            # The destination is not gitbit's import: start over (an export
            # archive of the unchanged source may still be re-used).
            journal.imported = {}
            # A record of an earlier destination never applies to this one: a
            # first import (new or empty destination) uploads with none.
            journal.dest_refs = None
            journal.dest_precreated = plan.dest is not None
            journal.dest_name = _expected_name(plan)
            journal.stages = [s for s in journal.stages if s in ("snapshot", "export")]
        else:
            journal.dest_name = _refreshed_name(journal, plan)
        if ctx.force_overwrite:
            # --force-overwrite: export and import again, whatever was done. The
            # current destination stays recorded as gitbit's (if it is) until a
            # new import replaces it: a failed or interrupted forced run is
            # then finished by --retry-failed.
            journal.restart()
        journal.status, journal.failed_stage, journal.error = "running", None, None

        stage = "snapshot"
        cancel.check()
        before = snapshot(ctx, project)
        changed = journal.snapshot != asdict(before)
        checked = None
        if owned and not ctx.force_overwrite:
            if changed or not journal.done("import"):
                # Export and import again over gitbit's own import: only if nothing
                # changed on the destination since, even if it counts as empty
                # (dest_is_empty does not see every change, e.g. an edited wiki).
                # Before restart(), so a refusal keeps the journal's record.
                stage = "export"
                checked = check_before_reimport(ctx, project, before, journal)
                stage = "snapshot"
        if changed:
            journal.restart()  # new or changed source: export again
        if checked is not None:
            # What the check found holds only values gitbit wrote: the next run
            # checks against it if this run's export or import does not finish.
            journal.dest_refs = checked
        journal.snapshot = asdict(before)
        journal.complete("snapshot")
        _save(ctx, journal)
        start, dest = _resume_point(ctx, project, journal, plan.dest)

        if start == "export":
            stage = "export"
            cancel.check("before the export")
            logger.info("[%s] Exporting from source", name)
            archive, scheduled_at = export_project(
                ctx, project, int(plan.source["id"]), export_estimate(plan.source)
            )
            check_export(archive, before, scheduled_at)
            journal.archive, journal.archive_sha256 = archive, _sha256(archive)
            journal.archive_time = time.time()
            journal.complete("export")
            _save(ctx, journal)
        if start in ("export", "import"):
            stage = "import"
            cancel.check("before the import")
            logger.info("[%s] Importing into destination (%s)", name, action)
            dest = import_project(ctx, project, plan, str(journal.archive), journal)
        current = dest
        # The import replaced whatever was at the target path: only it (and an
        # upload still in flight, none here) is gitbit's now.
        pending = {str(pid) for pid in journal.uploads}
        journal.imported = {k: v for k, v in journal.imported.items() if k in pending}
        journal.record_import(dest)
        journal.complete("import")
        _save(ctx, journal)
        dest = _restore_name(ctx, project, journal, dest, notes)

        stage = "parity"
        cancel.check("before the git parity step")
        if start == "parity":
            unguarded = _check_destination_unchanged(ctx, project, before, journal)
        else:
            _record_destination(ctx, project, before, journal)
            unguarded = True
        logger.info("[%s] Git parity sync", name)
        parity_sync(ctx, project, before, plan.source, unguarded=unguarded)
        journal.complete("parity")
        _save(ctx, journal)

        stage = "verify"
        cancel.check("before verification")
        logger.info("[%s] Verifying", name)
        report = verify_project(ctx, project, dest=dest, dest_precreated=journal.dest_precreated)
        write_report([report], ctx.path("reports", f"{name}.json"))
        if not report.ok:
            raise MigrationError(f"verification failed: {report.summary()}")
        journal.complete("verify")
        _save(ctx, journal)

        stage = "freeze"
        cancel.check("before the freeze check")
        freeze_check(before, snapshot(ctx, project))
        journal.complete("freeze")
        journal.status = "succeeded"
        _save(ctx, journal)
        _prune_exports(ctx, project, journal)  # never fails the project
        return RepoResult(name, True, "; ".join([f"migrated; {report.summary()}", *notes]))
    except GitMirrorError as e:
        interrupted = isinstance(e, OperationCancelled)
        message = "; ".join([str(e), *notes])
        if journal is not None:
            journal.status = "interrupted" if interrupted else "failed"
            journal.failed_stage, journal.error = stage, message
            try:
                _save(ctx, journal)
            except GitMirrorError as save_error:
                logger.error("[%s] Cannot write the migration journal: %s", name, save_error)
            needs_force = (
                plan is not None
                and current is not None
                and not (current is plan.dest and plan.dest_is_empty)
                and not journal.owns(current)
            )
            # These name the --force-overwrite command and say what a rerun does.
            if not isinstance(e, (_DestinationChanged, _GuardRefused, ReimportRefused)):
                message += _retry_hint(ctx, journal, stage, needs_force)
        logger.error("[%s] Migration %s: %s", name, "interrupted" if interrupted else "failed", e)
        return RepoResult(name, False, message, interrupted=interrupted)


def build_context(
    cfg: MigrationConfig,
    *,
    force_overwrite: bool = False,
    client_factory: Optional[Callable[[Any], GitLabClient]] = None,
    config_path: str = "migrate.json",
) -> MigrationContext:
    """Connect to both servers and read their versions."""
    from .gitlab_api import client_for

    timeout = cfg.global_config.api_timeout
    pages = cfg.global_config.api_max_pages
    factory = client_factory or (
        lambda server: client_for(server, timeout=timeout, max_pages=pages)
    )
    src = factory(cfg.gitlab.source)
    dst = factory(cfg.gitlab.dest)
    src_version = _server_version(src, "source", cfg.gitlab.source)
    dst_version = _server_version(dst, "destination", cfg.gitlab.dest)
    return MigrationContext(
        cfg, src, dst, src_version, dst_version, force_overwrite, config_path=config_path
    )


def _server_version(client: GitLabClient, side: str, server: Any) -> Version:
    """GET /version of one server; a failure names the server and, for HTTP 401
    or 403, the token variable to check."""
    try:
        return client.version()
    except GitLabAPIError as e:
        hint = ""
        if e.status in (401, 403):
            hint = (
                f"; check the token in {server.token_env} (an administrator's personal "
                "access token with the api scope, for this server)"
            )
        raise MigrationError(
            f"cannot read the {side} GitLab version ({server.url}): {e}{hint}"
        ) from e
