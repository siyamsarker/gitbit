"""Tests for gitbit.preflight."""

from __future__ import annotations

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
            f"1 export archive(s) in {exports} use 2.3 GB; delete those you no longer need to "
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
