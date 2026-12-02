"""In-memory stand-in for gitbit.gitlab_api.GitLabClient used by migration tests."""

from __future__ import annotations

import re
from typing import Any, Iterator, Optional

from gitbit.exceptions import GitLabAPIError
from gitbit.gitlab_api import Version

_PROJECT_SUB = re.compile(r"^/projects/(\d+)/(.+)$")

# GitLab's refusal of POST /projects/:id/export while an export is queued or
# running (lib/api/project_export.rb, Project::ExportAlreadyInProgress).
EXPORT_RUNNING_MESSAGE = (
    "An export is already running or queued for this project. Please try again once it's done."
)


def export_running_error(project_id: int) -> GitLabAPIError:
    """The GitLabAPIError GitLabClient raises for that HTTP 400 answer."""
    return GitLabAPIError(
        f"POST /projects/{project_id}/export returned HTTP 400: "
        f'{{"message":"{EXPORT_RUNNING_MESSAGE}"}}',
        status=400,
        request=f"POST /projects/{project_id}/export",
        server_message=EXPORT_RUNNING_MESSAGE,
    )


class FakeGitLab:
    """A tiny model of one GitLab server's REST API."""

    def __init__(self, version: str = "16.8.1", *, admin: bool = True) -> None:
        self._version = version
        self.user = {"username": "root", "is_admin": admin}
        self.settings: dict[str, Any] = {
            "project_export_enabled": True,
            "import_sources": ["gitlab_project"],
            "max_import_size": 0,
        }
        self.users_list: list[dict[str, Any]] = []
        self.namespaces: set[str] = set()
        self.projects: dict[int, dict[str, Any]] = {}
        # Per-project collections: {project_id: {"issues": [..], "labels": [..], ...}}
        self.data: dict[int, dict[str, list[Any]]] = {}
        self.export_statuses: list[str] = ["finished"]
        self.export_before = "none"
        # An export an earlier (e.g. interrupted) run left on the server, as the
        # export_status values GET /projects/:id/export returns before this run's
        # export is scheduled: one per GET, the last repeats. While the latest
        # one is queued, started or regeneration_in_progress, POST
        # /projects/:id/export is refused (see schedule_export).
        self.earlier_export: list[str] = []
        self._earlier_now: Optional[str] = None
        self.schedule_time: Optional[float] = 1_800_000_000.0
        self.import_statuses: list[dict[str, Any]] = [{"import_status": "finished"}]
        self.imports: list[dict[str, Any]] = []
        self.calls: list[str] = []
        self.searches: list[str] = []  # namespace_projects() searches (read-only)
        self.pending_swaps: dict[int, str] = {}  # overwrite imports: project id -> target
        # The project name inside uploaded archives (project.json); None: no clash modelled.
        self.archive_project_name: Optional[str] = None
        # Uploads whose import GitLab failed: project id -> import_error.
        self.failed_imports: dict[int, str] = {}
        # True: a finished overwrite import keeps the upload's (temporary) name.
        self.keep_temporary_name = False
        # True: DELETE /projects/:id only marks the project for deletion (GitLab 18.0+).
        self.delayed_deletion = False
        # True: DELETE /projects/:id is done by a background job, after the answer (CE < 18.0).
        self.async_deletion = False
        self.deleted: list[int] = []
        self.updates: list[tuple[int, dict[str, Any]]] = []
        self.download_estimates: list[Optional[int]] = []  # download_export(estimate=)
        self._next_id = 100

    # -- helpers for tests ---------------------------------------------------

    def add_project(self, path: str, **attrs: Any) -> dict[str, Any]:
        self._next_id += 1
        project = {
            "id": self._next_id,
            "path_with_namespace": path,
            "name": path.split("/")[-1],
            "description": "",
            "default_branch": "main",
            "visibility": "private",
            "archived": False,
            "empty_repo": False,
            "last_activity_at": "2026-10-01T00:00:00Z",
            "created_at": f"2026-11-25T00:{self._next_id // 60:02d}:{self._next_id % 60:02d}Z",
            "statistics": {"lfs_objects_size": 0, "storage_size": 1000},
        }
        project.update(attrs)
        self.projects[project["id"]] = project
        # GitLab lists the issues and merge requests of any project ([] if it has
        # none); a test removes one to model an answer of HTTP 404.
        self.data[project["id"]] = {"issues": [], "merge_requests": []}
        self.namespaces.add(path.rsplit("/", 1)[0])
        return project

    def set(self, project: dict[str, Any], resource: str, items: list[Any]) -> None:
        self.data[project["id"]][resource] = items

    def _find(self, path_or_id: str | int) -> Optional[dict[str, Any]]:
        """By ID, or by path ignoring case (GitLab's routes are case-insensitive)."""
        for p in self.projects.values():
            if str(p["id"]) == str(path_or_id):
                return p
            if isinstance(path_or_id, str) and (
                p["path_with_namespace"].casefold() == path_or_id.casefold()
            ):
                return p
        return None

    def _resource(self, path: str) -> Optional[list[Any]]:
        m = _PROJECT_SUB.match(path)
        if not m or int(m.group(1)) not in self.data:
            raise GitLabAPIError(f"GET {path} returned HTTP 404", status=404)
        return self.data[int(m.group(1))].get(m.group(2))

    # -- GitLabClient interface ---------------------------------------------

    def version(self) -> Version:
        return Version.parse(self._version)

    def raw_version(self) -> str:
        return self._version

    def current_user(self) -> dict[str, Any]:
        return dict(self.user)

    def app_settings(self) -> dict[str, Any]:
        return dict(self.settings)

    def users(self) -> list[dict[str, Any]]:
        return list(self.users_list)

    def project(
        self, path_or_id: str | int, *, statistics: bool = False
    ) -> Optional[dict[str, Any]]:
        p = self._find(path_or_id)
        return dict(p) if p else None

    def namespace(self, path: str) -> Optional[dict[str, Any]]:
        if path not in self.namespaces:
            return None
        return {"id": sorted(self.namespaces).index(path) + 1, "kind": "group", "full_path": path}

    def namespace_projects(self, namespace: dict[str, Any], search: str) -> list[dict[str, Any]]:
        """Projects directly in a namespace whose name contains `search` (GitLab:
        case-insensitive substring search)."""
        self.searches.append(search)
        return [
            dict(p)
            for p in self.projects.values()
            if p["path_with_namespace"].rsplit("/", 1)[0] == namespace["full_path"]
            and search.lower() in str(p["name"]).lower()
        ]

    def get(self, path: str, params: Optional[dict[str, Any]] = None) -> Any:
        items = self._resource(path)
        return [] if items is None else list(items)

    def get_or_none(self, path: str, params: Optional[dict[str, Any]] = None) -> Any:
        try:
            return self._resource(path)
        except GitLabAPIError:
            return None

    def paginate(self, path: str, params: Optional[dict[str, Any]] = None) -> Iterator[Any]:
        yield from self._resource(path) or []

    def count(self, path: str, params: Optional[dict[str, Any]] = None) -> Optional[int]:
        try:
            items = self._resource(path)
        except GitLabAPIError:
            return None
        return None if items is None else len(items)

    def export_status(self, project_id: int) -> str:
        if "schedule" not in self.calls:
            if not self.earlier_export:
                return self.export_before
            self._earlier_now = self.earlier_export[0]
            if len(self.earlier_export) > 1:
                self.earlier_export.pop(0)
            return self._earlier_now
        status = self.export_statuses[0]
        if len(self.export_statuses) > 1:
            self.export_statuses.pop(0)
        return status

    def schedule_export(self, project_id: int) -> Optional[float]:
        """POST /projects/:id/export. GitLab refuses it while an export of the
        project by the same user is queued or started (lib/api/project_export.rb
        rescues Project::ExportAlreadyInProgress with HTTP 400; app/models/
        project.rb check_duplicate_export!; lab: 18.11 -> 19.1)."""
        now = self._earlier_now or (self.earlier_export or [None])[0]
        if now in ("queued", "started", "regeneration_in_progress"):
            self.calls.append("schedule-refused")
            raise export_running_error(project_id)
        self.calls.append("schedule")
        return self.schedule_time

    def download_export(self, project_id: int, dest: str, *, estimate: Optional[int] = None) -> int:
        self.calls.append("download")
        self.download_estimates.append(estimate)
        with open(dest, "wb") as fh:
            fh.write(b"archive")
        return 7

    def import_project(self, archive: str, **kwargs: Any) -> dict[str, Any]:
        """POST /projects/import as GitLab 19.1 / 19.6 answered it in the lab.

        A project's name must be unique in its namespace: a name another
        project already has is refused at once (HTTP 400 "Project namespace
        name has already been taken"), also when overwriting the project that
        has it. Without a name, a new project is named after its path.

        An overwrite imports into a new project at the temporary path
        '<path>-<32 hex>' (the upload's response, named after the sent name or
        else after that path) and, when the import finishes, swaps it in at
        the target path: it keeps the upload's ID and created_at and takes
        the PRE-EXISTING project's name (unless keep_temporary_name). Until
        then the target path still shows the existing project.

        GitLab before 19.6 (lab: 19.1.10) gives the temporary project the
        archive's project name (archive_project_name) when no name is sent;
        if another project in the namespace has that name the import job
        fails asynchronously (import_status 'failed', "Validation failed:
        Project namespace name has already been taken, Name has already been
        taken") and the temporary project stays. 19.6 imports the same upload.
        """
        self.calls.append("import")
        self.imports.append(dict(kwargs, archive=archive))
        namespace, path = kwargs["namespace"], kwargs["path"]
        full_path = f"{namespace}/{path}"
        name = kwargs.get("name")
        existing = self._find(full_path)
        if existing and not kwargs.get("overwrite"):
            raise GitLabAPIError(
                "POST /projects/import returned HTTP 400: "
                '{"message":"Path has already been taken"}',
                status=400,
            )
        if name is not None and self._name_taken(namespace, name):
            raise GitLabAPIError(
                "POST /projects/import returned HTTP 400: "
                '{"message":"Project namespace name has already been taken"}',
                status=400,
            )
        if not existing:
            return self.add_project(full_path, name=name if name is not None else path)
        # Named after the existing project's path (its case may differ from the request's).
        temporary = f"{existing['path_with_namespace']}-{self._next_id + 1:032x}"
        created = self.add_project(
            temporary, name=name if name is not None else temporary.rsplit("/", 1)[1]
        )
        self.pending_swaps[created["id"]] = full_path
        archive_name = self.archive_project_name
        if (
            name is None
            and Version.parse(self._version) < Version(19, 6)
            and archive_name is not None
            and self._name_taken(namespace, archive_name, but=created["id"])
        ):
            self.failed_imports[created["id"]] = (
                f"Error importing repository  into {temporary} - Validation failed: "
                "Project namespace name has already been taken, Name has already been taken"
            )
        return created

    def _name_taken(self, namespace: str, name: str, but: Optional[int] = None) -> bool:
        return any(
            p["path_with_namespace"].rsplit("/", 1)[0] == namespace
            and p["name"] == name
            and p["id"] != but
            for p in self.projects.values()
        )

    def finish_import(self, project_id: int) -> None:
        """Swap a finished overwrite import in at its target path."""
        target = self.pending_swaps.pop(project_id, None)
        if target is None or project_id not in self.projects:
            return
        old = self._find(target)
        if old is not None and old["id"] != project_id:
            del self.projects[old["id"]]
            if not self.keep_temporary_name:
                self.projects[project_id]["name"] = old["name"]
        self.projects[project_id]["path_with_namespace"] = target

    def import_status(self, project_id: int) -> dict[str, Any]:
        if project_id in self.failed_imports:
            return {"import_status": "failed", "import_error": self.failed_imports[project_id]}
        status = self.import_statuses[0]
        if len(self.import_statuses) > 1:
            self.import_statuses.pop(0)
        if status.get("import_status") == "finished":
            self.finish_import(project_id)
        return dict(status)

    def delete_project(self, project_id: int) -> None:
        """DELETE /projects/:id: removed at once, or (delayed_deletion, GitLab 18.0+)
        marked for deletion and moved to '<path>-deletion_scheduled-<id>'."""
        self.calls.append("delete")
        self.deleted.append(project_id)
        project = self.projects.get(project_id)
        if project is None:
            raise GitLabAPIError(f"DELETE /projects/{project_id} returned HTTP 404", status=404)
        if self.delayed_deletion:
            project["marked_for_deletion_on"] = "2026-12-03"
            project["path_with_namespace"] += f"-deletion_scheduled-{project_id}"
        elif not self.async_deletion:
            del self.projects[project_id]
        # async_deletion (CE < 18.0): a background job deletes it later; until
        # then it looks unchanged.

    def update_project(self, project_id: int, **attrs: Any) -> dict[str, Any]:
        """PUT /projects/:id."""
        self.calls.append("update")
        self.updates.append((project_id, dict(attrs)))
        self.projects[project_id].update(attrs)
        return dict(self.projects[project_id])
