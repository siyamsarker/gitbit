"""Tests for gitbit.preflight."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import pytest

from gitbit.exceptions import PrerequisiteError
from gitbit.preflight import run_preflight
from tests.test_migrate import World


@pytest.fixture()
def world(tmp_path: Path, mocker: Any, monkeypatch: pytest.MonkeyPatch) -> World:
    w = World(tmp_path, mocker, monkeypatch)
    mocker.patch("gitbit.preflight.git_ops.ensure_git_version")
    mocker.patch("gitbit.preflight.git_ops.lfs_available", return_value=True)
    mocker.patch("gitbit.preflight.shutil.disk_usage", return_value=mocker.Mock(free=10**12))
    return w


def run(world: World) -> list:
    return run_preflight(world.ctx, world.cfg.projects)


def messages(findings: list, level: str) -> list[str]:
    return [f.message for f in findings if f.level == level]


class TestInstance:
    def test_clean_run_has_no_errors(self, world: World) -> None:
        findings = run(world)
        assert messages(findings, "error") == []
        assert any(
            "source GitLab 16.8.1, destination GitLab 16.10.0" in m
            for m in messages(findings, "info")
        )
        assert any("will create g/app" in m for m in messages(findings, "info"))

    def test_incompatible_versions(self, world: World) -> None:
        world.ctx.dst_version = type(world.ctx.dst_version)(17, 5, 0)
        assert any("minor versions ahead" in m for m in messages(run(world), "error"))

    def test_non_admin_tokens(self, world: World) -> None:
        world.dst.user["is_admin"] = False
        assert any("destination token user" in m for m in messages(run(world), "error"))

    def test_server_text_in_findings_is_cleaned(self, world: World) -> None:
        """D3: usernames and versions come from the servers and are printed by the CLI."""
        from gitbit.preflight import Finding
        from gitbit.redact import register_secret
        from tests.test_redact import PAYLOAD, assert_clean

        world.dst.user["is_admin"] = False
        world.dst.user["username"] = f"adm{PAYLOAD}"
        errors = messages(run(world), "error")
        assert any("token user 'admlinkred'" in m for m in errors)
        for message in errors:
            assert_clean(message)
        register_secret("glpat-preflight-SECRET")
        finding = Finding("info", f"g/{PAYLOAD}", "token glpat-preflight-SECRET")
        assert (finding.scope, finding.message) == ("g/linkred", "token ***")

    def test_settings(self, world: World) -> None:
        world.src.settings["project_export_enabled"] = False
        world.dst.settings["import_sources"] = []
        errors = messages(run(world), "error")
        assert any("export is disabled" in m for m in errors)
        assert any("not an enabled import source" in m for m in errors)

    def test_ee_to_ce_warning(self, world: World) -> None:
        world.src._version = "16.8.1-ee"
        assert any("Enterprise Edition" in m for m in messages(run(world), "warning"))

    def test_old_git(self, world: World, mocker: Any) -> None:
        mocker.patch(
            "gitbit.preflight.git_ops.ensure_git_version",
            side_effect=PrerequisiteError("git 2.31 or later is required"),
        )
        assert "git 2.31 or later is required" in messages(run(world), "error")

    def test_git_lfs_missing(self, world: World, mocker: Any) -> None:
        world.project.lfs = True
        mocker.patch("gitbit.preflight.git_ops.lfs_available", return_value=False)
        assert any("git-lfs is not installed" in m for m in messages(run(world), "error"))

    @pytest.mark.parametrize("free, level", [(500, "error"), (1500, "warning"), (10**9, "info")])
    def test_disk_space(self, world: World, mocker: Any, free: int, level: str) -> None:
        mocker.patch("gitbit.preflight.shutil.disk_usage", return_value=mocker.Mock(free=free))
        assert any("work_dir free space" in m for m in messages(run(world), level))

    def test_sizes_in_decimal_units(self, world: World, mocker: Any) -> None:
        mocker.patch(
            "gitbit.preflight.shutil.disk_usage", return_value=mocker.Mock(free=1_234_000_000)
        )
        world.sp["statistics"] = {"storage_size": 2_500_000}
        world.dst.settings["max_import_size"] = 1  # MiB, as GitLab stores it
        found = run(world)
        assert (
            "work_dir free space 1.23 GB; projects total 2.5 MB (about 5.0 MB recommended)"
            in messages(found, "info")
        )
        # GitLab's max_import_size is in MiB: shown as the admin sets it, and the
        # project size in the same unit, so the two compare.
        assert any(
            m.startswith(
                "project storage is 2.4 MiB and the destination's max_import_size is 1 MiB; "
            )
            for m in messages(found, "warning")
        )

    def test_archives_in_exports_are_reported(self, world: World, tmp_path: Path) -> None:
        """A directory scan: how much the export archives in <work_dir>/exports
        use, so the space can be reclaimed. Other files are not counted."""
        exports = tmp_path / "work" / "exports"
        exports.mkdir(parents=True)
        (exports / "g__app-20260101T000000.tar.gz").write_bytes(b"x" * 1_500_000)
        (exports / "other-20260102T000000.tar.gz").write_bytes(b"x" * 1_000_000)
        (exports / "g__app-20260103T000000.tar.gz.part").write_bytes(b"x" * 10**7)
        (exports / "notes.txt").write_bytes(b"x" * 10**7)
        (exports / "dir-20260104T000000.tar.gz").mkdir()
        (exports / "link-20260105T000000.tar.gz").symlink_to(exports / "notes.txt")
        world.cfg.global_config.keep_exports = "all"
        found = [m for m in messages(run(world), "info") if "export archive" in m]
        assert found == [
            f"2 export archive(s) in {exports} use 2.5 MB; delete those you no longer need to "
            'reclaim the space (keep_exports = "all" keeps every archive)'
        ]

    def test_large_archives_in_gb(self, world: World, tmp_path: Path) -> None:
        exports = tmp_path / "work" / "exports"
        exports.mkdir(parents=True)
        with open(exports / "g__app-20260101T000000.tar.gz", "wb") as fh:
            fh.truncate(2_340_000_000)  # sparse: no real disk space used
        found = [m for m in messages(run(world), "info") if "export archive" in m]
        assert found == [
            f"1 export archive(s) in {exports} use 2.34 GB; delete those you no longer need to "
            'reclaim the space (keep_exports = "last" keeps only the archive a project '
            "imported, once it migrated successfully)"
        ]

    def test_no_exports_folder_no_finding(self, world: World, tmp_path: Path) -> None:
        assert not any("export archive(s)" in m for m in messages(run(world), "info"))
        assert not (tmp_path / "work" / "exports").exists()  # preflight creates nothing
        (tmp_path / "work" / "exports").mkdir(parents=True)
        (tmp_path / "work" / "exports" / "notes.txt").write_bytes(b"x")
        assert not any("export archive(s)" in m for m in messages(run(world), "info"))


class TestProject:
    def test_resolve_error_reported(self, world: World) -> None:
        world.dst.namespaces.clear()
        assert any("does not exist" in m for m in messages(run(world), "error"))

    def test_destination_states(self, world: World) -> None:
        existing = world.dst.add_project("g/app", empty_repo=True)
        assert any("overwrite empty project" in m for m in messages(run(world), "info"))
        existing["empty_repo"] = False
        assert any("refusing to overwrite" in m for m in messages(run(world), "error"))
        world.ctx.force_overwrite = True
        assert any("WILL BE DESTROYED" in m for m in messages(run(world), "warning"))

    def test_foreign_data_refusal_names_the_exact_force_command(self, world: World) -> None:
        """Lab: with foreign data and no journal, migrate stopped in preflight with
        only '... already contains data; refusing to overwrite' - no way forward."""
        existing = world.dst.add_project("g/app")
        world.dst.set(existing, "issues", [{}])
        world.ctx.config_path = "/srv/gitbit configs/migrate.json"
        assert messages(run(world), "error") == [
            "g/app already contains data that gitbit did not import (no matching journal); "
            "refusing to overwrite it. Only if that data may be destroyed, run: gitbit "
            "migrate -c '/srv/gitbit configs/migrate.json' --only g/app --force-overwrite "
            "- this replaces the destination's data with the source project's"
        ]

    def test_already_migrated_refusal_names_the_exact_force_command(self, world: World) -> None:
        from gitbit.journal import load_journal

        assert world.run().success
        journal = load_journal(world.ctx.work_dir, "g__app")
        assert journal is not None
        assert messages(run(world), "error") == [
            f"g/app was already migrated by gitbit ({journal.updated_at}); refusing to "
            "overwrite it. To migrate it again, run: gitbit migrate -c migrate.json --only "
            "g/app --force-overwrite - this replaces the destination's data with the source "
            "project's"
        ]

    def test_unfinished_import_says_the_resume_stops_on_destination_changes(
        self, world: World
    ) -> None:
        """Security audit (SEC1): the info line said only 'migrate resumes it',
        while the resumed parity push deleted refs added on the destination."""
        import json

        from gitbit.sync import RepoResult

        world.sync.side_effect = lambda repo, *a, **k: RepoResult(repo.name, False, "boom")
        assert not world.run().success
        assert [m for m in messages(run(world), "info") if "holds gitbit" in m] == [
            "g/app holds gitbit's own unfinished import (journal: failed at parity); migrate "
            "resumes it, and stops before the git parity step if refs were added or moved on "
            "the destination since gitbit's import"
        ]
        # A journal from gitbit 0.6.0 has no record of the destination's refs.
        path = Path(world.ctx.work_dir) / "journal" / "g__app.json"
        data = json.loads(path.read_text())
        del data["dest_refs"]
        path.write_text(json.dumps(data))
        assert [m for m in messages(run(world), "warning") if "holds gitbit" in m] == [
            "g/app holds gitbit's own unfinished import (journal: failed at parity); migrate "
            "resumes it at the git parity step, but the journal has no record of the "
            "destination's refs after gitbit's import: the push keeps the deletion guard, "
            "which can still delete or reset a few branches or tags changed on the "
            "destination since then"
        ]

    CHANGED = (
        "g/app holds gitbit's own unfinished import (journal: failed at parity); migrate "
        "resumes it: the source changed since gitbit's import, so it exports and imports "
        "the project again, which replaces the destination's data. No branch, tag or other "
        "ref changed there since that import; issues, merge requests and other data are "
        "not compared"
    )

    def _failed_at_parity(self, world: World) -> None:
        from gitbit.sync import RepoResult

        world.sync.side_effect = lambda repo, *a, **k: RepoResult(repo.name, False, "boom")
        assert not world.run().success

    def _journal_without_recorded_refs(self, world: World) -> None:
        import json

        self._failed_at_parity(world)
        path = Path(world.ctx.work_dir) / "journal" / "g__app.json"
        data = json.loads(path.read_text())
        del data["dest_refs"]
        path.write_text(json.dumps(data))

    def _own(self, world: World, level: str) -> list[str]:
        return [m for m in messages(run(world), level) if "holds gitbit" in m]

    def test_no_record_and_a_changed_source_is_an_error(self, world: World) -> None:
        """Review (SEC1 round 1): migrate re-exports and re-imports when the source
        changed, so the parity-resume warning did not apply. SEC2: without a record
        of the destination's refs migrate refuses that re-import; preflight says so,
        as an error that blocks migrate."""
        from tests.test_migrate import NO_RECORD

        self._journal_without_recorded_refs(world)
        world.src_refs["refs/heads/main"] = "e" * 40
        findings = run(world)
        assert [m for m in messages(findings, "warning") if "holds gitbit" in m] == []
        assert messages(findings, "error") == [NO_RECORD]

    def test_recorded_refs_and_a_changed_source_say_it_exports_again(self, world: World) -> None:
        """Review (SEC1 round 2): with recorded refs the line said the rerun stops
        before the git parity step, but a changed source is exported and imported
        again."""
        self._failed_at_parity(world)
        world.src_refs["refs/heads/main"] = "e" * 40
        assert self._own(world, "warning") == []
        assert self._own(world, "info") == [self.CHANGED]

    @pytest.mark.parametrize("change", ["added", "deleted"])
    def test_destination_change_and_a_changed_source_is_an_error(
        self, world: World, change: str
    ) -> None:
        """SEC2: migrate refuses to export and import again over a destination whose
        refs changed since gitbit's import; preflight blocks with the same advice."""
        from tests.test_migrate import FORCE

        self._failed_at_parity(world)
        if change == "added":
            world.dst_refs["refs/heads/dst-user"] = "e" * 40
            ref = "refs/heads/dst-user"
        else:
            del world.dst_refs["refs/tags/v1"]
            ref = "refs/tags/v1 (deleted)"
        world.src_refs["refs/heads/main"] = "e" * 40
        findings = run(world)
        assert [m for m in messages(findings, "info") if "holds gitbit" in m] == []
        assert messages(findings, "error") == [
            "'g/app' changed on the destination since gitbit's import: 1 ref(s) added, moved "
            f"or deleted there ({ref}). The source changed too, so the rerun would export and "
            "import the project again, which replaces the destination's data, those changes "
            "included; gitbit stops before exporting. Find out who changed the project. To "
            f"replace it with the source project anyway (this discards those changes): {FORCE}"
        ]
        assert world.src.calls.count("schedule") == 1  # preflight exports nothing

    def test_wiki_edited_on_an_otherwise_empty_destination_is_an_error(self, world: World) -> None:
        """Review (SEC2 round 1): gitbit's own import that counts as empty (no
        commits, issues or merge requests) said 'will overwrite empty project',
        although migrate checks it like any import of its own."""
        world.src_refs = {}
        world.archive.repo_refs = {}
        world.dst_repo_missing = True
        world.sp.update(empty_repo=True, default_branch=None)
        for resource in ("issues", "merge_requests"):
            world.src.set(world.sp, resource, [])
        world.src_wiki = {"refs/heads/main": "d" * 40}
        world.archive.wiki_refs = dict(world.src_wiki)
        world.dst_wiki = dict(world.src_wiki)
        self._failed_at_parity(world)
        dest = world.dst._find("g/app")
        assert dest is not None
        dest["empty_repo"] = True  # GitLab created no repository
        world.dst_wiki["refs/heads/main"] = "9" * 40  # a page edited on the destination
        world.src_wiki["refs/heads/main"] = "8" * 40  # the source changes too
        findings = run(world)
        assert not [m for m in messages(findings, "info") if "empty project" in m]
        errors = messages(findings, "error")
        assert len(errors) == 1 and "(wiki refs/heads/main)" in errors[0]

    @pytest.mark.parametrize("forced", [False, True])
    def test_pending_overwrite_upload_says_migrate_waits(
        self, world: World, mocker: Any, forced: bool
    ) -> None:
        """Review (SEC2 round 1): an overwrite upload is imported into a temporary
        project, so the target path still shows the project it replaces, and the
        line said migrate imports again; migrate first waits for the upload."""
        from gitbit import migrate

        self._failed_at_parity(world)
        world.src_refs["refs/heads/main"] = "e" * 40
        world.archive.repo_refs = dict(world.src_refs)
        world.ctx.force_overwrite = forced
        still = mocker.patch("gitbit.migrate.await_import", side_effect=migrate._StillRunning("x"))
        assert not world.run().success
        mocker.stop(still)
        world.ctx.force_overwrite = False
        listed = mocker.patch("gitbit.migrate._destination_refs")
        assert [m for m in messages(run(world), "info") if "g/app " in m[:6]] == [
            "g/app may still be importing gitbit's earlier upload; migrate waits for it"
        ]
        assert listed.call_count == 0

    def test_destination_change_with_an_unchanged_source_is_left_to_the_resume_check(
        self, world: World, mocker: Any
    ) -> None:
        """The source is unchanged: migrate resumes at the git parity step, which
        has its own check; preflight lists nothing on the destination."""
        from gitbit import migrate

        self._failed_at_parity(world)
        world.dst_refs["refs/heads/dst-user"] = "e" * 40
        spy = mocker.patch("gitbit.migrate._destination_refs", wraps=migrate._destination_refs)
        assert self._own(world, "info") == [
            "g/app holds gitbit's own unfinished import (journal: failed at parity); migrate "
            "resumes it, and stops before the git parity step if refs were added or moved on "
            "the destination since gitbit's import"
        ]
        assert spy.call_count == 0

    def test_destination_listed_only_for_a_finished_import_and_a_changed_source(
        self, world: World, mocker: Any
    ) -> None:
        from gitbit import migrate

        spy = mocker.patch("gitbit.migrate._destination_refs", wraps=migrate._destination_refs)
        run(world)  # no journal
        self._failed_at_parity(world)
        spy.reset_mock()
        run(world)  # source unchanged
        assert spy.call_count == 0
        world.src_refs["refs/heads/main"] = "e" * 40
        run(world)
        assert sorted(c.args[2] for c in spy.call_args_list) == ["repo", "wiki"]

    def test_unreadable_destination_is_a_warning(self, world: World, mocker: Any) -> None:
        from gitbit.exceptions import GitOperationError

        self._failed_at_parity(world)
        world.src_refs["refs/heads/main"] = "e" * 40
        mocker.patch("gitbit.migrate._destination_refs", side_effect=GitOperationError("timed out"))
        assert self._own(world, "warning") == [
            "g/app holds gitbit's own unfinished import (journal: failed at parity); migrate "
            "resumes it: the source changed since gitbit's import, so it exports and imports "
            "the project again, which replaces the destination's data. Gitbit could not list "
            "the destination's refs to check that nobody changed them (timed out); migrate "
            "checks them before it exports"
        ]

    def test_an_interruption_while_listing_the_destination_stops_preflight(
        self, world: World, mocker: Any
    ) -> None:
        from gitbit.exceptions import OperationCancelled

        self._failed_at_parity(world)
        world.src_refs["refs/heads/main"] = "e" * 40
        mocker.patch("gitbit.migrate._destination_refs", side_effect=OperationCancelled("stop"))
        with pytest.raises(OperationCancelled):
            run(world)

    def test_cut_off_reexport_is_checked_like_migrate(self, world: World) -> None:
        """After a re-export cut off, migrate checks the destination against what its
        last check found (journal.dest_refs) whether the source changed again or not."""
        self._failed_at_parity(world)
        world.src_refs["refs/heads/main"] = "e" * 40
        world.archive.repo_refs = dict(world.src_refs)
        world.src.export_statuses = ["started", "failed"]
        assert not world.run().success  # checked, then the new export failed
        world.src.export_statuses = ["finished"]
        assert [m.split("; migrate ")[1] for m in self._own(world, "info")] == [
            self.CHANGED.split("; migrate ")[1]
        ]
        world.dst_refs["refs/heads/dst-user"] = "e" * 40
        errors = messages(run(world), "error")
        assert len(errors) == 1 and "(refs/heads/dst-user)" in errors[0]

    def test_import_that_did_not_finish_says_the_import_replaces_the_data(
        self, world: World, mocker: Any
    ) -> None:
        from gitbit import migrate

        world.dst.import_statuses = [{"import_status": "failed", "import_error": "boom"}]
        assert not world.run().success  # GitLab's failed import is at the target path
        spy = mocker.patch("gitbit.preflight.snapshot", wraps=migrate.snapshot)
        assert self._own(world, "info") == [
            "g/app holds gitbit's own unfinished import (journal: failed at import); migrate "
            "imports the project again, which replaces the destination's data"
        ]
        assert spy.call_count == 0

    def test_source_snapshot_only_for_an_unfinished_finished_import(
        self, world: World, mocker: Any
    ) -> None:
        from gitbit import preflight

        spy = mocker.patch("gitbit.preflight.snapshot", wraps=preflight.snapshot)
        run(world)  # no journal
        assert world.run().success
        run(world)  # migrated: refused, nothing to resume
        assert spy.call_count == 0

    def test_guard_warning_when_the_source_cannot_be_read(
        self, world: World, mocker: Any, caplog: pytest.LogCaptureFixture
    ) -> None:
        from gitbit.exceptions import GitOperationError

        self._journal_without_recorded_refs(world)
        spy = mocker.patch("gitbit.preflight.snapshot", side_effect=GitOperationError("timed out"))
        with caplog.at_level(logging.WARNING):
            warnings = self._own(world, "warning")
        assert spy.call_count == 1  # the source was read, and could not be
        assert [w.split("; migrate ")[1] for w in warnings] == [
            "resumes it at the git parity step, but the journal has no record of the "
            "destination's refs after gitbit's import: the push keeps the deletion guard, "
            "which can still delete or reset a few branches or tags changed on the "
            "destination since then"
        ]
        assert "[g__app] Cannot take the source snapshot: timed out" in caplog.text

    def test_an_interruption_while_reading_the_source_stops_preflight(
        self, world: World, mocker: Any
    ) -> None:
        from gitbit.exceptions import OperationCancelled

        self._journal_without_recorded_refs(world)
        mocker.patch("gitbit.preflight.snapshot", side_effect=OperationCancelled("stop"))
        with pytest.raises(OperationCancelled):
            run(world)

    def test_import_size_limit_and_archived(self, world: World) -> None:
        world.dst.settings["max_import_size"] = 1  # MB
        world.sp["statistics"]["storage_size"] = 5 * 1024 * 1024
        world.sp["archived"] = True
        findings = run(world)
        assert any("max_import_size" in m for m in messages(findings, "warning"))
        assert any("archived" in m for m in messages(findings, "info"))

    def test_not_exported_data_counted(self, world: World) -> None:
        world.src.set(world.sp, "variables", [{}, {}])
        world.src.set(world.sp, "hooks", [{}])
        warnings = messages(run(world), "warning")
        assert any("2 CI/CD variables" in m and "1 webhooks" in m for m in warnings)

    def test_count_errors_are_ignored(self, world: World, mocker: Any) -> None:
        from gitbit.exceptions import GitLabAPIError

        original = world.src.count

        def count(path: str, params: Any = None) -> Any:
            if path.endswith("/variables"):
                raise GitLabAPIError("HTTP 403", status=403)
            return original(path, params)

        world.src.count = count  # type: ignore[method-assign]
        assert messages(run(world), "error") == []

    def test_member_mapping(self, world: World) -> None:
        world.src.users_list = [
            {"id": 1, "public_email": "a@x.com"},
            {"id": 2, "public_email": ""},
            {"id": 3, "public_email": "c@x.com"},
        ]
        world.dst.users_list = [{"email": "A@x.com"}]
        world.src.set(
            world.sp,
            "members/all",
            [
                {"id": 1, "username": "alice"},
                {"id": 2, "username": "bob"},
                {"id": 3, "username": "carol"},
            ]
            + [{"id": 2, "username": f"u{i}"} for i in range(20)],
        )
        warning = next(m for m in messages(run(world), "warning") if "will NOT be mapped" in m)
        assert "bob (no public email on source)" in warning
        assert "carol (c@x.com not found on destination)" in warning
        assert "alice" not in warning
        assert warning.endswith(" …")


class TestDestinationName:
    """GitLab refuses a project whose name another project in the namespace has."""

    def test_name_taken_on_the_create_path_is_an_error(self, world: World) -> None:
        world.dst.add_project("g/application", name="App")
        errors = messages(run(world), "error")
        assert any(
            "'g/application' is already named 'App'" in m and "pre-create" in m for m in errors
        ), errors

    def test_substring_and_other_namespace_matches_are_not_clashes(self, world: World) -> None:
        world.dst.add_project("g/app-tools", name="App tools")
        world.dst.add_project("other/app", name="App")
        assert messages(run(world), "error") == []

    def test_precreated_destination_is_not_checked(self, world: World) -> None:
        # Overwrite sends a temporary name; the project keeps the pre-created one.
        world.dst.add_project("g/app", name="App", empty_repo=True)
        findings = run(world)
        assert messages(findings, "error") == []
        assert any("will overwrite empty project g/app" in m for m in messages(findings, "info"))
        assert "App" not in world.dst.searches  # no name clash check


class TestLeftoverUploads:
    """Lab (19.1): a failed overwrite import leaves '<target path>-<32 hex>' with a
    full repository copy. preflight reports such projects; only migrate deletes,
    and only gitbit's own (journal) failed uploads."""

    def test_unrecorded_leftover_is_a_warning(self, world: World) -> None:
        world.dst.add_project("g/app", name="App", empty_repo=True)
        left = world.dst.add_project("g/app-" + "0123456789abcdef" * 2)
        warning = next(m for m in messages(run(world), "warning") if "failed GitLab import" in m)
        assert f"g/app-{'0123456789abcdef' * 2} (project ID {left['id']})" in warning
        assert "not recorded as gitbit's upload" in warning and "by hand" in warning

    def test_gitbits_own_upload_is_info(self, world: World) -> None:
        world.dst.add_project("g/app", name="App", empty_repo=True)
        world.dst.import_statuses = [{"import_status": "started"}]
        world.cfg.global_config.stage_timeout = 60
        assert not world.run().success  # the upload stays recorded, still importing
        info = [m for m in messages(run(world), "info") if "gitbit's upload" in m]
        assert len(info) == 1 and "migrate waits for it" in info[0]
        assert not any("failed GitLab import" in m for m in messages(run(world), "warning"))

    def test_leftover_is_found_when_the_config_differs_in_case(self, world: World) -> None:
        world.project.dest_path = "g/App"  # GitLab paths are case-insensitive
        world.dst.add_project("g/app", name="App", empty_repo=True)
        world.dst.add_project("g/app-" + "a" * 32)
        assert any("failed GitLab import" in m for m in messages(run(world), "warning"))

    @pytest.mark.parametrize("path", ["g/app-tools", "g/app-" + "0" * 31, "g/apps-" + "0" * 32])
    def test_other_projects_are_not_leftovers(self, world: World, path: str) -> None:
        world.dst.add_project(path, name="x app")
        assert not any("failed GitLab import" in m for m in messages(run(world), "warning"))


_OTHER_MIGRATION = [
    ("source_url", "https://other-old.example.com"),
    ("dest_url", "https://other-new.example.com"),
    ("source_path", "g/other"),
    ("target_path", "h/app"),
]


def _plant_journal(world: World, **fields: Any) -> Path:
    """Write the project's journal (as gitbit would) with `fields` changed."""
    import json

    from tests.test_migrate import DST_URL, SRC_URL

    path = Path(world.ctx.work_dir) / "journal" / "g__app.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "version": 1,
        "name": "g__app",
        "source_path": "g/app",
        "target_path": "g/app",
        "source_url": SRC_URL,
        "dest_url": DST_URL,
        "status": "failed",
        "failed_stage": "parity",
        "stages": ["snapshot"],
        **fields,
    }
    path.write_text(json.dumps(data))
    return path


class TestForeignJournal:
    """WP-SEC3: a journal migrate refuses (journal.mismatch(): written for other
    paths or servers) made preflight treat foreign destination data as
    gitbit's own unfinished import, or as an upload migrate waits for, and
    pass; migrate then refused the project."""

    @pytest.mark.parametrize("key, value", _OTHER_MIGRATION)
    def test_a_journal_owning_the_destination_is_migrates_refusal(
        self, world: World, key: str, value: str
    ) -> None:
        dest = world.dst.add_project("g/app")
        world.dst.set(dest, "issues", [{}])  # data gitbit did not import
        path = _plant_journal(world, imported={str(dest["id"]): dest["created_at"]}, **{key: value})
        findings = run(world)
        errors = messages(findings, "error")
        refusal = [m for m in errors if "belongs to another migration" in m]
        assert len(refusal) == 1
        assert f"the journal {path} belongs to another migration" in refusal[0]
        assert f"{key} {value!r} (config: " in refusal[0]
        assert "move it away to migrate g/app from scratch" in refusal[0]
        # The destination is judged without the journal: foreign data.
        assert any("already contains data that gitbit did not import" in m for m in errors)
        assert not any("gitbit's own" in f.message for f in findings)
        assert not any("resumes it" in f.message for f in findings)

    def test_the_finding_is_migrates_own_message(self, world: World) -> None:
        """migrate_project, given the same journal, refuses with the same words."""
        dest = world.dst.add_project("g/app")
        world.dst.set(dest, "issues", [{}])
        _plant_journal(
            world,
            imported={str(dest["id"]): dest["created_at"]},
            dest_url="https://other-new.example.com",
        )
        refusal = next(m for m in messages(run(world), "error") if "another migration" in m)
        result = world.run()
        assert not result.success and result.message.startswith(refusal)

    @pytest.mark.parametrize("key, value", _OTHER_MIGRATION)
    def test_its_uploads_are_not_waited_for(self, world: World, key: str, value: str) -> None:
        dest = world.dst.add_project("g/app")
        world.dst.set(dest, "issues", [{}])
        left = world.dst.add_project("g/app-" + "0123456789abcdef" * 2)
        _plant_journal(world, uploads=[dest["id"], left["id"], *range(1, 20001)], **{key: value})
        findings = run(world)
        assert not any("may still be importing" in m for m in messages(findings, "info"))
        assert not any("gitbit's upload" in m for m in messages(findings, "info"))
        assert any(
            f"(project ID {left['id']}) looks like what a failed GitLab import leaves" in m
            for m in messages(findings, "warning")
        )
        assert any("belongs to another migration" in m for m in messages(findings, "error"))

    def test_an_empty_destination_it_owns_is_not_gitbits_own(self, world: World) -> None:
        dest = world.dst.add_project("g/app", empty_repo=True)
        _plant_journal(
            world,
            imported={str(dest["id"]): dest["created_at"]},
            source_url="https://other-old.example.com",
        )
        findings = run(world)
        assert any("will overwrite empty project g/app" in m for m in messages(findings, "info"))
        assert any("belongs to another migration" in m for m in messages(findings, "error"))

    def test_a_new_destination_is_refused_too(self, world: World) -> None:
        """migrate refuses such a journal whatever the destination holds."""
        _plant_journal(world, target_path="h/app")
        findings = run(world)
        assert any("will create g/app" in m for m in messages(findings, "info"))
        assert [m for m in messages(findings, "error") if "another migration" in m]

    def test_a_matching_journal_keeps_its_findings(self, world: World) -> None:
        dest = world.dst.add_project("g/app")
        world.dst.set(dest, "issues", [{}])
        _plant_journal(world, imported={str(dest["id"]): dest["created_at"]})
        findings = run(world)
        assert messages(findings, "error") == []
        assert any("holds gitbit's own unfinished import" in m for m in messages(findings, "info"))

    def test_the_journal_is_read_once_per_project(self, world: World, mocker: Any) -> None:
        from gitbit import journal

        dest = world.dst.add_project("g/app")
        world.dst.set(dest, "issues", [{}])
        _plant_journal(world, imported={str(dest["id"]): dest["created_at"]}, uploads=[7])
        load = mocker.spy(journal, "load_journal")
        run(world)
        assert load.call_count == 1


class TestAttributesNotExported:
    """Lab: topics and ci_config_path are not in GitLab's export archive. They are
    not migrated (user decision); preflight lists the values that will be lost."""

    def test_non_empty_values_are_listed(self, world: World) -> None:
        world.sp["topics"] = ["payments", "backend"]
        world.sp["ci_config_path"] = "ci/main.yml"
        warning = next(m for m in messages(run(world), "warning") if "topics" in m)
        assert "NOT carried by GitLab's export" in warning
        assert "topics ['backend', 'payments']" in warning
        assert "ci_config_path 'ci/main.yml'" in warning

    def test_old_servers_tag_list_counts_as_topics(self, world: World) -> None:
        world.sp["tag_list"] = ["legacy"]
        assert any("topics ['legacy']" in m for m in messages(run(world), "warning"))

    def test_empty_values_are_not_reported(self, world: World) -> None:
        world.sp["topics"] = []
        world.sp["ci_config_path"] = ""
        assert not any("topics" in m for m in messages(run(world), "warning"))
        assert not any("ci_config_path" in m for m in messages(run(world), "warning"))


class TestNeverExportedWording:
    def test_issue_links_are_named_as_gitlab_documents_them(self, world: World) -> None:
        info = next(m for m in messages(run(world), "info") if "never exported" in m)
        assert "links between issues and linked items" in info
        assert "links to related merge requests" in info
        assert "links between issues and merge requests" not in info


class TestIssueLinks:
    """GitLab's export leaves out links between issues: preflight counts them per
    project (one GET .../issues/:iid/links per issue the contributor scan reads)."""

    def _issues(self, world: World, links: dict[int, list]) -> None:
        world.src.set(world.sp, "issues", [{"iid": iid} for iid in links])
        for iid, items in links.items():
            world.src.set(world.sp, f"issues/{iid}/links", items)

    def test_links_are_counted_and_reported(self, world: World) -> None:
        self._issues(
            world,
            {1: [{"issue_link_id": 7}], 2: [{"issue_link_id": 7}], 3: [{"issue_link_id": 8}]},
        )
        warning = next(m for m in messages(run(world), "warning") if "issue link" in m)
        assert warning.startswith("2 issue link(s) will NOT be migrated:")
        assert "not in GitLab's export" in warning

    def test_no_links_no_warning(self, world: World) -> None:
        self._issues(world, {1: [], 2: []})
        assert not any("issue link" in m for m in messages(run(world), "warning"))

    def test_a_capped_scan_gives_a_lower_bound(self, world: World) -> None:
        world.cfg.global_config.preflight_author_scan_limit = 2
        world.src.set(world.sp, "merge_requests", [])
        self._issues(world, {i: [{"issue_link_id": i}] for i in range(1, 6)})
        warning = next(m for m in messages(run(world), "warning") if "issue link" in m)
        assert warning.startswith("at least 2 issue link(s) will NOT be migrated")
        assert "counted on the first 2 issue(s)" in warning
        assert "preflight_author_scan_limit = 2" in warning

    def test_a_capped_scan_without_links_says_so(self, world: World) -> None:
        world.cfg.global_config.preflight_author_scan_limit = 2
        world.src.set(world.sp, "merge_requests", [])
        self._issues(world, {i: [] for i in range(1, 6)})
        warning = next(m for m in messages(run(world), "warning") if "issue link" in m)
        assert warning.startswith("issue links: none found (counted on the first 2 issue(s)")

    def test_an_interruption_stops_the_scan_at_the_next_item(self, world: World) -> None:
        """Review M1: the scan sends a request per issue (and its comments)."""
        import signal

        from gitbit import cancel
        from gitbit.exceptions import OperationCancelled

        self._issues(world, {i: [] for i in range(1, 50)})
        original = world.src.get_or_none
        links: list[str] = []

        def get_or_none(path: str, params: Any = None) -> Any:
            if path.endswith("/links"):
                links.append(path)
                cancel.request(signal.SIGINT)
            return original(path, params)

        world.src.get_or_none = get_or_none  # type: ignore[method-assign]
        with pytest.raises(OperationCancelled, match="contributor scan"):
            run(world)
        assert len(links) == 1

    def test_links_of_merge_requests_are_not_requested(self, world: World) -> None:
        paths: list[str] = []
        original = world.src.get_or_none

        def get_or_none(path: str, params: Any = None) -> Any:
            paths.append(path)
            return original(path, params)

        world.src.get_or_none = get_or_none  # type: ignore[method-assign]
        world.src.set(world.sp, "merge_requests", [{"iid": 4}])
        self._issues(world, {1: []})
        run(world)
        links = [p for p in paths if p.endswith("/links")]
        assert links == [f"/projects/{world.sp['id']}/issues/1/links"]


class TestContributorMapping:
    """Lab: bob authored an issue and a comment but was not a project member; the
    import attributed both to root and preflight said nothing. GitLab maps
    contributions only to users in the export's member list."""

    def _users(self, world: World) -> None:
        world.src.users_list = [
            {"id": 1, "username": "alice", "public_email": "alice@x.com"},
            {"id": 2, "username": "bob", "public_email": "bob@x.com"},
            {"id": 3, "username": "carol", "public_email": ""},
            {"id": 4, "username": "dave", "public_email": "dave@x.com"},
        ]
        world.dst.users_list = [{"email": e} for e in ("alice@x.com", "bob@x.com")]
        world.src.set(world.sp, "members/all", [{"id": 1, "username": "alice"}])

    @staticmethod
    def _user(uid: int, name: str) -> dict:
        return {"id": uid, "username": name}

    def _warning(self, world: World) -> str:
        return next(m for m in messages(run(world), "warning") if "contributor(s)" in m)

    def test_non_member_authors_assignees_and_commenters_are_reported(self, world: World) -> None:
        self._users(world)
        alice, bob, carol, dave = (
            self._user(i, n) for i, n in enumerate(("alice", "bob", "carol", "dave"), 1)
        )
        world.src.set(world.sp, "issues", [{"iid": 1, "author": bob, "assignees": [alice]}])
        world.src.set(world.sp, "issues/1/notes", [{"author": carol}, {"author": alice}])
        world.src.set(
            world.sp,
            "merge_requests",
            [{"iid": 7, "author": alice, "assignees": [], "assignee": dave}],
        )
        world.src.set(world.sp, "merge_requests/7/notes", [{"author": bob}])
        warning = self._warning(world)
        assert warning.startswith("3 contributor(s) of issues, merge requests or comments")
        assert "bob (not a project member)" in warning
        assert "carol (not a project member; no public email on source)" in warning
        assert "dave (not a project member; dave@x.com not found on destination)" in warning
        assert "alice" not in warning  # a member who maps
        assert "project_members" in warning or "member list" in warning

    def test_members_and_mapped_contributors_raise_nothing(self, world: World) -> None:
        self._users(world)
        world.src.set(world.sp, "issues", [{"iid": 1, "author": self._user(1, "alice")}])
        assert not any("contributor(s)" in m for m in messages(run(world), "warning"))

    def test_unknown_source_user_is_reported(self, world: World) -> None:
        self._users(world)
        world.src.set(world.sp, "issues", [{"iid": 1, "author": self._user(9, "ghost")}])
        assert "ghost (not a project member; unknown user on source)" in self._warning(world)

    def test_item_budget_is_split_between_issues_and_merge_requests(self, world: World) -> None:
        self._users(world)
        world.cfg.global_config.preflight_author_scan_limit = 4
        alice, bob = self._user(1, "alice"), self._user(2, "bob")
        world.src.set(world.sp, "issues", [{"iid": i, "author": alice} for i in range(1, 11)])
        world.src.set(
            world.sp, "merge_requests", [{"iid": i, "author": alice} for i in range(1, 4)]
        )
        world.src.set(world.sp, "merge_requests/2/notes", [{"author": bob}])
        findings = run(world)
        assert "bob" in next(m for m in messages(findings, "warning") if "contributor(s)" in m)
        capped = next(m for m in messages(findings, "warning") if "scan capped" in m)
        assert "issues: 2 read, more not read; merge requests: 2 read, more not read" in capped
        assert "preflight_author_scan_limit = 4" in capped

    def test_unused_share_goes_to_the_other_kind(self, world: World) -> None:
        self._users(world)
        world.cfg.global_config.preflight_author_scan_limit = 4
        alice = self._user(1, "alice")
        world.src.set(world.sp, "issues", [{"iid": i, "author": alice} for i in range(1, 4)])
        world.src.set(world.sp, "merge_requests", [{"iid": 1, "author": alice}])
        assert not any("scan capped" in m for m in messages(run(world), "warning"))

    @pytest.mark.parametrize("total", [0, 10**9, None])
    def test_server_totals_are_never_used(self, world: World, total: Any) -> None:
        """A server can lie in X-Total; caps and the report come from the scan."""
        self._users(world)
        calls: list[str] = []

        def lying_count(path: str, params: Any = None) -> Any:
            calls.append(path)
            return total

        world.src.count = lying_count  # type: ignore[method-assign]
        world.cfg.global_config.preflight_author_scan_limit = 4
        alice = self._user(1, "alice")
        world.src.set(world.sp, "issues", [{"iid": i, "author": alice} for i in range(1, 7)])
        world.src.set(world.sp, "merge_requests", [{"iid": 1, "author": alice}])
        capped = next(m for m in messages(run(world), "warning") if "scan capped" in m)
        # Issues get half (2), merge requests need 1, the spare one goes to issues.
        assert "issues: 3 read, more not read; merge requests: 1 read (all)" in capped
        assert not any(c.endswith(("/issues", "/merge_requests")) for c in calls)

    def test_exactly_the_limit_is_not_capped(self, world: World) -> None:
        self._users(world)
        world.cfg.global_config.preflight_author_scan_limit = 4
        alice = self._user(1, "alice")
        world.src.set(world.sp, "issues", [{"iid": i, "author": alice} for i in (1, 2)])
        world.src.set(world.sp, "merge_requests", [{"iid": i, "author": alice} for i in (1, 2)])
        assert not any("scan capped" in m for m in messages(run(world), "warning"))

    def test_limit_setting_is_validated(self, world: World) -> None:
        from pydantic import ValidationError

        from gitbit.config import MigrationGlobal

        g = MigrationGlobal()
        assert (g.preflight_author_scan_limit, g.preflight_notes_per_item_limit) == (20000, 1000)
        assert g.preflight_notes_limit == 100000
        for field in (
            "preflight_author_scan_limit",
            "preflight_notes_per_item_limit",
            "preflight_notes_limit",
        ):
            with pytest.raises(ValidationError):
                MigrationGlobal(**{field: 0})


class TestContributorScanSafety:
    """Security review of the contributor scan."""

    @pytest.mark.parametrize("iid", ["../../users", "1/../2", -1, 0, None, "１", True, 1.5])
    def test_unusable_iid_is_never_put_into_a_path(self, world: World, iid: Any) -> None:
        paths: list[str] = []
        original = world.src.paginate

        def paginate(path: str, params: Any = None) -> Any:
            paths.append(path)
            return original(path, params)

        world.src.paginate = paginate  # type: ignore[method-assign]
        world.src.set(world.sp, "issues", [{"iid": iid, "author": {"id": 2, "username": "bob"}}])
        world.src.set(world.sp, "merge_requests", [])
        findings = run(world)
        assert not any("/notes" in p for p in paths), paths
        warning = next(m for m in messages(findings, "warning") if "unverifiable" in m)
        assert "1 issue or merge request" in warning

    def test_numeric_string_iid_is_used_as_an_int(self, world: World) -> None:
        paths: list[str] = []
        original = world.src.paginate

        def paginate(path: str, params: Any = None) -> Any:
            paths.append(path)
            return original(path, params)

        world.src.paginate = paginate  # type: ignore[method-assign]
        world.src.set(world.sp, "issues", [{"iid": "12"}])
        run(world)
        assert f"/projects/{world.sp['id']}/issues/12/notes" in paths

    def _counting(self, world: World) -> dict:
        consumed = {"notes": 0}
        original = world.src.paginate

        def paginate(path: str, params: Any = None) -> Any:
            for item in original(path, params):
                if path.endswith("/notes"):
                    consumed["notes"] += 1
                yield item

        world.src.paginate = paginate  # type: ignore[method-assign]
        return consumed

    def test_huge_discussion_does_not_starve_merge_requests(self, world: World) -> None:
        """One issue with 10,000 comments: the comments stop at the per-item limit
        and the merge requests (and their authors) are still scanned."""
        world.cfg.global_config.preflight_notes_per_item_limit = 500
        consumed = self._counting(world)
        world.src.set(world.sp, "issues", [{"iid": 1}])
        world.src.set(world.sp, "issues/1/notes", [{"author": {"id": 9, "username": "x"}}] * 10_000)
        world.src.set(
            world.sp, "merge_requests", [{"iid": 1, "author": {"id": 8, "username": "mrauthor"}}]
        )
        findings = run(world)
        assert consumed["notes"] <= 501  # the comment that hit the limit may be read
        warning = next(m for m in messages(findings, "warning") if "contributor(s)" in m)
        assert "mrauthor" in warning and "x (" in warning
        capped = next(m for m in messages(findings, "warning") if "scan capped" in m)
        assert "comments cut at 500 on 1 item(s) (preflight_notes_per_item_limit)" in capped
        assert "more not read" not in capped  # the item budget was not hit

    def test_overall_comment_budget(self, world: World) -> None:
        world.cfg.global_config.preflight_notes_limit = 3
        consumed = self._counting(world)
        note = {"author": {"id": 9, "username": "x"}}
        world.src.set(world.sp, "issues", [{"iid": i} for i in (1, 2, 3)])
        for i in (1, 2, 3):
            world.src.set(world.sp, f"issues/{i}/notes", [note, note])
        world.src.set(world.sp, "merge_requests", [{"iid": 1}])
        capped = next(m for m in messages(run(world), "warning") if "scan capped" in m)
        assert consumed["notes"] <= 4  # 3 read + the one that showed more were left
        # Issue 2 stopped at the budget; issue 3 and the merge request were not read.
        assert "comments of 3 item(s) not (fully) read: preflight_notes_limit = 3" in capped
        assert "comments cut at" not in capped


class _Counting:
    """Counts every API call a FakeGitLab gets (thread-safe), by method and path."""

    def __init__(self, fake: Any) -> None:
        import threading
        from collections import Counter

        self.calls: Counter[str] = Counter()
        lock = threading.Lock()
        for name in ("get", "get_or_none", "paginate", "count", "project", "namespace"):
            original = getattr(fake, name)

            def counted(*args: Any, _original: Any = original, _name: str = name, **kw: Any) -> Any:
                with lock:
                    self.calls[f"{_name} {args[0] if args else ''}"] += 1
                return _original(*args, **kw)

            setattr(fake, name, counted)


def _many_projects(world: World, count: int = 12) -> None:
    """Projects with different findings: issues with comments and links,
    merge requests, members who do or do not map, existing destinations."""
    from gitbit.config import MigrationProject

    world.cfg.projects.clear()
    world.src.users_list = [
        {"id": 1, "username": "alice", "public_email": "alice@x"},
        {"id": 2, "username": "bob", "public_email": ""},
    ]
    world.dst.users_list = [{"email": "alice@x"}]
    for n in range(count):
        path = f"g/p{n:02d}"
        world.cfg.projects.append(MigrationProject(source_path=path))
        project = world.src.add_project(path, statistics={"storage_size": 1000 * n})
        issues = [
            {"iid": i, "author": {"id": 1 + (i + n) % 3, "username": f"u{(i + n) % 3}"}}
            for i in range(1, n % 4 + 2)
        ]
        world.src.set(project, "issues", issues)
        world.src.set(project, "merge_requests", [{"iid": 1, "author": {"id": 2}}] * (n % 2))
        world.src.set(project, "members/all", [{"id": 1 + n % 2, "username": "m"}])
        world.src.set(project, "hooks", [{}] * (n % 3))
        for issue in issues:
            world.src.set(project, f"issues/{issue['iid']}/notes", [{"author": {"id": 3}}])
            world.src.set(project, f"issues/{issue['iid']}/links", [{}] * (n % 2))
        if n % 5 == 0:
            world.dst.add_project(path, empty_repo=True)


def _as_tuples(findings: list) -> list[tuple[str, str, str]]:
    return [(f.level, f.scope, f.message) for f in findings]


class TestParallel:
    """Projects are checked concurrently (MigrationGlobal.parallel or
    --parallel); the findings are exactly the serial ones, in project order."""

    def test_same_findings_and_requests_as_serial(self, world: World) -> None:
        _many_projects(world)
        counters = (_Counting(world.src), _Counting(world.dst))
        serial = run_preflight(world.ctx, world.cfg.projects, parallel=1)
        serial_calls = [dict(c.calls) for c in counters]
        for c in counters:
            c.calls.clear()
        for workers in (2, 5, 8):
            assert _as_tuples(run_preflight(world.ctx, world.cfg.projects, parallel=workers)) == (
                _as_tuples(serial)
            )
            assert [dict(c.calls) for c in counters] == serial_calls  # not one more request
            for c in counters:
                c.calls.clear()
        scopes = [f.scope for f in serial if f.scope != "instance"]
        assert scopes == sorted(scopes)  # project order as configured
        assert len(set(scopes)) == 12

    def test_projects_really_run_at_once(self, world: World) -> None:
        """Four projects wait for each other: only a parallel run gets through."""
        import threading

        _many_projects(world, 4)
        barrier = threading.Barrier(4, timeout=10)
        original = world.src.project

        def project(path_or_id: Any, **kw: Any) -> Any:
            if isinstance(path_or_id, str):
                barrier.wait()
            return original(path_or_id, **kw)

        world.src.project = project  # type: ignore[method-assign]
        findings = run_preflight(world.ctx, world.cfg.projects, parallel=4)
        assert {f.scope for f in findings} >= {"g__p00", "g__p01", "g__p02", "g__p03"}

    def test_workers_default_to_the_parallel_setting(self, world: World, mocker: Any) -> None:
        from gitbit import preflight

        _many_projects(world, 6)
        pool = mocker.spy(preflight, "ThreadPoolExecutor")
        world.cfg.global_config.parallel = 3
        run_preflight(world.ctx, world.cfg.projects)
        assert pool.call_args.kwargs["max_workers"] == 3
        run_preflight(world.ctx, world.cfg.projects, parallel=8)
        assert pool.call_args.kwargs["max_workers"] == 6  # never more than projects

    def test_progress_line_per_project(
        self, world: World, caplog: pytest.LogCaptureFixture
    ) -> None:
        import logging
        import re

        _many_projects(world, 5)
        caplog.set_level(logging.INFO, logger="gitbit.preflight")
        run_preflight(world.ctx, world.cfg.projects, parallel=3)
        lines = [r.getMessage() for r in caplog.records if r.name == "gitbit.preflight"]
        progress = [line for line in lines if re.fullmatch(r"\[\d/5\] g/p\d\d checked", line)]
        assert [line.split("]")[0] for line in progress] == [f"[{n}/5" for n in range(1, 6)]
        assert sorted(line.split()[1] for line in progress) == [f"g/p{n:02d}" for n in range(5)]

    def test_first_error_in_project_order_is_raised_and_no_thread_is_left(
        self, world: World
    ) -> None:
        import threading

        from gitbit.exceptions import GitLabAPIError

        _many_projects(world, 8)
        started: list[str] = []
        original = world.src.paginate

        def paginate(path: str, params: Any = None) -> Any:
            if path.endswith("/members/all"):
                pid = int(path.split("/")[2])
                name = world.src.projects[pid]["path_with_namespace"]
                started.append(name)
                if name in ("g/p01", "g/p02"):
                    raise GitLabAPIError(f"GET {path} returned HTTP 500 ({name})")
            return original(path, params)

        world.src.paginate = paginate  # type: ignore[method-assign]
        with pytest.raises(GitLabAPIError, match=r"\(g/p01\)"):
            run_preflight(world.ctx, world.cfg.projects, parallel=2)
        assert len(started) < 8  # no project starts after an error
        assert not [t for t in threading.enumerate() if t.name.startswith("preflight")]

    @pytest.mark.parametrize("signum", ["SIGINT", "SIGTERM"])
    def test_interruption_stops_promptly_and_leaves_no_thread(
        self, world: World, signum: str
    ) -> None:
        """Ctrl-C / SIGTERM (cancel.request) during a parallel preflight: the
        running projects stop at their next check, none starts, and no
        worker thread is left."""
        import signal
        import threading

        from gitbit import cancel
        from gitbit.exceptions import OperationCancelled

        _many_projects(world, 12)
        notes: list[str] = []
        original = world.src.paginate

        def paginate(path: str, params: Any = None) -> Any:
            if path.endswith("/notes"):
                notes.append(path)
                cancel.request(getattr(signal, signum))
            return original(path, params)

        world.src.paginate = paginate  # type: ignore[method-assign]
        with pytest.raises(OperationCancelled, match=f"interrupted \\({signum}\\)"):
            run_preflight(world.ctx, world.cfg.projects, parallel=4)
        assert len(notes) <= 4  # each running project stopped at its next item
        assert not [t for t in threading.enumerate() if t.name.startswith("preflight")]

    def test_interruption_between_projects(self, world: World, mocker: Any) -> None:
        """A request that comes while projects finish (no check fails) still
        stops the run: the projects not started are never checked."""
        import signal

        from gitbit import cancel, preflight
        from gitbit.exceptions import OperationCancelled

        _many_projects(world, 6)
        original = preflight._project_checks
        checked: list[str] = []

        def checks(ctx: Any, project: Any, *a: Any) -> Any:
            checked.append(project.source_path)
            result = original(ctx, project, *a)
            cancel.request(signal.SIGTERM)
            return result

        mocker.patch.object(preflight, "_project_checks", side_effect=checks)
        with pytest.raises(OperationCancelled, match="before every project was checked"):
            run_preflight(world.ctx, world.cfg.projects, parallel=1)
        assert checked == ["g/p00"]


def _slow_counts(world: World, seconds: float, skip: tuple[str, ...] = ()) -> list[str]:
    """Make every count() of the source (the NOT_EXPORTED checks) take `seconds`,
    except for the projects in `skip`; return the list of counted paths."""
    import time

    counted: list[str] = []
    original = world.src.count

    def count(path: str, params: Any = None) -> Any:
        pid = int(path.split("/")[2])
        if world.src.projects[pid]["path_with_namespace"] not in skip:
            counted.append(path)
            time.sleep(seconds)
        return original(path, params)

    world.src.count = count  # type: ignore[method-assign]
    return counted


class TestStopsPromptly:
    """Between the steps of a project's checks (and between the NOT_EXPORTED
    counts and member pages) preflight checks for Ctrl-C / SIGTERM and for
    an error in an earlier project, so it stops within about one request."""

    def test_interrupt_during_slow_counts(self, world: World) -> None:
        import signal
        import threading
        import time

        from gitbit import cancel
        from gitbit.exceptions import OperationCancelled

        _many_projects(world, 8)
        counted = _slow_counts(world, 0.2)  # 9 counts: 1.8 s per project
        timer = threading.Timer(0.3, cancel.request, args=(signal.SIGINT,))
        start = time.monotonic()
        timer.start()
        with pytest.raises(OperationCancelled, match=r"interrupted \(SIGINT\)"):
            run_preflight(world.ctx, world.cfg.projects, parallel=4)
        elapsed = time.monotonic() - start
        timer.join()
        assert elapsed < 1.0, elapsed  # within a few request durations, not 1.8 s+
        assert len(counted) <= 4 * 3  # each running project stopped after its current count

    def test_interrupt_during_member_pages(self, world: World) -> None:
        import signal

        from gitbit import cancel
        from gitbit.exceptions import OperationCancelled

        _many_projects(world, 1)
        project = world.src.projects[max(world.src.projects)]
        world.src.set(project, "members/all", [{"id": n, "username": f"m{n}"} for n in range(50)])
        original = world.src.paginate
        seen: list[int] = []

        def paginate(path: str, params: Any = None) -> Any:
            for item in original(path, params):
                if path.endswith("/members/all"):
                    seen.append(item["id"])
                    if len(seen) == 3:
                        cancel.request(signal.SIGINT)
                yield item

        world.src.paginate = paginate  # type: ignore[method-assign]
        with pytest.raises(OperationCancelled, match="members"):
            run_preflight(world.ctx, world.cfg.projects, parallel=1)
        assert len(seen) <= 4

    @pytest.mark.parametrize("server", ["src", "dst"])
    def test_an_interrupted_resolve_is_no_error_finding(self, world: World, server: str) -> None:
        """WP-SEC3: an API retry wait now ends at Ctrl-C / SIGTERM with
        OperationCancelled. While resolving the last (here: only) project it
        was turned into an "error" finding and preflight returned as if the
        project had been checked."""
        import signal

        from gitbit import cancel
        from gitbit.exceptions import OperationCancelled

        world.dst.add_project("g/app", empty_repo=True)
        client = getattr(world, server)

        def interrupted(*a: Any, **k: Any) -> Any:
            cancel.request(signal.SIGTERM)
            raise OperationCancelled("interrupted (SIGTERM) before retrying GET /projects/g%2Fapp")

        client.project = interrupted  # type: ignore[method-assign]
        with pytest.raises(OperationCancelled, match=r"interrupted \(SIGTERM\)"):
            run(world)

    def test_a_later_projects_error_stops_the_others_at_once(self, world: World) -> None:
        import threading
        import time

        from gitbit.exceptions import GitLabAPIError

        _many_projects(world, 4)
        counted = _slow_counts(world, 0.2, skip=("g/p00",))
        original = world.src.paginate
        ready = threading.Event()

        def paginate(path: str, params: Any = None) -> Any:
            if path.endswith("/members/all"):
                pid = int(path.split("/")[2])
                if world.src.projects[pid]["path_with_namespace"] == "g/p00":
                    ready.wait(5)  # the others are counting
                    raise GitLabAPIError(f"GET {path} returned HTTP 500 (g/p00)")
            return original(path, params)

        def first_count(path: str, params: Any = None, _count: Any = world.src.count) -> Any:
            ready.set()
            return _count(path, params)

        world.src.paginate = paginate  # type: ignore[method-assign]
        world.src.count = first_count  # type: ignore[method-assign]
        start = time.monotonic()
        with pytest.raises(GitLabAPIError, match=r"\(g/p00\)"):
            run_preflight(world.ctx, world.cfg.projects, parallel=4)
        assert time.monotonic() - start < 1.0
        assert len(counted) <= 3 * 3  # not the 27 counts of three full projects

    def test_an_earlier_project_still_finishes_and_its_error_wins(self, world: World) -> None:
        """Like the serial run: a project before the failed one in the list
        runs to its end, and its own error is the one raised."""
        import threading

        from gitbit.exceptions import GitLabAPIError

        _many_projects(world, 2)
        counted = _slow_counts(world, 0.05, skip=("g/p01",))
        original = world.src.paginate
        failed = threading.Event()

        def paginate(path: str, params: Any = None) -> Any:
            if path.endswith("/members/all"):
                pid = int(path.split("/")[2])
                name = world.src.projects[pid]["path_with_namespace"]
                if name == "g/p01":
                    failed.set()
                    raise GitLabAPIError(f"GET {path} returned HTTP 500 ({name})")
                assert failed.wait(5)
                raise GitLabAPIError(f"GET {path} returned HTTP 500 ({name})")
            return original(path, params)

        world.src.paginate = paginate  # type: ignore[method-assign]
        with pytest.raises(GitLabAPIError, match=r"\(g/p00\)"):
            run_preflight(world.ctx, world.cfg.projects, parallel=2)
        assert len(counted) == 9  # g/p00 made every count
