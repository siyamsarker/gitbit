"""
Read-only pre-flight checks for a GitLab → GitLab migration.

run_preflight() never changes anything on either server. It returns a list of
Findings; any finding with level 'error' blocks `gitbit migrate`.

Instance checks: both tokens work and belong to administrators; server
versions and export/import compatibility (compat.py); project export enabled
on the source; 'GitLab export' import source enabled on the destination;
EE → CE data loss warning; local git and git-lfs; free disk space.

Project checks: source project exists; destination group exists; destination
project absent / empty / non-empty; LFS usage versus the 'lfs' setting;
import size limit; data GitLab does not export (counted where the API allows,
issue links per issue within the contributor scan's budget) and project
attributes it leaves out (topics, ci_config_path); project
members, and authors / assignees / commenters of issues and merge requests,
who will not be mapped to the same user on the destination (see
_contributor_findings for GitLab's rule; preflight_author_scan_limit caps
the scan per project).

Projects are checked concurrently (_check_projects), by MigrationGlobal.parallel
worker threads or the --parallel option, each thread with its own HTTP
session (GitLabClient._session). The findings are the same, in the same
order (instance first, then each project in the configured order), as a
serial run, with the same requests: each project's checks are independent
and read-only, and the contributor scan's budgets are per project.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import threading
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import asdict, dataclass, field
from typing import Any, Optional

from . import cancel, git_ops
from .compat import check_compatibility
from .config import MigrationProject
from .exceptions import ForeignJournalError, GitMirrorError, OperationCancelled
from .fsutil import size_text
from .journal import Journal
from .migrate import (
    ARCHIVE_SUFFIX,
    MigrationContext,
    ProjectPlan,
    ReimportRefused,
    check_before_reimport,
    force_overwrite_command,
    is_upload_path,
    project_journal,
    resolve,
    snapshot,
)
from .redact import clean
from .verify import LinkTally, not_exported_attributes, positive_iid

logger = logging.getLogger(__name__)

# Data that GitLab's project export does not include, per GitLab's docs
# (https://docs.gitlab.com/user/project/settings/import_export/, "Project
# items that are not exported"), with the API endpoint used to count it where
# one exists. The docs list "Links between issues and linked items" and
# "Links to related merge requests"; GitLab has no project-wide endpoint for
# issue links (only GET /projects/:id/issues/:iid/links, one request per
# issue), so they are named here without a count and counted per project by
# the contributor scan, within its budget (_issue_link_findings).
NOT_EXPORTED: tuple[tuple[str, Optional[str]], ...] = (
    ("CI/CD variables", "/variables"),
    ("webhooks", "/hooks"),
    ("deploy keys", "/deploy_keys"),
    ("pipeline triggers", "/triggers"),
    ("container registry repositories", "/registry/repositories"),
    ("packages", "/packages"),
    ("secure files", "/secure_files"),
    ("project access tokens", "/access_tokens"),
    ("pipeline schedules (variables are not exported)", "/pipeline_schedules"),
    ("CI/CD job artifacts and traces", None),
    ("links between issues and linked items", None),
    ("links to related merge requests", None),
)


class _Stopped(Exception):
    """Raised by _checkpoint in a project whose checks are no longer needed:
    a project earlier in the configured order already failed."""


class _RunState:
    """What the projects of one run share: the index of the earliest project
    (in the configured order) whose checks raised an error, if any."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.first_error: Optional[int] = None

    def failed(self, index: int) -> None:
        with self.lock:
            if self.first_error is None or index < self.first_error:
                self.first_error = index


# The current worker thread's project: (its index, the run's _RunState).
_current = threading.local()


def _checkpoint(where: str) -> None:
    """Stop the current project's checks if they are no longer wanted.

    Called between the steps of _project_checks, between the NOT_EXPORTED
    counts, per member and per contributor scan item, so a project stops
    within about one request:
      - Ctrl-C / SIGTERM: OperationCancelled (cancel.check);
      - a project EARLIER in the configured order failed: _Stopped. A
        serial run would have stopped there and never checked this one.
        A project before the failed one runs on, as it would serially, so
        the error raised is still the first in project order.

    Raises:
        OperationCancelled: Interrupted.
        _Stopped:           An earlier project failed.
    """
    cancel.check(where)
    state: Optional[tuple[int, _RunState]] = getattr(_current, "project", None)
    if state is not None:
        index, run = state
        first = run.first_error
        if first is not None and first < index:
            raise _Stopped()


@dataclass
class Finding:
    """One pre-flight result.

    scope and message embed server data (version strings, usernames, public
    emails) and are printed by the CLI, so they pass through redact.clean()
    when the Finding is created (as verify.Check does).
    """

    level: str  # "error" | "warning" | "info"
    scope: str  # "instance" or a project name
    message: str

    def __post_init__(self) -> None:
        self.scope = clean(self.scope)
        self.message = clean(self.message)


def _instance_checks(
    ctx: MigrationContext, raw_versions: tuple[str, str]
) -> tuple[list[Finding], int]:
    """Instance-level findings and the destination import size limit in bytes (0 = none)."""
    out: list[Finding] = []
    src_raw, dst_raw = raw_versions
    out.append(
        Finding("info", "instance", f"source GitLab {src_raw}, destination GitLab {dst_raw}")
    )
    reason = check_compatibility(ctx.src_version, ctx.dst_version)
    if reason:
        out.append(Finding("error", "instance", reason))
    if src_raw.endswith("-ee") and not dst_raw.endswith("-ee"):
        out.append(
            Finding(
                "warning",
                "instance",
                "source is Enterprise Edition and destination is not; "
                "EE-only data is lost on import",
            )
        )

    for label, client in (("source", ctx.src), ("destination", ctx.dst)):
        user = client.current_user()
        if not user.get("is_admin"):
            out.append(
                Finding(
                    "error",
                    "instance",
                    f"{label} token user '{user.get('username')}' is not an administrator "
                    "(required to export/import with correct user mapping)",
                )
            )

    src_settings = ctx.src.app_settings()
    if src_settings.get("project_export_enabled") is False:
        out.append(
            Finding(
                "error", "instance", "project export is disabled on the source (Admin > Settings)"
            )
        )
    dst_settings = ctx.dst.app_settings()
    if "gitlab_project" not in (dst_settings.get("import_sources") or []):
        out.append(
            Finding(
                "error",
                "instance",
                "'GitLab export' is not an enabled import source on the destination "
                "(Admin > Settings > General > Import and export settings)",
            )
        )
    max_import_bytes = int(dst_settings.get("max_import_size") or 0) * 1024 * 1024

    try:
        git_ops.ensure_git_version()
    except GitMirrorError as e:
        out.append(Finding("error", "instance", str(e)))
    return out, max_import_bytes


def _members_findings(
    ctx: MigrationContext,
    project: MigrationProject,
    source: dict[str, Any],
    src_users: dict[int, dict[str, Any]],
    dst_emails: set[str],
) -> list[Finding]:
    out: list[Finding] = []
    unmapped: list[str] = []
    member_ids: set[Any] = set()
    for member in ctx.src.paginate(f"/projects/{source['id']}/members/all"):
        _checkpoint(f"while reading the members of {project.source_path}")
        member_ids.add(member["id"])
        problem = _mapping_problem(member["id"], src_users, dst_emails)
        if problem:
            unmapped.append(f"{member.get('username')} ({problem})")
    if unmapped:
        out.append(
            Finding(
                "warning",
                project.name,
                f"{len(unmapped)} member(s) will NOT be mapped; their contributions will be "
                "attributed to the importing admin: "
                + ", ".join(unmapped[:20])
                + (" …" if len(unmapped) > 20 else ""),
            )
        )
    out.extend(_contributor_findings(ctx, project, source, member_ids, src_users, dst_emails))
    return out


def _name_clash(
    ctx: MigrationContext, project: MigrationProject, plan: ProjectPlan
) -> list[Finding]:
    """An error if another destination project in the namespace has the source's name.

    A new project gets the source project's name, and GitLab refuses a name
    another project in the namespace already has (HTTP 400 "Project namespace
    name has already been taken"). An existing destination project is
    overwritten under a unique temporary name (migrate.temporary_name) and
    keeps its own, so this is checked only when creating.
    """
    name = str(plan.source.get("name") or plan.path)
    clashes = sorted(
        str(p.get("path_with_namespace") or p.get("path"))
        for p in ctx.dst.namespace_projects(plan.dest_namespace, name)
        if p.get("name") == name
    )
    if not clashes:
        return []
    return [
        Finding(
            "error",
            project.name,
            f"destination project '{clashes[0]}' is already named '{name}' in '{plan.namespace}'; "
            'GitLab would refuse the import ("Project namespace name has already been taken"). '
            f"Rename that project, or pre-create {project.target_path} (gitbit then imports into "
            "it and GitLab keeps its name)",
        )
    ]


def _mapping_problem(
    user_id: Any, src_users: dict[int, dict[str, Any]], dst_emails: set[str]
) -> Optional[str]:
    """Why GitLab will not map this source user to a destination user, or None."""
    user = src_users.get(user_id)
    if user is None:
        return "unknown user on source"
    public_email = (user.get("public_email") or "").strip().lower()
    if not public_email:
        return "no public email on source"
    if public_email not in dst_emails:
        return f"{public_email} not found on destination"
    return None


_END = object()


@dataclass
class _Scan:
    """Result of _contributors(). Truncation is what the scan itself saw, never
    a server-reported total."""

    users: dict[Any, str] = field(default_factory=dict)
    read: dict[str, int] = field(default_factory=dict)  # kind -> items read
    more: dict[str, bool] = field(default_factory=dict)  # kind -> items left unread
    notes_cut: int = 0  # items whose comments stopped at the per-item limit
    notes_budget_hit: int = 0  # items whose comments were (partly) left: budget used up
    unverifiable: int = 0  # issues / merge requests without a usable iid
    links: LinkTally = field(default_factory=LinkTally)  # links of the issues read


class _Lister:
    """A lazily paginated list read in parts, with one item of look-ahead."""

    def __init__(self, items: Any) -> None:
        self._items = iter(items)
        self._next: Any = _END
        self.done = False

    def take(self) -> Any:
        """The next item, or _END (and done) when the list is exhausted."""
        item, self._next = self._next, _END
        if item is _END:
            item = next(self._items, _END)
        self.done = item is _END
        return item

    def peek_more(self) -> bool:
        """True if an item is left (reads at most one more item / page)."""
        if self._next is _END and not self.done:
            self._next = next(self._items, _END)
            self.done = self._next is _END
        return not self.done


def _contributors(ctx: MigrationContext, source_id: int) -> _Scan:
    """Users who authored or are assigned to issues and merge requests, or wrote
    their comments; and the links of the issues read (scan.links).

    Three budgets (MigrationGlobal) keep preflight bounded and fair:
      - preflight_author_scan_limit issues plus merge requests: issues are
        read up to half of it, then merge requests up to what is left, then
        more issues if the merge requests needed less;
      - preflight_notes_per_item_limit comments per item;
      - preflight_notes_limit comments in all.
    Lists are paginated lazily (no further page once a budget is used up),
    and whether something was left unread is decided by the scan itself (one
    item of look-ahead), never by server-reported totals.
    """
    g = ctx.cfg.global_config
    scan = _Scan()
    params = {"state": "all", "scope": "all"}
    listers = {
        kind: _Lister(ctx.src.paginate(f"/projects/{source_id}/{kind}", params))
        for kind in ("issues", "merge_requests")
    }
    notes_left = [g.preflight_notes_limit]

    def add(person: Any) -> None:
        if isinstance(person, dict) and person.get("id") is not None:
            scan.users.setdefault(person["id"], str(person.get("username")))

    def item_notes(kind: str, iid: int) -> None:
        if notes_left[0] <= 0:
            scan.notes_budget_hit += 1
            return
        allowed = min(g.preflight_notes_per_item_limit, notes_left[0])
        taken = 0
        for note in ctx.src.paginate(f"/projects/{source_id}/{kind}/{iid}/notes"):
            if taken >= allowed:  # a comment is left unread
                if allowed < g.preflight_notes_per_item_limit:
                    scan.notes_budget_hit += 1
                else:
                    scan.notes_cut += 1
                break
            taken += 1
            add(note.get("author"))
        notes_left[0] -= taken

    def read(kind: str, budget: int) -> int:
        lister, count = listers[kind], 0
        while count < budget:
            # One or more requests per item (comments, issue links), up to
            # preflight_author_scan_limit items: stop at Ctrl-C / SIGTERM.
            _checkpoint("during the contributor scan")
            item = lister.take()
            if item is _END:
                break
            count += 1
            add(item.get("author"))
            add(item.get("assignee"))
            for person in item.get("assignees") or []:
                add(person)
            iid = positive_iid(item.get("iid"))
            if iid is None:
                scan.unverifiable += 1
            else:
                item_notes(kind, iid)
                if kind == "issues":
                    scan.links.read(ctx.src, source_id, iid)
        scan.read[kind] = scan.read.get(kind, 0) + count
        return count

    limit = g.preflight_author_scan_limit
    issues = read("issues", limit - limit // 2)
    merge_requests = read("merge_requests", limit - issues)
    read("issues", limit - issues - merge_requests)  # what merge requests did not need
    for kind, lister in listers.items():
        scan.more[kind] = lister.peek_more()
    return scan


def _contributor_findings(
    ctx: MigrationContext,
    project: MigrationProject,
    source: dict[str, Any],
    member_ids: set[Any],
    src_users: dict[int, dict[str, Any]],
    dst_emails: set[str],
) -> list[Finding]:
    """Contributors whose issues, merge requests or comments will not be mapped.

    GitLab's import maps a contribution to a destination user only through
    the export's member list (tree/project/project_members.ndjson), and only
    when, per https://docs.gitlab.com/user/project/settings/import_export/:
    "Required users must exist on the destination GitLab instance" and
    "Users must set a public email in their profiles on the source GitLab
    instance that matches their confirmed primary email address on the
    destination GitLab instance" — "If any of the previous conditions are not
    met, user contributions are not mapped correctly. Instead, all GitLab
    user associations are changed to the user who performed the import." An
    export made with administrator access includes inherited members ("Inherited
    project members as direct project members (if you have ... administrator
    access to the instance)"), so the member list is GET .../members/all. The
    lab confirmed that a non-member's issue and comment went to the importing
    admin.
    """
    g = ctx.cfg.global_config
    scan = _contributors(ctx, source["id"])
    out: list[Finding] = _issue_link_findings(ctx, project, scan)
    unmapped: list[str] = []
    for user_id, username in scan.users.items():
        if user_id in member_ids:
            continue  # members are reported by _members_findings
        reasons = ["not a project member"]
        problem = _mapping_problem(user_id, src_users, dst_emails)
        if problem:
            reasons.append(problem)
        unmapped.append(f"{username} ({'; '.join(reasons)})")
    if unmapped:
        out.append(
            Finding(
                "warning",
                project.name,
                f"{len(unmapped)} contributor(s) of issues, merge requests or comments will NOT "
                "be mapped (GitLab maps contributions only to users in the export's member "
                "list, project_members.ndjson); their work will be attributed to the importing "
                "admin. Add them as project members on the source (with a public email that "
                "matches their destination account) before migrating: "
                + ", ".join(unmapped[:20])
                + (" …" if len(unmapped) > 20 else ""),
            )
        )
    capped: list[str] = []
    if any(scan.more.values()):
        counts = "; ".join(
            f"{kind.replace('_', ' ')}: {scan.read[kind]} read"
            + (", more not read" if scan.more[kind] else " (all)")
            for kind in ("issues", "merge_requests")
        )
        capped.append(f"{counts} (preflight_author_scan_limit = {g.preflight_author_scan_limit})")
    if scan.notes_cut:
        capped.append(
            f"comments cut at {g.preflight_notes_per_item_limit} on {scan.notes_cut} item(s) "
            "(preflight_notes_per_item_limit)"
        )
    if scan.notes_budget_hit:
        capped.append(
            f"comments of {scan.notes_budget_hit} item(s) not (fully) read: "
            f"preflight_notes_limit = {g.preflight_notes_limit} was used up"
        )
    if capped:
        out.append(
            Finding(
                "warning",
                project.name,
                "contributor scan capped: " + "; ".join(capped) + ". Contributors of what was "
                "not read were not checked; raise the limits in migrate.json to check them all",
            )
        )
    if scan.unverifiable:
        out.append(
            Finding(
                "warning",
                project.name,
                f"{scan.unverifiable} issue or merge request(s) had no usable iid from the "
                "server; the authors of their comments are unverifiable and were not checked",
            )
        )
    return out


def _issue_link_findings(
    ctx: MigrationContext, project: MigrationProject, scan: _Scan
) -> list[Finding]:
    """A warning with the project's issue links, which GitLab does not export.

    Counted on the issues the contributor scan read (one GET
    /projects/:id/issues/:iid/links per issue, within its budget); when
    issues were left unread the count is a lower bound and says so.
    """
    count, capped = scan.links.count, scan.more.get("issues", False)
    if not count and not capped:
        return []
    limit = ctx.cfg.global_config.preflight_author_scan_limit
    where = (
        f" (counted on the first {scan.read.get('issues', 0)} issue(s); more were not read: "
        f"preflight_author_scan_limit = {limit})"
        if capped
        else ""
    )
    if count:
        what = f"{'at least ' if capped else ''}{count} issue link(s) will NOT be migrated"
    else:
        what = "issue links: none found"
    return [
        Finding(
            "warning",
            project.name,
            f"{what}{where}: links between issues are not in GitLab's export; recreate them "
            "on the destination by hand",
        )
    ]


def _leftover_findings(
    ctx: MigrationContext,
    project: MigrationProject,
    plan: ProjectPlan,
    journal: Optional[Journal],
) -> list[Finding]:
    """Projects at '<target path>-<32 hex>' in the target namespace.

    That is where GitLab runs an overwrite import; a failed one stays there
    with a full repository copy (lab, 19.1). One recorded in the project's
    journal as gitbit's upload is waited for (or, failed, deleted) by
    migrate: info. Any other is only reported: migrate never deletes it.
    `journal` is the project's journal as _project_checks read it (None for
    one that belongs to another migration).
    """
    uploads = set(journal.uploads) if journal is not None else set()
    out: list[Finding] = []
    for found in ctx.dst.namespace_projects(plan.dest_namespace, plan.path):
        path = str(found.get("path_with_namespace") or "")
        if not is_upload_path(project.target_path, path):
            continue
        where = f"{path} (project ID {found.get('id')})"
        if found.get("id") in uploads:
            out.append(
                Finding(
                    "info",
                    project.name,
                    f"{where} is gitbit's upload whose import was not seen to end; migrate "
                    "waits for it (and deletes it if GitLab's import failed)",
                )
            )
        else:
            out.append(
                Finding(
                    "warning",
                    project.name,
                    f"{where} looks like what a failed GitLab import leaves (a full copy of "
                    "the repository) and is not recorded as gitbit's upload, so gitbit will "
                    "not delete it: check it and delete it by hand if it is not needed",
                )
            )
    return out


def _reimport_finding(
    ctx: MigrationContext, project: MigrationProject, journal: Journal, unfinished: str
) -> Optional[Finding]:
    """For gitbit's own unfinished import: what migrate's check before a new export
    over it (migrate.check_before_reimport) will say, or None if migrate does
    not export again (it resumes at the git parity step) or has nothing to check.

    Only a journal whose import finished, or whose last check's result is
    recorded (dest_refs after a new export that did not finish), costs requests:
    the source snapshot, and the destination's refs if migrate would export
    again. A source that cannot be read counts as unchanged (logged; migrate
    then fails at its own snapshot).

    An error with migrate's own message when refs changed or no record exists
    (it blocks migrate); a warning if the destination's refs cannot be listed
    (migrate checks them again); otherwise info: the project is exported and
    imported again, which replaces the destination's data.
    """
    if not (journal.done("import") or journal.dest_refs is not None):
        return None
    try:
        current = snapshot(ctx, project)
    except OperationCancelled:
        raise
    except GitMirrorError as e:
        logger.warning("[%s] Cannot take the source snapshot: %s", project.name, e)
        return None
    if journal.done("import") and asdict(current) == journal.snapshot:
        return None  # resumed at the parity step
    again = (
        unfinished + "resumes it: the source changed since gitbit's import, so it exports "
        "and imports the project again, which replaces the destination's data."
    )
    try:
        check_before_reimport(ctx, project, current, journal)
    except ReimportRefused as e:
        return Finding("error", project.name, str(e))
    except OperationCancelled:
        raise
    except GitMirrorError as e:
        return Finding(
            "warning",
            project.name,
            f"{again} Gitbit could not list the destination's refs to check that nobody "
            f"changed them ({e}); migrate checks them before it exports",
        )
    return Finding(
        "info",
        project.name,
        f"{again} No branch, tag or other ref changed there since that import; issues, "
        "merge requests and other data are not compared",
    )


def _own_unfinished(journal: Optional[Journal], plan: ProjectPlan) -> bool:
    """True if the project's journal shows the destination is gitbit's own unfinished
    import. migrate checks such a destination before importing again even when
    it counts as empty (migrate.check_before_reimport), so its finding comes
    from _existing_data_finding."""
    return journal is not None and journal.owns(plan.dest) and journal.status != "succeeded"


def _existing_data_finding(
    ctx: MigrationContext,
    project: MigrationProject,
    plan: ProjectPlan,
    journal: Optional[Journal],
) -> Finding:
    """The destination holds data, or is gitbit's own unfinished import
    (_own_unfinished), and --force-overwrite was not given.

    Info when gitbit's upload may still be importing (the project at the target
    path is that upload, or gitbit's own import an overwrite upload replaces):
    migrate waits for it first. Fine (info) when the project's journal shows it
    is gitbit's own, unfinished import: migrate resumes it, and stops before the parity push if
    the destination's refs changed since the import. When the import finished
    and the source changed since, migrate exports and imports again instead,
    after checking the destination (_reimport_finding, the only case that
    reads the source or lists the destination): an error with migrate's own
    refusal when refs changed there or the journal has no record of them,
    else info saying it replaces the destination's data. A warning when the
    import finished but the journal has no record of the destination's refs
    (for example a 0.6.0 journal) and the source is unchanged: that push
    keeps the deletion guard, which still lets a few deletions through. When
    no import finished, info: migrate imports again. Otherwise an error naming
    the exact command that replaces the destination's data
    (migrate.force_overwrite_command, with the config path as given).
    `journal` is the project's journal as _project_checks read it (None for
    one that belongs to another migration, which is then its own error).
    """
    force = (
        f"run: {force_overwrite_command(ctx, project.source_path)} - this replaces the "
        "destination's data with the source project's"
    )
    # An overwrite upload is imported into a temporary project, so the target path
    # still shows the project it replaces (gitbit's own): migrate waits for it first.
    if (
        journal is not None
        and plan.dest is not None
        and journal.uploads
        and (int(plan.dest["id"]) in journal.uploads or journal.owns(plan.dest))
    ):
        return Finding(
            "info",
            project.name,
            f"{project.target_path} may still be importing gitbit's earlier upload; migrate "
            "waits for it",
        )
    if journal is not None and journal.owns(plan.dest):
        if journal.status != "succeeded":
            unfinished = (
                f"{project.target_path} holds gitbit's own unfinished import (journal: "
                f"{journal.status} at {journal.failed_stage or 'an unknown stage'}); migrate "
            )
            # Only a finished import resumes at the parity step, and only while the
            # source is unchanged; otherwise migrate checks the destination first.
            reimport = _reimport_finding(ctx, project, journal, unfinished)
            if reimport is not None:
                return reimport
            if journal.done("import") and journal.dest_refs is None:
                # migrate._check_destination_unchanged cannot check this destination.
                return Finding(
                    "warning",
                    project.name,
                    unfinished + "resumes it at the git parity step, but the journal has no "
                    "record of the destination's refs after gitbit's import: the push keeps "
                    "the deletion guard, which can still delete or reset a few branches or "
                    "tags changed on the destination since then",
                )
            if journal.done("import"):
                return Finding(
                    "info",
                    project.name,
                    unfinished + "resumes it, and stops before the git parity step if refs were "
                    "added or moved on the destination since gitbit's import",
                )
            # No import finished: nothing to compare the destination with.
            return Finding(
                "info",
                project.name,
                unfinished + "imports the project again, which replaces the destination's data",
            )
        return Finding(
            "error",
            project.name,
            f"{project.target_path} was already migrated by gitbit ({journal.updated_at}); "
            f"refusing to overwrite it. To migrate it again, {force}",
        )
    return Finding(
        "error",
        project.name,
        f"{project.target_path} already contains data that gitbit did not import (no "
        "matching journal); refusing to overwrite it. Only if that data may be destroyed, "
        f"{force}",
    )


def _project_checks(
    ctx: MigrationContext,
    project: MigrationProject,
    src_users: dict[int, dict[str, Any]],
    dst_emails: set[str],
    max_import_bytes: int,
) -> tuple[list[Finding], int]:
    """Return findings for one project and its estimated storage size in bytes."""
    where = f"during the pre-flight checks of {project.source_path}"
    try:
        plan = resolve(ctx, project)
    except OperationCancelled:
        raise  # interrupted (e.g. in an API retry wait): not a finding about the project
    except GitMirrorError as e:
        return [Finding("error", project.name, str(e))], 0
    _checkpoint(where)
    out: list[Finding] = []
    stats = plan.source.get("statistics") or {}
    size = int(stats.get("storage_size") or 0)

    # Read once, by migrate's rule: another migration's journal is migrate's
    # refusal here, and never makes the destination (or an upload) gitbit's.
    journal: Optional[Journal] = None
    try:
        journal = project_journal(ctx, project)
    except ForeignJournalError as e:
        out.append(Finding("error", project.name, str(e)))

    if plan.dest is None:
        out.append(Finding("info", project.name, f"will create {project.target_path}"))
        out.extend(_name_clash(ctx, project, plan))
    elif plan.dest_is_empty and (ctx.force_overwrite or not _own_unfinished(journal, plan)):
        out.append(
            Finding("info", project.name, f"will overwrite empty project {project.target_path}")
        )
    elif ctx.force_overwrite:
        out.append(
            Finding(
                "warning",
                project.name,
                f"{project.target_path} contains data and WILL BE DESTROYED " "(--force-overwrite)",
            )
        )
    else:
        out.append(_existing_data_finding(ctx, project, plan, journal))
    _checkpoint(where)
    out.extend(_leftover_findings(ctx, project, plan, journal))

    if max_import_bytes and size > max_import_bytes:
        out.append(
            Finding(
                "warning",
                project.name,
                # GitLab's max_import_size is a number of MiB: shown as the admin
                # sets it, with the project size in the same unit to compare.
                f"project storage is {size / 2**20:.1f} MiB and the destination's "
                f"max_import_size is {max_import_bytes // 2**20} MiB; the import may be "
                "rejected if the archive exceeds it",
            )
        )
    if plan.source.get("archived"):
        out.append(Finding("info", project.name, "source project is archived"))

    pid = plan.source["id"]
    not_exported = []
    for label, suffix in NOT_EXPORTED:
        if suffix is None:
            continue
        _checkpoint(where)
        try:
            count = ctx.src.count(f"/projects/{pid}{suffix}")
        except GitMirrorError:
            count = None
        if count:
            not_exported.append(f"{count} {label}")
    if not_exported:
        out.append(
            Finding(
                "warning",
                project.name,
                "NOT included in GitLab exports — recreate manually on the destination: "
                + ", ".join(not_exported),
            )
        )
    lost = [f"{attr} {value!r}" for attr, value, _ in not_exported_attributes(plan.source) if value]
    if lost:
        out.append(
            Finding(
                "warning",
                project.name,
                "NOT carried by GitLab's export and not migrated (set them on the destination "
                "by hand if needed): " + ", ".join(lost),
            )
        )
    _checkpoint(where)
    out.extend(_members_findings(ctx, project, plan.source, src_users, dst_emails))
    return out, size


def _check_projects(
    ctx: MigrationContext,
    projects: list[MigrationProject],
    workers: int,
    check: Any,
) -> list[tuple[list[Finding], int]]:
    """check(project) for every project, `workers` at a time; results in project order.

    Projects are started lazily, at most `workers` at once, like
    sync.run_parallel. After Ctrl-C / SIGTERM (cancel.requested()) or an
    error no project starts. The running ones stop at their next
    _checkpoint (about one request later) when interrupted, or when a
    project earlier in the configured order failed; one before the failed
    project runs on, as it would in a serial run. The pool is shut down
    before this returns or raises, so no worker thread is left. One INFO
    line is logged per finished project: '[3/40] group/app checked'.

    Raises:
        Exception: The error of the first project, in the configured order,
                   whose checks raised one.
        OperationCancelled: Interrupted before every project was checked.
    """
    results: dict[int, tuple[list[Finding], int]] = {}
    errors: dict[int, Exception] = {}
    queue = iter(enumerate(projects))
    running: dict[Future[tuple[list[Finding], int]], int] = {}
    run = _RunState()

    def one(index: int, project: MigrationProject) -> tuple[list[Finding], int]:
        _current.project = (index, run)
        try:
            cancel.check(f"before the checks of {project.source_path}")
            result: tuple[list[Finding], int] = check(project)
            return result
        except Exception:
            run.failed(index)  # _Stopped too: only ever after an earlier failure
            raise
        finally:
            _current.project = None

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="preflight") as pool:

        def start_next() -> None:
            if errors or cancel.requested():
                return
            item = next(queue, None)
            if item is not None:
                running[pool.submit(one, *item)] = item[0]

        for _ in range(workers):
            start_next()
        while running:
            finished, _ = wait(running, return_when=FIRST_COMPLETED)
            for future in finished:
                index = running.pop(future)
                try:
                    results[index] = future.result()
                except _Stopped:
                    continue  # an earlier project failed; its error is raised
                except Exception as e:  # raised below, in project order
                    errors[index] = e
                    continue
                logger.info(
                    "[%d/%d] %s checked", len(results), len(projects), projects[index].source_path
                )
                start_next()
    if errors:
        raise errors[min(errors)]
    if len(results) < len(projects):
        raise OperationCancelled(
            f"interrupted ({cancel.signal_name()}) before every project was checked"
        )
    return [results[index] for index in range(len(projects))]


def run_preflight(
    ctx: MigrationContext, projects: list[MigrationProject], parallel: Optional[int] = None
) -> list[Finding]:
    """Run every read-only check; return all findings (errors block migration).

    `parallel`: projects checked at once (the --parallel option); default
    MigrationGlobal.parallel. Never more threads than projects.
    """
    findings, max_import_bytes = _instance_checks(
        ctx, (ctx.src.raw_version(), ctx.dst.raw_version())
    )

    needs_lfs = any(p.lfs for p in projects)
    if needs_lfs and not git_ops.lfs_available():
        findings.append(
            Finding("error", "instance", "git-lfs is not installed but some projects use lfs=true")
        )

    src_users = {u["id"]: u for u in ctx.src.users()}
    dst_emails = {str(u.get("email") or "").lower() for u in ctx.dst.users()} - {""}

    workers = max(1, min(parallel or ctx.cfg.global_config.parallel, len(projects)))
    total = 0
    for project_findings, size in _check_projects(
        ctx,
        projects,
        workers,
        lambda project: _project_checks(ctx, project, src_users, dst_emails, max_import_bytes),
    ):
        findings.extend(project_findings)
        total += size

    free = shutil.disk_usage(_existing_parent(ctx.work_dir)).free
    # Each project needs its export archive plus a bare mirror (repo + LFS).
    needed = 2 * total
    level = "error" if free < total else ("warning" if free < needed else "info")
    findings.append(
        Finding(
            level,
            "instance",
            f"work_dir free space {size_text(free)}; projects total {size_text(total)} "
            f"(about {size_text(needed)} recommended)",
        )
    )
    archives = _archives_finding(ctx)
    if archives is not None:
        findings.append(archives)
    findings.append(
        Finding(
            "info",
            "instance",
            "never exported by GitLab, check manually: "
            + ", ".join(label for label, suffix in NOT_EXPORTED if suffix is None),
        )
    )
    return findings


_ANY_ARCHIVE = re.compile(".+" + ARCHIVE_SUFFIX)

_KEEP_EXPORTS = {
    "last": 'keep_exports = "last" keeps only the archive a project imported, once it '
    "migrated successfully",
    "none": 'keep_exports = "none" deletes a project\'s archives once it migrated successfully',
    "all": 'keep_exports = "all" keeps every archive',
}


def _archives_finding(ctx: MigrationContext) -> Optional[Finding]:
    """An info finding with the space export archives use in <work_dir>/exports.

    A single directory scan (nothing is created or opened): regular files
    named '<name>-<YYYYmmddTHHMMSS>.tar.gz'. None when there are none, or the
    folder does not exist or cannot be read.
    """
    exports = os.path.join(ctx.work_dir, "exports")
    count = size = 0
    try:
        with os.scandir(exports) as entries:
            for entry in entries:
                if _ANY_ARCHIVE.fullmatch(entry.name) and entry.is_file(follow_symlinks=False):
                    count += 1
                    size += entry.stat(follow_symlinks=False).st_size
    except OSError:
        return None
    if not count:
        return None
    return Finding(
        "info",
        "instance",
        f"{count} export archive(s) in {exports} use {size_text(size)}; delete those you no longer "
        f"need to reclaim the space ({_KEEP_EXPORTS[ctx.cfg.global_config.keep_exports]})",
    )


def _existing_parent(path: str) -> str:
    """Return path or its nearest existing ancestor (for disk usage queries)."""
    while not os.path.exists(path):
        path = os.path.dirname(path) or "/"
    return path
