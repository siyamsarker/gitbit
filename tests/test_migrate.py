"""Tests for gitbit.migrate (GitLab servers faked in memory)."""

from __future__ import annotations

import copy
import json
import logging
import os
import re
import stat
from pathlib import Path
from typing import Any

import pytest

from gitbit import journal, migrate
from gitbit.archive import ArchiveInfo
from gitbit.config import MigrationConfig
from gitbit.exceptions import (
    GitLabAPIError,
    GitOperationError,
    MigrationError,
    RemoteNotFoundError,
    UnsafePathError,
)
from gitbit.gitlab_api import Version
from gitbit.migrate import MigrationContext, build_context, migrate_project
from gitbit.sync import RepoResult
from tests.fake_gitlab import FakeGitLab, export_running_error

SRC_URL = "https://old.example.com"
DST_URL = "https://new.example.com"
REFS = {
    "refs/heads/main": "a" * 40,
    "refs/tags/v1": "b" * 40,
    "refs/merge-requests/1/head": "c" * 40,
}


class World:
    """A source and destination fake GitLab plus the patched git layer."""

    def __init__(self, tmp_path: Path, mocker: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("OLD_T", "glpat-old-token")
        monkeypatch.setenv("NEW_T", "glpat-new-token")
        self.cfg = MigrationConfig.model_validate(
            {
                "global": {
                    "work_dir": str(tmp_path / "work"),
                    "poll_interval": 5,
                    "stage_timeout": 600,
                },
                "gitlab": {
                    "source": {"url": SRC_URL, "token_env": "OLD_T"},
                    "dest": {"url": DST_URL, "token_env": "NEW_T"},
                },
                "projects": [{"source_path": "g/app", "dest_path": "g/app"}],
            }
        )
        self.project = self.cfg.projects[0]
        self.src = FakeGitLab("16.8.1")
        self.dst = FakeGitLab("16.10.0")
        self.sp = self.src.add_project("g/app", name="App", description="desc")
        for resource, n in (("issues", 3), ("merge_requests", 2), ("releases", 1), ("snippets", 0)):
            self.src.set(self.sp, resource, [{}] * n)
        self.src.set(self.sp, "labels", [{"name": "bug"}])
        self.src.set(self.sp, "milestones", [{"title": "v1"}])
        self.src.set(self.sp, "wikis", [])
        self.dst.namespaces.add("g")
        # The exported archive carries the source project's name (project.json).
        self.dst.archive_project_name = "App"
        # Import copies the source project data, like a real GitLab import. An
        # overwrite imports into a temporary project, so the refs at the target
        # path change only when it finishes and is swapped in (a failed one
        # leaves the existing project as it was).
        original_import = self.dst.import_project
        original_finish = self.dst.finish_import
        pending_refs: dict[int, dict[str, str]] = {}

        def import_and_copy(archive: str, **kw: Any) -> dict:
            created = original_import(archive, **kw)
            self.dst.projects[created["id"]].update(
                {k: self.sp[k] for k in ("description", "default_branch")}
            )
            self.dst.data[created["id"]] = copy.deepcopy(self.src.data[self.sp["id"]])
            if kw.get("overwrite"):
                pending_refs[created["id"]] = dict(self.src_refs)
            else:
                self.dst_refs.update(self.src_refs)
            return created

        def finish_and_copy(project_id: int) -> None:
            original_finish(project_id)
            self.dst_refs.update(pending_refs.pop(project_id, {}))

        self.dst.import_project = import_and_copy  # type: ignore[method-assign]
        self.dst.finish_import = finish_and_copy  # type: ignore[method-assign]

        self.src_refs = dict(REFS)
        self.dst_refs: dict[str, str] = {}
        self.src_wiki: dict[str, str] = {}
        # The destination's wiki refs; None: the same as the source's.
        self.dst_wiki: dict[str, str] | None = None
        self.wiki_error = False
        self.dst_repo_missing = False
        self.dst_wiki_missing = False
        self.ls_calls = 0
        self.ls_excludes: list[set[str]] = []
        self.ls_follow: list[object] = []

        def fake_ls(url: str, auth: Any, timeout: int, **kw: Any) -> dict[str, str]:
            self.ls_calls += 1
            self.ls_excludes.append(set(kw.get("exclude", ())))
            self.ls_follow.append(kw.get("follow_redirects"))
            source = url.startswith(SRC_URL)
            if url.endswith(".wiki.git"):
                # GitLab has no wiki repository until the first page exists.
                if self.wiki_error or (not source and self.dst_wiki_missing):
                    raise RemoteNotFoundError("fatal: repository '…wiki.git/' not found")
                if source or self.dst_wiki is None:
                    return dict(self.src_wiki)
                return dict(self.dst_wiki)
            if not source and self.dst_repo_missing and not self.dst_refs:
                # Lab: importing a project without commits leaves no repository.
                raise RemoteNotFoundError(
                    "remote: A repository for this project does not exist yet."
                )
            return dict(self.src_refs) if source else dict(self.dst_refs)

        mocker.patch("gitbit.migrate._ls", side_effect=fake_ls)
        self.archive = ArchiveInfo(
            version="0.2.4", repo_refs=dict(REFS), newest_mtime=1_800_000_100.0
        )
        mocker.patch("gitbit.migrate.check_archive", side_effect=lambda path: self.archive)
        self.sync = mocker.patch(
            "gitbit.migrate.sync_repo",
            side_effect=lambda repo, *a, **k: RepoResult(repo.name, True, "export ok"),
        )
        self.now = 0.0

        def clock() -> float:
            self.now += 5.0
            return self.now

        self.ctx = MigrationContext(
            self.cfg,
            self.src,
            self.dst,  # type: ignore[arg-type]
            Version(16, 8, 1),
            Version(16, 10, 0),
            sleep=lambda s: None,
            clock=clock,
        )

    def run(self, dry_run: bool = False) -> RepoResult:
        return migrate_project(
            self.project,
            self.cfg.global_config.mirrors_dir,
            timeout=60,
            dry_run=dry_run,
            ctx=self.ctx,
        )


@pytest.fixture()
def world(tmp_path: Path, mocker: Any, monkeypatch: pytest.MonkeyPatch) -> World:
    return World(tmp_path, mocker, monkeypatch)


class TestHappyPath:
    def test_full_migration_succeeds(self, world: World, tmp_path: Path) -> None:
        result = world.run()
        assert result.success, result.message
        assert "checks passed" in result.message
        assert world.dst.calls == ["import"]
        assert world.src.calls == ["schedule", "download"]
        imported = world.dst.imports[0]
        assert imported["namespace"] == "g" and imported["path"] == "app"
        # A new project is created with overwrite=false: GitLab then refuses a path
        # someone took after gitbit checked it (security audit SEC1).
        assert imported["name"] == "App" and imported["overwrite"] is False
        assert imported["server_version"] == Version(16, 10, 0)
        report = json.loads((tmp_path / "work" / "reports" / "g__app.json").read_text())
        assert report["ok"] is True
        archives = list((tmp_path / "work" / "exports").iterdir())
        assert len(archives) == 1 and archives[0].name.startswith("g__app-")

    def test_work_directories_are_owner_only(self, world: World, tmp_path: Path) -> None:
        old = os.umask(0o022)
        try:
            assert world.run().success
        finally:
            os.umask(old)
        for d in ("work", "work/exports", "work/reports"):
            assert stat.S_IMODE((tmp_path / d).stat().st_mode) == 0o700, d
        report = tmp_path / "work" / "reports" / "g__app.json"
        assert stat.S_IMODE(report.stat().st_mode) == 0o600

    @pytest.mark.parametrize("sub", ["exports", "reports"])
    def test_symlinked_work_subdirectory_fails_the_project(
        self, world: World, tmp_path: Path, sub: str
    ) -> None:
        outside = tmp_path / "outside"
        outside.mkdir()
        (tmp_path / "work").mkdir(mode=0o700)
        (tmp_path / "work" / sub).symlink_to(outside, target_is_directory=True)
        result = world.run()
        assert not result.success and "symbolic link" in result.message
        assert list(outside.iterdir()) == []

    def test_parity_sync_uses_each_servers_auth_and_clean_urls(self, world: World) -> None:
        assert world.run().success
        repo = world.sync.call_args_list[0][0][0]
        assert repo.source == f"{SRC_URL}/g/app.git" and repo.dest == f"{DST_URL}/g/app.git"
        assert repo.source_auth.token_env == "OLD_T"
        assert repo.dest_auth.token_env == "NEW_T"
        assert (
            world.sync.call_args_list[0][1]["exclude_refs"] == world.cfg.global_config.exclude_refs
        )
        # Audit H1: no deletion guard on the parity sync - the destination was just
        # overwritten by the import of this source's export (see parity_sync).
        assert world.sync.call_args_list[0][1]["allow_deletions"] is True
        # Lab: a parity push failure was logged as "Export failed:".
        assert world.sync.call_args_list[0][1]["stage_names"] == (
            "Git parity fetch",
            "Git parity push",
        )

    def test_wiki_is_synced_when_it_has_content(self, world: World) -> None:
        world.src_wiki = {"refs/heads/main": "d" * 40}
        world.archive.wiki_refs = dict(world.src_wiki)
        assert world.run().success
        mirrors = world.cfg.global_config.mirrors_dir
        calls = [(c[0][0].name, c[0][1]) for c in world.sync.call_args_list]
        # The wiki mirror lives in '<mirrors>/.wikis/<name>': a project named
        # 'g/app__wiki' would collide with the old '<mirrors>/g__app__wiki'.
        assert calls == [("g__app", mirrors), ("g__app", os.path.join(mirrors, ".wikis"))]
        assert world.sync.call_args_list[1][0][0].source.endswith("/g/app.wiki.git")

    def test_wiki_failure_names_the_wiki(self, world: World) -> None:
        world.src_wiki = {"refs/heads/main": "d" * 40}
        world.archive.wiki_refs = dict(world.src_wiki)
        world.sync.side_effect = lambda repo, mirrors, **k: RepoResult(
            repo.name, not mirrors.endswith(".wikis"), "rejected"
        )
        result = world.run()
        assert not result.success and "git parity sync of g__app (wiki) failed" in result.message

    def test_overwrites_existing_empty_project(self, world: World) -> None:
        world.dst.add_project("g/app", empty_repo=True)
        assert world.run().success


class TestPrecreatedDestination:
    """The user's flow: an empty project with the source's name and path is
    created on the new server first, then gitbit imports into it."""

    def test_same_named_precreated_project_is_overwritten_with_a_temporary_name(
        self, world: World
    ) -> None:
        # Lab, GitLab 19.1.10: an overwrite WITHOUT a name failed in GitLab's
        # import job ("Project namespace name has already been taken, Name has
        # already been taken": the archive's name is the pre-created project's)
        # for 6 of 6 projects; with the same name it is refused with HTTP 400.
        # A unique temporary name imports on 19.1 and 19.6, and the finished
        # project has the pre-created project's name.
        world.dst.add_project("g/app", name="App", empty_repo=True)
        result = world.run()
        assert result.success, result.message
        imported = world.dst.imports[0]
        assert imported["overwrite"] is True
        assert migrate.is_temporary_name(imported["name"])
        assert world.dst.project("g/app")["name"] == "App"
        assert world.dst.updates == []  # GitLab restored the name itself
        assert "warnings" not in result.message

    def test_temporary_name_sent_is_logged(self, world: World, caplog) -> None:
        """Lab: the temporary name sent with an overwrite upload was never logged."""
        world.dst.add_project("g/app", name="App", empty_repo=True)
        with caplog.at_level(logging.INFO, logger="gitbit.migrate"):
            assert world.run().success
        sent = world.dst.imports[0]["name"]
        assert f"[g__app] Importing into existing g/app as temporary name '{sent}'" in [
            r.getMessage() for r in caplog.records if r.levelno == logging.INFO
        ]

    def test_a_new_project_logs_no_temporary_name(self, world: World, caplog) -> None:
        with caplog.at_level(logging.INFO, logger="gitbit.migrate"):
            assert world.run().success
        assert "temporary name" not in caplog.text

    @pytest.mark.parametrize("version", ["19.1.10", "19.6.1"])
    def test_fake_models_both_gitlab_versions(self, world: World, version: str) -> None:
        """The fake's model of the lab: without a unique name 19.1 fails the
        import asynchronously, 19.6 imports it."""
        world.dst._version = version
        world.dst.add_project("g/app", name="App", empty_repo=True)
        upload = world.dst.import_project("a", namespace="g", path="app", name=None, overwrite=True)
        status = world.dst.import_status(upload["id"])
        if version.startswith("19.1"):
            assert status["import_status"] == "failed"
            assert "Name has already been taken" in status["import_error"]
        else:
            assert status["import_status"] == "finished"
            assert world.dst.project("g/app")["name"] == "App"

    @pytest.mark.parametrize("path", ["app", "a" * 255, "_x.y-z"])
    def test_temporary_name_is_a_valid_unique_gitlab_project_name(self, path: str) -> None:
        # GitLab's project name rules (lib/gitlab/regex.rb project_name_regex,
        # app/models/project.rb: at most 255 characters): letters, digits,
        # emoji, '_', '.', '+', dashes and spaces; it starts with a letter,
        # digit, emoji or '_'. No parentheses.
        import re

        names = {migrate.temporary_name(path) for _ in range(20)}
        assert len(names) == 20
        for name in names:
            assert re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.+\- ]*", name), name
            assert len(name) <= 255 and migrate.is_temporary_name(name)
        assert not migrate.is_temporary_name("App")
        assert not migrate.is_temporary_name("gitbit-import-notahexvalue x")

    def test_temporary_name_left_by_gitlab_is_renamed_back(self, world: World) -> None:
        world.dst.add_project("g/app", name="My App", empty_repo=True)
        world.dst.keep_temporary_name = True  # if GitLab ever leaves it in place
        result = world.run()
        assert result.success, result.message
        dest = world.dst.project("g/app")
        assert dest["name"] == "My App"
        assert world.dst.updates == [(dest["id"], {"name": "My App"})]
        assert "renamed it back to 'My App'" in result.message

    def test_failed_rename_fails_the_project_with_the_name_to_set(self, world: World) -> None:
        world.dst.add_project("g/app", name="My App", empty_repo=True)
        world.dst.keep_temporary_name = True

        def refuse(pid: int, **attrs: Any) -> dict:
            raise GitLabAPIError("PUT /projects/1 returned HTTP 403: forbidden", status=403)

        world.dst.update_project = refuse  # type: ignore[method-assign]
        result = world.run()
        assert not result.success
        assert "rename it to 'My App' by hand" in result.message
        assert "HTTP 403" in result.message

    def test_a_name_that_is_not_gitbits_temporary_name_is_left(self, world: World) -> None:
        world.dst.add_project("g/app", name="App (new)", empty_repo=True)
        world.dst.keep_temporary_name = True
        original = world.dst.finish_import

        def users_rename(pid: int) -> None:
            original(pid)
            if pid in world.dst.projects:
                world.dst.projects[pid]["name"] = "Renamed by someone"

        world.dst.finish_import = users_rename  # type: ignore[method-assign]
        world.run()
        assert world.dst.updates == []
        assert world.dst.project("g/app")["name"] == "Renamed by someone"

    def _journal(self, world: World) -> dict:
        path = Path(world.cfg.global_config.work_dir) / "journal" / "g__app.json"
        return json.loads(path.read_text())

    def test_a_rename_by_the_user_between_runs_is_the_name_kept(self, world: World) -> None:
        """Review L5: dest_name was fixed on the first run, so a re-import whose
        temporary name GitLab left would have restored the OLD name."""
        world.dst.add_project("g/app", name="My App", empty_repo=True)
        world.sync.side_effect = lambda repo, *a, **k: RepoResult(repo.name, False, "rejected")
        assert not world.run().success  # gitbit's import is in place, parity failed
        assert self._journal(world)["dest_name"] == "My App"
        world.dst.update_project(world.dst.project("g/app")["id"], name="Renamed")  # the user
        world.dst.updates.clear()
        world.sync.side_effect = lambda repo, *a, **k: RepoResult(repo.name, True, "ok")
        world.dst.keep_temporary_name = True
        world.ctx.force_overwrite = True
        result = world.run()
        assert result.success, result.message
        assert world.dst.project("g/app")["name"] == "Renamed"
        assert "renamed it back to 'Renamed'" in result.message
        assert self._journal(world)["dest_name"] == "Renamed"

    @pytest.mark.parametrize(
        "dest, recorded, expected",
        [
            ({"id": 1, "name": "Renamed"}, "My App", "Renamed"),  # the user's new name
            ({"id": 1, "name": "gitbit-import-0123456789abcdef app"}, "My App", "My App"),
            ({"id": 7, "name": "Upload"}, "My App", "My App"),  # gitbit's in-flight upload
            ({"id": 1, "name": "gitbit-import-0123456789abcdef app"}, None, "App"),  # < 0.5.x
        ],
    )
    def test_refreshed_name(self, dest: dict, recorded: Any, expected: str) -> None:
        jr = journal.Journal("g__app", "g/app", "g/app", dest_name=recorded, uploads=[7])
        plan = migrate.ProjectPlan(source={"name": "App"}, dest=dest, namespace="g", path="app")
        assert migrate._refreshed_name(jr, plan) == expected

    def test_failed_rename_is_retried_by_retry_failed(self, world: World) -> None:
        """Review L6: the resume at the parity step renames again."""
        world.dst.add_project("g/app", name="My App", empty_repo=True)
        world.dst.keep_temporary_name = True
        original = world.dst.update_project
        calls = {"n": 0}

        def fails_once(pid: int, **attrs: Any) -> dict:
            calls["n"] += 1
            if calls["n"] == 1:
                raise GitLabAPIError("PUT /projects/1 returned HTTP 502", status=502)
            return original(pid, **attrs)

        world.dst.update_project = fails_once  # type: ignore[method-assign]
        first = world.run()
        assert not first.success and "rename it to 'My App' by hand" in first.message
        assert "--retry-failed - it resumes at the git parity step" in first.message
        temporary = world.dst.project("g/app")["name"]
        assert migrate.is_temporary_name(temporary)
        assert self._journal(world)["dest_name"] == "My App"  # not the temporary name
        result = world.run()  # --retry-failed
        assert result.success, result.message
        assert world.dst.project("g/app")["name"] == "My App"
        assert world.dst.calls.count("import") == 1  # resumed, not imported again

    def test_leftover_temporary_name_on_the_destination_is_replaced_by_the_sources(
        self, world: World
    ) -> None:
        # A destination that still carries a temporary name (e.g. left by a
        # run whose journal is gone) gets the source project's name back.
        world.dst.add_project("g/app", name="gitbit-import-0123456789abcdef app", empty_repo=True)
        world.dst.keep_temporary_name = True
        result = world.run()
        assert result.success, result.message
        assert world.dst.project("g/app")["name"] == "App"
        assert "renamed it back to 'App'" in result.message

    def test_reimport_into_gitbits_own_import_also_uses_a_temporary_name(
        self, world: World
    ) -> None:
        # Lab, 19.1: every re-import (retry, --force-overwrite) failed the same way.
        world.dst.add_project("g/app", name="App", empty_repo=True)
        assert world.run().success
        world.ctx.force_overwrite = True
        result = world.run()
        assert result.success, result.message
        assert migrate.is_temporary_name(world.dst.imports[1]["name"])
        assert world.dst.project("g/app")["name"] == "App"

    def test_precreated_project_keeps_its_own_name_with_a_warning(
        self, world: World, tmp_path: Path
    ) -> None:
        # GitLab keeps the pre-created project's name: the user chose it.
        world.dst.add_project("g/app", name="App (new)", empty_repo=True)
        result = world.run()
        assert result.success, result.message
        assert "warnings: name" in result.message
        report = json.loads((tmp_path / "work" / "reports" / "g__app.json").read_text())
        name = next(c for c in report["projects"][0]["checks"] if c["name"] == "name")
        assert name["severity"] == "warning" and "App (new)" in name["detail"]

    def test_created_project_is_named_like_the_source(self, world: World) -> None:
        assert world.run().success
        assert world.dst.imports[0]["name"] == "App"
        assert world.dst.project("g/app")["name"] == "App"

    def test_name_taken_by_another_project_fails_the_create(self, world: World) -> None:
        world.dst.add_project("g/other-path", name="App")
        result = world.run()
        assert not result.success
        assert "Project namespace name has already been taken" in result.message

    def test_dry_run_changes_nothing(self, world: World) -> None:
        result = world.run(dry_run=True)
        assert result.success and result.message.startswith("dry-run")
        assert world.src.calls == [] and world.dst.calls == []

    def test_old_export_switch_observed(self, world: World) -> None:
        world.src.export_before = "finished"
        world.src.export_statuses = ["finished", "regeneration_in_progress", "finished"]
        assert world.run().success

    def test_old_export_switch_not_observed_accepted_after_window(self, world: World) -> None:
        world.src.export_before = "finished"
        world.src.export_statuses = ["finished"]
        assert world.run().success
        assert world.now >= migrate._EXPORT_SWITCH_WINDOW

    def test_missing_date_header_relies_on_content(self, world: World, caplog) -> None:
        world.src.schedule_time = None
        assert world.run().success
        assert "no Date header" in caplog.text


class TestFailedUploadCleanup:
    """Lab (19.1): every failed overwrite import leaves its upload, a project at
    '<target path>-<32 hex>' holding a full repository copy. gitbit deletes
    only its OWN failed uploads: recorded in the journal's uploads, with the
    recorded created_at, import_status 'failed', at '<target path>-<hex>' in
    the target namespace. Anything else is reported, never deleted."""

    def _journal(self, world: World) -> dict:
        path = Path(world.cfg.global_config.work_dir) / "journal" / "g__app.json"
        return json.loads(path.read_text())

    def _fail_import(self, world: World, error: str = "boom") -> Any:
        """Make every upload's import fail; return the working import."""
        original = world.dst.import_project

        def failing(archive: str, **kw: Any) -> dict:
            created = original(archive, **kw)
            world.dst.failed_imports[created["id"]] = error
            return created

        world.dst.import_project = failing  # type: ignore[method-assign]
        return original

    def test_failed_new_project_at_the_target_path_is_kept_as_the_destination(
        self, world: World, caplog
    ) -> None:
        # Create path: the upload is the destination itself, gitbit's own
        # import, which the next run overwrites; nothing is deleted or reported.
        original = self._fail_import(world)
        result = world.run()
        assert not result.success and world.dst.deleted == []
        assert "did NOT delete" not in result.message and "did NOT delete" not in caplog.text
        upload = world.dst.project("g/app")
        assert self._journal(world)["imported"] == {str(upload["id"]): upload["created_at"]}
        world.dst.import_project = original  # type: ignore[method-assign]
        result = world.run()
        assert result.success, result.message
        assert world.dst.calls == ["import", "import"] and world.dst.deleted == []

    def test_own_failed_upload_is_deleted_and_reported(self, world: World) -> None:
        pre = world.dst.add_project("g/app", name="App", empty_repo=True)
        self._fail_import(world)
        result = world.run()
        assert not result.success and "boom" in result.message
        upload = world.dst.deleted
        assert len(upload) == 1 and upload[0] != pre["id"]
        assert upload[0] not in world.dst.projects
        assert f"deleted gitbit's failed upload g/app-{upload[0]:032x}" in result.message
        assert world.dst.project("g/app")["id"] == pre["id"]  # untouched
        data = self._journal(world)
        assert data["uploads"] == [] and str(upload[0]) not in data["imported"]

    @pytest.mark.parametrize("field", ["marked_for_deletion_on", "marked_for_deletion_at"])
    def test_marked_for_deletion_is_reported_as_such(self, world: World, field: str) -> None:
        world.dst.add_project("g/app", name="App", empty_repo=True)
        world.dst.delayed_deletion = True
        original = world.dst.delete_project

        def delete(pid: int) -> None:
            original(pid)
            marked = world.dst.projects[pid]
            marked[field] = marked.pop("marked_for_deletion_on")  # either field (versions)

        world.dst.delete_project = delete  # type: ignore[method-assign]
        self._fail_import(world)
        result = world.run()
        assert "is marked for deletion" in result.message
        assert "retention period" in result.message

    def test_deletion_still_in_progress_is_not_called_marked(self, world: World) -> None:
        """Review L3: CE < 18.0 deletes in a background job, without marking."""
        world.dst.add_project("g/app", name="App", empty_repo=True)
        world.dst.async_deletion = True
        self._fail_import(world)
        result = world.run()
        assert "deletion of gitbit's failed upload" in result.message
        assert "was requested and is in progress" in result.message
        assert "marked for deletion" not in result.message

    def test_failed_delete_is_reported(self, world: World) -> None:
        world.dst.add_project("g/app", name="App", empty_repo=True)
        self._fail_import(world)

        def refuse(pid: int) -> None:
            raise GitLabAPIError(f"DELETE /projects/{pid} returned HTTP 403", status=403)

        world.dst.delete_project = refuse  # type: ignore[method-assign]
        result = world.run()
        assert "could not delete gitbit's failed upload" in result.message
        assert "HTTP 403" in result.message and "delete it by hand" in result.message

    def test_lookup_error_after_the_delete_is_reported_as_requested(self, world: World) -> None:
        world.dst.add_project("g/app", name="App", empty_repo=True)
        self._fail_import(world)
        original = world.dst.project

        def flaky(path_or_id: Any, **kw: Any) -> Any:
            if world.dst.deleted and path_or_id == world.dst.deleted[0]:
                raise GitLabAPIError("GET /projects/x returned HTTP 502", status=502)
            return original(path_or_id, **kw)

        world.dst.project = flaky  # type: ignore[method-assign]
        result = world.run()
        assert "deletion of gitbit's failed upload" in result.message
        assert "requested" in result.message

    def test_failed_lookup_keeps_the_upload_recorded_for_the_next_run(self, world: World) -> None:
        world.dst.add_project("g/app", name="App", empty_repo=True)
        original = self._fail_import(world)
        lookup = world.dst.project

        def flaky(path_or_id: Any, **kw: Any) -> Any:
            if isinstance(path_or_id, int):
                raise GitLabAPIError("GET /projects/x returned HTTP 502", status=502)
            return lookup(path_or_id, **kw)

        world.dst.project = flaky  # type: ignore[method-assign]
        result = world.run()
        assert not result.success and "import of g/app failed: boom" in result.message
        assert "cannot look up gitbit's failed upload" in result.message
        upload = self._journal(world)["uploads"]
        assert len(upload) == 1 and world.dst.deleted == []
        world.dst.project = lookup  # type: ignore[method-assign]
        world.dst.import_project = original  # type: ignore[method-assign]
        result = world.run()  # the next run deletes it, then imports
        assert result.success, result.message
        assert world.dst.deleted == upload

    def test_upload_with_another_created_at_is_not_deleted(self, world: World) -> None:
        world.dst.add_project("g/app", name="App", empty_repo=True)
        original = world.dst.import_project

        def failing_and_recreated(archive: str, **kw: Any) -> dict:
            created = dict(original(archive, **kw))  # the upload's response
            world.dst.failed_imports[created["id"]] = "boom"
            world.dst.projects[created["id"]]["created_at"] = "2031-01-01T00:00:00Z"
            return created

        world.dst.import_project = failing_and_recreated  # type: ignore[method-assign]
        result = world.run()
        assert world.dst.deleted == []
        assert "gitbit did NOT delete it" in result.message
        assert "created_at" in result.message

    @pytest.mark.parametrize(
        "path",
        [
            "g/app-" + "0" * 31,  # not 32 hex digits
            "g/app-" + "G" * 32,
            "h/app-" + "0" * 32,  # another namespace
            "g/other-" + "0" * 32,
        ],
    )
    def test_upload_at_an_unexpected_path_is_not_deleted(self, world: World, path: str) -> None:
        world.dst.add_project("g/app", name="App", empty_repo=True)
        original = world.dst.import_project

        def failing_elsewhere(archive: str, **kw: Any) -> dict:
            created = original(archive, **kw)
            world.dst.failed_imports[created["id"]] = "boom"
            world.dst.projects[created["id"]]["path_with_namespace"] = path
            return created

        world.dst.import_project = failing_elsewhere  # type: ignore[method-assign]
        result = world.run()
        assert world.dst.deleted == []
        assert "gitbit did NOT delete it" in result.message

    def test_own_failed_upload_is_deleted_when_the_config_differs_in_case(
        self, world: World
    ) -> None:
        """Review L2: GitLab paths are case-insensitive."""
        world.project.dest_path = "g/App"
        pre = world.dst.add_project("g/app", name="App", empty_repo=True)
        self._fail_import(world)
        result = world.run()
        upload = world.dst.deleted
        assert len(upload) == 1 and upload[0] != pre["id"]
        assert f"deleted gitbit's failed upload g/app-{upload[0]:032x}" in result.message
        assert "did NOT delete" not in result.message

    def test_failed_create_at_the_target_in_another_case_gives_no_note(
        self, world: World, caplog
    ) -> None:
        world.project.dest_path = "g/App"
        original = world.dst.import_project

        def failing_lowercased(archive: str, **kw: Any) -> dict:
            created = original(archive, **kw)
            world.dst.failed_imports[created["id"]] = "boom"
            world.dst.projects[created["id"]]["path_with_namespace"] = "g/app"  # server's case
            return created

        world.dst.import_project = failing_lowercased  # type: ignore[method-assign]
        result = world.run()
        assert not result.success and world.dst.deleted == []
        assert "did NOT delete" not in result.message and "did NOT delete" not in caplog.text

    @pytest.mark.parametrize(
        "path, ok",
        [
            ("g/App-" + "0" * 32, True),
            ("G/app-" + "0123456789abcdef" * 2, True),
            ("g/app-" + "0123456789ABCDEF" * 2, False),  # GitLab's suffix is lowercase hex
            ("g/app-" + "0" * 31, False),
            ("g/apps-" + "0" * 32, False),
        ],
    )
    def test_upload_path_ignores_the_case_of_the_target_only(self, path: str, ok: bool) -> None:
        assert migrate.is_upload_path("g/app", path) is ok

    def test_only_ascii_letters_match_ignoring_case(self) -> None:
        """Review I-a: GitLab paths are ASCII; casefold() would also match the
        Kelvin sign (U+212A) with 'k' and 'ß' with 'ss'."""
        suffix = "-" + "0" * 32
        assert migrate.same_path("g/KIT", "g/kit")
        assert not migrate.same_path("g/Kit", "g/kit")
        assert not migrate.same_path("g/straße", "g/strasse")
        assert migrate.is_upload_path("g/kit", "G/KIT" + suffix)
        assert not migrate.is_upload_path("g/kit", "g/Kit" + suffix)
        assert not migrate.is_upload_path("g/strasse", "g/straße" + suffix)

    def test_upload_not_in_the_journal_is_not_deleted(self, world: World) -> None:
        world.dst.add_project("g/app", name="App", empty_repo=True)
        jr = journal.Journal("g__app", "g/app", "g/app", source_url=SRC_URL, dest_url=DST_URL)
        upload = world.dst.add_project("g/app-" + "a" * 32, name="x")
        jr.imported[str(upload["id"])] = upload["created_at"]  # recorded, but not an upload
        log: list[str] = []
        migrate._discard_failed_upload(world.ctx, world.project, jr, upload["id"], log)
        assert world.dst.deleted == [] and upload["id"] in world.dst.projects

    def test_upload_whose_import_did_not_fail_is_not_deleted(self, world: World) -> None:
        # e.g. finished with failed relations: it is the destination now.
        world.dst.add_project("g/app", name="App", empty_repo=True)
        bad = {"relation_name": "issues", "exception_class": "E", "exception_message": "x"}
        world.dst.import_statuses = [{"import_status": "finished", "failed_relations": [bad]}]
        result = world.run()
        assert not result.success and "failed relation" in result.message
        assert world.dst.deleted == []

    def test_earlier_run_failed_upload_is_deleted_on_the_rerun(self, world: World) -> None:
        """The user's 19.1 case: gitbit < 0.5.x left the failed uploads recorded."""
        world.dst.add_project("g/app", name="App", empty_repo=True)
        import signal

        from gitbit import cancel

        original = world.dst.import_status

        def interrupted(pid: int) -> dict:
            cancel.request(signal.SIGINT)
            return {"import_status": "started"}

        world.dst.import_status = interrupted  # type: ignore[method-assign]
        assert world.run().interrupted
        cancel.reset()
        world.dst.import_status = original  # type: ignore[method-assign]
        first = self._journal(world)["uploads"][0]
        world.dst.failed_imports[first] = "Validation failed: Name has already been taken"
        result = world.run()
        assert result.success, result.message
        assert world.dst.deleted == [first]
        assert f"deleted gitbit's failed upload g/app-{first:032x}" in result.message
        assert world.dst.calls.count("import") == 2

    def test_vanished_upload_is_not_deleted_again(self, world: World) -> None:
        jr = journal.Journal("g__app", "g/app", "g/app", source_url=SRC_URL, dest_url=DST_URL)
        jr.uploads.append(4711)
        jr.imported["4711"] = "2026-11-25T00:00:00Z"
        log: list[str] = []
        migrate._discard_failed_upload(world.ctx, world.project, jr, 4711, log)
        assert jr.uploads == [] and world.dst.deleted == [] and log == []


class TestRefusals:
    def test_source_missing(self, world: World) -> None:
        world.src.projects.clear()
        result = world.run()
        assert not result.success and "not found" in result.message

    def test_destination_group_missing(self, world: World) -> None:
        world.dst.namespaces.clear()
        result = world.run()
        assert not result.success and "does not exist" in result.message

    def test_lfs_objects_with_lfs_false(self, world: World) -> None:
        world.sp["statistics"]["lfs_objects_size"] = 5000
        result = world.run()
        assert not result.success and "lfs" in result.message.lower()
        assert world.src.calls == []

    def test_non_empty_destination_refused(self, world: World) -> None:
        existing = world.dst.add_project("g/app")
        world.dst.set(existing, "issues", [{}])
        result = world.run()
        assert not result.success and "refusing to overwrite" in result.message
        assert world.src.calls == []  # nothing exported or imported

    def test_non_empty_destination_with_force(self, world: World) -> None:
        world.dst.add_project("g/app")
        world.ctx.force_overwrite = True
        assert world.run().success


class TestExportFailures:
    def test_export_job_failed(self, world: World) -> None:
        world.src.export_statuses = ["started", "none"]
        result = world.run()
        assert not result.success and "export job failed" in result.message

    def test_export_status_failed_fails_at_once(self, world: World) -> None:
        """GitLab's export_status is 'failed' when the export job failed
        (app/models/project.rb export_status); it is not waited out."""
        world.src.export_statuses = ["started", "failed"]
        result = world.run()
        assert not result.success
        assert "export of g/app failed: GitLab reports the export failed" in result.message
        assert world.now < 100 and "download" not in world.src.calls

    def test_an_earlier_failed_export_is_not_this_runs_failure(self, world: World) -> None:
        world.src.export_before = "failed"
        world.src.export_statuses = ["failed", "failed", "started", "finished"]
        assert world.run().success

    def test_export_never_starts(self, world: World) -> None:
        world.src.export_statuses = ["none"]
        world.cfg.global_config.stage_timeout = 100000
        result = world.run()
        assert not result.success and "never started" in result.message

    def test_export_times_out(self, world: World) -> None:
        world.src.export_statuses = ["started"]
        result = world.run()
        assert not result.success and "did not finish within 600s" in result.message

    def test_stale_archive_rejected(self, world: World) -> None:
        world.archive.newest_mtime = 1_800_000_000.0 - 3600
        result = world.run()
        assert not result.success and "predates the export request" in result.message
        assert "import" not in world.dst.calls

    def test_bundle_mismatch_rejected(self, world: World) -> None:
        world.archive.repo_refs = {"refs/heads/main": "f" * 40}
        result = world.run()
        assert not result.success and "stale or incomplete" in result.message
        assert "import" not in world.dst.calls


class TestEarlierExportStillRunning:
    """Lab (18.11 -> 19.1): migrate --force-overwrite, Ctrl-C right after 'Exporting
    from source', then --retry-failed at once: 'POST /projects/6/export returned
    HTTP 400 "An export is already running or queued for this project…"'; the same
    retry 10 s later succeeded. gitbit waits for that export to end, then
    schedules its own: the running one may predate this run's snapshot."""

    def test_lab_sequence_retry_waits_and_exports_exactly_once(self, world: World) -> None:
        import signal

        from gitbit import cancel

        assert world.run().success
        world.ctx.force_overwrite = True
        world.src.calls.clear()
        original = world.src.export_status

        def interrupted_after_scheduling(project_id: int) -> str:
            if "schedule" in world.src.calls:
                cancel.request(signal.SIGINT)
                return "started"
            return original(project_id)

        world.src.export_status = interrupted_after_scheduling  # type: ignore[method-assign]
        second = world.run()
        assert second.interrupted and "download" not in world.src.calls
        cancel.reset()

        # --retry-failed at once: the interrupted run's export is still running.
        world.src.export_status = original  # type: ignore[method-assign]
        world.ctx.force_overwrite = False
        world.src.calls.clear()
        world.src.earlier_export = ["started", "started", "finished"]
        third = world.run()
        assert third.success, third.message
        assert world.src.calls == ["schedule-refused", "schedule", "download"]

    @pytest.mark.parametrize("settled", ["finished", "failed", "none"])
    def test_waits_until_it_ends_then_schedules_its_own(
        self, world: World, settled: str, caplog
    ) -> None:
        world.src.earlier_export = ["queued", "started", "started", settled]
        with caplog.at_level(logging.INFO, logger="gitbit.migrate"):
            result = world.run()
        assert result.success, result.message
        # Never the earlier export's archive: exactly one export of this run's own.
        assert world.src.calls == ["schedule-refused", "schedule", "download"]
        assert world.src.earlier_export == [settled]  # polled until it ended
        assert (
            "[g__app] GitLab is still running an earlier export of g/app (queued); waiting "
            "for it to end before exporting (an export that may have started before this "
            "run's source snapshot is never used)" in caplog.text
        )

    def test_another_export_started_meanwhile_is_waited_for_too(self, world: World) -> None:
        original = world.src.schedule_export
        refusals = {"left": 2}

        def schedule_export(project_id: int) -> Any:
            if refusals["left"]:
                refusals["left"] -= 1
                world.src.calls.append("schedule-refused")
                raise export_running_error(project_id)
            return original(project_id)

        world.src.schedule_export = schedule_export  # type: ignore[method-assign]
        assert world.run().success
        assert world.src.calls == ["schedule-refused", "schedule-refused", "schedule", "download"]

    def test_a_stuck_export_hits_the_timeout_with_a_clear_message(self, world: World) -> None:
        world.src.earlier_export = ["started"]
        result = world.run()
        assert not result.success and not result.interrupted
        assert result.message.startswith(
            "an export of g/app that was already queued or running on the source (e.g. "
            "started by an interrupted run) did not end within 600s (last status: started); "
            "gitbit schedules its own export only after it ends and never uses that one (it "
            "may predate this run's source snapshot) - if it is stuck, check the source "
            "server's Sidekiq logs; to retry: gitbit migrate -c migrate.json --retry-failed"
        ), result.message
        assert world.src.calls == ["schedule-refused"]
        assert world.dst.calls == []

    def test_ctrl_c_while_waiting_is_an_interruption(self, world: World) -> None:
        import signal

        from gitbit import cancel

        world.src.earlier_export = ["started"]
        original = world.src.export_status
        polls = {"n": 0}

        def export_status(project_id: int) -> str:
            polls["n"] += 1
            if polls["n"] == 3:
                cancel.request(signal.SIGINT)
            return original(project_id)

        world.src.export_status = export_status  # type: ignore[method-assign]
        result = world.run()
        assert not result.success and result.interrupted
        assert result.message.startswith(
            "interrupted (SIGINT) while waiting for an earlier export of g/app to end"
        ), result.message
        assert polls["n"] == 3 and world.src.calls == ["schedule-refused"]
        path = Path(world.cfg.global_config.work_dir) / "journal" / "g__app.json"
        data = json.loads(path.read_text())
        assert data["status"] == "interrupted" and data["failed_stage"] == "export"

    def test_any_other_http_400_still_fails_at_once(self, world: World) -> None:
        calls = {"n": 0}

        def schedule_export(project_id: int) -> Any:
            calls["n"] += 1
            raise GitLabAPIError(
                f"POST /projects/{project_id}/export returned HTTP 400: "
                '{"message":"excluded_relations contains unknown relations"}',
                status=400,
            )

        world.src.schedule_export = schedule_export  # type: ignore[method-assign]
        result = world.run()
        assert not result.success and "excluded_relations contains" in result.message
        assert calls["n"] == 1

    LAB_MESSAGE = (
        "An export is already running or queued for this project. Please try again once "
        "it's done."
    )

    @pytest.mark.parametrize(
        "status, request_, server_message",
        [
            (403, "POST /projects/101/export", LAB_MESSAGE),  # another status
            (500, "POST /projects/101/export", LAB_MESSAGE),
            (None, None, None),  # no HTTP answer
            # The phrase only elsewhere in the error: a path or another body field.
            (400, "POST /projects/101/export", "excluded_relations contains unknown relations"),
            # Not anchored at the start of GitLab's message.
            (400, "POST /projects/101/export", "Error: An export is already running or queued"),
            (400, "POST /projects/101/export", None),  # a 400 whose body is not JSON
            (400, "POST /projects/999/export", LAB_MESSAGE),  # another project
            (400, "GET /projects/101/export", LAB_MESSAGE),  # not the scheduling request
        ],
    )
    def test_only_gitlabs_own_refusal_of_this_export_is_waited_for(
        self, world: World, status: Any, request_: Any, server_message: Any
    ) -> None:
        calls = {"n": 0}

        def schedule_export(project_id: int) -> Any:
            calls["n"] += 1
            # The free text carries the phrase in every case (echoed body / path).
            raise GitLabAPIError(
                "POST /projects/101/export returned HTTP 400: "
                '{"message":"x","note":"An export is already running or queued"}',
                status=status,
                request=request_,
                server_message=server_message,
            )

        world.src.schedule_export = schedule_export  # type: ignore[method-assign]
        result = world.run()
        assert not result.success and calls["n"] == 1
        assert "already queued or running" not in result.message

    @pytest.mark.parametrize("case", ["exact", "lowercase"])
    def test_gitlabs_refusal_matches_ignoring_case(self, case: str) -> None:
        message = self.LAB_MESSAGE if case == "exact" else self.LAB_MESSAGE.lower()
        error = GitLabAPIError(
            "x", status=400, request="POST /projects/6/export", server_message=message
        )
        assert migrate._export_already_running(error, 6)
        assert not migrate._export_already_running(error, 7)

    def test_the_real_clients_error_for_the_lab_answer_matches(self) -> None:
        """End to end through GitLabClient: the lab's HTTP 400 body is recognised."""
        import responses

        from gitbit.gitlab_api import GitLabClient

        client = GitLabClient("https://old.example.com", "tok-1234", sleep=lambda s: None)
        with responses.RequestsMock() as mock:
            mock.post(
                "https://old.example.com/api/v4/projects/6/export",
                status=400,
                body=json.dumps({"message": self.LAB_MESSAGE}),
            )
            with pytest.raises(GitLabAPIError) as exc:
                client.schedule_export(6)
        assert migrate._export_already_running(exc.value, 6)


class TestImportFailures:
    def test_import_failed(self, world: World) -> None:
        world.dst.import_statuses = [{"import_status": "failed", "import_error": "boom"}]
        result = world.run()
        assert not result.success and "boom" in result.message

    def test_failed_relations_fail_the_project(self, world: World) -> None:
        world.dst.import_statuses = [
            {
                "import_status": "finished",
                "failed_relations": [
                    {
                        "relation_name": "merge_requests",
                        "exception_class": "RuntimeError",
                        "exception_message": "A failure occurred",
                    }
                ],
            }
        ]
        result = world.run()
        assert not result.success
        assert "1 failed relation" in result.message and "merge_requests" in result.message

    def test_import_error_is_sanitised(self, world: World) -> None:
        """S10(b): import_error comes from the server."""
        from tests.test_redact import PAYLOAD, assert_clean

        world.dst.import_statuses = [{"import_status": "failed", "import_error": PAYLOAD}]
        result = world.run()
        assert not result.success and "linkred" in result.message
        assert_clean(result.message)

    def test_huge_import_error_is_capped(self, world: World) -> None:
        """import_error is server text of any length; only its head and tail are kept."""
        from gitbit.redact import MAX_UNTRUSTED_TEXT

        error = "first line\n" + "spam " * 100_000 + "last words"
        world.dst.import_statuses = [{"import_status": "failed", "import_error": error}]
        result = world.run()
        assert not result.success
        assert len(result.message) < MAX_UNTRUSTED_TEXT + 500
        assert "first line" in result.message and "last words" in result.message
        assert "characters omitted ...]" in result.message

    @pytest.mark.parametrize("offset", [1, 4, 5, 7, 10, 16])
    def test_secret_across_the_cut_of_an_import_error_is_masked(
        self, world: World, offset: int
    ) -> None:
        from gitbit.redact import MAX_UNTRUSTED_TEXT, register_secret
        from tests.test_redact import longest_secret_run

        secret = "glpat-CUTzq7Wvx-0042"  # no word of the message ('import', ...) in it
        register_secret(secret)
        at = MAX_UNTRUSTED_TEXT // 2 - offset  # the head ends `offset` characters into it
        error = "." * at + secret + "." * (2 * MAX_UNTRUSTED_TEXT)
        world.dst.import_statuses = [{"import_status": "failed", "import_error": error}]
        result = world.run()
        assert not result.success and "characters omitted ...]" in result.message
        assert longest_secret_run(result.message, secret) < 4, result.message

    def test_split_token_in_import_error_is_masked(self, world: World) -> None:
        from gitbit.redact import register_secret
        from tests.test_redact import SPLIT_TOKEN, SPLITS, assert_no_token

        register_secret(SPLIT_TOKEN)
        error = " | ".join(SPLITS)
        world.dst.import_statuses = [{"import_status": "failed", "import_error": error}]
        result = world.run()
        assert not result.success
        assert_no_token(result.message)

    def test_split_token_in_failed_relations_is_masked(self, world: World) -> None:
        from gitbit.redact import register_secret
        from tests.test_redact import SPLIT_TOKEN, SPLITS, assert_no_token

        register_secret(SPLIT_TOKEN)
        relations = [
            {"relation_name": s, "exception_class": s, "exception_message": s} for s in SPLITS
        ]
        world.dst.import_statuses = [{"import_status": "finished", "failed_relations": relations}]
        result = world.run()
        assert not result.success
        assert_no_token(result.message)

    def test_failed_relations_are_sanitised(self, world: World) -> None:
        from tests.test_redact import PAYLOAD, assert_clean

        relation = {
            "relation_name": f"issues{PAYLOAD}",
            "exception_class": PAYLOAD,
            "exception_message": f"bad {PAYLOAD}",
        }
        world.dst.import_statuses = [{"import_status": "finished", "failed_relations": [relation]}]
        result = world.run()
        assert not result.success and "bad linkred" in result.message
        assert_clean(result.message)


class TestGitFollowRedirects:
    @pytest.mark.parametrize("follow", [False, True])
    def test_setting_reaches_ls_and_parity_sync(self, world: World, follow: bool) -> None:
        world.cfg.global_config.git_follow_redirects = follow
        assert world.run().success
        assert world.ls_follow and all(f is follow for f in world.ls_follow)
        assert all(c[1]["git_follow_redirects"] is follow for c in world.sync.call_args_list)

    def test_ls_passes_follow_redirects_to_git_env(self, mocker: Any) -> None:
        ls = mocker.patch("gitbit.migrate.git_ops.ls_remote", return_value={})
        migrate._ls("git@h:g/a.git", None, 30, follow_redirects=True)
        env = ls.call_args[1]["env"]
        values = {env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"] for i in range(2)}
        assert values["http.followRedirects"] == "initial"


class TestParityDiskSpace:
    """Before the parity sync clones the mirrors, free space must cover the
    project: max(1 GB, (repository_size + wiki_size + lfs_objects_size) x 1.1),
    sizes from the source project's statistics (bytes)."""

    GB = 10**9  # decimal, as every size gitbit shows

    def _sized(self, world: World) -> None:
        world.project.lfs = True
        world.sp["statistics"] = {
            "storage_size": 50 * self.GB,  # not what a mirror holds
            "repository_size": 2 * self.GB,
            "wiki_size": self.GB // 2,
            "lfs_objects_size": self.GB // 2,
        }

    def test_too_little_space_fails_before_the_clone(self, world: World, mocker: Any) -> None:
        self._sized(world)
        usage = mocker.patch(
            "gitbit.git_ops.shutil.disk_usage", return_value=mocker.Mock(free=3 * self.GB)
        )
        result = world.run()
        assert not result.success
        mirrors = world.cfg.global_config.mirrors_dir
        assert result.message.startswith(
            f"Insufficient disk space at {mirrors}: 3.00 GB free, need 3.30 GB"
        )
        usage.assert_called_once_with(mirrors)
        world.sync.assert_not_called()
        saved = journal.load_journal(world.cfg.global_config.work_dir, "g__app")
        assert saved is not None and saved.failed_stage == "parity"

    def test_enough_space_clones(self, world: World, mocker: Any) -> None:
        self._sized(world)
        mocker.patch(
            "gitbit.git_ops.shutil.disk_usage", return_value=mocker.Mock(free=int(3.31 * self.GB))
        )
        assert world.run().success
        world.sync.assert_called()

    def test_small_project_needs_the_usual_1_gb(self, world: World, mocker: Any) -> None:
        mocker.patch("gitbit.git_ops.shutil.disk_usage", return_value=mocker.Mock(free=self.GB - 1))
        result = world.run()
        assert not result.success and "999.9 MB free, need 1.00 GB" in result.message

    @pytest.mark.parametrize("bad", [True, -(10**12), "3000000000", 2.5e9, 2**63, 10**400])
    def test_an_invalid_statistic_is_skipped(self, world: World, bad: Any) -> None:
        """An invalid size (a bool, negative, string or float) is skipped; the
        valid ones still count. Nothing valid: the usual 1 GB applies."""
        stats = {"repository_size": 5 * self.GB, "wiki_size": bad, "lfs_objects_size": 0}
        assert migrate._parity_space_gb({"statistics": stats}) == 5.5
        assert migrate._parity_space_gb({"statistics": {"wiki_size": bad}}) == 1.0
        assert migrate._parity_space_gb({"statistics": bad}) == 1.0

    def test_existing_mirror_is_not_checked(self, world: World, mocker: Any) -> None:
        """A fetch into an existing mirror only adds what changed."""
        self._sized(world)
        os.makedirs(os.path.join(world.cfg.global_config.mirrors_dir, "g__app"))
        mocker.patch("gitbit.git_ops.shutil.disk_usage", side_effect=AssertionError("checked"))
        mocker.patch("gitbit.migrate.fsck_check", return_value=None)  # not a real mirror
        assert world.run().success


class TestParitySyncConfig:
    """Internal RepoConfig objects inherit allow_insecure_http and never raise raw errors."""

    def _snap(self) -> migrate.Snapshot:
        return migrate.Snapshot(dict(REFS), {}, None)

    def test_http_source_server_allowed_over_http(self, world: World) -> None:
        from gitbit.config import GitLabServerConfig

        world.cfg.gitlab.source = GitLabServerConfig(
            url="http://old.example.com", token_env="OLD_T", allow_insecure_http=True
        )
        migrate.parity_sync(world.ctx, world.project, self._snap())
        repo = world.sync.call_args_list[0][0][0]
        assert repo.source == "http://old.example.com/g/app.git"
        assert repo.allow_insecure_http is True
        assert repo.dest.startswith("https://")

    def test_https_servers_keep_strict_repo_config(self, world: World) -> None:
        migrate.parity_sync(world.ctx, world.project, self._snap())
        assert world.sync.call_args_list[0][0][0].allow_insecure_http is False

    def test_invalid_internal_repo_config_is_a_migration_error(
        self, world: World, mocker: Any
    ) -> None:
        from pydantic import BaseModel, ValidationError

        class Strict(BaseModel):
            x: int

        try:
            Strict(x="nope")  # type: ignore[arg-type]
        except ValidationError as e:
            error = e
        mocker.patch("gitbit.migrate.RepoConfig", side_effect=error)
        with pytest.raises(MigrationError, match="cannot build the git parity config"):
            migrate.parity_sync(world.ctx, world.project, self._snap())
        # Through migrate_project it is an ordinary project failure, not "unexpected".
        result = world.run()
        assert not result.success
        assert "cannot build the git parity config" in result.message


class TestLegacyWikiMirror:
    """gitbit < 0.5 kept wiki mirrors at '<mirrors>/<name>__wiki'; they move once."""

    def _snap(self) -> migrate.Snapshot:
        return migrate.Snapshot(dict(REFS), {"refs/heads/main": "d" * 40}, None)

    def _legacy(
        self, world: World, url: str = f"{SRC_URL}/g/app.wiki.git", name: str = "g__app__wiki"
    ) -> Path:
        legacy = Path(world.cfg.global_config.mirrors_dir) / name
        legacy.mkdir(parents=True)
        (legacy / "HEAD").write_text("ref: refs/heads/main\n")
        (legacy / "config").write_text(f'[remote "origin"]\n\turl = {url}\n')
        return legacy

    def _new(self, world: World) -> Path:
        return Path(world.cfg.global_config.mirrors_dir) / ".wikis" / "g__app"

    def test_legacy_wiki_mirror_is_moved_once(self, world: World, caplog) -> None:
        legacy = self._legacy(world)
        new = self._new(world)
        with caplog.at_level(logging.INFO, logger="gitbit.migrate"):
            migrate.parity_sync(world.ctx, world.project, self._snap())
        assert not legacy.exists()
        assert (new / "HEAD").read_text() == "ref: refs/heads/main\n"
        assert oct(new.parent.stat().st_mode & 0o777) == "0o700"
        assert "Moved legacy wiki mirror" in caplog.text
        migrate.parity_sync(world.ctx, world.project, self._snap())  # nothing left to move
        assert (new / "HEAD").exists()

    def test_mirror_from_0_3_with_token_in_url_is_recognised(self, world: World) -> None:
        legacy = self._legacy(world, url="https://oauth2:glpat-old@old.example.com/g/app.wiki.git")
        migrate.parity_sync(world.ctx, world.project, self._snap())
        assert not legacy.exists() and (self._new(world) / "HEAD").exists()

    @pytest.mark.parametrize(
        "url",
        [
            f"{SRC_URL}/g/app__wiki.git",  # the repository of project g/app__wiki
            f"{SRC_URL}/other/app.wiki.git",  # another project's wiki (shared work_dir)
            "",
        ],
    )
    def test_not_moved_when_origin_is_not_this_wiki(self, world: World, caplog, url: str) -> None:
        legacy = self._legacy(world, url=url)
        if not url:
            (legacy / "config").unlink()
        with caplog.at_level(logging.WARNING, logger="gitbit.migrate"):
            migrate.parity_sync(world.ctx, world.project, self._snap())
        assert (legacy / "HEAD").exists() and not self._new(world).exists()
        assert "not moved" in caplog.text and "origin" in caplog.text

    def test_both_locations_warned_and_left(self, world: World, caplog) -> None:
        legacy = self._legacy(world)
        new = self._new(world)
        new.mkdir(parents=True)
        with caplog.at_level(logging.WARNING, logger="gitbit.migrate"):
            migrate.parity_sync(world.ctx, world.project, self._snap())
        assert (legacy / "HEAD").exists() and list(new.iterdir()) == []
        assert "both" in caplog.text and str(legacy) in caplog.text

    def test_not_moved_without_a_wiki_to_sync(self, world: World) -> None:
        legacy = self._legacy(world)
        migrate.parity_sync(world.ctx, world.project, migrate.Snapshot(dict(REFS), {}, None))
        assert (legacy / "HEAD").exists()

    @pytest.mark.parametrize("other", ["g/app__wiki", "g/app__WIKI", "G/App__Wiki"])
    def test_not_moved_when_a_project_has_that_name_ignoring_case(
        self, world: World, caplog, other: str
    ) -> None:
        # Reviewer D4: 'grp/app__WIKI' owns 'grp__app__WIKI', which IS
        # 'grp__app__wiki' on a case-insensitive file system.
        from gitbit.config import MigrationProject

        world.cfg.projects.append(MigrationProject(source_path=other))
        legacy = self._legacy(world)  # even with a matching origin URL
        with caplog.at_level(logging.WARNING, logger="gitbit.migrate"):
            migrate.parity_sync(world.ctx, world.project, self._snap())
        assert (legacy / "HEAD").exists()
        assert "not moved" in caplog.text

    def test_symlinked_legacy_wiki_mirror_is_left_alone(self, world: World, tmp_path: Path) -> None:
        outside = tmp_path / "outside"
        outside.mkdir()
        mirrors = Path(world.cfg.global_config.mirrors_dir)
        mirrors.mkdir(parents=True)
        (mirrors / "g__app__wiki").symlink_to(outside, target_is_directory=True)
        migrate.parity_sync(world.ctx, world.project, self._snap())
        assert (mirrors / "g__app__wiki").is_symlink()
        assert not self._new(world).exists()
        assert list(outside.iterdir()) == []

    def test_symlinked_wikis_directory_fails_the_project(
        self, world: World, tmp_path: Path
    ) -> None:
        self._legacy(world)
        outside = tmp_path / "outside"
        outside.mkdir()
        (Path(world.cfg.global_config.mirrors_dir) / ".wikis").symlink_to(
            outside, target_is_directory=True
        )
        with pytest.raises(UnsafePathError, match="symbolic link"):
            migrate.parity_sync(world.ctx, world.project, self._snap())
        assert list(outside.iterdir()) == []

    def test_verify_checks_a_not_yet_adopted_legacy_wiki_mirror(
        self, world: World, mocker: Any
    ) -> None:
        assert world.run().success
        legacy = self._legacy(world)
        (Path(world.cfg.global_config.mirrors_dir) / "g__app").mkdir()
        mocker.patch("gitbit.verify.git_ops.check_mirror")  # plain directories here
        fsck = mocker.patch("gitbit.verify.git_ops.fsck_mirror")
        report = migrate.verify_project(world.ctx, world.project)
        names = [c.name for c in report.checks if c.name.startswith("fsck")]
        assert names == ["fsck g__app", "fsck g__app (wiki, legacy location)"]
        assert fsck.call_args_list[1][0][0] == str(legacy)

    def test_verify_ignores_a_legacy_directory_of_another_repository(
        self, world: World, mocker: Any
    ) -> None:
        assert world.run().success
        self._legacy(world, url=f"{SRC_URL}/g/app__wiki.git")
        mocker.patch("gitbit.verify.git_ops.fsck_mirror")
        report = migrate.verify_project(world.ctx, world.project)
        assert not any("wiki" in c.name for c in report.checks if c.name.startswith("fsck"))


class TestOwnedWorkDirectories:
    """R5: directories gitbit owns are tightened, user-configured ones refused."""

    def test_default_work_dir_and_old_archives_tightened(self, world: World) -> None:
        from gitbit.config import gitbit_home

        work = Path(gitbit_home()) / "migration"
        (work / "exports").mkdir(parents=True)
        work.parent.chmod(0o700)
        work.chmod(0o775)  # 0.3.x / umask 002
        (work / "exports").chmod(0o755)
        old = work / "exports" / "g__app-20250101T000000.tar.gz"
        old.write_bytes(b"old archive")
        old.chmod(0o644)
        world.cfg.global_config.work_dir = str(work)
        world.cfg.global_config.keep_exports = "all"  # keep the old archive to look at
        assert world.run().success
        for d in (work, work / "exports", work / "reports", work / "mirrors"):
            assert stat.S_IMODE(d.stat().st_mode) == 0o700, d
        assert stat.S_IMODE(old.stat().st_mode) == 0o600

    def test_gitbit_subdirectories_of_a_user_work_dir_tightened(
        self, world: World, tmp_path: Path
    ) -> None:
        work = tmp_path / "work"
        for sub in ("exports", "reports"):
            (work / sub).mkdir(parents=True)
            (work / sub).chmod(0o777)
        work.chmod(0o700)
        assert world.run().success
        for sub in ("exports", "reports"):
            assert stat.S_IMODE((work / sub).stat().st_mode) == 0o700

    def test_user_configured_shared_work_dir_refused_not_chmodded(
        self, world: World, tmp_path: Path
    ) -> None:
        work = tmp_path / "work"
        work.mkdir()
        work.chmod(0o775)
        result = world.run()
        assert not result.success and "chmod go-w" in result.message
        assert stat.S_IMODE(work.stat().st_mode) == 0o775
        assert world.src.calls == []


class TestAfterImport:
    def test_parity_sync_refuses_a_folder_that_is_not_a_mirror(
        self, world: World, mocker: Any
    ) -> None:
        """Audit F1: migrate's mirrors are checked too (the real sync_repo, check_mirror)."""
        from gitbit.sync import sync_repo

        mocker.patch("gitbit.migrate.sync_repo", side_effect=sync_repo)
        folder = Path(world.cfg.global_config.mirrors_dir) / "g__app"
        folder.mkdir(parents=True)
        with pytest.raises(MigrationError, match=re.escape(f"{folder} exists but is not a")):
            migrate.parity_sync(world.ctx, world.project, migrate.Snapshot(dict(REFS), {}, None))
        assert list(folder.iterdir()) == []

    def test_parity_sync_failure(self, world: World) -> None:
        world.sync.side_effect = lambda repo, *a, **k: RepoResult(repo.name, False, "rejected")
        result = world.run()
        assert not result.success and "parity sync" in result.message

    def test_verification_mismatch_fails(self, world: World, tmp_path: Path) -> None:
        original = world.dst.import_project

        def lossy(archive: str, **kw: Any) -> dict:
            created = original(archive, **kw)
            world.dst.data[created["id"]]["issues"] = [{}]  # 1 instead of 3
            return created

        world.dst.import_project = lossy  # type: ignore[method-assign]
        result = world.run()
        assert not result.success and "verification failed" in result.message
        assert "issues (source 3, destination 1)" in result.message
        report = json.loads((tmp_path / "work" / "reports" / "g__app.json").read_text())
        assert report["ok"] is False

    def test_source_changed_during_migration(self, world: World) -> None:
        original = world.dst.import_project

        def push_during_import(archive: str, **kw: Any) -> dict:
            created = original(archive, **kw)
            world.src_refs["refs/heads/main"] = "e" * 40
            world.dst_refs["refs/heads/main"] = "e" * 40  # parity sync would copy it
            return created

        world.dst.import_project = push_during_import  # type: ignore[method-assign]
        result = world.run()
        assert not result.success and "source modified during migration" in result.message

    def test_activity_changed_during_migration(self, world: World) -> None:
        world.src.set(world.sp, "events", [{"id": 500}])
        original = world.dst.import_project

        def comment_during_import(archive: str, **kw: Any) -> dict:
            created = original(archive, **kw)
            world.src.set(world.sp, "events", [{"id": 501}])  # e.g. a new comment
            return created

        world.dst.import_project = comment_during_import  # type: ignore[method-assign]
        result = world.run()
        assert not result.success
        assert "new project activity (event 500 -> 501)" in result.message

    def test_unchanged_events_pass(self, world: World) -> None:
        world.src.set(world.sp, "events", [{"id": 500}])
        assert world.run().success

    def test_source_disappears_during_migration(self, world: World) -> None:
        original = world.dst.import_project

        def delete_source(archive: str, **kw: Any) -> dict:
            created = original(archive, **kw)
            world.src.projects.clear()
            return created

        world.dst.import_project = delete_source  # type: ignore[method-assign]
        result = world.run()
        assert not result.success and "source project not found" in result.message

    def test_snapshot_of_missing_source_raises(self, world: World) -> None:
        world.src.projects.clear()
        with pytest.raises(MigrationError, match="disappeared"):
            migrate.snapshot(world.ctx, world.project)

    def test_import_finished_but_project_missing(self, world: World) -> None:
        original = world.dst.import_project

        def vanish(archive: str, **kw: Any) -> dict:
            created = dict(original(archive, **kw))
            world.dst.projects.clear()
            return created

        world.dst.import_project = vanish  # type: ignore[method-assign]
        result = world.run()
        assert not result.success and "no project exists at 'g/app'" in result.message

    def test_upload_failure_explains_recovery(self, world: World) -> None:
        def fail(archive: str, **kw: Any) -> dict:
            raise GitLabAPIError("POST /projects/import failed: read timed out")

        world.dst.import_project = fail  # type: ignore[method-assign]
        result = world.run()
        assert not result.success
        assert "import upload failed" in result.message and "--force-overwrite" in result.message


class TestOverwriteGuardBoundToTheUpload:
    """Security audit (SEC1): the overwrite guard ran once, at resolve time, but
    every upload was sent with overwrite=true. A project that appeared at the
    target path while gitbit exported was replaced without --force-overwrite."""

    def _during_download(self, world: World, change: Any) -> None:
        original = world.src.download_export

        def download(project_id: int, dest: str, **kw: Any) -> int:
            change()
            return original(project_id, dest, **kw)

        world.src.download_export = download  # type: ignore[method-assign]

    def _theirs(self, world: World, name: str = "Theirs") -> dict:
        theirs = world.dst.add_project("g/app", name=name)
        world.dst.set(theirs, "issues", [{}] * 3)
        return theirs

    @pytest.mark.parametrize("name", ["Theirs", "App"])
    def test_project_created_at_the_target_meanwhile_is_kept(self, world: World, name: str) -> None:
        theirs: dict = {}
        self._during_download(world, lambda: theirs.update(self._theirs(world, name)))
        result = world.run()
        assert not result.success
        assert world.dst.imports[0]["overwrite"] is False
        assert theirs["id"] in world.dst.projects  # not replaced
        assert world.dst.project("g/app")["id"] == theirs["id"]
        assert (
            "'g/app' was created on the destination while gitbit exported the project"
            in result.message
        )
        assert "nothing was imported" in result.message
        # The retry finds it and refuses it as data gitbit did not import.
        result = world.run()
        assert not result.success and "did not import" in result.message
        assert "--only g/app --force-overwrite" in result.message

    def test_refused_create_without_a_project_at_the_target_keeps_the_old_message(
        self, world: World
    ) -> None:
        def refuse(archive: str, **kw: Any) -> dict:
            raise GitLabAPIError("POST /projects/import returned HTTP 400: bad", status=400)

        world.dst.import_project = refuse  # type: ignore[method-assign]
        result = world.run()
        assert not result.success and "import upload failed" in result.message
        assert "was created on the destination" not in result.message

    def test_replaced_target_is_not_overwritten(self, world: World) -> None:
        empty = world.dst.add_project("g/app", name="App", empty_repo=True)

        def replace() -> None:
            del world.dst.projects[empty["id"]]
            self._theirs(world)

        self._during_download(world, replace)
        result = world.run()
        assert not result.success and world.dst.imports == []
        assert "'g/app' changed on the destination while gitbit exported" in result.message
        assert f"it is now project ID {empty['id'] + 1}, not {empty['id']}" in result.message

    def test_deleted_target_is_not_overwritten(self, world: World) -> None:
        empty = world.dst.add_project("g/app", name="App", empty_repo=True)
        self._during_download(world, lambda: world.dst.projects.pop(empty["id"]))
        result = world.run()
        assert not result.success and world.dst.imports == []
        assert "it no longer exists" in result.message

    def test_empty_target_that_got_data_is_not_overwritten(self, world: World) -> None:
        empty = world.dst.add_project("g/app", name="App", empty_repo=True)
        self._during_download(world, lambda: world.dst.set(empty, "issues", [{}]))
        result = world.run()
        assert not result.success and world.dst.imports == []
        assert (
            "it now holds data (branches, tags, wiki pages, issues or merge requests)"
            in result.message
        )
        assert empty["id"] in world.dst.projects

    def test_unchanged_targets_are_overwritten(self, world: World) -> None:
        """The empty project approved at resolve time, and a project with data under
        --force-overwrite, are still overwritten."""
        world.dst.add_project("g/app", name="App", empty_repo=True)
        assert world.run().success
        assert world.dst.imports[0]["overwrite"] is True
        world.ctx.force_overwrite = True
        assert world.run().success
        assert world.dst.imports[1]["overwrite"] is True


class TestDestIsEmptyFailsClosed:
    """Security audit (SEC1, needs-validation lead): dest_is_empty read a 404 from
    the issue or merge request list (count() None) as 'no issues', so an
    existing project whose lists could not be read was overwritten without
    --force-overwrite. Only lists that answer with zero items prove it empty."""

    @pytest.mark.parametrize("resource", ["issues", "merge_requests"])
    def test_unlisted_records_are_not_provably_empty(
        self, world: World, resource: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        existing = world.dst.add_project("g/app", name="App", empty_repo=True)
        del world.dst.data[existing["id"]][resource]  # GitLab answers 404
        assert migrate.dest_is_empty(world.ctx, world.project, existing) is False
        assert f"cannot list the {resource.replace('_', ' ')}" in caplog.text
        result = world.run()
        assert not result.success and world.dst.imports == []
        assert "gitbit migrate -c migrate.json --only g/app --force-overwrite" in result.message

    def test_lists_with_no_items_prove_it_empty(self, world: World) -> None:
        existing = world.dst.add_project("g/app", name="App", empty_repo=True)
        assert migrate.dest_is_empty(world.ctx, world.project, existing) is True
        existing["empty_repo"] = False
        assert migrate.dest_is_empty(world.ctx, world.project, existing) is False


def _ambiguous_wiki(mocker: Any, while_: Any = lambda: True) -> None:
    """The destination wiki answers with GitLab's ambiguous not-found while `while_()`
    is true (World's fake answers everything else)."""
    listed = migrate._ls.side_effect

    def ls(url: str, auth: Any, timeout: int, **kw: Any) -> dict:
        if url == f"{DST_URL}/g/app.wiki.git" and while_():
            raise GitOperationError(
                "Command failed (exit 128): git ls-remote -- https://new.example.com/g/"
                "app.wiki.git\nstderr: remote: The project you were looking for could not "
                "be found or you don't have permission to view it.\nfatal: repository "
                "'https://new.example.com/g/app.wiki.git/' not found"
            )
        return listed(url, auth, timeout, **kw)

    mocker.patch("gitbit.migrate._ls", side_effect=ls)


class TestDestIsEmptyChecksTheWiki:
    """Review (SEC2 round 1): dest_is_empty looked at commits, issues and merge
    requests only, so a project someone created with wiki pages but no commits
    was overwritten, wiki and all, without --force-overwrite."""

    WIKI = f"{DST_URL}/g/app.wiki.git"

    def _precreated(self, world: World) -> dict:
        return world.dst.add_project("g/app", name="App", empty_repo=True)

    def _listed(self, mocker: Any) -> list[str]:
        """Record every URL git ls-remote is run for (World's fake answers)."""
        urls: list[str] = []
        listed = migrate._ls.side_effect

        def ls(url: str, auth: Any, timeout: int, **kw: Any) -> dict:
            urls.append(url)
            return listed(url, auth, timeout, **kw)

        mocker.patch("gitbit.migrate._ls", side_effect=ls)
        return urls

    def test_wiki_pages_are_data(self, world: World) -> None:
        self._precreated(world)
        world.dst_wiki = {"refs/heads/main": "9" * 40}
        result = world.run()
        assert not result.success and world.dst.imports == []
        assert result.message.startswith(
            "destination project 'g/app' already contains data that gitbit did not import "
            "(no matching journal); refusing to overwrite it. Only if that data may be "
            "destroyed: gitbit migrate -c migrate.json --only g/app --force-overwrite"
        )

    def test_wiki_pages_are_data_for_preflight_too(self, world: World, mocker: Any) -> None:
        from gitbit.preflight import run_preflight

        mocker.patch("gitbit.preflight.git_ops.ensure_git_version")
        mocker.patch("gitbit.preflight.git_ops.lfs_available", return_value=True)
        mocker.patch("gitbit.preflight.shutil.disk_usage", return_value=mocker.Mock(free=10**12))
        self._precreated(world)
        world.dst_wiki = {"refs/heads/main": "9" * 40}
        findings = run_preflight(world.ctx, world.cfg.projects)
        assert not [f for f in findings if "empty project" in f.message]
        assert [f.message for f in findings if f.level == "error"] == [
            "g/app already contains data that gitbit did not import (no matching journal); "
            "refusing to overwrite it. Only if that data may be destroyed, run: gitbit "
            "migrate -c migrate.json --only g/app --force-overwrite - this replaces the "
            "destination's data with the source project's"
        ]

    def test_unreadable_wiki_is_data(
        self, world: World, mocker: Any, caplog: pytest.LogCaptureFixture
    ) -> None:
        self._precreated(world)
        listed = migrate._ls.side_effect

        def ls(url: str, auth: Any, timeout: int, **kw: Any) -> dict:
            if url == self.WIKI:
                raise GitOperationError("Command failed (exit 128)\nstderr: fatal: timed out")
            return listed(url, auth, timeout, **kw)

        mocker.patch("gitbit.migrate._ls", side_effect=ls)
        with caplog.at_level(logging.WARNING):
            result = world.run()
        assert not result.success and world.dst.imports == []
        assert "already contains data that gitbit did not import" in result.message
        assert "cannot read the wiki of destination project g/app" in caplog.text
        assert "timed out" in caplog.text

    @pytest.mark.parametrize("answer", ["missing", "gitlab-not-found", "no-refs"])
    def test_no_wiki_is_empty(self, world: World, mocker: Any, answer: str) -> None:
        self._precreated(world)
        listed = migrate._ls.side_effect

        def ls(url: str, auth: Any, timeout: int, **kw: Any) -> dict:
            if url == self.WIKI and world.dst.imports == []:
                if answer == "missing":
                    raise RemoteNotFoundError("fatal: repository '…wiki.git/' not found")
                if answer == "gitlab-not-found":
                    raise GitOperationError(
                        "Command failed (exit 128)\nstderr: remote: The project you were "
                        "looking for could not be found or you don't have permission to "
                        "view it.\nfatal: repository 'x' not found"
                    )
                return {}
            return listed(url, auth, timeout, **kw)

        mocker.patch("gitbit.migrate._ls", side_effect=ls)
        existing = world.dst._find("g/app")
        assert existing is not None
        world.dst.set(existing, "wikis", [])  # the API confirms an ambiguous answer
        result = world.run()
        assert result.success, result.message
        assert world.dst.imports[0]["overwrite"] is True

    DISABLED = {"wiki_access_level": "disabled"}

    @pytest.mark.parametrize(
        "wikis, attrs, wiki_size, empty",
        [
            ([], {}, None, True),  # the API lists no pages
            ([{"slug": "home"}], {}, 0, False),  # the API lists pages git could not read
            (None, {}, 0, False),  # 404 for an enabled wiki: cannot tell
            # 404 because the wiki feature is disabled, which keeps an existing wiki
            # repository: only the statistics can show there is none.
            (None, DISABLED, 0, True),
            (None, DISABLED, 4096, False),
            (None, DISABLED, None, False),  # no statistics (non-administrator token)
            (None, DISABLED, "0", False),  # not a number
        ],
    )
    def test_gitlabs_ambiguous_answer_needs_the_api(
        self,
        world: World,
        mocker: Any,
        caplog: pytest.LogCaptureFixture,
        wikis: Any,
        attrs: dict,
        wiki_size: Any,
        empty: bool,
    ) -> None:
        """Security review (SEC2 rounds 1 and 2): GitLab's 'could not be found or you
        don't have permission' answer also comes for a wiki the token cannot read,
        so it alone is no proof of an empty wiki (only RemoteNotFoundError is)."""
        existing = self._precreated(world)
        existing.update(attrs)
        if wikis is not None:
            world.dst.set(existing, "wikis", wikis)
        if wiki_size is not None:
            existing["statistics"]["wiki_size"] = wiki_size
        _ambiguous_wiki(mocker)
        with caplog.at_level(logging.WARNING):
            assert migrate.dest_is_empty(world.ctx, world.project, existing) is empty
        if not empty:
            assert "cannot read the wiki of destination project g/app" in caplog.text
            assert "its API does not confirm that it has none" in caplog.text
        if attrs and not empty:  # why the statistics did not confirm it
            reason = (
                f"wiki_size is {wiki_size} bytes"
                if isinstance(wiki_size, int)
                else "no valid wiki_size in its statistics"
            )
            assert f"destination project g/app: {reason}" in caplog.text

    def test_wiki_page_added_during_the_export_stops_the_upload(self, world: World) -> None:
        self._precreated(world)
        original = world.src.download_export

        def download(project_id: int, dest: str, **kw: Any) -> int:
            world.dst_wiki = {"refs/heads/main": "9" * 40}
            return original(project_id, dest, **kw)

        world.src.download_export = download  # type: ignore[method-assign]
        result = world.run()
        assert not result.success and world.dst.imports == []
        assert "it now holds data (branches, tags, wiki pages, issues or merge requests)" in (
            result.message
        )

    def test_an_interruption_while_reading_the_wiki_stops(self, world: World, mocker: Any) -> None:
        from gitbit.exceptions import OperationCancelled

        existing = self._precreated(world)
        mocker.patch("gitbit.migrate._destination_refs", side_effect=OperationCancelled("stop"))
        with pytest.raises(OperationCancelled):
            migrate.dest_is_empty(world.ctx, world.project, existing)

    def test_wiki_listed_only_for_a_destination_that_looks_empty(
        self, world: World, mocker: Any
    ) -> None:
        urls = self._listed(mocker)
        migrate.resolve(world.ctx, world.project)  # no destination
        assert self.WIKI not in urls
        existing = world.dst.add_project("g/app", name="App")  # it has commits
        migrate.resolve(world.ctx, world.project)
        assert self.WIKI not in urls
        existing["empty_repo"] = True
        migrate.resolve(world.ctx, world.project)
        assert urls.count(self.WIKI) == 1
        assert urls.count(f"{DST_URL}/g/app.git") == 1  # and the repository, once

    def test_tags_only_project_is_data(self, world: World) -> None:
        """Review (SEC2 round 2): GitLab's empty_repo means 'no branches', so a
        project with tags only counted as empty and was overwritten."""
        self._precreated(world)
        world.dst_refs = {"refs/tags/keep-me": "e" * 40}
        result = world.run()
        assert not result.success and world.dst.imports == []
        assert "already contains data that gitbit did not import" in result.message

    def test_unreadable_repository_is_data(
        self, world: World, mocker: Any, caplog: pytest.LogCaptureFixture
    ) -> None:
        existing = self._precreated(world)
        listed = migrate._ls.side_effect

        def ls(url: str, auth: Any, timeout: int, **kw: Any) -> dict:
            if url == f"{DST_URL}/g/app.git":
                raise GitOperationError("Command failed (exit 128)\nstderr: fatal: timed out")
            return listed(url, auth, timeout, **kw)

        mocker.patch("gitbit.migrate._ls", side_effect=ls)
        with caplog.at_level(logging.WARNING):
            assert migrate.dest_is_empty(world.ctx, world.project, existing) is False
        assert "cannot read the repository of destination project g/app" in caplog.text


class TestDownloadRetry:
    def test_download_retried(self, world: World) -> None:
        attempts = {"n": 0}
        original = world.src.download_export

        def flaky(project_id: int, dest: str, **kw: Any) -> int:
            attempts["n"] += 1
            if attempts["n"] < 3:
                raise GitLabAPIError("Export download failed: connection reset")
            return original(project_id, dest, **kw)

        world.src.download_export = flaky  # type: ignore[method-assign]
        assert world.run().success
        assert attempts["n"] == 3

    def test_download_gives_up(self, world: World) -> None:
        def broken(project_id: int, dest: str, **kw: Any) -> int:
            raise GitLabAPIError("Export download failed: connection reset")

        world.src.download_export = broken  # type: ignore[method-assign]
        result = world.run()
        assert not result.success and "connection reset" in result.message

    def test_a_malformed_content_length_is_retried(self, world: World) -> None:
        """GitLabClient refuses a malformed Content-Length with a GitLabAPIError;
        like any download failure it is retried (_DOWNLOAD_ATTEMPTS), then fails."""
        from gitbit.gitlab_api import _content_length

        attempts = {"n": 0}

        def malformed(project_id: int, dest: str, **kw: Any) -> int:
            attempts["n"] += 1
            _content_length("+5", dest)
            raise AssertionError("not refused")  # pragma: no cover

        world.src.download_export = malformed  # type: ignore[method-assign]
        result = world.run()
        assert not result.success and "invalid Content-Length from the server" in result.message
        assert attempts["n"] == migrate._DOWNLOAD_ATTEMPTS == 3

    def test_full_disk_is_not_retried(self, world: World) -> None:
        """Audit M4: downloading again cannot help when the disk is full."""
        from gitbit.exceptions import DiskSpaceError

        attempts = {"n": 0}

        def full(project_id: int, dest: str, **kw: Any) -> int:
            attempts["n"] += 1
            raise DiskSpaceError("No space left on device writing the export archive")

        world.src.download_export = full  # type: ignore[method-assign]
        result = world.run()
        assert not result.success and "No space left on device" in result.message
        assert attempts["n"] == 1

    def test_download_gets_the_export_size_estimate(self, world: World) -> None:
        """Without a Content-Length, the free-space check before the download
        uses what the export carries, from the project statistics (GET
        /projects/:id?statistics=true, sizes in bytes)."""
        world.sp["statistics"] = {
            "storage_size": 10**12,  # job artifacts, packages, ...: not exported
            "repository_size": 3000,
            "wiki_size": 200,
            "lfs_objects_size": 40000,
            "uploads_size": 500000,
            "snippets_size": 6,
            "job_artifacts_size": 10**11,
        }
        world.project.lfs = True
        assert world.run().success
        assert world.src.download_estimates == [543206]

    @pytest.mark.parametrize(
        "bad",
        [True, False, -1, -(10**12), "3000", 3.5, [1], {"a": 1}, 2**63, 10**400],
    )
    def test_an_invalid_statistic_is_skipped(
        self, world: World, bad: Any, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Server data: a bool (an int in Python), a negative number, a string
        or a float is skipped, with a warning; the valid sizes still make an
        estimate (a lower bound), so the check is not skipped."""
        world.sp["statistics"] = {"repository_size": 3000, "wiki_size": bad, "snippets_size": 6}
        assert migrate.export_estimate(world.sp) == 3006
        assert "invalid project statistics ignored: wiki_size" in caplog.text
        world.sp["statistics"] = {"repository_size": 3000, "uploads_size": None}
        assert migrate.export_estimate(world.sp) == 3000  # null: not sent
        world.sp["statistics"] = {"repository_size": bad, "wiki_size": bad}
        assert migrate.export_estimate(world.sp) is None  # no valid value at all
        world.sp["statistics"] = bad
        assert migrate.export_estimate(world.sp) is None

    def test_a_huge_statistic_never_breaks_the_run(self, world: World) -> None:
        """10**400 is an int >= 0, but no disk holds it and float arithmetic on
        it overflows: above 2**63 - 1 a size is invalid, like a negative one."""
        world.sp["statistics"] = {"repository_size": 10**400, "wiki_size": 2**63 - 1}
        assert migrate.export_estimate(world.sp) == 2**63 - 1
        world.sp["statistics"] = {"repository_size": 2**63 - 1, "wiki_size": 2**63 - 1}
        assert migrate.export_estimate(world.sp) == 2**63 - 1  # the sum is capped too
        assert migrate._parity_space_gb(world.sp) > 1.0  # and no float overflow
        result = world.run()  # a clean refusal, never an unexpected OverflowError
        assert not result.success
        assert result.message.startswith("Insufficient disk space at ")

    @pytest.mark.parametrize("statistics", [{}, None, "absent"])
    def test_no_statistics_no_estimate(self, world: World, statistics: Any) -> None:
        if statistics == "absent":
            world.sp.pop("statistics")
        else:
            world.sp["statistics"] = statistics
        assert world.run().success
        assert world.src.download_estimates == [None]


class TestWikiSnapshot:
    def test_missing_wiki_repo_without_pages_is_empty(self, world: World) -> None:
        world.wiki_error = True
        assert world.run().success

    def test_missing_wiki_repo_with_pages_fails(self, world: World) -> None:
        world.wiki_error = True
        world.src.set(world.sp, "wikis", [{"slug": "home"}])
        result = world.run()
        assert not result.success and "wiki.git/' not found" in result.message


class TestBuildContext:
    def test_reads_versions(self, world: World) -> None:
        clients = iter([world.src, world.dst])
        ctx = build_context(
            world.cfg, force_overwrite=True, client_factory=lambda server: next(clients)
        )
        assert ctx.src_version == Version(16, 8, 1)
        assert ctx.dst_version == Version(16, 10, 0)
        assert ctx.force_overwrite is True

    @pytest.mark.parametrize("side, url", [("source", SRC_URL), ("destination", DST_URL)])
    def test_version_error_names_the_server(self, world: World, side: str, url: str) -> None:
        """Lab: 'cannot read GitLab versions: GET /version returned HTTP 401' did
        not say which server refused the token."""

        def broken() -> Version:
            raise GitLabAPIError("GET /version returned HTTP 401: 401 Unauthorized", status=401)

        client = world.src if side == "source" else world.dst
        client.version = broken  # type: ignore[method-assign]
        clients = iter([world.src, world.dst])
        with pytest.raises(MigrationError) as exc:
            build_context(world.cfg, client_factory=lambda server: next(clients))
        message = str(exc.value)
        assert message.startswith(f"cannot read the {side} GitLab version ({url}): ")
        assert "HTTP 401" in message
        token_env = "OLD_T" if side == "source" else "NEW_T"
        assert f"check the token in {token_env}" in message

    def test_version_error_without_a_token_problem_has_no_token_hint(self, world: World) -> None:
        def broken() -> Version:
            raise GitLabAPIError("GET /version failed: connection refused")

        world.dst.version = broken  # type: ignore[method-assign]
        clients = iter([world.src, world.dst])
        with pytest.raises(MigrationError) as exc:
            build_context(world.cfg, client_factory=lambda server: next(clients))
        assert str(exc.value) == (
            f"cannot read the destination GitLab version ({DST_URL}): "
            "GET /version failed: connection refused"
        )


class TestLsAndVerifyBranches:
    def test_ls_uses_server_credentials(self, mocker: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("TOK", "glpat-ls-token")
        ls = mocker.patch("gitbit.migrate.git_ops.ls_remote", return_value={"refs/heads/a": "1"})
        from gitbit.config import AuthConfig

        refs = migrate._ls("https://h/g/a.git", AuthConfig(type="https", token_env="TOK"), 30)
        assert refs == {"refs/heads/a": "1"}
        assert ls.call_args[1]["env"]["GITBIT_GIT_TOKEN"] == "glpat-ls-token"

    def test_ls_env_excludes_other_server_token(
        self, mocker: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("TOK", "glpat-ls-token")
        monkeypatch.setenv("LC_OTHER_TOKEN", "glpat-other-server")
        monkeypatch.setenv("GIT_SSL_NO_VERIFY", "1")
        ls = mocker.patch("gitbit.migrate.git_ops.ls_remote", return_value={})
        from gitbit.config import AuthConfig

        auth = AuthConfig(type="https", token_env="TOK")
        migrate._ls("https://h/g/a.git", auth, 30, exclude=["TOK", "LC_OTHER_TOKEN"])
        env = ls.call_args[1]["env"]
        assert "LC_OTHER_TOKEN" not in env
        assert "GIT_SSL_NO_VERIFY" not in env
        assert env["GITBIT_GIT_TOKEN"] == "glpat-ls-token"

    def test_every_ls_excludes_both_server_tokens(self, world: World) -> None:
        assert world.run().success
        assert world.ls_excludes
        assert all(names == {"OLD_T", "NEW_T"} for names in world.ls_excludes)

    def test_verify_source_repo_unreachable_fails_the_check(
        self, world: World, mocker: Any
    ) -> None:
        assert world.run().success
        mocker.patch("gitbit.migrate._ls", side_effect=GitOperationError("timeout"))
        report = migrate.verify_project(world.ctx, world.project)
        repo = next(c for c in report.checks if c.name == "repo_refs")
        assert not repo.ok and "cannot list the source refs: timeout" in repo.detail
        assert not report.ok

    def test_verify_destination_repo_unreachable_fails_the_check(
        self, world: World, mocker: Any
    ) -> None:
        assert world.run().success

        def ls(url: str, auth: Any, timeout: int, **kw: Any) -> dict:
            if url.startswith(DST_URL):
                raise GitOperationError("connection refused")
            return dict(REFS)

        mocker.patch("gitbit.migrate._ls", side_effect=ls)
        report = migrate.verify_project(world.ctx, world.project)
        repo = next(c for c in report.checks if c.name == "repo_refs")
        assert not repo.ok and "cannot list the destination refs" in repo.detail

    def test_verify_missing_wikis_on_both_sides_is_empty(self, world: World, mocker: Any) -> None:
        assert world.run().success

        def ls(url: str, auth: Any, timeout: int, **kw: Any) -> dict:
            if url.endswith(".wiki.git"):
                raise RemoteNotFoundError("fatal: repository not found")
            return dict(REFS)

        mocker.patch("gitbit.migrate._ls", side_effect=ls)
        report = migrate.verify_project(world.ctx, world.project)
        wiki = next(c for c in report.checks if c.name == "wiki_refs")
        assert wiki.ok and wiki.detail == "0 refs identical"

    @pytest.mark.parametrize("side", ["source", "destination"])
    def test_an_interrupted_ls_remote_is_not_a_failed_check(
        self, world: World, mocker: Any, side: str
    ) -> None:
        """Review L-a: Ctrl-C during git ls-remote propagates (never a FAIL check)."""
        from gitbit.exceptions import OperationCancelled

        assert world.run().success

        def ls(url: str, auth: Any, timeout: int, **kw: Any) -> dict:
            if url.startswith(SRC_URL if side == "source" else DST_URL):
                raise OperationCancelled("interrupted (SIGINT): git ls-remote")
            return dict(REFS)

        mocker.patch("gitbit.migrate._ls", side_effect=ls)
        with pytest.raises(OperationCancelled):
            migrate.verify_project(world.ctx, world.project)

    def test_verify_includes_fsck_of_local_mirrors(self, world: World, mocker: Any) -> None:
        assert world.run().success
        mirrors = Path(world.cfg.global_config.mirrors_dir)
        (mirrors / "g__app").mkdir(parents=True)
        (mirrors / ".wikis" / "g__app").mkdir(parents=True)
        mocker.patch("gitbit.verify.git_ops.check_mirror")  # plain directories here
        fsck = mocker.patch("gitbit.verify.git_ops.fsck_mirror")
        report = migrate.verify_project(world.ctx, world.project)
        names = [c.name for c in report.checks if c.name.startswith("fsck")]
        assert names == ["fsck g__app", "fsck g__app (wiki)"]
        assert [c[0][0] for c in fsck.call_args_list] == [
            str(mirrors / "g__app"),
            str(mirrors / ".wikis" / "g__app"),
        ]


class TestEmptySourceRepository:
    """Lab: a source project without commits always failed. The parity push of
    the empty mirror failed ('A repository for this project does not exist
    yet', retried 5 times) and verify re-raised that error from ls-remote."""

    def _empty(self, world: World) -> None:
        world.src_refs = {}
        world.archive.repo_refs = {}
        world.dst_repo_missing = True
        world.sp.update(empty_repo=True, default_branch=None)  # what GitLab reports

    def test_project_without_commits_migrates(self, world: World) -> None:
        self._empty(world)
        result = world.run()
        assert result.success, result.message
        assert world.sync.call_count == 0  # nothing to push: no git step at all
        report = migrate.verify_project(world.ctx, world.project)
        repo = next(c for c in report.checks if c.name == "repo_refs")
        assert repo.ok and repo.detail == "0 refs identical"

    def test_missing_destination_repository_fails_when_the_source_has_refs(
        self, world: World
    ) -> None:
        assert world.run().success
        world.dst_refs.clear()
        world.dst_repo_missing = True
        report = migrate.verify_project(world.ctx, world.project)
        repo = next(c for c in report.checks if c.name == "repo_refs")
        assert not repo.ok and not report.ok
        assert "destination repository does not exist" in repo.detail
        assert "source has 3 refs" in repo.detail

    def test_missing_source_repository_fails_the_check(self, world: World, mocker: Any) -> None:
        assert world.run().success

        def ls(url: str, auth: Any, timeout: int, **kw: Any) -> dict:
            raise RemoteNotFoundError("repository not found")

        mocker.patch("gitbit.migrate._ls", side_effect=ls)
        report = migrate.verify_project(world.ctx, world.project)
        repo = next(c for c in report.checks if c.name == "repo_refs")
        assert not repo.ok and "cannot list the source refs" in repo.detail

    def test_empty_source_not_confirmed_by_the_api_fails(self, world: World) -> None:
        """Security review: zero source refs plus a missing destination repository
        pass only when the API also says the source repository is empty."""
        self._empty(world)
        assert world.run().success
        world.sp.update(empty_repo=False, default_branch="main")
        report = migrate.verify_project(world.ctx, world.project)
        repo = next(c for c in report.checks if c.name == "repo_refs")
        assert not repo.ok and "not confirmed empty by the API" in repo.detail

    def test_permission_style_error_on_the_destination_is_never_empty(
        self, world: World, mocker: Any
    ) -> None:
        """GitLab's 'could not be found or you don't have permission' is not a
        confirmed not-found (git_ops keeps it a GitOperationError): never empty."""
        self._empty(world)
        assert world.run().success

        def ls(url: str, auth: Any, timeout: int, **kw: Any) -> dict:
            if url.startswith(DST_URL):
                raise GitOperationError(
                    "remote: The project you were looking for could not be found or you "
                    "don't have permission to view it."
                )
            return {}

        mocker.patch("gitbit.migrate._ls", side_effect=ls)
        report = migrate.verify_project(world.ctx, world.project)
        for name in ("repo_refs", "wiki_refs"):
            check = next(c for c in report.checks if c.name == name)
            assert not check.ok and "cannot list the destination refs" in check.detail

    def test_missing_source_wiki_with_pages_fails(self, world: World) -> None:
        assert world.run().success
        world.wiki_error = True  # no wiki repository on the source...
        world.dst_wiki_missing = True
        world.src.set(world.sp, "wikis", [{"slug": "home"}])  # ...but the API lists a page
        report = migrate.verify_project(world.ctx, world.project)
        wiki = next(c for c in report.checks if c.name == "wiki_refs")
        assert not wiki.ok and "cannot list the source refs" in wiki.detail

    @pytest.mark.parametrize(
        "attrs, ok",
        [
            ({"wiki_enabled": False}, True),
            ({"wiki_access_level": "disabled"}, True),
            ({"wiki_access_level": "enabled"}, False),
            ({}, False),
        ],
    )
    def test_missing_wiki_with_wiki_api_404(self, world: World, attrs: dict, ok: bool) -> None:
        """GET /projects/:id/wikis answering 404 confirms 'empty' only for a
        project whose wiki is disabled."""
        assert world.run().success
        world.wiki_error = True
        world.dst_wiki_missing = True
        del world.src.data[world.sp["id"]]["wikis"]  # the fake answers 404 (None)
        world.sp.update(attrs)
        report = migrate.verify_project(world.ctx, world.project)
        wiki = next(c for c in report.checks if c.name == "wiki_refs")
        assert wiki.ok is ok

    def test_missing_destination_wiki_with_unconfirmed_empty_source_fails(
        self, world: World
    ) -> None:
        assert world.run().success  # the source wiki exists, without refs
        world.dst_wiki_missing = True
        world.src.set(world.sp, "wikis", [{"slug": "home"}])
        report = migrate.verify_project(world.ctx, world.project)
        wiki = next(c for c in report.checks if c.name == "wiki_refs")
        assert not wiki.ok and "not confirmed empty" in wiki.detail

    def test_wiki_with_pages_but_missing_destination_wiki_fails(self, world: World) -> None:
        world.src_wiki = {"refs/heads/main": "d" * 40}
        world.archive.wiki_refs = dict(world.src_wiki)
        assert world.run().success
        world.dst_wiki_missing = True
        report = migrate.verify_project(world.ctx, world.project)
        wiki = next(c for c in report.checks if c.name == "wiki_refs")
        assert not wiki.ok and "destination repository does not exist" in wiki.detail

    def test_missing_wikis_on_both_sides_are_empty(self, world: World) -> None:
        world.wiki_error = True  # no wiki repository on the source either
        world.dst_wiki_missing = True
        assert world.run().success
        report = migrate.verify_project(world.ctx, world.project)
        wiki = next(c for c in report.checks if c.name == "wiki_refs")
        assert wiki.ok and wiki.detail == "0 refs identical"


class TestJournalAndRetry:
    """Lab: after a failure late in a project (verify, freeze) the message said
    'run gitbit migrate --retry-failed', but the rerun was refused because the
    destination now held data. The journal records gitbit's own import, so a
    retry resumes without --force-overwrite where that is safe."""

    def _journal(self, world: World) -> dict:
        path = Path(world.cfg.global_config.work_dir) / "journal" / "g__app.json"
        return json.loads(path.read_text())

    def test_success_is_journaled_privately(self, world: World) -> None:
        old = os.umask(0o022)
        try:
            assert world.run().success
        finally:
            os.umask(old)
        journal_dir = Path(world.cfg.global_config.work_dir) / "journal"
        assert stat.S_IMODE(journal_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE((journal_dir / "g__app.json").stat().st_mode) == 0o600
        data = self._journal(world)
        assert data["status"] == "succeeded" and data["failed_stage"] is None
        assert data["stages"] == list(journal.STAGES)
        dest = world.dst.project("g/app")
        assert data["imported"] == {str(dest["id"]): dest["created_at"]}
        assert data["archive"].endswith(".tar.gz") and len(data["archive_sha256"]) == 64
        assert data["snapshot"]["repo_refs"] == REFS
        assert data["dest_precreated"] is False

    def test_parity_failure_retry_resumes_at_parity(self, world: World) -> None:
        world.sync.side_effect = lambda repo, *a, **k: RepoResult(repo.name, False, "rejected")
        result = world.run()
        assert not result.success
        assert "--retry-failed - it resumes at the git parity step" in result.message
        assert "--force-overwrite is not needed" in result.message
        data = self._journal(world)
        assert data["status"] == "failed" and data["failed_stage"] == "parity"
        world.sync.side_effect = lambda repo, *a, **k: RepoResult(repo.name, True, "ok")
        result = world.run()  # no --force-overwrite although the destination has data
        assert result.success, result.message
        assert world.src.calls == ["schedule", "download"]  # not exported again
        assert world.dst.calls == ["import"]  # not imported again
        assert self._journal(world)["status"] == "succeeded"

    def test_verify_failure_retry_resumes_at_parity(self, world: World) -> None:
        original = world.dst.import_project

        def lose_a_label(archive: str, **kw: Any) -> dict:
            created = original(archive, **kw)
            world.dst.data[created["id"]]["labels"] = []
            return created

        world.dst.import_project = lose_a_label  # type: ignore[method-assign]
        result = world.run()
        assert not result.success and "verification failed" in result.message
        assert self._journal(world)["failed_stage"] == "verify"
        dest = world.dst.project("g/app")
        world.dst.data[dest["id"]]["labels"] = [{"name": "bug"}]  # the cause is fixed
        assert world.run().success
        assert world.dst.calls == ["import"]

    def test_freeze_failure_retry_exports_and_imports_again(self, world: World) -> None:
        original = world.dst.import_project
        pushed = {"done": False}

        def push_during_import(archive: str, **kw: Any) -> dict:
            created = original(archive, **kw)
            if not pushed["done"]:
                pushed["done"] = True
                world.src_refs["refs/heads/main"] = "e" * 40
                world.dst_refs["refs/heads/main"] = "e" * 40  # parity sync would copy it
            return created

        world.dst.import_project = push_during_import  # type: ignore[method-assign]
        result = world.run()
        assert not result.success and "source modified during migration" in result.message
        assert "it exports and imports the project again (the source changed)" in result.message
        world.archive.repo_refs = dict(world.src_refs)  # the new export has the new commit
        result = world.run()
        assert result.success, result.message
        assert world.src.calls.count("schedule") == 2
        assert world.dst.calls == ["import", "import"]
        assert world.dst.imports[1]["overwrite"] is True
        assert migrate.is_temporary_name(world.dst.imports[1]["name"])  # re-import, 19.1-safe

    def test_import_still_running_is_awaited_not_repeated(self, world: World) -> None:
        world.dst.import_statuses = [{"import_status": "started"}]
        world.cfg.global_config.stage_timeout = 60
        result = world.run()
        assert not result.success and "did not finish" in result.message
        data = self._journal(world)
        assert data["failed_stage"] == "import" and "import_started" in data["stages"]
        assert "import" not in data["stages"]
        world.dst.import_statuses = [{"import_status": "finished"}]
        result = world.run()
        assert result.success, result.message
        assert world.dst.calls == ["import"] and world.src.calls == ["schedule", "download"]

    def test_failed_import_is_retried_from_the_same_archive(self, world: World) -> None:
        world.dst.import_statuses = [{"import_status": "failed", "import_error": "boom"}]
        assert not world.run().success
        # The failed import ended: it is not waited for again.
        world.dst.import_statuses = [{"import_status": "finished"}]
        result = world.run()
        assert result.success, result.message
        assert world.src.calls == ["schedule", "download"]  # the archive is re-used
        assert world.dst.calls == ["import", "import"]
        assert world.dst.imports[0]["archive"] == world.dst.imports[1]["archive"]

    def test_upload_failure_reuses_the_archive(self, world: World) -> None:
        original = world.dst.import_project
        world.dst.import_project = lambda archive, **kw: (_ for _ in ()).throw(  # type: ignore
            GitLabAPIError("POST /projects/import failed: read timed out")
        )
        result = world.run()
        assert not result.success
        assert "--only g/app --force-overwrite" in result.message
        assert "gitbit migrate -c migrate.json --retry-failed" in result.message
        world.dst.import_project = original  # type: ignore[method-assign]
        assert world.run().success
        assert world.src.calls == ["schedule", "download"]

    def test_upload_failure_on_the_create_path_points_at_the_target(self, world: World) -> None:
        world.dst.import_project = lambda archive, **kw: (_ for _ in ()).throw(  # type: ignore
            GitLabAPIError("POST /projects/import failed: read timed out")
        )
        message = world.run().message
        assert "check 'g/app' on the destination" in message
        assert "g/app-<32 hex digits>" not in message

    def test_upload_failure_on_the_overwrite_path_points_at_the_temporary_project(
        self, world: World
    ) -> None:
        """Review L4: an overwrite import runs at '<target>-<32 hex>', not at the target."""
        world.dst.add_project("g/app", name="App", empty_repo=True)
        world.dst.import_project = lambda archive, **kw: (_ for _ in ()).throw(  # type: ignore
            GitLabAPIError("POST /projects/import failed: read timed out")
        )
        message = world.run().message
        assert "a new project at 'g/app-<32 hex digits>'" in message
        assert "gitbit preflight -c migrate.json" in message  # lists such a project
        assert "check 'g/app' on the destination" not in message
        assert "gitbit migrate -c migrate.json --retry-failed" in message

    def test_changed_archive_is_exported_again(self, world: World) -> None:
        world.dst.import_statuses = [{"import_status": "failed", "import_error": "boom"}]
        assert not world.run().success
        Path(self._journal(world)["archive"]).write_bytes(b"tampered")
        # The failed import ended: it is not waited for again.
        world.dst.import_statuses = [{"import_status": "finished"}]
        assert world.run().success
        assert world.src.calls.count("download") == 2

    def test_archive_outside_exports_is_never_reused(self, world: World, tmp_path: Path) -> None:
        world.dst.import_statuses = [{"import_status": "failed", "import_error": "boom"}]
        assert not world.run().success
        path = Path(world.cfg.global_config.work_dir) / "journal" / "g__app.json"
        data = json.loads(path.read_text())
        outside = tmp_path / "elsewhere.tar.gz"
        outside.write_bytes(Path(data["archive"]).read_bytes())
        data["archive"] = str(outside)
        path.write_text(json.dumps(data))
        # The failed import ended: it is not waited for again.
        world.dst.import_statuses = [{"import_status": "finished"}]
        assert world.run().success
        assert world.src.calls.count("download") == 2

    def test_destination_replaced_by_someone_else_is_refused(self, world: World) -> None:
        world.sync.side_effect = lambda repo, *a, **k: RepoResult(repo.name, False, "rejected")
        assert not world.run().success
        # Someone deletes gitbit's import and creates another project with data.
        world.dst.projects.clear()
        other = world.dst.add_project("g/app")
        world.dst.set(other, "issues", [{}])
        result = world.run()
        assert not result.success
        assert "gitbit did not import (no matching journal)" in result.message
        assert "gitbit migrate -c migrate.json --only g/app --force-overwrite" in result.message
        assert world.dst.calls == ["import"]

    def test_same_id_with_other_created_at_is_not_gitbits(self, world: World) -> None:
        world.sync.side_effect = lambda repo, *a, **k: RepoResult(repo.name, False, "rejected")
        assert not world.run().success
        world.dst._find("g/app")["created_at"] = "2030-01-01T00:00:00Z"
        result = world.run()
        assert not result.success and "no matching journal" in result.message

    def test_succeeded_migration_is_not_overwritten_again(self, world: World) -> None:
        assert world.run().success
        result = world.run()
        assert not result.success
        assert "was already migrated by gitbit" in result.message
        assert "--only g/app --force-overwrite" in result.message
        assert world.dst.calls == ["import"]

    def test_unreadable_journal_is_ignored(self, world: World, caplog) -> None:
        world.sync.side_effect = lambda repo, *a, **k: RepoResult(repo.name, False, "rejected")
        assert not world.run().success
        path = Path(world.cfg.global_config.work_dir) / "journal" / "g__app.json"
        path.write_text("{not json")
        result = world.run()
        assert not result.success and "no matching journal" in result.message
        assert "Ignoring unreadable migration journal" in caplog.text

    def test_dry_run_mentions_the_resume_and_writes_nothing(self, world: World) -> None:
        world.sync.side_effect = lambda repo, *a, **k: RepoResult(repo.name, False, "rejected")
        assert not world.run().success
        before = self._journal(world)
        result = world.run(dry_run=True)
        assert result.success and "resuming gitbit's earlier, unfinished import" in result.message
        assert self._journal(world) == before

    def test_commands_quote_the_config_path(self, world: World) -> None:
        world.ctx.config_path = "my configs/migrate.json"
        world.sync.side_effect = lambda repo, *a, **k: RepoResult(repo.name, False, "rejected")
        result = world.run()
        assert "gitbit migrate -c 'my configs/migrate.json' --retry-failed" in result.message

    def test_verify_takes_the_precreated_flag_from_the_journal(self, world: World) -> None:
        world.dst.add_project("g/app", name="Chosen", empty_repo=True)
        assert world.run().success
        report = migrate.verify_project(world.ctx, world.project)  # as `gitbit verify` does
        name = next(c for c in report.checks if c.name == "name")
        assert not name.ok and name.severity == "warning" and report.ok

    def test_journal_write_failure_fails_the_project_and_is_logged(
        self, world: World, tmp_path: Path, caplog
    ) -> None:
        work = Path(world.cfg.global_config.work_dir)
        (work / "journal").mkdir(parents=True)
        work.chmod(0o700)
        outside = tmp_path / "outside.json"
        outside.write_text("{}")
        (work / "journal" / "g__app.json").symlink_to(outside)
        result = world.run()
        assert not result.success and "symbolic link" in result.message
        assert "Cannot write the migration journal" in caplog.text
        assert outside.read_text() == "{}"

    def test_deleted_archive_is_exported_again(self, world: World) -> None:
        world.dst.import_statuses = [{"import_status": "failed", "import_error": "boom"}]
        assert not world.run().success
        Path(self._journal(world)["archive"]).unlink()
        # The failed import ended: it is not waited for again.
        world.dst.import_statuses = [{"import_status": "finished"}]
        assert world.run().success
        assert world.src.calls.count("download") == 2


class TestInterruption:
    """Ctrl-C / SIGTERM (cancel.request()) stops a project at the next stage or poll."""

    def _journal(self, world: World) -> dict:
        path = Path(world.cfg.global_config.work_dir) / "journal" / "g__app.json"
        return json.loads(path.read_text())

    def test_interrupted_during_export_polling(self, world: World) -> None:
        import signal

        from gitbit import cancel

        polls = {"n": 0}
        original = world.src.export_status

        def export_status(project_id: int) -> str:
            polls["n"] += 1
            if polls["n"] == 2:
                cancel.request(signal.SIGINT)
            return original(project_id) if polls["n"] == 1 else "started"

        world.src.export_status = export_status  # type: ignore[method-assign]
        result = world.run()
        assert not result.success and result.interrupted
        assert "interrupted (SIGINT) while waiting for the export of g/app" in result.message
        assert polls["n"] == 2 and "download" not in world.src.calls
        assert world.dst.calls == []
        data = self._journal(world)
        assert data["status"] == "interrupted" and data["failed_stage"] == "export"

    def test_interrupted_while_gitlab_imports_says_how_to_resume(self, world: World) -> None:
        import signal

        from gitbit import cancel

        def import_status(project_id: int) -> dict:
            cancel.request(signal.SIGTERM)
            return {"import_status": "started"}

        world.dst.import_status = import_status  # type: ignore[method-assign]
        result = world.run()
        assert not result.success and result.interrupted
        assert "to resume: gitbit migrate -c migrate.json --retry-failed - it waits for" in (
            result.message
        )
        data = self._journal(world)
        assert data["status"] == "interrupted" and "import_started" in data["stages"]
        # The resume waits for GitLab's import instead of importing again.
        cancel.reset()
        world.dst.import_status = lambda pid: {"import_status": "finished"}  # type: ignore
        assert world.run().success
        assert world.dst.calls == ["import"]

    @pytest.mark.parametrize("stage", ["parity", "verify", "freeze"])
    def test_stage_boundaries_check_for_an_interruption(self, world: World, stage: str) -> None:
        import signal

        from gitbit import cancel

        hooks = {
            "parity": "gitbit.migrate.import_project",
            "verify": "gitbit.migrate.parity_sync",
            "freeze": "gitbit.migrate.write_report",
        }
        import importlib

        module_name, attr = hooks[stage].rsplit(".", 1)
        module = importlib.import_module(module_name)
        real = getattr(module, attr)

        def then_interrupt(*a: Any, **k: Any) -> Any:
            value = real(*a, **k)
            cancel.request(signal.SIGINT)
            return value

        setattr(module, attr, then_interrupt)
        try:
            result = world.run()
        finally:
            setattr(module, attr, real)
        assert result.interrupted and self._journal(world)["failed_stage"] == stage

    def test_interrupted_before_anything_ran(self, world: World) -> None:
        import signal

        from gitbit import cancel

        cancel.request(signal.SIGINT)
        result = world.run()
        assert result.interrupted and world.src.calls == []
        assert self._journal(world)["failed_stage"] == "snapshot"

    @pytest.mark.parametrize("where", ["ls-remote", "fsck", "issue links"])
    def test_interrupted_verify_stage_is_resumed_by_retry_failed(
        self, world: World, mocker: Any, where: str
    ) -> None:
        """Review: Ctrl-C inside the verify stage (git ls-remote of the refs check,
        git fsck of a mirror, the per-issue link count) is an interruption, not a
        failed verification; --retry-failed resumes at the parity step."""
        import signal

        from gitbit import cancel
        from gitbit.exceptions import OperationCancelled

        armed = {"on": False}  # set once the parity step ran: the verify stage is next

        def parity(repo: Any, *a: Any, **k: Any) -> RepoResult:
            armed["on"] = True
            return RepoResult(repo.name, True, "ok")

        world.sync.side_effect = parity

        def interrupt_git(*a: Any, **k: Any) -> Any:
            cancel.request(signal.SIGINT)  # what git_ops raises for a stopped git
            raise OperationCancelled(f"interrupted (SIGINT): git {where}")

        if where == "ls-remote":
            fake_ls = migrate._ls.side_effect  # type: ignore[attr-defined]
            mocker.patch(
                "gitbit.migrate._ls",
                side_effect=lambda *a, **k: interrupt_git() if armed["on"] else fake_ls(*a, **k),
            )
        elif where == "fsck":
            Path(world.cfg.global_config.mirrors_dir, "g__app").mkdir(parents=True)
            mocker.patch("gitbit.verify.git_ops.check_mirror")  # a plain directory here
            mocker.patch(
                "gitbit.verify.git_ops.fsck_mirror",
                side_effect=lambda *a, **k: interrupt_git() if armed["on"] else None,
            )
        else:
            world.src.set(world.sp, "issues", [{"iid": i} for i in (1, 2, 3)])
            original = world.src.get_or_none

            def get_or_none(path: str, params: Any = None) -> Any:
                if armed["on"] and path.endswith("/links"):
                    cancel.request(signal.SIGINT)  # the count stops at the next issue
                return original(path, params)

            world.src.get_or_none = get_or_none  # type: ignore[method-assign]

        result = world.run()
        assert result.interrupted and not result.success
        assert "verification failed" not in result.message
        assert "to resume: gitbit migrate -c migrate.json --retry-failed" in result.message
        # No destructive advice: an interruption is no sign of lost data.
        assert "If the import itself lost data" not in result.message
        assert "--only g/app --force-overwrite" not in result.message
        data = self._journal(world)
        assert data["status"] == "interrupted" and data["failed_stage"] == "verify"
        assert "import" in data["stages"] and "verify" not in data["stages"]
        report = Path(world.cfg.global_config.work_dir) / "reports" / "g__app.json"
        assert not report.exists()

        cancel.reset()  # --retry-failed
        armed["on"] = False
        world.sync.side_effect = lambda repo, *a, **k: RepoResult(repo.name, True, "ok")
        result = world.run()
        assert result.success, result.message
        assert world.dst.calls.count("import") == 1  # resumed at the parity step
        assert world.sync.call_count == 2  # the parity step ran again
        assert self._journal(world)["status"] == "succeeded"
        assert json.loads(report.read_text())["ok"] is True

    @pytest.mark.parametrize("status, advised", [("failed", True), ("interrupted", False)])
    def test_force_overwrite_advice_at_verify_only_for_a_real_failure(
        self, world: World, status: str, advised: bool
    ) -> None:
        """Review: an interrupted verify must not point at the destructive option."""
        jr = journal.Journal("g__app", "g/app", "g/app", status=status, stages=["import"])
        jr.imported["5"] = "t"
        hint = migrate._retry_hint(world.ctx, jr, "verify", needs_force=False)
        verb = "resume" if status == "interrupted" else "retry"
        assert f"; to {verb}: gitbit migrate -c migrate.json --retry-failed" in hint
        assert ("If the import itself lost data" in hint) is advised
        assert ("--only g/app --force-overwrite" in hint) is advised

    def test_default_sleep_stops_at_an_interruption(self) -> None:
        import signal

        from gitbit import cancel
        from gitbit.exceptions import OperationCancelled

        assert MigrationContext.__dataclass_fields__["sleep"].default is cancel.sleep
        cancel.request(signal.SIGINT)
        with pytest.raises(OperationCancelled):
            cancel.sleep(30)


class TestReviewFollowUps:
    def test_interrupt_during_parity_is_recorded_as_interrupted(self, world: World) -> None:
        import signal

        from gitbit import cancel

        def interrupted_push(repo: Any, *a: Any, **k: Any) -> RepoResult:
            cancel.request(signal.SIGINT)  # Ctrl-C while git pushes
            return RepoResult(repo.name, False, "interrupted (SIGINT): git push", interrupted=True)

        world.sync.side_effect = interrupted_push
        result = world.run()
        assert result.interrupted and not result.success
        path = Path(world.cfg.global_config.work_dir) / "journal" / "g__app.json"
        data = json.loads(path.read_text())
        assert data["status"] == "interrupted" and data["failed_stage"] == "parity"

    @pytest.mark.parametrize(
        "attrs, empty",
        [
            ({"empty_repo": True, "default_branch": "main"}, True),
            ({"empty_repo": False, "default_branch": None}, False),  # the field decides
            ({"default_branch": None}, True),  # older servers without the field
            ({"default_branch": "main"}, False),
        ],
    )
    def test_repo_confirmed_empty(self, attrs: dict, empty: bool) -> None:
        assert migrate._repo_confirmed_empty(attrs) is empty


class TestInFlightUploads:
    """Review: GitLab imports an overwrite into a new project at a temporary path
    and swaps it in when done, so after an interrupt the target path still shows
    the pre-created project; a rerun must wait for the same upload, never start
    a second, concurrent import (fake_gitlab models the temporary path)."""

    def _precreated(self, world: World) -> dict:
        return world.dst.add_project("g/app", name="App", empty_repo=True)

    def _interrupt_during_import(self, world: World) -> None:
        import signal

        from gitbit import cancel

        original = world.dst.import_status

        def interrupted(pid: int) -> dict:
            cancel.request(signal.SIGINT)
            return {"import_status": "started"}

        world.dst.import_status = interrupted  # type: ignore[method-assign]
        result = world.run()
        assert result.interrupted
        cancel.reset()
        world.dst.import_status = original  # type: ignore[method-assign]

    def test_interrupt_during_import_then_retry_waits_for_the_same_upload(
        self, world: World
    ) -> None:
        pre = self._precreated(world)
        self._interrupt_during_import(world)
        upload = world.dst.imports[0]
        assert world.dst.project("g/app")["id"] == pre["id"]  # not swapped in yet
        world.dst.import_statuses = [{"import_status": "started"}] * 2 + [
            {"import_status": "finished"}
        ]
        result = world.run()
        assert result.success, result.message
        assert world.dst.calls == ["import"] and world.dst.imports == [upload]  # one upload
        dest = world.dst.project("g/app")
        assert dest["id"] != pre["id"] and dest["name"] == "App"
        journal = json.loads(
            (Path(world.cfg.global_config.work_dir) / "journal" / "g__app.json").read_text()
        )
        assert journal["uploads"] == [] and str(dest["id"]) in journal["imported"]
        assert journal["dest_precreated"] is True

    def test_failed_upload_is_imported_again(self, world: World) -> None:
        self._precreated(world)
        self._interrupt_during_import(world)
        world.dst.import_statuses = [
            {"import_status": "failed", "import_error": "boom"},  # the earlier upload
            {"import_status": "finished"},
        ]
        result = world.run()
        assert result.success, result.message
        # The failed upload (gitbit's own, at g/app-<hex>) is deleted first.
        assert world.dst.calls == ["import", "delete", "import"]

    def test_vanished_upload_counts_as_gone(self, world: World, caplog) -> None:
        self._precreated(world)
        self._interrupt_during_import(world)
        for pid in list(world.dst.pending_swaps):
            del world.dst.projects[pid]  # someone deleted the temporary project
        result = world.run()
        assert result.success, result.message
        assert world.dst.calls == ["import", "import"]
        assert "no longer exists" in caplog.text

    def test_upload_finishing_with_failed_relations_is_imported_again(self, world: World) -> None:
        self._precreated(world)
        self._interrupt_during_import(world)
        bad = {"relation_name": "issues", "exception_class": "E", "exception_message": "x"}
        world.dst.import_statuses = [
            {"import_status": "finished", "failed_relations": [bad]},  # the status check
            {"import_status": "finished", "failed_relations": [bad]},  # the wait
            {"import_status": "finished"},
        ]
        assert world.run().success
        assert world.dst.calls == ["import", "import"]

    def test_dry_run_says_it_would_wait(self, world: World) -> None:
        self._precreated(world)
        self._interrupt_during_import(world)
        result = world.run(dry_run=True)
        assert result.success and "after waiting for gitbit's earlier import" in result.message

    def test_import_finishing_as_another_project_fails(self, world: World) -> None:
        original = world.dst.import_project

        def renumber(archive: str, **kw: Any) -> dict:
            created = dict(original(archive, **kw))
            created["id"] = 99999  # the upload; the target path holds another project
            return created

        world.dst.import_project = renumber  # type: ignore[method-assign]
        result = world.run()
        assert not result.success
        assert "which gitbit did not import" in result.message

    def test_preflight_sees_a_running_upload_as_info(self, world: World, mocker: Any) -> None:
        from gitbit.preflight import run_preflight

        mocker.patch("gitbit.preflight.git_ops.ensure_git_version")
        mocker.patch("gitbit.preflight.git_ops.lfs_available", return_value=True)
        world.dst.import_statuses = [{"import_status": "started"}]
        world.cfg.global_config.stage_timeout = 60
        assert not world.run().success  # create path: the upload is at the target path
        findings = run_preflight(world.ctx, world.cfg.projects)
        assert any("may still be importing" in f.message for f in findings)
        assert not any(f.level == "error" and "g/app" in f.message for f in findings)


class TestForceOverwriteRestarts:
    """Review: a completed import was never imported again, not even with
    --force-overwrite, so a verify failure caused by the import was permanent."""

    def test_verify_failure_hint_and_force_reimport(self, world: World) -> None:
        original = world.dst.import_project

        def drop_label(archive: str, **kw: Any) -> dict:
            created = original(archive, **kw)
            world.dst.data[created["id"]]["labels"] = []  # GitLab lost a label
            return created

        world.dst.import_project = drop_label  # type: ignore[method-assign]
        result = world.run()
        assert not result.success and "verification failed" in result.message
        assert "gitbit migrate -c migrate.json --only g/app --force-overwrite" in result.message
        world.dst.import_project = original  # type: ignore[method-assign]
        world.ctx.force_overwrite = True
        result = world.run()
        assert result.success, result.message
        assert world.src.calls.count("schedule") == 2  # exported again
        assert world.dst.calls == ["import", "import"]

    def test_force_after_success_migrates_again(self, world: World) -> None:
        assert world.run().success
        world.ctx.force_overwrite = True
        assert world.run().success
        assert world.dst.calls == ["import", "import"]
        assert world.src.calls.count("download") == 2

    def _journal(self, world: World) -> dict:
        path = Path(world.cfg.global_config.work_dir) / "journal" / "g__app.json"
        return json.loads(path.read_text())

    def test_interrupted_force_overwrite_keeps_ownership_and_retry_finishes_it(
        self, world: World
    ) -> None:
        """Lab repro: migrate OK -> migrate --force-overwrite -> Ctrl-C during the
        export -> --retry-failed was refused ('already contains data'): the
        forced run had forgotten gitbit's import before importing anything."""
        import signal

        from gitbit import cancel

        assert world.run().success
        dest = world.dst.project("g/app")
        world.ctx.force_overwrite = True
        world.src.export_statuses = ["started"]
        polls = {"n": 0}
        original = world.src.export_status

        def export_status(project_id: int) -> str:
            polls["n"] += 1
            if polls["n"] == 3:
                cancel.request(signal.SIGINT)
            return original(project_id)

        world.src.export_status = export_status  # type: ignore[method-assign]
        result = world.run()
        assert result.interrupted
        assert "to resume: gitbit migrate -c migrate.json --retry-failed" in result.message
        assert "it exports and imports the project again" in result.message
        assert "--force-overwrite is not needed" in result.message
        data = self._journal(world)
        assert data["imported"] == {str(dest["id"]): dest["created_at"]}
        cancel.reset()
        world.ctx.force_overwrite = False  # --retry-failed
        world.src.export_status = original  # type: ignore[method-assign]
        world.src.export_statuses = ["finished"]
        result = world.run()
        assert result.success, result.message
        assert world.dst.calls == ["import", "import"]  # the forced re-import completed
        new = world.dst.project("g/app")
        assert self._journal(world)["imported"] == {str(new["id"]): new["created_at"]}

    def test_failed_forced_import_names_the_retry_not_force(self, world: World) -> None:
        assert world.run().success
        world.ctx.force_overwrite = True
        world.dst.import_statuses = [{"import_status": "failed", "import_error": "boom"}]
        result = world.run()
        assert not result.success
        assert "to retry: gitbit migrate -c migrate.json --retry-failed" in result.message
        world.ctx.force_overwrite = False
        world.dst.import_statuses = [{"import_status": "finished"}]
        assert world.run().success

    def test_failed_force_over_data_gitbit_did_not_import_names_force_again(
        self, world: World
    ) -> None:
        other = world.dst.add_project("g/app")
        world.dst.set(other, "issues", [{}])
        world.ctx.force_overwrite = True
        world.src.export_statuses = ["started", "none"]  # the export fails
        result = world.run()
        assert not result.success and "export job failed" in result.message
        assert "--force-overwrite is not needed" not in result.message
        assert (
            "to retry: gitbit migrate -c migrate.json --only g/app --force-overwrite"
            in result.message
        )
        assert "gitbit did not import" in result.message
        # Indeed: --retry-failed alone refuses it.
        world.ctx.force_overwrite = False
        world.src.export_statuses = ["finished"]
        assert "refusing to overwrite" in world.run().message

    def test_failed_import_over_data_gitbit_did_not_import_says_the_upload_may_settle(
        self, world: World
    ) -> None:
        other = world.dst.add_project("g/app")
        world.dst.set(other, "issues", [{}])
        world.ctx.force_overwrite = True
        world.dst.import_statuses = [{"import_status": "started"}]
        world.cfg.global_config.stage_timeout = 60
        result = world.run()
        assert not result.success and "did not finish" in result.message
        assert "it waits for the import GitLab may still be running" in result.message
        assert "--only g/app --force-overwrite" in result.message


class TestJournalScope:
    def _path(self, world: World) -> Path:
        return Path(world.cfg.global_config.work_dir) / "journal" / "g__app.json"

    @pytest.mark.parametrize(
        "key, value",
        [
            ("source_url", "https://other-old.example.com"),
            ("dest_url", "https://other-new.example.com"),
            ("source_path", "g/other"),
            ("target_path", "h/app"),
        ],
    )
    def test_journal_of_another_migration_is_refused(
        self, world: World, key: str, value: str
    ) -> None:
        world.sync.side_effect = lambda repo, *a, **k: RepoResult(repo.name, False, "rejected")
        assert not world.run().success
        data = json.loads(self._path(world).read_text())
        assert data["source_url"] == SRC_URL and data["dest_url"] == DST_URL
        data[key] = value
        self._path(world).write_text(json.dumps(data))
        result = world.run()
        assert not result.success and "belongs to another migration" in result.message
        assert key in result.message and "move it away" in result.message

    @pytest.mark.parametrize(
        "key, value",
        [
            ("source_url", "https://other-old.example.com"),
            ("dest_url", "https://other-new.example.com"),
            ("source_path", "g/other"),
            ("target_path", "h/app"),
        ],
    )
    def test_verify_ignores_another_migrations_precreated_flag(
        self, world: World, key: str, value: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        """WP-SEC3: verify read dest_precreated from any journal that owned the
        destination, so a foreign journal turned a name mismatch into a warning."""
        world.dst.add_project("g/app", name="Chosen", empty_repo=True)
        assert world.run().success
        data = json.loads(self._path(world).read_text())
        assert data["dest_precreated"] is True
        report = migrate.verify_project(world.ctx, world.project)
        name = next(c for c in report.checks if c.name == "name")
        assert name.severity == "warning"  # this migration's own journal: a warning
        data[key] = value
        self._path(world).write_text(json.dumps(data))
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="gitbit.migrate"):
            report = migrate.verify_project(world.ctx, world.project)
        name = next(c for c in report.checks if c.name == "name")
        assert not name.ok and name.severity == "error" and not report.ok
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert any(
            f"the journal {self._path(world)} belongs to another migration" in m
            and f"{key} {value!r}" in m
            for m in warnings
        ), warnings

    def test_name_comes_from_the_file(self, world: World) -> None:
        world.sync.side_effect = lambda repo, *a, **k: RepoResult(repo.name, False, "rejected")
        assert not world.run().success
        data = json.loads(self._path(world).read_text())
        data["name"] = "../../evil"
        self._path(world).write_text(json.dumps(data))
        world.sync.side_effect = lambda repo, *a, **k: RepoResult(repo.name, True, "ok")
        assert world.run().success
        assert json.loads(self._path(world).read_text())["name"] == "g__app"
        assert not (Path(world.cfg.global_config.work_dir).parent / "evil.json").exists()

    def test_old_archive_is_exported_again(self, world: World) -> None:
        world.dst.import_statuses = [{"import_status": "failed", "import_error": "boom"}]
        assert not world.run().success
        data = json.loads(self._path(world).read_text())
        data["archive_time"] -= world.cfg.global_config.max_archive_age + 1
        self._path(world).write_text(json.dumps(data))
        # The failed import ended: it is not waited for again.
        world.dst.import_statuses = [{"import_status": "finished"}]
        assert world.run().success
        assert world.src.calls.count("download") == 2


class TestSettleFollowUps:
    """Confirmation review: a still-running upload must never be dropped, and an
    upload is adopted only if its project's created_at is the recorded one."""

    def _interrupt_during_import(self, world: World) -> None:
        import signal

        from gitbit import cancel

        original = world.dst.import_status

        def interrupted(pid: int) -> dict:
            cancel.request(signal.SIGINT)
            return {"import_status": "started"}

        world.dst.import_status = interrupted  # type: ignore[method-assign]
        result = world.run()
        assert result.interrupted
        assert "to resume: gitbit migrate -c migrate.json --retry-failed" in result.message
        cancel.reset()
        world.dst.import_status = original  # type: ignore[method-assign]

    def _journal(self, world: World) -> dict:
        path = Path(world.cfg.global_config.work_dir) / "journal" / "g__app.json"
        return json.loads(path.read_text())

    def test_upload_still_running_after_the_timeout_is_kept(self, world: World) -> None:
        world.dst.add_project("g/app", name="App", empty_repo=True)
        world.dst.import_statuses = [{"import_status": "started"}]
        world.cfg.global_config.stage_timeout = 60
        first = world.run()
        assert not first.success and "did not finish" in first.message
        upload = self._journal(world)["uploads"]
        assert len(upload) == 1
        second = world.run()  # GitLab is still importing
        assert not second.success
        assert f"GitLab is still importing g/app (upload project ID {upload[0]})" in (
            second.message
        )
        assert "gitbit migrate -c migrate.json --retry-failed" in second.message
        assert world.dst.calls == ["import"]  # exactly one upload
        assert self._journal(world)["uploads"] == upload
        world.dst.import_statuses = [{"import_status": "finished"}]
        assert world.run().success
        assert world.dst.calls == ["import"]

    def test_interrupted_while_waiting_for_an_earlier_upload_names_the_command(
        self, world: World
    ) -> None:
        self._interrupt_during_import(world)
        upload = self._journal(world)["uploads"]
        import signal

        from gitbit import cancel

        world.dst.import_status = lambda pid: (  # type: ignore[method-assign]
            cancel.request(signal.SIGTERM) or {"import_status": "started"}
        )
        result = world.run()
        assert result.interrupted
        assert "to resume: gitbit migrate -c migrate.json --retry-failed" in result.message
        assert self._journal(world)["uploads"] == upload

    def test_upload_gitlab_has_no_import_for_is_dropped(self, world: World, caplog) -> None:
        world.dst.add_project("g/app", name="App", empty_repo=True)
        self._interrupt_during_import(world)
        world.dst.import_statuses = [{"import_status": "none"}, {"import_status": "finished"}]
        result = world.run()
        assert result.success, result.message
        assert "import (project ID" in caplog.text and ") none" in caplog.text
        assert world.dst.calls == ["import", "import"] and world.dst.deleted == []

    def test_earlier_upload_failing_while_awaited_is_deleted(self, world: World) -> None:
        world.dst.add_project("g/app", name="App", empty_repo=True)
        self._interrupt_during_import(world)
        upload = self._journal(world)["uploads"][0]
        original = world.dst.import_status
        polls = {"n": 0}

        def fails_while_awaited(pid: int) -> dict:
            polls["n"] += 1
            if pid == upload and polls["n"] == 2:
                world.dst.failed_imports[pid] = "boom"
            if pid == upload and polls["n"] == 1:
                return {"import_status": "started"}
            return original(pid)

        world.dst.import_status = fails_while_awaited  # type: ignore[method-assign]
        result = world.run()
        assert result.success, result.message
        assert world.dst.deleted == [upload]
        assert f"deleted gitbit's failed upload g/app-{upload:032x}" in result.message

    def test_reused_id_with_another_created_at_is_not_adopted(self, world: World) -> None:
        self._interrupt_during_import(world)  # create path: the upload is at the target path
        upload = self._journal(world)["uploads"][0]
        world.dst.projects[upload]["created_at"] = "2031-01-01T00:00:00Z"  # not our project
        world.dst.import_statuses = [{"import_status": "finished"}]
        result = world.run()
        assert not result.success
        assert "gitbit did not import (no matching journal)" in result.message
        assert world.dst.calls == ["import"] and world.sync.call_count == 0
        assert self._journal(world)["uploads"] == []


class TestKeepExports:
    """keep_exports: after a project succeeded, 'last' keeps only the archive
    it imported, 'none' deletes all of its archives, 'all' keeps everything.
    Only regular files named exactly '<name>-<YYYYmmddTHHMMSS>.tar.gz' are
    ever deleted."""

    OLD = ("g__app-20260101T000000.tar.gz", "g__app-20260102T000000.tar.gz")
    # Never this project's archives: another project's, partial or foreign files.
    OTHERS = (
        "g__app-2-20261201T101010.tar.gz",  # project 'g__app-2'
        "g__app-20260103T000000.tar.gz.part",
        "g__app-20260103T000000.tar",
        "x-g__app-20260103T000000.tar.gz",
        "G__APP-20260103T000000.tar.gz",
        "g__app-2026010T000000.tar.gz",
        "notes.txt",
    )

    def _exports(self, world: World) -> Path:
        exports = Path(world.cfg.global_config.work_dir) / "exports"
        exports.mkdir(parents=True, exist_ok=True)
        for name in self.OLD + self.OTHERS:
            (exports / name).write_bytes(b"x" * 1000)
        return exports

    def _imported(self, world: World) -> str:
        data = journal.load_journal(world.cfg.global_config.work_dir, "g__app")
        assert data is not None and data.archive
        return os.path.basename(data.archive)

    def test_default_last_keeps_the_imported_archive(
        self, world: World, caplog: pytest.LogCaptureFixture
    ) -> None:
        assert world.cfg.global_config.keep_exports == "last"
        exports = self._exports(world)
        caplog.set_level(logging.INFO)
        assert world.run().success
        imported = self._imported(world)
        assert sorted(os.listdir(exports)) == sorted({imported, *self.OTHERS})
        for name in self.OLD:
            assert f"[g__app] Deleted old export archive {exports / name}" in caplog.text
        assert f'[g__app] Freed 0.0 MB in {exports} (keep_exports = "last")' in caplog.text

    def test_none_deletes_every_archive_of_the_project(self, world: World) -> None:
        world.cfg.global_config.keep_exports = "none"
        exports = self._exports(world)
        assert world.run().success
        assert sorted(os.listdir(exports)) == sorted(self.OTHERS)
        data = journal.load_journal(world.cfg.global_config.work_dir, "g__app")
        assert data is not None and data.archive is None and data.archive_sha256 is None

    def test_all_keeps_everything(self, world: World) -> None:
        world.cfg.global_config.keep_exports = "all"
        exports = self._exports(world)
        assert world.run().success
        assert sorted(os.listdir(exports)) == sorted(
            {self._imported(world), *self.OLD, *self.OTHERS}
        )

    def test_failed_project_keeps_everything(self, world: World) -> None:
        world.cfg.global_config.keep_exports = "none"
        exports = self._exports(world)
        world.sync.side_effect = lambda repo, *a, **k: RepoResult(repo.name, False, "rejected")
        assert not world.run().success
        assert sorted(os.listdir(exports)) == sorted(
            {self._imported(world), *self.OLD, *self.OTHERS}
        )

    def test_dry_run_deletes_nothing(self, world: World) -> None:
        world.cfg.global_config.keep_exports = "none"
        exports = self._exports(world)
        assert world.run(dry_run=True).success
        assert sorted(os.listdir(exports)) == sorted(self.OLD + self.OTHERS)

    def test_never_through_a_link_or_a_folder(self, world: World, tmp_path: Path) -> None:
        world.cfg.global_config.keep_exports = "none"
        exports = self._exports(world)
        outside = tmp_path / "precious.tar.gz"
        outside.write_bytes(b"keep")
        (exports / "g__app-20260104T000000.tar.gz").symlink_to(outside)
        (exports / "g__app-20260105T000000.tar.gz").mkdir()
        assert world.run().success
        assert outside.read_bytes() == b"keep"
        assert (exports / "g__app-20260104T000000.tar.gz").is_symlink()
        assert (exports / "g__app-20260105T000000.tar.gz").is_dir()

    def test_a_deletion_error_does_not_fail_the_project(
        self, world: World, mocker: Any, caplog: pytest.LogCaptureFixture
    ) -> None:
        from gitbit.exceptions import UnsafePathError

        exports = self._exports(world)
        mocker.patch(
            "gitbit.migrate.remove_stale_file", side_effect=UnsafePathError("owned by another")
        )
        result = world.run()
        assert result.success, result.message
        assert "Could not delete old export archive" in caplog.text
        assert all((exports / name).exists() for name in self.OLD)

    def test_freeze_failure_deletes_nothing(self, world: World) -> None:
        """Pruning comes after the freeze check: a project that fails it keeps
        every archive, whatever keep_exports says."""
        world.cfg.global_config.keep_exports = "none"
        exports = self._exports(world)
        original = world.dst.import_project

        def push_during_import(archive: str, **kw: Any) -> dict:
            created = original(archive, **kw)
            world.src_refs["refs/heads/main"] = "e" * 40
            world.dst_refs["refs/heads/main"] = "e" * 40
            return created

        world.dst.import_project = push_during_import  # type: ignore[method-assign]
        result = world.run()
        assert not result.success and "source modified during migration" in result.message
        assert sorted(os.listdir(exports)) == sorted(
            {self._imported(world), *self.OLD, *self.OTHERS}
        )

    def test_deletes_only_once_succeeded_is_saved(self, world: World, mocker: Any) -> None:
        """Every deletion happens after the journal says 'succeeded' on disk."""
        self._exports(world)
        statuses: list[Any] = []
        real = migrate.remove_stale_file

        def remove(path: str) -> None:
            saved = journal.load_journal(world.cfg.global_config.work_dir, "g__app")
            statuses.append(saved.status if saved else None)
            real(path)

        mocker.patch("gitbit.migrate.remove_stale_file", side_effect=remove)
        assert world.run().success
        assert statuses == ["succeeded", "succeeded"]

    def test_last_keeps_the_imported_archive_not_the_newest_name(self, world: World) -> None:
        """A newer-named archive (e.g. one downloaded later and rejected) is not
        the backup of what was imported: the imported one is kept."""
        exports = self._exports(world)
        newer = "g__app-29991231T235959.tar.gz"
        (exports / newer).write_bytes(b"rejected download")
        assert world.run().success
        imported = self._imported(world)
        assert imported != newer and (exports / imported).exists()
        assert not (exports / newer).exists()

    def test_links_and_folders_are_never_listed(self, tmp_path: Path) -> None:
        """project_archives itself leaves out anything that is not a regular
        file (defence in depth: remove_stale_file refuses them too)."""
        target = tmp_path / "elsewhere.tar.gz"
        target.write_bytes(b"x")
        (tmp_path / "app-20261201T101010.tar.gz").symlink_to(target)
        (tmp_path / "app-20261201T101011.tar.gz").mkdir()
        (tmp_path / "app-20261201T101012.tar.gz").write_bytes(b"x")
        assert migrate.project_archives(str(tmp_path), "app") == ["app-20261201T101012.tar.gz"]

    def test_an_unsafe_exports_folder_only_warns(
        self, world: World, caplog: pytest.LogCaptureFixture
    ) -> None:
        """An error outside the per-file deletions (the exports folder check)
        never turns a succeeded project into a failed one."""
        from gitbit.exceptions import UnsafePathError

        exports = self._exports(world)
        original = world.ctx.subdir
        work = world.cfg.global_config.work_dir

        def subdir(*parts: str) -> str:
            saved = journal.load_journal(work, "g__app")
            if parts == ("exports",) and saved is not None and saved.status == "succeeded":
                raise UnsafePathError(f"Refusing {parts[0]}: it is a symbolic link")
            return original(*parts)

        world.ctx.subdir = subdir  # type: ignore[method-assign]
        result = world.run()
        assert result.success, result.message
        assert "keep_exports: could not delete old export archives" in caplog.text
        assert "symbolic link" in caplog.text
        saved = journal.load_journal(work, "g__app")
        assert saved is not None and saved.status == "succeeded"
        assert all((exports / name).exists() for name in self.OLD)

    def test_an_unreadable_exports_folder_only_warns(
        self, world: World, mocker: Any, caplog: pytest.LogCaptureFixture
    ) -> None:
        self._exports(world)
        mocker.patch("gitbit.migrate.os.scandir", side_effect=PermissionError(13, "denied"))
        result = world.run()
        assert result.success, result.message
        assert "keep_exports: could not delete old export archives" in caplog.text
        saved = journal.load_journal(world.cfg.global_config.work_dir, "g__app")
        assert saved is not None and saved.status == "succeeded"

    def test_a_failed_journal_save_after_pruning_only_warns(
        self, world: World, mocker: Any, caplog: pytest.LogCaptureFixture
    ) -> None:
        from gitbit.exceptions import UnsafePathError

        world.cfg.global_config.keep_exports = "none"
        self._exports(world)
        real = migrate._save
        calls = {"n": 0}

        def save(ctx: Any, data: Any) -> None:
            if data.status == "succeeded" and data.archive is None:
                calls["n"] += 1
                raise UnsafePathError("cannot write the journal")
            real(ctx, data)

        mocker.patch("gitbit.migrate._save", side_effect=save)
        result = world.run()
        assert result.success, result.message
        assert calls["n"] == 1
        assert "cannot write the journal" in caplog.text

    @pytest.mark.parametrize(
        "name, files, mine",
        [
            ("app", ["app-2-20261201T101010.tar.gz", "app-20261201T101010.tar.gz"], [1]),
            ("app-2", ["app-20261201T101010.tar.gz", "app-2-20261201T101010.tar.gz"], [1]),
            ("a.p", ["axp-20261201T101010.tar.gz", "a.p-20261201T101010.tar.gz"], [1]),
            ("app", ["app-20261201T101010.tar.gz\n", "app-20261201T101011.tar.gz"], [1]),
        ],
    )
    def test_only_exact_names_are_the_projects_archives(
        self, tmp_path: Path, name: str, files: list[str], mine: list[int]
    ) -> None:
        for file in files:
            (tmp_path / file).write_bytes(b"x")
        assert migrate.project_archives(str(tmp_path), name) == [files[i] for i in mine]


class _DestinationRecord:
    """Helpers for the tests of the destination refs the journal records after
    gitbit's import (migrate._check_destination_unchanged, check_before_reimport)."""

    USER_REF = "refs/heads/dst-user"

    @pytest.fixture(autouse=True)
    def _keep(self, world: World) -> None:
        self.world = world

    def _journal_file(self) -> Path:
        return Path(self.world.cfg.global_config.work_dir) / "journal" / "g__app.json"

    def _edit_journal(self, **changes: Any) -> None:
        data = json.loads(self._journal_file().read_text())
        data.update(changes)
        self._journal_file().write_text(json.dumps(data))

    def _push(self, repo: Any, mirrors_dir: str, **kw: Any) -> RepoResult:
        """The parity push as git runs it: with allow_deletions, the destination
        ends up exactly like the source (forced and pruned)."""
        if kw.get("allow_deletions"):
            self.world.dst_refs.clear()
            self.world.dst_refs.update(self.world.src_refs)
        return RepoResult(repo.name, True, "ok")

    def _fail_once(self, at: str, mocker: Any) -> None:
        """A first run that fails after the import, at `at` (parity or verify)."""
        world = self.world
        if at == "parity":
            world.sync.side_effect = lambda repo, *a, **k: RepoResult(repo.name, False, "boom")
        else:
            real = migrate.verify_project
            calls = {"n": 0}

            def verify_once(*a: Any, **k: Any) -> Any:
                calls["n"] += 1
                report = real(*a, **k)
                if calls["n"] == 1:
                    report.checks.append(migrate.Check("labels", False, "simulated"))
                return report

            mocker.patch("gitbit.migrate.verify_project", side_effect=verify_once)
        assert not world.run().success
        world.sync.reset_mock()
        world.sync.side_effect = self._push

    def _allow_deletions(self) -> list[Any]:
        return [c.kwargs["allow_deletions"] for c in self.world.sync.call_args_list]

    def _drop_recorded_refs(self) -> None:
        data = json.loads(self._journal_file().read_text())
        del data["dest_refs"]  # as gitbit 0.6.0 wrote it
        self._journal_file().write_text(json.dumps(data))


class TestResumeKeepsDestinationChanges(_DestinationRecord):
    """Security audit (SEC1): a plain --retry-failed after a failure after the
    import resumed at the git parity step and pushed with the deletion guard
    off, so branches and tags added or moved on the destination since gitbit's
    import were deleted or rewound. The journal now records the destination's
    refs right after the import; a resume at the parity step pushes unguarded
    only while every destination ref still holds a value gitbit wrote."""

    def test_recorded_after_the_import(self, world: World) -> None:
        assert world.run().success
        data = json.loads(self._journal_file().read_text())
        # Every ref the parity push can change: outside exclude_refs, as verify compares.
        assert data["dest_refs"] == {
            "repo": {"refs/heads/main": "a" * 40, "refs/tags/v1": "b" * 40}
        }

    @pytest.mark.parametrize("at", ["parity", "verify"])
    def test_added_destination_branch_stops_the_resume(
        self, world: World, mocker: Any, at: str
    ) -> None:
        self._fail_once(at, mocker)
        world.dst_refs[self.USER_REF] = "e" * 40
        result = world.run()
        assert not result.success
        assert world.sync.call_count == 0  # nothing was pushed
        assert world.dst_refs[self.USER_REF] == "e" * 40
        assert "changed on the destination since gitbit's import" in result.message
        assert self.USER_REF in result.message
        assert "gitbit migrate -c migrate.json --only g/app --force-overwrite" in result.message
        assert "--force-overwrite is not needed" not in result.message
        data = json.loads(self._journal_file().read_text())
        assert data["status"] == "failed" and data["failed_stage"] == "parity"
        # A plain retry is still refused; --force-overwrite replaces the destination.
        assert not world.run().success and world.sync.call_count == 0
        world.ctx.force_overwrite = True
        assert world.run().success
        assert self.USER_REF not in world.dst_refs

    def test_moved_destination_branch_stops_the_resume(self, world: World, mocker: Any) -> None:
        self._fail_once("parity", mocker)
        world.dst_refs["refs/heads/main"] = "e" * 40
        result = world.run()
        assert not result.success and "refs/heads/main" in result.message
        assert world.sync.call_count == 0 and world.dst_refs["refs/heads/main"] == "e" * 40

    def test_unchanged_destination_resumes_unguarded(self, world: World, mocker: Any) -> None:
        self._fail_once("parity", mocker)
        result = world.run()
        assert result.success, result.message
        assert self._allow_deletions() == [True]

    def test_refs_gitbit_wrote_do_not_stop_the_resume(self, world: World, mocker: Any) -> None:
        """A parity push cut off halfway leaves refs at the source snapshot's value;
        GitLab's internal refs (exclude_refs) and a deleted ref never count."""
        self._fail_once("parity", mocker)
        self._edit_journal(dest_refs={"repo": {"refs/heads/main": "a" * 40}})
        world.dst_refs["refs/merge-requests/9/head"] = "f" * 40
        world.dst_refs["refs/pipelines/7"] = "f" * 40
        del world.dst_refs["refs/heads/main"]
        result = world.run()
        assert result.success, result.message
        assert self._allow_deletions() == [True]

    def test_journal_without_recorded_refs_keeps_the_deletion_guard(
        self, world: World, mocker: Any, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A journal written by gitbit 0.6.0 has no destination refs."""
        self._fail_once("parity", mocker)
        data = json.loads(self._journal_file().read_text())
        del data["dest_refs"]
        self._journal_file().write_text(json.dumps(data))
        with caplog.at_level(logging.WARNING):
            result = world.run()
        assert result.success, result.message
        assert self._allow_deletions() == [False]
        assert "deletion guard" in caplog.text

    def test_changed_wiki_stops_the_resume(self, world: World, mocker: Any) -> None:
        world.src_wiki = {"refs/heads/main": "d" * 40}
        world.archive.wiki_refs = dict(world.src_wiki)
        world.dst_wiki = dict(world.src_wiki)
        self._fail_once("parity", mocker)
        data = json.loads(self._journal_file().read_text())
        assert data["dest_refs"]["wiki"] == {"refs/heads/main": "d" * 40}
        world.dst_wiki["refs/heads/main"] = "9" * 40  # a page edited on the destination
        result = world.run()
        assert not result.success and world.sync.call_count == 0
        assert "wiki refs/heads/main" in result.message

    @pytest.mark.parametrize("confirmed", [True, False])
    def test_ambiguous_destination_wiki_needs_the_api_before_the_resume(
        self, world: World, mocker: Any, confirmed: bool
    ) -> None:
        """Review (SEC2 round 2): GitLab's ambiguous not-found (also a proxy's or a
        passing server error's answer) made the destination wiki look empty, and
        the resumed push, which may work a moment later, forced and pruned wiki
        refs changed on the destination."""
        world.src_wiki = {"refs/heads/main": "d" * 40}
        world.archive.wiki_refs = dict(world.src_wiki)
        world.dst_wiki = dict(world.src_wiki)
        self._fail_once("parity", mocker)
        _ambiguous_wiki(mocker, while_=lambda: world.sync.call_count == 0)
        dest = world.dst._find("g/app")
        assert dest is not None
        if not confirmed:
            world.dst_wiki["refs/heads/main"] = "9" * 40  # a page edited on the destination
            del world.dst.data[dest["id"]]["wikis"]  # the API answers 404 too
        result = world.run()
        if confirmed:  # the API says the wiki has no pages: nothing to keep there
            assert result.success, result.message
            assert self._allow_deletions() == [True, True]  # repository and wiki
        else:
            assert not result.success and world.sync.call_count == 0
            assert result.message == (
                "GitLab answered 'not found' for the destination wiki of 'g/app', and its "
                "API does not confirm that it has none (the token may lack access, or a "
                "proxy answered), so gitbit cannot tell what is there. Resuming the git "
                "parity step could delete or reset refs changed there since gitbit's "
                "import, so gitbit stops. Check the destination project. To replace it "
                "with the source project anyway (this discards whatever is there; it "
                "exports and imports again): gitbit migrate -c migrate.json --only g/app "
                "--force-overwrite"
            )

    def test_empty_source_lists_no_destination_repository(self, world: World, mocker: Any) -> None:
        """GitLab creates no repository when it imports a project without commits."""
        world.src_refs = {}
        world.archive.repo_refs = {}
        world.dst_repo_missing = True
        world.sp.update(empty_repo=True, default_branch=None)
        self._fail_once("verify", mocker)
        assert json.loads(self._journal_file().read_text())["dest_refs"] == {}
        assert world.run().success

    def test_missing_destination_repository_is_recorded_as_empty(
        self, world: World, mocker: Any
    ) -> None:
        listed = migrate._ls.side_effect  # World's fake
        missing = {"now": True}

        def ls(url: str, auth: Any, timeout: int, **kw: Any) -> dict:
            if missing["now"] and url == f"{DST_URL}/g/app.git":
                raise RemoteNotFoundError("remote: A repository for this project does not exist")
            return listed(url, auth, timeout, **kw)

        mocker.patch("gitbit.migrate._ls", side_effect=ls)
        self._fail_once("parity", mocker)
        assert json.loads(self._journal_file().read_text())["dest_refs"] == {"repo": {}}
        # A repository the cut-off push created holds the source snapshot's refs: gitbit's.
        missing["now"] = False
        assert world.run().success
        assert self._allow_deletions() == [True]

    def test_gitlab_not_found_answer_for_the_destination_wiki_is_no_refs(
        self, world: World, mocker: Any
    ) -> None:
        """Review (SEC1 round 1): GitLab's ambiguous not-found answer (a
        GitOperationError, not RemoteNotFoundError) for a destination wiki that
        does not exist yet failed the project at the parity step."""
        world.src_wiki = {"refs/heads/main": "d" * 40}
        world.archive.wiki_refs = dict(world.src_wiki)
        listed = migrate._ls.side_effect  # World's fake
        missing = {"now": True}

        def ls(url: str, auth: Any, timeout: int, **kw: Any) -> dict:
            if missing["now"] and url == f"{DST_URL}/g/app.wiki.git":
                raise GitOperationError(
                    "Command failed (exit 128): git ls-remote -- https://new.example.com/g/"
                    "app.wiki.git\nstderr: remote: The project you were looking for could not "
                    "be found or you don't have permission to view it.\nfatal: repository "
                    "'https://new.example.com/g/app.wiki.git/' not found"
                )
            return listed(url, auth, timeout, **kw)

        def push(repo: Any, mirrors_dir: str, **kw: Any) -> RepoResult:
            missing["now"] = False  # the parity push creates the wiki repository
            return RepoResult(repo.name, True, "ok")

        mocker.patch("gitbit.migrate._ls", side_effect=ls)
        world.sync.side_effect = push
        result = world.run()
        assert result.success, result.message
        data = json.loads(self._journal_file().read_text())
        assert data["dest_refs"]["wiki"] == {}

    def test_other_git_errors_listing_the_destination_still_fail(
        self, world: World, mocker: Any
    ) -> None:
        listed = migrate._ls.side_effect

        def ls(url: str, auth: Any, timeout: int, **kw: Any) -> dict:
            if url == f"{DST_URL}/g/app.git":
                raise GitOperationError("Command failed (exit 128)\nstderr: fatal: timed out")
            return listed(url, auth, timeout, **kw)

        mocker.patch("gitbit.migrate._ls", side_effect=ls)
        result = world.run()
        assert not result.success and "timed out" in result.message
        assert json.loads(self._journal_file().read_text())["failed_stage"] == "parity"

    def test_a_new_upload_forgets_the_recorded_refs(self, world: World, mocker: Any) -> None:
        self._fail_once("parity", mocker)
        world.ctx.force_overwrite = True
        mocker.patch("gitbit.migrate.await_import", side_effect=migrate._StillRunning("busy"))
        assert not world.run().success  # GitLab still imports the new upload
        data = json.loads(self._journal_file().read_text())
        assert data["uploads"] and data["dest_refs"] is None

    def test_retry_hint_says_the_resume_stops_on_destination_changes(self, world: World) -> None:
        world.sync.side_effect = lambda repo, *a, **k: RepoResult(repo.name, False, "boom")
        result = world.run()
        assert "--force-overwrite is not needed" in result.message
        assert (
            "the rerun stops before the git parity step if refs were added or moved on the "
            "destination since that import" in result.message
        )

    def test_guarded_resume_refused_names_force_overwrite_not_allow_deletions(
        self, world: World, mocker: Any
    ) -> None:
        """Review (SEC1 round 1): a guarded resume stopped by the deletion guard
        said 're-run with --allow-deletions', which migrate does not have, and
        '--force-overwrite is not needed'."""
        from tests.test_sync import _guard_error

        self._fail_once("parity", mocker)
        self._drop_recorded_refs()
        refusal = str(_guard_error())
        world.sync.side_effect = lambda repo, *a, **k: RepoResult(
            repo.name, False, refusal, deletion_guard=True
        )
        expected = (
            "git parity sync of g__app stopped by the deletion guard: "
            + refusal.removesuffix("; if these changes are intended, re-run with --allow-deletions")
            + ". The journal has no record of the destination's refs right after gitbit's "
            "import (for example, gitbit 0.6.0 or older wrote it, only a later run saw that "
            "import finish, or the destination could not be listed right after it), so "
            "gitbit cannot tell whether they were changed on the "
            "destination since then, and the decision is yours. To replace the destination "
            "with the source project (this discards any such changes; it exports and imports "
            "again): gitbit migrate -c migrate.json --only g/app --force-overwrite"
        )
        for _ in range(2):  # every plain --retry-failed gives the same advice
            result = world.run()
            assert not result.success
            assert result.message == expected
            assert self._allow_deletions()[-1] is False
        data = json.loads(self._journal_file().read_text())
        assert data["status"] == "failed" and data["failed_stage"] == "parity"

    def test_guarded_resume_refused_logs_no_allow_deletions_advice(
        self, world: World, mocker: Any, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Review (SEC1 round 2): sync.py's own log line said 're-run with
        --allow-deletions' before migrate's --force-overwrite advice. The real
        sync_repo runs here; its git step raises the guard's refusal."""
        from gitbit import sync
        from tests.test_sync import _guard_error

        self._fail_once("parity", mocker)
        self._drop_recorded_refs()
        mocker.patch("gitbit.sync.git_ops.clone_mirror", side_effect=_guard_error())
        world.sync.side_effect = sync.sync_repo
        with caplog.at_level(logging.INFO):
            result = world.run()
        assert not result.success and "stopped by the deletion guard" in result.message
        assert world.sync.call_args.kwargs["guard_advice"] is False
        assert "refusing to push to x" in caplog.text  # sync's log line is there
        assert not [r for r in caplog.records if "--allow-deletions" in r.getMessage()]

    @pytest.mark.parametrize(
        "bad", [["x"], {"repo": ["x"]}, {"repo": {"refs/heads/a": 1}}, "x", {"repo": None}]
    )
    def test_unreadable_recorded_refs_ignore_the_journal(
        self, world: World, mocker: Any, bad: Any
    ) -> None:
        self._fail_once("parity", mocker)
        self._edit_journal(dest_refs=bad)
        assert journal.load_journal(world.cfg.global_config.work_dir, "g__app") is None


FORCE = "gitbit migrate -c migrate.json --only g/app --force-overwrite"

NO_RECORD = (
    "'g/app' is gitbit's own import, and the source changed since, so the rerun would export "
    "and import the project again, which replaces the destination's data. The journal has no "
    "record of the destination's refs right after that import (for example, gitbit 0.6.0 or "
    "older wrote it, only a later run saw that import finish, or the destination could not "
    "be listed right after it), so gitbit cannot tell whether anyone changed the project on "
    "the destination since then, and stops before exporting. Check the destination project. "
    f"To replace it with the source project (this discards any changes made there): {FORCE}"
)


class TestReimportKeepsDestinationChanges(_DestinationRecord):
    """Security (SEC2): after a failure after the import, someone changed the
    destination and the source changed too. A plain --retry-failed then saw a
    new source snapshot, exported and imported again over gitbit's own import,
    and so replaced everything done on the destination since that import, with
    no --force-overwrite. Before any new export over gitbit's own import, the
    destination's refs are now checked like before a resumed parity push, and
    a deleted ref counts too."""

    def _source_changes(self) -> None:
        world = self.world
        world.src_refs["refs/heads/main"] = "e" * 40
        world.archive.repo_refs = dict(world.src_refs)  # a new export has the new commit

    def _exports(self) -> int:
        return self.world.src.calls.count("schedule")

    def _data(self) -> dict:
        return json.loads(self._journal_file().read_text())

    def _changed(self, change: str) -> str:
        """Change the destination after gitbit's import; return the ref as named."""
        refs = self.world.dst_refs
        if change == "added":
            refs[self.USER_REF] = "e" * 40
            return self.USER_REF
        if change == "moved":
            refs["refs/tags/v1"] = "9" * 40
            return "refs/tags/v1"
        del refs["refs/tags/v1"]
        return "refs/tags/v1 (deleted)"

    @pytest.mark.parametrize("change", ["added", "moved", "deleted"])
    @pytest.mark.parametrize("at", ["parity", "verify"])
    def test_destination_change_then_a_source_change_stops_before_the_export(
        self, world: World, mocker: Any, at: str, change: str
    ) -> None:
        self._fail_once(at, mocker)
        before = self._data()
        ref = self._changed(change)
        self._source_changes()
        exports = self._exports()
        result = world.run()
        assert not result.success
        assert self._exports() == exports and world.dst.calls == ["import"]
        assert world.sync.call_count == 0
        assert result.message == (
            "'g/app' changed on the destination since gitbit's import: 1 ref(s) added, moved "
            f"or deleted there ({ref}). The source changed too, so the rerun would export and "
            "import the project again, which replaces the destination's data, those changes "
            "included; gitbit stops before exporting. Find out who changed the project. To "
            f"replace it with the source project anyway (this discards those changes): {FORCE}"
        )
        data = self._data()  # the journal still knows the import and its refs
        assert data["status"] == "failed" and data["failed_stage"] == "export"
        for key in ("stages", "dest_refs", "snapshot", "imported", "archive"):
            assert data[key] == before[key], key
        assert not world.run().success and self._exports() == exports  # refused again
        world.ctx.force_overwrite = True
        result = world.run()
        assert result.success, result.message
        assert self._exports() == exports + 1 and world.dst.calls == ["import", "import"]
        assert self.USER_REF not in world.dst_refs

    def test_unchanged_destination_then_a_source_change_imports_again(
        self, world: World, mocker: Any
    ) -> None:
        self._fail_once("parity", mocker)
        self._source_changes()
        exports = self._exports()
        result = world.run()
        assert result.success, result.message
        assert self._exports() == exports + 1
        assert world.dst.calls == ["import", "import"]
        assert world.dst.imports[1]["overwrite"] is True

    def test_refs_gitbit_wrote_do_not_stop_the_reimport(self, world: World, mocker: Any) -> None:
        """A parity push writes the source's values: the old snapshot's (cut off
        halfway), or a newer source's (the freeze check then failed). The new
        export writes the current source's values too, so a ref holding one of
        them, or missing where the current source has none, loses nothing.
        GitLab's internal refs (exclude_refs) never count."""
        self._fail_once("parity", mocker)
        recorded = {"refs/heads/main": "0" * 40, "refs/tags/v1": "b" * 40}
        self._edit_journal(dest_refs={"repo": recorded})
        world.dst_refs.update({"refs/heads/main": "a" * 40, "refs/heads/new": "d" * 40})
        world.dst_refs["refs/merge-requests/9/head"] = "f" * 40
        del world.dst_refs["refs/tags/v1"]  # the source deleted it; the push pruned it
        world.src_refs["refs/heads/new"] = "d" * 40
        del world.src_refs["refs/tags/v1"]
        world.archive.repo_refs = dict(world.src_refs)
        result = world.run()
        assert result.success, result.message
        assert world.dst.calls == ["import", "import"]

    def test_no_record_then_a_source_change_stops_before_the_export(
        self, world: World, mocker: Any
    ) -> None:
        """A 0.6.0 journal, an import only a later run saw finish, or a failed
        listing right after the import: gitbit cannot tell whether the
        destination changed, so it does not replace it."""
        self._fail_once("parity", mocker)
        self._drop_recorded_refs()
        self._source_changes()
        exports = self._exports()
        result = world.run()
        assert not result.success
        assert self._exports() == exports and world.dst.calls == ["import"]
        assert result.message == NO_RECORD
        assert self._data()["stages"][-1] == "import"  # kept for the next run
        assert world.run().message == NO_RECORD
        world.ctx.force_overwrite = True
        assert world.run().success
        assert world.dst.calls == ["import", "import"]

    def test_no_record_and_an_unchanged_source_resume_with_the_guard_as_before(
        self, world: World, mocker: Any
    ) -> None:
        self._fail_once("parity", mocker)
        self._drop_recorded_refs()
        result = world.run()
        assert result.success, result.message
        assert self._allow_deletions() == [False] and world.dst.calls == ["import"]

    def test_import_a_later_run_saw_finish_then_a_source_change_is_refused(
        self, world: World, mocker: Any
    ) -> None:
        """The upload is waited for as before (_settle_uploads); its import then
        finished without a record of the destination's refs."""
        self._fail_once("parity", mocker)
        self._source_changes()
        world.ctx.force_overwrite = True
        still = mocker.patch("gitbit.migrate.await_import", side_effect=migrate._StillRunning("x"))
        assert not world.run().success  # the forced re-import's upload is pending
        mocker.stop(still)
        world.ctx.force_overwrite = False
        world.src_refs["refs/heads/main"] = "7" * 40  # the source changes again
        world.archive.repo_refs = dict(world.src_refs)
        exports = self._exports()
        result = world.run()
        assert not result.success and result.message == NO_RECORD
        assert self._exports() == exports and world.dst.calls == ["import", "import"]
        assert self._data()["uploads"] == []

    def test_pending_upload_that_failed_is_imported_again_as_before(
        self, world: World, mocker: Any
    ) -> None:
        self._fail_once("parity", mocker)
        self._source_changes()
        still = mocker.patch("gitbit.migrate.await_import", side_effect=migrate._StillRunning("x"))
        assert not world.run().success  # the re-import's upload is pending
        mocker.stop(still)
        assert self._data()["uploads"]
        world.dst.import_statuses = [
            {"import_status": "failed", "import_error": "boom"},  # the pending upload
            {"import_status": "finished"},
        ]
        result = world.run()
        assert result.success, result.message
        assert world.dst.calls == ["import", "import", "delete", "import"]

    def test_a_cut_off_reexport_is_checked_again(self, world: World, mocker: Any) -> None:
        """The check passed and the new export failed: the next run checks the
        destination against what this check found, not against nothing."""
        self._fail_once("parity", mocker)
        self._source_changes()
        world.src.export_statuses = ["started", "failed"]
        result = world.run()
        assert not result.success and "export of g/app failed" in result.message
        data = self._data()
        assert "import" not in data["stages"]
        assert data["dest_refs"]["repo"] == {"refs/heads/main": "a" * 40, "refs/tags/v1": "b" * 40}
        assert "the rerun stops before exporting or importing again if refs were added" in (
            result.message
        )
        world.src.export_statuses = ["finished"]
        world.dst_refs[self.USER_REF] = "e" * 40
        exports = self._exports()
        result = world.run()
        assert not result.success and f"({self.USER_REF})" in result.message
        assert self._exports() == exports
        del world.dst_refs[self.USER_REF]
        result = world.run()
        assert result.success, result.message
        assert self._exports() == exports + 1

    def test_a_failed_new_import_keeps_the_check(self, world: World, mocker: Any) -> None:
        """Review (SEC2 round 1): the upload cleared the record, so after a failed
        new import (GitLab keeps the original project; the upload is deleted) the
        next retry imported again without a check."""
        self._fail_once("parity", mocker)
        self._source_changes()
        world.dst.import_statuses = [{"import_status": "failed", "import_error": "boom"}]
        result = world.run()
        assert not result.success and world.dst.calls == ["import", "import", "delete"]
        assert self._data()["dest_refs"] is not None
        world.dst.import_statuses = [{"import_status": "finished"}]
        world.dst_refs[self.USER_REF] = "e" * 40  # someone pushes meanwhile
        result = world.run()
        assert not result.success and f"({self.USER_REF})" in result.message
        assert world.dst.calls == ["import", "import", "delete"]  # nothing imported
        del world.dst_refs[self.USER_REF]
        assert world.run().success
        assert world.dst.calls == ["import", "import", "delete", "import"]

    def _pending_checked_upload(self, mocker: Any) -> RepoResult:
        """A re-import whose check passed, with GitLab still importing the upload."""
        self._fail_once("parity", mocker)
        self._source_changes()
        still = mocker.patch("gitbit.migrate.await_import", side_effect=migrate._StillRunning("x"))
        result = self.world.run()
        mocker.stop(still)
        assert self._data()["uploads"] and self._data()["dest_refs"] is not None
        return result

    def test_an_upload_a_later_run_saw_finish_keeps_the_check(
        self, world: World, mocker: Any
    ) -> None:
        """The record kept through the upload describes the project before it; the
        finished import holds the new snapshot's values, which are allowed too."""
        self._pending_checked_upload(mocker)
        result = world.run()  # waits for the upload, then resumes at the parity step
        assert result.success, result.message
        assert self._allow_deletions() == [True]  # checked, so no guard needed

    def test_an_upload_a_later_run_saw_finish_then_a_change_is_refused(
        self, world: World, mocker: Any
    ) -> None:
        self._pending_checked_upload(mocker)
        world.dst_refs[self.USER_REF] = "e" * 40  # pushed after the new import finished
        result = world.run()
        assert not result.success and f"({self.USER_REF})" in result.message
        assert world.sync.call_count == 0

    def test_hint_with_a_pending_checked_upload_names_both_stops(
        self, world: World, mocker: Any
    ) -> None:
        assert self._pending_checked_upload(mocker).message == (
            "x; to retry: gitbit migrate -c migrate.json --retry-failed - it waits for the "
            "import GitLab may still be running (or imports again if it failed). The "
            "destination is gitbit's own import (journal), so --force-overwrite is not "
            "needed; the rerun stops before the git parity step if refs were added or moved "
            "on the destination since gitbit last checked them, or before exporting or "
            "importing again if refs were added, moved or deleted there"
        )

    def test_a_failed_listing_after_a_new_import_leaves_no_old_record(
        self, world: World, mocker: Any
    ) -> None:
        """The record kept through the upload describes the project before it: once
        the new import finished, only a new listing replaces it."""
        self._fail_once("parity", mocker)
        self._source_changes()
        real = migrate._destination_refs

        def listing(ctx: Any, project: Any, kind: str, **kw: Any) -> dict:
            if world.dst.calls.count("import") == 2:
                raise GitOperationError("Command failed (exit 128)\nstderr: fatal: timed out")
            return real(ctx, project, kind, **kw)

        mocker.patch("gitbit.migrate._destination_refs", side_effect=listing)
        result = world.run()
        assert not result.success and "timed out" in result.message
        data = self._data()
        assert data["stages"][-1] == "import" and data["dest_refs"] is None

    def test_changed_wiki_stops_the_reimport(self, world: World, mocker: Any) -> None:
        world.src_wiki = {"refs/heads/main": "d" * 40}
        world.archive.wiki_refs = dict(world.src_wiki)
        world.dst_wiki = dict(world.src_wiki)
        self._fail_once("parity", mocker)
        world.dst_wiki["refs/heads/main"] = "9" * 40  # a page edited on the destination
        self._source_changes()
        exports = self._exports()
        result = world.run()
        assert not result.success and self._exports() == exports
        assert "(wiki refs/heads/main)" in result.message

    def test_wiki_pages_added_after_an_import_without_a_wiki_stop_the_reimport(
        self, world: World, mocker: Any
    ) -> None:
        """The source had no wiki, so nothing was recorded for it; a new
        export would still replace the destination's wiki."""
        self._fail_once("parity", mocker)
        assert "wiki" not in self._data()["dest_refs"]
        world.dst_wiki = {"refs/heads/main": "9" * 40}
        self._source_changes()
        result = world.run()
        assert not result.success and "(wiki refs/heads/main)" in result.message

    def test_ambiguous_destination_wiki_the_api_cannot_confirm_stops_the_reimport(
        self, world: World, mocker: Any
    ) -> None:
        """Security review (SEC2 round 1): the source had no wiki, so nothing was
        recorded for it; GitLab's ambiguous not-found also comes for a wiki the
        token cannot read, so 'no refs' there could hide pages added since."""
        self._fail_once("parity", mocker)
        _ambiguous_wiki(mocker)
        del world.dst.data[self._dest()["id"]]["wikis"]  # the API answers 404 too
        self._source_changes()
        exports = self._exports()
        result = world.run()
        assert not result.success and self._exports() == exports
        assert world.dst.calls == ["import"]
        assert result.message == (
            "GitLab answered 'not found' for the destination wiki of 'g/app', and its API "
            "does not confirm that it has none (the token may lack access, or a proxy "
            "answered), so gitbit cannot tell what is there. Exporting and importing the "
            "project again would replace it, so gitbit stops before exporting. Check the "
            "destination project. To replace it with the source project anyway (this "
            f"discards whatever is there): {FORCE}"
        )

    def test_ambiguous_destination_wiki_the_api_confirms_imports_again(
        self, world: World, mocker: Any
    ) -> None:
        self._fail_once("parity", mocker)
        _ambiguous_wiki(mocker, while_=lambda: len(world.dst.imports) < 2)
        assert world.dst.data[self._dest()["id"]]["wikis"] == []  # the import copied none
        self._source_changes()
        result = world.run()
        assert result.success, result.message
        assert world.dst.calls == ["import", "import"]

    @pytest.mark.parametrize(
        "empty_repo, repository_size, confirmed",
        [
            (True, 0, True),
            (True, 5000, False),  # no branch, but tags (empty_repo means no branches)
            (True, None, False),  # no statistics (they need an administrator's token)
            (False, 0, False),
        ],
    )
    def test_ambiguous_destination_repository_needs_the_api(
        self,
        world: World,
        mocker: Any,
        empty_repo: bool,
        repository_size: Any,
        confirmed: bool,
    ) -> None:
        """An empty source has no recorded repository refs; GitLab's ambiguous answer
        for the destination repository counts as 'none' only when the API says the
        repository has no branches (empty_repo) and holds nothing at all (its size
        in the project statistics is 0)."""
        self._empty_source()
        self._fail_once("verify", mocker)
        self._dest()["empty_repo"] = empty_repo
        stats = self._dest()["statistics"]
        if repository_size is not None:
            stats["repository_size"] = repository_size
        listed = migrate._ls.side_effect

        def ls(url: str, auth: Any, timeout: int, **kw: Any) -> dict:
            if url == f"{DST_URL}/g/app.git" and len(world.dst.imports) < 2:
                raise GitOperationError(
                    "Command failed (exit 128)\nstderr: remote: The project you were looking "
                    "for could not be found or you don't have permission to view it."
                )
            return listed(url, auth, timeout, **kw)

        mocker.patch("gitbit.migrate._ls", side_effect=ls)
        world.src_refs = {"refs/heads/main": "a" * 40}  # the source got its first commit
        world.archive.repo_refs = dict(world.src_refs)
        world.sp.update(empty_repo=False, default_branch="main")
        result = world.run()
        if confirmed:
            assert world.dst.calls == ["import", "import"], result.message
        else:
            assert not result.success and world.dst.calls == ["import"]
            assert result.message.startswith(
                "GitLab answered 'not found' for the destination repository of 'g/app'"
            )

    def test_a_destination_gone_is_not_confirmed_empty(self, world: World) -> None:
        assert migrate._confirmed_none(world.ctx, world.project, "wiki") is False

    def test_wiki_false_lists_no_destination_wiki(self, world: World, mocker: Any) -> None:
        world.project.wiki = False
        self._fail_once("parity", mocker)
        world.dst_wiki = {"refs/heads/main": "9" * 40}
        self._source_changes()
        assert world.run().success

    def test_empty_source_then_a_push_to_the_destination_stops_the_reimport(
        self, world: World, mocker: Any
    ) -> None:
        """GitLab creates no repository for a source without commits, so the
        record has no repository refs; refs pushed there later are not gitbit's.
        The project has no issues or merge requests either: only the push makes
        the destination hold data."""
        self._empty_source()
        self._fail_once("verify", mocker)
        assert self._data()["dest_refs"] == {}
        self._dest()["empty_repo"] = True  # GitLab created no repository
        world.dst_refs[self.USER_REF] = "e" * 40  # someone pushed to the destination
        self._dest()["empty_repo"] = False  # as GitLab reports it after that push
        world.src_refs = {"refs/heads/main": "a" * 40}  # the source got its first commit
        world.archive.repo_refs = dict(world.src_refs)
        world.sp.update(empty_repo=False, default_branch="main")
        result = world.run()
        assert not result.success and f"({self.USER_REF})" in result.message
        assert world.dst.calls == ["import"]

    def _empty_source(self) -> None:
        """A source project without commits, issues or merge requests."""
        world = self.world
        world.src_refs = {}
        world.archive.repo_refs = {}
        world.dst_repo_missing = True
        world.sp.update(empty_repo=True, default_branch=None)
        for resource in ("issues", "merge_requests"):
            world.src.set(world.sp, resource, [])

    def _dest(self) -> dict:
        """The destination project itself (FakeGitLab.project() returns a copy)."""
        found = self.world.dst._find("g/app")
        assert found is not None
        return found

    def test_tag_pushed_to_an_empty_import_stops_the_reimport(
        self, world: World, mocker: Any
    ) -> None:
        """Review (SEC2 round 2): GitLab's empty_repo means 'no branches', so a tag
        pushed to gitbit's import of an empty source left it looking empty, and the
        check was skipped (before 2b11cda) or the project overwritten as empty."""
        self._empty_source()
        self._fail_once("verify", mocker)
        self._dest()["empty_repo"] = True  # GitLab created no repository
        world.dst_refs["refs/tags/keep-me"] = "e" * 40  # pushed; still no branch
        world.src_refs = {"refs/heads/main": "a" * 40}  # the source got its first commit
        world.archive.repo_refs = dict(world.src_refs)
        world.sp.update(empty_repo=False, default_branch="main")
        exports = self._exports()
        result = world.run()
        assert not result.success and "(refs/tags/keep-me)" in result.message
        assert self._exports() == exports and world.dst.calls == ["import"]
        assert world.dst_refs["refs/tags/keep-me"] == "e" * 40

    def test_deleted_tag_on_an_import_that_looks_empty_stops_the_reimport(
        self, world: World, mocker: Any
    ) -> None:
        """Only check_before_reimport sees this: a source with a tag and no branch,
        imported; the tag deleted on the destination leaves it with no refs at all
        (dest_is_empty), yet differing from what gitbit's import left there."""
        self._empty_source()
        world.src_refs = {"refs/tags/v1": "b" * 40}
        world.archive.repo_refs = dict(world.src_refs)
        world.dst_repo_missing = False
        self._fail_once("verify", mocker)
        assert self._data()["dest_refs"] == {"repo": {"refs/tags/v1": "b" * 40}}
        self._dest()["empty_repo"] = True  # a tag but no branch
        del world.dst_refs["refs/tags/v1"]  # deleted on the destination
        world.src_refs["refs/heads/main"] = "a" * 40  # the source got its first commit
        world.archive.repo_refs = dict(world.src_refs)
        world.sp.update(empty_repo=False, default_branch="main")
        exports = self._exports()
        result = world.run()
        assert not result.success and "(refs/tags/v1 (deleted))" in result.message
        assert self._exports() == exports and world.dst.calls == ["import"]

    def test_wiki_edited_on_an_otherwise_empty_destination_stops_the_reimport(
        self, world: World, mocker: Any
    ) -> None:
        """Review (SEC2 round 1): the check was skipped for a destination that
        counted as empty (no commits, issues or merge requests), although its
        wiki held pages the parity step pushed and someone edited since."""
        self._empty_source()
        world.src_wiki = {"refs/heads/main": "d" * 40}
        world.archive.wiki_refs = dict(world.src_wiki)
        world.dst_wiki = dict(world.src_wiki)
        self._fail_once("verify", mocker)
        self._dest()["empty_repo"] = True  # GitLab created no repository
        world.dst_wiki["refs/heads/main"] = "9" * 40  # a page edited on the destination
        world.src_wiki["refs/heads/main"] = "8" * 40  # the source changes too
        world.archive.wiki_refs = dict(world.src_wiki)
        exports = self._exports()
        result = world.run()
        assert not result.success and "(wiki refs/heads/main)" in result.message
        assert self._exports() == exports and world.dst.calls == ["import"]
        assert world.dst_wiki["refs/heads/main"] == "9" * 40

    def test_listing_error_fails_without_forgetting_the_import(
        self, world: World, mocker: Any
    ) -> None:
        self._fail_once("parity", mocker)
        before = self._data()
        listed = migrate._ls.side_effect

        def ls(url: str, auth: Any, timeout: int, **kw: Any) -> dict:
            if url == f"{DST_URL}/g/app.git":
                raise GitOperationError("Command failed (exit 128)\nstderr: fatal: timed out")
            return listed(url, auth, timeout, **kw)

        mocker.patch("gitbit.migrate._ls", side_effect=ls)
        self._source_changes()
        exports = self._exports()
        result = world.run()
        assert not result.success and "timed out" in result.message
        assert self._exports() == exports
        assert self._data()["dest_refs"] == before["dest_refs"]
        assert self._data()["stages"] == before["stages"]

    # Retry hints (_retry_hint) for each journal state.

    def test_hint_with_recorded_refs_names_both_stops(self, world: World) -> None:
        world.sync.side_effect = lambda repo, *a, **k: RepoResult(repo.name, False, "boom")
        assert world.run().message == (
            "git parity sync of g__app failed: boom; to retry: gitbit migrate -c migrate.json "
            "--retry-failed - it resumes at the git parity step if the source is unchanged, "
            "else exports and imports again. The destination is gitbit's own import (journal), "
            "so --force-overwrite is not needed; the rerun stops before the git parity step if "
            "refs were added or moved on the destination since that import, or before "
            "exporting again if refs were added, moved or deleted there"
        )

    def test_hint_without_recorded_refs_names_the_refusal_too(
        self, world: World, mocker: Any
    ) -> None:
        self._fail_once("parity", mocker)
        self._drop_recorded_refs()
        world.sync.side_effect = lambda repo, *a, **k: RepoResult(repo.name, False, "boom")
        assert world.run().message == (
            "git parity sync of g__app failed: boom; to retry: gitbit migrate -c migrate.json "
            "--retry-failed - it resumes at the git parity step if the source is unchanged, "
            "else exports and imports again. The destination is gitbit's own import (journal), "
            "but the journal has no record of its refs after that import, so if the source is "
            "unchanged, the rerun pushes with the deletion guard on (if the guard stops it, "
            "the message names the --force-overwrite command), and if the source changed, it "
            "stops before exporting again and names that command"
        )

    def test_hint_with_a_pending_upload_names_both_outcomes(
        self, world: World, mocker: Any
    ) -> None:
        mocker.patch("gitbit.migrate.await_import", side_effect=migrate._StillRunning("busy"))
        result = world.run()
        data = self._data()
        assert data["uploads"] and data["dest_refs"] is None
        assert result.message == (
            "busy; to retry: gitbit migrate -c migrate.json --retry-failed - it waits for the "
            "import GitLab may still be running (or imports again if it failed). The "
            "destination is gitbit's own import (journal), but the journal has no record of "
            "its refs after that import, so if that import finished, the rerun may push with "
            "the deletion guard on (if the guard stops it, the message names the "
            "--force-overwrite command), or, if the source changed, stop before exporting "
            "again and name that command"
        )

    def _source_pushed_during_parity(self) -> None:
        """The source changes while the parity step runs (the push copies it), so
        verify passes and the freeze check fails."""
        world = self.world

        def push(repo: Any, mirrors_dir: str, **kw: Any) -> RepoResult:
            for refs in (world.src_refs, world.dst_refs):
                refs["refs/heads/main"] = "e" * 40
            return RepoResult(repo.name, True, "ok")

        world.sync.side_effect = push

    def test_hint_after_a_failed_freeze_check_names_only_the_export_stop(
        self, world: World
    ) -> None:
        self._source_pushed_during_parity()
        result = world.run()
        assert "source modified during migration" in result.message
        assert result.message.endswith(
            "it exports and imports the project again (the source changed). The destination "
            "is gitbit's own import (journal), so --force-overwrite is not needed; the rerun "
            "stops before exporting again if refs were added, moved or deleted on the "
            "destination since that import"
        )
        world.archive.repo_refs = dict(world.src_refs)
        result = world.run()  # the parity push wrote the newer source's value: gitbit's
        assert result.success, result.message
        assert world.dst.calls == ["import", "import"]

    def test_hint_after_a_failed_freeze_check_without_a_record_names_the_refusal(
        self, world: World, mocker: Any
    ) -> None:
        self._fail_once("parity", mocker)
        self._drop_recorded_refs()
        self._source_pushed_during_parity()
        result = world.run()  # resumed with the guard on, then the freeze check failed
        assert "source modified during migration" in result.message
        assert result.message.endswith(
            "it exports and imports the project again (the source changed). The destination "
            "is gitbit's own import (journal), but the journal has no record of its refs "
            "after that import, so the rerun stops before exporting again and names the "
            "--force-overwrite command"
        )
        assert world.run().message == NO_RECORD

    def test_hint_after_an_import_that_did_not_finish_says_it_replaces_the_data(
        self, world: World
    ) -> None:
        world.dst.import_statuses = [{"import_status": "failed", "import_error": "boom"}]
        result = world.run()
        assert not result.success
        assert result.message.endswith(
            "to retry: gitbit migrate -c migrate.json --retry-failed - it imports the export "
            "archive again if it is unchanged and recent, else exports and imports the project "
            "again. The destination is gitbit's own import (journal), so --force-overwrite is "
            "not needed; the new import replaces its data"
        )
