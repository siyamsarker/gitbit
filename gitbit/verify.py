"""
Source-versus-destination verification for migrated GitLab projects.

verify_project() collects a list of Check results. A project passes only if
every check with severity 'error' passes. Checks performed:

  Git data (authoritative, SHA by SHA):
    repo refs   — every ref on the source equals the destination, except
                  GitLab-internal namespaces (exclude_refs).
    wiki refs   — the same for the wiki repository.
    mirror fsck — `git fsck --full` on the local mirror, when present.

  GitLab data (via the REST API):
    default branch, name, description          (error on mismatch; name is a
                                                warning for a pre-created
                                                destination project)
    visibility, archived                       (warning: GitLab may cap them)
    topics, ci_config_path                     (warning: not in GitLab's export,
                                                not migrated)
    issue links                                (warning: the source's count; not
                                                in GitLab's export, not migrated)
    issues, merge requests, releases, snippets,
    wiki pages                                 (counts must be equal)
    labels, milestones                         (every source title must exist;
                                                source labels: project labels only)
    LFS storage                                (warning: statistics are async)

Reports are written with fsutil.atomic_write() (mode 0600, never through a
symlink); missing report directories are created 0700.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, Iterable, Optional, Sequence

from . import cancel, git_ops
from .exceptions import GitMirrorError, OperationCancelled
from .fsutil import atomic_write, resolve_trusted, secure_mkdir
from .gitlab_api import GitLabClient
from .redact import clean


@dataclass
class Check:
    """One verification result.

    name and detail embed server data (titles, descriptions, ref names, git
    output); they are passed through redact.clean() when the Check is
    created, so no terminal control sequence or secret reaches the console
    or a report.
    """

    name: str
    ok: bool
    detail: str = ""
    severity: str = "error"  # "error" | "warning"

    def __post_init__(self) -> None:
        self.name = clean(self.name)
        self.detail = clean(self.detail)


@dataclass
class VerifyReport:
    """All checks for one project."""

    project: str
    source_path: str
    dest_path: str
    checks: list[Check] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """True when no error-severity check failed."""
        return all(c.ok for c in self.checks if c.severity == "error")

    def failures(self, severity: str = "error") -> list[Check]:
        """Failed checks of the given severity."""
        return [c for c in self.checks if not c.ok and c.severity == severity]

    def summary(self) -> str:
        """One line: passed/failed counts plus the names of failed checks."""
        errors = self.failures("error")
        warnings = self.failures("warning")
        text = f"{len(self.checks) - len(errors) - len(warnings)}/{len(self.checks)} checks passed"
        if errors:
            text += "; FAILED: " + ", ".join(f"{c.name} ({c.detail})" for c in errors)
        if warnings:
            text += "; warnings: " + ", ".join(c.name for c in warnings)
        return text


def is_excluded(ref: str, exclude_refs: Sequence[str]) -> bool:
    """True if ref matches an exclude pattern ('refs/x/*' = prefix, else exact)."""
    for pattern in exclude_refs:
        if pattern.endswith("*"):
            if ref.startswith(pattern[:-1]):
                return True
        elif ref == pattern:
            return True
    return False


def compare_refs(
    name: str,
    source: dict[str, str],
    dest: dict[str, str],
    exclude_refs: Sequence[str],
) -> Check:
    """Compare two {ref: sha} maps, ignoring excluded namespaces."""
    src = {r: s for r, s in source.items() if not is_excluded(r, exclude_refs)}
    dst = {r: s for r, s in dest.items() if not is_excluded(r, exclude_refs)}
    missing = sorted(set(src) - set(dst))
    extra = sorted(set(dst) - set(src))
    differ = sorted(r for r in set(src) & set(dst) if src[r] != dst[r])
    if not (missing or extra or differ):
        return Check(name, True, f"{len(src)} refs identical")
    parts = []
    for label, items in (("missing", missing), ("extra", extra), ("different", differ)):
        if items:
            shown = ", ".join(items[:10]) + (" …" if len(items) > 10 else "")
            parts.append(f"{len(items)} {label}: {shown}")
    return Check(name, False, "; ".join(parts))


def project_topics(project: dict[str, Any]) -> list[str]:
    """A project's topics, sorted ('tag_list' on GitLab < 14.0)."""
    return sorted(str(t) for t in (project.get("topics") or project.get("tag_list") or []))


def not_exported_attributes(
    src_project: dict[str, Any], dst_project: Optional[dict[str, Any]] = None
) -> list[tuple[str, Any, Any]]:
    """(attribute, source value, destination value) for each project attribute that
    GitLab's export leaves out and gitbit does not migrate.

    Verified in a real export archive (GitLab 18.11 and 19.4): the project's
    topics and its CI/CD configuration file path (ci_config_path) are not in
    it. Unset values are normalised ([] and ''), so 'unset' equals 'empty'.
    """
    dst_project = dst_project or {}
    return [
        ("topics", project_topics(src_project), project_topics(dst_project)),
        (
            "ci_config_path",
            src_project.get("ci_config_path") or "",
            dst_project.get("ci_config_path") or "",
        ),
    ]


def _count_check(name: str, src: Optional[int], dst: Optional[int]) -> Check:
    if src is None and dst is None:
        return Check(name, True, "not available on either server")
    if src == dst:
        return Check(name, True, f"{src}")
    return Check(name, False, f"source {src}, destination {dst}")


def _titles(items: Iterable[dict[str, Any]]) -> set[str]:
    return {str(i.get("title") or i.get("name")) for i in items}


def _subset_check(name: str, src: set[str], dst: set[str]) -> Check:
    missing = sorted(src - dst)
    if not missing:
        return Check(name, True, f"all {len(src)} present")
    return Check(name, False, f"{len(missing)} missing: {', '.join(missing[:10])}")


def _list_or_empty(
    client: GitLabClient, path: str, params: Optional[dict[str, Any]] = None
) -> list[dict[str, Any]]:
    try:
        return list(client.paginate(path, params))
    except GitMirrorError as e:
        if getattr(e, "status", None) == 404:
            return []
        raise


def positive_iid(value: Any) -> Optional[int]:
    """A server-sent iid as a positive int, or None if it is not one.

    It goes into an API path, so only an int or a string of ASCII digits is
    accepted (never '../x', a negative number, a bool or a fullwidth digit).
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value.isascii() and value.isdigit() and int(value) > 0:
        return int(value)
    return None


@dataclass
class IssueLinks:
    """Result of count_issue_links()."""

    links: int  # distinct links found
    issues_read: int
    capped: bool  # issues were left unread (the limit was reached)
    unverifiable: int = 0  # issues without a usable iid (their links not read)

    def describe(self, limit_name: str, limit: int) -> str:
        """'N issue link(s)', 'at least N issue link(s) (...)' and unchecked issues."""
        text = f"{self.links} issue link(s)"
        if self.capped:
            text = (
                f"at least {text} (counted on the first {self.issues_read} issue(s); "
                f"{limit_name} = {limit})"
            )
        if self.unverifiable:
            text += f"; {self.unverifiable} issue(s) without a usable iid were not checked"
        return text


class LinkTally:
    """Distinct issue links seen in GET /projects/:id/issues/:iid/links answers.

    A link between two issues of the same project is listed on both: links
    are counted once by their issue_link_id. Only an int (not a bool) is
    taken as an id; an entry without one, or with anything else (a list, a
    string, 1.0, true), counts on its own - server data never decides what
    is merged or crashes the count.
    """

    def __init__(self) -> None:
        self._seen: set[int] = set()
        self._anonymous = 0

    def read(self, client: GitLabClient, project_id: int, iid: int) -> None:
        """Add the links of issue `iid` (a 404 or a non-list answer adds none)."""
        links = client.get_or_none(f"/projects/{project_id}/issues/{iid}/links")
        for link in links if isinstance(links, list) else []:
            link_id = link.get("issue_link_id") if isinstance(link, dict) else None
            if isinstance(link_id, int) and not isinstance(link_id, bool):
                self._seen.add(link_id)
            else:
                self._anonymous += 1

    @property
    def count(self) -> int:
        return len(self._seen) + self._anonymous


def count_issue_links(client: GitLabClient, project_id: int, limit: int) -> IssueLinks:
    """Count the links between issues of a project (GitLab does not export them).

    GitLab has no project-wide endpoint, only GET /projects/:id/issues/:iid/links,
    so one request per issue, for at most `limit` issues (the list is read
    lazily; one item of look-ahead decides `capped`). See LinkTally.

    Raises:
        OperationCancelled: Ctrl-C / SIGTERM (checked before every issue).
    """
    tally = LinkTally()
    read = unverifiable = 0
    issues = client.paginate(f"/projects/{project_id}/issues", {"state": "all", "scope": "all"})
    for issue in issues:
        cancel.check("while counting the issue links")
        if read >= limit:
            return IssueLinks(tally.count, read, True, unverifiable)
        read += 1
        iid = positive_iid(issue.get("iid") if isinstance(issue, dict) else None)
        if iid is None:
            unverifiable += 1
        else:
            tally.read(client, project_id, iid)
    return IssueLinks(tally.count, read, False, unverifiable)


def _issue_links_check(client: GitLabClient, project_id: int, limit: int) -> Check:
    """Warning: the source's issue links, which the import does not carry.

    An API error becomes a warning; an interruption propagates (verify is
    then interrupted, never ok).
    """
    try:
        links = count_issue_links(client, project_id, limit)
    except OperationCancelled:
        raise
    except GitMirrorError as e:
        return Check("issue_links", False, f"cannot count the source's issue links: {e}", "warning")
    if not links.links and not links.capped:
        detail = "none on the source"
        if links.unverifiable:
            detail += f" ({links.unverifiable} issue(s) without a usable iid were not checked)"
        return Check("issue_links", True, detail, "warning")
    return Check(
        "issue_links",
        False,
        f"source has {links.describe('preflight_author_scan_limit', limit)}; links between "
        "issues are not in GitLab's export, so they were not migrated (recreate them by hand)",
        severity="warning",
    )


def api_checks(
    src: GitLabClient,
    dst: GitLabClient,
    src_project: dict[str, Any],
    dst_project: dict[str, Any],
    *,
    dest_precreated: bool = False,
    issue_link_limit: int = 20000,
) -> list[Check]:
    """Compare GitLab-level data of two projects through the REST API.

    dest_precreated: the destination project existed before the import
    (created by the user, then overwritten). GitLab keeps that project's
    name, so a different name is the user's choice: a warning, not an error.
    issue_link_limit: most source issues whose links are counted
    (preflight_author_scan_limit).
    """
    checks: list[Check] = []
    for attr, severity in (
        ("default_branch", "error"),
        ("name", "warning" if dest_precreated else "error"),
        ("description", "error"),
        # GitLab may cap visibility to the target group's, and archiving is a
        # separate flag; report differences without failing the project.
        ("visibility", "warning"),
        ("archived", "warning"),
    ):
        src_value, dst_value = src_project.get(attr), dst_project.get(attr)
        if severity == "error":
            src_value, dst_value = src_value or "", dst_value or ""
        same = src_value == dst_value
        detail = (
            ""
            if same
            else (f"source {src_project.get(attr)!r}, destination {dst_project.get(attr)!r}")
        )
        if not same and attr == "name" and dest_precreated:
            detail += " (the destination project existed before the import; GitLab kept its name)"
        checks.append(Check(attr, same, detail, severity=severity))

    for attr, src_value, dst_value in not_exported_attributes(src_project, dst_project):
        same = src_value == dst_value
        checks.append(
            Check(
                attr,
                same,
                (
                    ""
                    if same
                    else f"source {src_value!r}, destination {dst_value!r} (not in GitLab's "
                    "export: set it on the destination by hand if it is needed)"
                ),
                severity="warning",
            )
        )

    sid, did = src_project["id"], dst_project["id"]
    counted = (
        ("issues", "/issues", {"state": "all", "scope": "all"}),
        ("merge_requests", "/merge_requests", {"state": "all", "scope": "all"}),
        ("releases", "/releases", None),
        ("snippets", "/snippets", None),
    )
    for name, suffix, params in counted:
        checks.append(
            _count_check(
                name,
                src.count(f"/projects/{sid}{suffix}", params),
                dst.count(f"/projects/{did}{suffix}", params),
            )
        )

    checks.append(_issue_links_check(src, sid, issue_link_limit))

    src_wiki = src.get_or_none(f"/projects/{sid}/wikis")
    dst_wiki = dst.get_or_none(f"/projects/{did}/wikis")
    checks.append(
        _count_check(
            "wiki_pages",
            None if src_wiki is None else len(src_wiki),
            None if dst_wiki is None else len(dst_wiki),
        )
    )

    # Source: project-level labels only (group labels are group data and are not
    # part of a project export). GitLab 18.11 and 19.4 still list the parent
    # group's labels with include_ancestor_groups=false, marked
    # is_project_label=false, so they are filtered out here too (a label
    # without the field, from an older server, counts as a project label).
    # Destination: include ancestor groups, because GitLab may attach
    # imported labels to an existing group label.
    src_labels = _list_or_empty(
        src, f"/projects/{sid}/labels", {"include_ancestor_groups": "false"}
    )
    checks.append(
        _subset_check(
            "labels",
            _titles(label for label in src_labels if label.get("is_project_label", True)),
            _titles(
                _list_or_empty(dst, f"/projects/{did}/labels", {"include_ancestor_groups": "true"})
            ),
        )
    )
    checks.append(
        _subset_check(
            "milestones",
            _titles(_list_or_empty(src, f"/projects/{sid}/milestones")),
            _titles(_list_or_empty(dst, f"/projects/{did}/milestones")),
        )
    )

    src_lfs = (src_project.get("statistics") or {}).get("lfs_objects_size")
    dst_lfs = (dst_project.get("statistics") or {}).get("lfs_objects_size")
    if src_lfs:
        checks.append(
            Check(
                "lfs_storage",
                src_lfs == dst_lfs,
                f"source {src_lfs} bytes, destination {dst_lfs} bytes"
                + (
                    ""
                    if src_lfs == dst_lfs
                    else " (statistics update asynchronously; re-run verify)"
                ),
                severity="warning",
            )
        )
    return checks


def fsck_check(mirror_dir: str, *, timeout: int, label: Optional[str] = None) -> Optional[Check]:
    """Run git fsck on a local mirror if it exists.

    A directory that is not a bare git repository of its own
    (git_ops.check_mirror) fails the check.

    The check is named 'fsck <label>' (default: the directory name).
    """
    if not os.path.isdir(mirror_dir):
        return None
    name = f"fsck {label or os.path.basename(mirror_dir)}"
    try:
        git_ops.check_mirror(mirror_dir)  # never fsck an enclosing repository
        git_ops.fsck_mirror(mirror_dir, timeout=timeout)
        return Check(name, True, "no corruption")
    except OperationCancelled:
        raise  # interrupted: the project is unverified, not failed
    except GitMirrorError as e:
        return Check(name, False, str(e).splitlines()[0])


def write_report(
    reports: list[VerifyReport],
    path: str,
    *,
    interrupted: bool = False,
    unverified: Sequence[str] = (),
) -> None:
    """Write verification reports as JSON, atomically and owner-only (0600).

    An interrupted run (Ctrl-C, SIGTERM, ...) is never reported as ok: the
    payload then has "ok": false, "interrupted": true and the source paths of
    the projects not verified in "unverified".

    The parent directory is resolved with resolve_trusted() (e.g. a --report
    path below a linked $HOME), created with secure_mkdir() (0700) if missing,
    and must be a private directory of the user either way.

    Raises:
        UnsafePathError: If `path` or its directory is a symbolic link, or the
                         directory is shared or owned by someone else. A link
                         at `path` is left unchanged.
    """
    # The directory is resolved once (trusted links only); the file name itself
    # is never followed.
    parent = secure_mkdir(resolve_trusted(os.path.dirname(path) or os.curdir))
    path = os.path.join(parent, os.path.basename(path))
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "ok": all(r.ok for r in reports) and not interrupted,
        "interrupted": interrupted,
        "unverified": list(unverified),
        "projects": [dict(asdict(r), ok=r.ok) for r in reports],
    }
    atomic_write(path, json.dumps(payload, indent=2))
