"""CLI tests for the GitLab migration commands (preflight, migrate, verify)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from gitbit.cli import main
from gitbit.exceptions import GitLabAPIError, OperationCancelled
from gitbit.lock import run_lock
from gitbit.state import state_path
from tests.test_migrate import World


@pytest.fixture()
def world(tmp_path: Path, mocker: Any, monkeypatch: pytest.MonkeyPatch) -> World:
    w = World(tmp_path, mocker, monkeypatch)
    mocker.patch("gitbit.preflight.git_ops.ensure_git_version")
    mocker.patch("gitbit.preflight.shutil.disk_usage", return_value=mocker.Mock(free=10**12))
    mocker.patch("gitbit.cli.build_context", return_value=w.ctx)
    return w


@pytest.fixture()
def config(world: World, tmp_path: Path) -> str:
    path = tmp_path / "migrate.json"
    path.write_text(world.cfg.model_dump_json(by_alias=True))
    return str(path)


def invoke(*args: str, input: str | None = None) -> Any:
    return CliRunner().invoke(main, list(args), input=input)


def _state(world: World) -> Path:
    """migrate's state file: '<work_dir>/.gitbit-state.json'."""
    return state_path(world.cfg.global_config.work_dir)


class TestPreflightCommand:
    def test_passes(self, config: str) -> None:
        result = invoke("preflight", "-c", config)
        assert result.exit_code == 0, result.output
        assert "Pre-flight passed." in result.output
        assert "0 error(s)" in result.output

    def test_blocking_error(self, world: World, config: str) -> None:
        world.dst.user["is_admin"] = False
        result = invoke("preflight", "-c", config)
        assert result.exit_code == 1
        assert "[error]" in result.output and "nothing was changed" in result.output

    def test_missing_config(self, tmp_path: Path) -> None:
        result = invoke("preflight", "-c", str(tmp_path / "nope.json"))
        assert result.exit_code == 1 and "Config file not found" in result.output

    def test_unknown_only(self, config: str) -> None:
        assert invoke("preflight", "-c", config, "--only", "g/missing").exit_code == 1

    @pytest.mark.parametrize("planted", [False, True], ids=["no-journal", "planted-journal"])
    @pytest.mark.parametrize("mode", [0o777, 0o775, 0o757])
    def test_an_unsafe_work_dir_is_refused_like_migrate(
        self, world: World, config: str, mode: int, planted: bool
    ) -> None:
        """WP-SEC3: preflight trusted journals in a work_dir others can write
        (and migrate refuses): a planted journal with 20000 uploads made it
        print "may still be importing gitbit's earlier upload" and pass."""
        import stat

        work = Path(world.cfg.global_config.work_dir)
        (work / "journal").mkdir(parents=True)
        dest = world.dst.add_project("g/app")
        world.dst.set(dest, "issues", [{}])  # foreign data
        if planted:
            (work / "journal" / "g__app.json").write_text(
                json.dumps(
                    {
                        "version": 1,
                        "name": "g__app",
                        "source_path": "g/app",
                        "target_path": "g/app",
                        "source_url": world.cfg.gitlab.source.url,
                        "dest_url": world.cfg.gitlab.dest.url,
                        "status": "failed",
                        "uploads": list(range(1, 20001)),
                    }
                )
            )
        work.chmod(mode)
        result = invoke("preflight", "-c", config)
        assert result.exit_code == 1, result.output
        assert (
            f"Error: Refusing to use {work}: it is group/world-writable (mode {mode:o})"
            in result.output
        )
        assert "Pre-flight passed" not in result.output
        assert "may still be importing" not in result.output
        assert stat.S_IMODE(work.stat().st_mode) == mode  # refused, never chmod-ed
        # migrate refuses it with the same message.
        migrate = invoke("migrate", "-c", config, "--yes")
        assert migrate.exit_code == 1
        assert f"Error: Refusing to use {work}: it is group/world-writable" in migrate.output

    def test_a_missing_work_dir_is_not_created(
        self, world: World, config: str, mocker: Any, tmp_path: Path
    ) -> None:
        """preflight is read-only; without a work_dir there is no journal to trust.
        The free-space check reads the nearest existing folder instead."""
        work = Path(world.cfg.global_config.work_dir)
        usage = mocker.patch(
            "gitbit.preflight.shutil.disk_usage", return_value=mocker.Mock(free=10**12)
        )
        result = invoke("preflight", "-c", config)
        assert result.exit_code == 0, result.output
        assert "Pre-flight passed." in result.output
        assert "work_dir free space 1000.00 GB" in result.output
        assert not work.exists()
        usage.assert_called_once_with(str(tmp_path))

    def test_a_work_dir_created_after_the_check_is_not_trusted(
        self, world: World, config: str
    ) -> None:
        """WP-SEC3 review: work_dir was missing at the check, and another local
        user (e.g. in a sticky /tmp) created it with a matching journal before
        the project checks read it. No work_dir at the check: no journal is read."""
        work = Path(world.cfg.global_config.work_dir)
        dest = world.dst.add_project("g/app")
        world.dst.set(dest, "issues", [{}])  # foreign data
        original_users = world.src.users

        def plant_then_list() -> Any:  # runs after the check, before the project checks
            (work / "journal").mkdir(parents=True, mode=0o700)
            (work / "journal" / "g__app.json").write_text(
                json.dumps(
                    {
                        "version": 1,
                        "name": "g__app",
                        "source_path": "g/app",
                        "target_path": "g/app",
                        "source_url": world.cfg.gitlab.source.url,
                        "dest_url": world.cfg.gitlab.dest.url,
                        "status": "failed",
                        "imported": {str(dest["id"]): dest["created_at"]},
                        "uploads": [dest["id"]],
                    }
                )
            )
            return original_users()

        world.src.users = plant_then_list  # type: ignore[method-assign]
        result = invoke("preflight", "-c", config)
        assert (work / "journal" / "g__app.json").exists()  # planted in time
        assert result.exit_code == 1, result.output
        text = " ".join(result.output.split())
        assert "g/app already contains data that gitbit did not import" in text
        assert "holds gitbit's own unfinished import" not in text
        assert "may still be importing" not in text

    def test_an_open_work_dir_in_gitbits_home_is_tightened(
        self, world: World, tmp_path: Path
    ) -> None:
        """Like migrate: ~/.gitbit/migration (the default) is gitbit's own."""
        import stat

        work = Path.home() / ".gitbit" / "migration"
        work.mkdir(parents=True)
        work.chmod(0o775)
        world.cfg.global_config.work_dir = str(work)
        path = tmp_path / "home-work.json"
        path.write_text(world.cfg.model_dump_json(by_alias=True))
        result = invoke("preflight", "-c", str(path))
        assert result.exit_code == 0, result.output
        assert stat.S_IMODE(work.stat().st_mode) == 0o700

    def test_a_file_at_the_work_dir_path_is_refused(self, world: World, config: str) -> None:
        work = Path(world.cfg.global_config.work_dir)
        work.write_text("not a folder")
        result = invoke("preflight", "-c", config)
        assert result.exit_code == 1, result.output
        assert f"Error: Refusing to use {work}: it is not a directory" in result.output
        assert work.read_text() == "not a folder"

    def test_a_safe_work_dir_passes(self, world: World, config: str) -> None:
        work = Path(world.cfg.global_config.work_dir)
        work.mkdir(mode=0o700)
        result = invoke("preflight", "-c", config)
        assert result.exit_code == 0, result.output
        assert "Pre-flight passed." in result.output

    def test_another_migrations_journal_fails_preflight(self, world: World, config: str) -> None:
        """WP-SEC3: a journal from another migration whose 'imported' matched the
        destination made preflight report gitbit's own unfinished import and
        pass; migrate then refused the project."""
        work = Path(world.cfg.global_config.work_dir)
        (work / "journal").mkdir(parents=True, mode=0o700)
        work.chmod(0o700)
        dest = world.dst.add_project("g/app")
        world.dst.set(dest, "issues", [{}])
        journal = work / "journal" / "g__app.json"
        journal.write_text(
            json.dumps(
                {
                    "version": 1,
                    "name": "g__app",
                    "source_path": "g/app",
                    "target_path": "g/app",
                    "source_url": "https://other-old.example.com",
                    "dest_url": world.cfg.gitlab.dest.url,
                    "status": "failed",
                    "imported": {str(dest["id"]): dest["created_at"]},
                }
            )
        )
        result = invoke("preflight", "-c", config)
        assert result.exit_code == 1, result.output
        text = " ".join(result.output.split())
        assert f"[error] the journal {journal} belongs to another migration" in text
        assert "source_url 'https://other-old.example.com'" in text
        assert "holds gitbit's own unfinished import" not in text
        assert "Pre-flight passed" not in text
        # migrate's own preflight stops before anything is changed.
        before = journal.read_text()
        migrate = invoke("migrate", "-c", config, "--yes")
        assert migrate.exit_code == 1, migrate.output
        assert "Pre-flight found blocking errors; nothing was changed." in migrate.output
        assert "belongs to another migration" in migrate.output
        assert world.src.calls == [] and world.dst.calls == []  # no export, import, delete
        assert journal.read_text() == before

    def test_api_failure(self, world: World, config: str) -> None:
        def broken() -> Any:
            raise GitLabAPIError("HTTP 502")

        world.src.current_user = broken  # type: ignore[method-assign]
        result = invoke("preflight", "-c", config)
        assert result.exit_code == 1 and "could not complete" in result.output

    @pytest.mark.parametrize("args, workers", [((), None), (("--parallel", "6"), 6)])
    def test_parallel_option(
        self, config: str, mocker: Any, args: tuple[str, ...], workers: Any
    ) -> None:
        run = mocker.patch("gitbit.cli.run_preflight", return_value=[])
        result = invoke("preflight", "-c", config, *args)
        assert result.exit_code == 0, result.output
        assert run.call_args.kwargs["parallel"] == workers  # None: the config's parallel

    @pytest.mark.parametrize("value", ["0", "9", "-1", "x"])
    def test_parallel_is_bounded_like_migrate(self, config: str, value: str) -> None:
        result = invoke("preflight", "-c", config, "--parallel", value)
        assert result.exit_code == 2
        assert "--parallel" in result.output

    def test_parallel_in_help(self) -> None:
        result = invoke("preflight", "--help")
        assert "--parallel N" in result.output
        assert "Number of projects to check concurrently (1-8)" in result.output

    def test_migrate_parallel_help_names_preflight(self) -> None:
        result = invoke("migrate", "--help")
        text = " ".join(result.output.split())
        assert (
            "Number of projects to migrate concurrently (1-8), and to check in the pre-flight "
            "that runs first. Overrides the config value parallel." in text
        )

    def test_migrate_runs_preflight_with_its_parallel(
        self, world: World, config: str, mocker: Any
    ) -> None:
        run = mocker.patch("gitbit.cli.run_preflight", return_value=[])
        mocker.patch("gitbit.cli.run_parallel", return_value=[])
        invoke("migrate", "-c", config, "--yes", "--parallel", "5")
        assert run.call_args.kwargs["parallel"] == 5


class TestMigrateCommand:
    def test_success_with_yes_records_state(self, world: World, config: str) -> None:
        result = invoke("migrate", "-c", config, "--yes", "--only", "g/app")
        assert result.exit_code == 0, result.output
        state = json.loads(_state(world).read_text())
        assert state["repos"]["g__app"]["last_sync_status"] == "success"
        assert state["repos"]["g__app"]["last_command"] == "migrate"

    def test_migrate_always_reads_its_journals(self, world: World, config: str) -> None:
        """migrate creates and checks work_dir itself, so it reads the journals even
        if a read-only command on the same context found no work_dir (and turned
        journal reads off)."""
        assert invoke("preflight", "-c", config).exit_code == 0
        assert world.ctx.read_journals is False  # no work_dir at preflight's check
        result = invoke("migrate", "-c", config, "--yes", "--only", "g/app")
        assert result.exit_code == 0, result.output
        assert world.ctx.read_journals is True

    def test_results_are_kept_in_the_work_dir(self, world: World, config: str) -> None:
        """Audit F4: migrate's results live next to its run lock, in work_dir, never in
        a file other configs or sync-all share (~/.gitbit/state.json until 0.5.0)."""
        result = invoke("migrate", "-c", config, "--yes", "--only", "g/app")
        assert result.exit_code == 0, result.output
        assert _state(world) == Path(world.cfg.global_config.work_dir, ".gitbit-state.json")
        assert set(json.loads(_state(world).read_text())["repos"]) == {"g__app"}
        assert not list((Path.home() / ".gitbit").glob("state.*"))

    def test_a_crash_keeps_the_results_of_the_projects_already_finished(
        self, world: World, tmp_path: Path, mocker: Any
    ) -> None:
        """Audit M3: each project's result is saved as soon as it finishes."""
        from gitbit.sync import RepoResult

        class Crash(BaseException):
            """SIGKILL / OOM / power loss: nothing after it runs."""

        data = json.loads(world.cfg.model_dump_json(by_alias=True))
        data["projects"] = [{"source_path": f"g/p{i}"} for i in range(4)]
        path = tmp_path / "three.json"
        path.write_text(json.dumps(data))

        def migrate(project: Any, mirrors_dir: str, **kwargs: Any) -> RepoResult:
            if project.name == "g__p2":
                raise Crash()
            return RepoResult(project.name, project.name == "g__p0", "done")

        mocker.patch("gitbit.cli._preflight_or_exit")
        mocker.patch("gitbit.cli.migrate_project", side_effect=migrate)
        with pytest.raises(Crash):
            invoke("migrate", "-c", str(path), "--yes", "--parallel", "1")
        repos = json.loads(_state(world).read_text())["repos"]
        assert {n: e["last_sync_status"] for n, e in repos.items()} == {
            "g__p0": "success",
            "g__p1": "failed",
        }

    def test_confirmation_required(self, world: World, config: str) -> None:
        result = invoke("migrate", "-c", config, input="n\n")
        assert result.exit_code == 1
        assert world.src.calls == []

    def test_confirmation_accepted(self, world: World, config: str) -> None:
        result = invoke("migrate", "-c", config, input="y\n")
        assert result.exit_code == 0, result.output

    def test_dry_run(self, world: World, config: str) -> None:
        result = invoke("migrate", "-c", config, "--dry-run")
        assert result.exit_code == 0, result.output
        assert world.src.calls == [] and world.dst.calls == []
        assert not _state(world).exists()

    def test_interrupted_dry_run_does_not_claim_saved_results(
        self, world: World, config: str, mocker: Any
    ) -> None:
        """Review of c778ed3: an interrupted --dry-run saves nothing."""
        import signal

        from gitbit import cancel
        from gitbit.sync import RepoResult

        def interrupted(*args: Any, **kwargs: Any) -> Any:
            cancel.request(signal.SIGINT)
            return [RepoResult("g__app", False, "interrupted", interrupted=True)]

        mocker.patch("gitbit.cli.run_parallel", side_effect=interrupted)
        result = invoke("migrate", "-c", config, "--dry-run")
        assert result.exit_code == 130
        assert "Interrupted (SIGINT)." in result.output
        assert "Finished results were saved" not in result.output
        assert not _state(world).exists()

    def test_preflight_errors_block(self, world: World, config: str, mocker: Any) -> None:
        world.dst.settings["import_sources"] = []
        rp = mocker.patch("gitbit.cli.run_parallel")
        result = invoke("migrate", "-c", config, "--yes")
        assert result.exit_code == 1
        rp.assert_not_called()

    def test_failure_exits_one(self, world: World, config: str) -> None:
        world.dst.import_statuses = [{"import_status": "failed", "import_error": "boom"}]
        result = invoke("migrate", "-c", config, "--yes")
        assert result.exit_code == 1
        state = json.loads(_state(world).read_text())
        assert state["repos"]["g__app"]["last_sync_status"] == "failed"

    def test_retry_failed_with_nothing_to_retry(self, config: str) -> None:
        result = invoke("migrate", "-c", config, "--retry-failed")
        assert result.exit_code == 0 and "Nothing to retry" in result.output

    def test_bad_selection(self, config: str) -> None:
        assert invoke("migrate", "-c", config, "--only", "nope").exit_code == 1

    def test_concurrent_run_refused(self, world: World, config: str) -> None:
        with run_lock(world.cfg.global_config.work_dir):
            result = invoke("migrate", "-c", config, "--yes")
        assert result.exit_code == 1 and "Another gitbit run" in result.output


class TestVerifyCommand:
    def _migrated(self, world: World) -> None:
        assert world.run().success

    def test_ok(self, world: World, config: str, tmp_path: Path) -> None:
        self._migrated(world)
        report = tmp_path / "v.json"
        result = invoke("verify", "-c", config, "--report", str(report))
        assert result.exit_code == 0, result.output
        assert "[OK  ] g/app -> g/app" in result.output
        assert json.loads(report.read_text())["ok"] is True

    def _precreated_and_migrated(self, world: World) -> Path:
        """A destination the user created (and named) first: after the
        migration its journal says dest_precreated, and the names differ."""
        world.dst.add_project("g/app", name="Chosen", empty_repo=True)
        self._migrated(world)
        return Path(world.cfg.global_config.work_dir)

    def test_an_unsafe_work_dir_is_refused(self, world: World, config: str, tmp_path: Path) -> None:
        """WP-SEC3 review: with a 0777 work_dir (and the report elsewhere) a
        planted journal with dest_precreated turned a name mismatch into [OK]."""
        import stat

        work = self._precreated_and_migrated(world)
        report = tmp_path / "v.json"
        ok = invoke("verify", "-c", config, "--report", str(report))
        assert ok.exit_code == 0 and "[OK  ]" in ok.output  # its own journal: a warning
        work.chmod(0o777)
        result = invoke("verify", "-c", config, "--report", str(tmp_path / "v2.json"))
        assert result.exit_code == 1, result.output
        assert f"Error: Refusing to use {work}: it is group/world-writable" in result.output
        assert "[OK  ]" not in result.output and not (tmp_path / "v2.json").exists()
        assert stat.S_IMODE(work.stat().st_mode) == 0o777

    def test_a_missing_work_dir_is_not_created_by_the_check(
        self, world: World, config: str, tmp_path: Path
    ) -> None:
        work = Path(world.cfg.global_config.work_dir)
        report = tmp_path / "v.json"
        result = invoke("verify", "-c", config, "--report", str(report))
        assert result.exit_code == 1  # nothing was migrated: destination not found
        assert "destination project not found" in result.output
        assert report.exists() and not work.exists()

    def test_a_work_dir_created_after_the_check_is_not_trusted(
        self, world: World, config: str, tmp_path: Path
    ) -> None:
        """No work_dir at the check: a journal that appears later (another
        local user in a sticky parent) is never read."""
        import shutil

        work = self._precreated_and_migrated(world)
        journal = (work / "journal" / "g__app.json").read_text()
        assert json.loads(journal)["dest_precreated"] is True
        shutil.rmtree(work)
        original_project = world.dst.project

        def plant_then_read(*a: Any, **k: Any) -> Any:  # runs after the check
            if not work.exists():
                (work / "journal").mkdir(parents=True, mode=0o700)
                (work / "journal" / "g__app.json").write_text(journal)
            return original_project(*a, **k)

        world.dst.project = plant_then_read  # type: ignore[method-assign]
        report = tmp_path / "v.json"
        result = invoke("verify", "-c", config, "--report", str(report))
        assert (work / "journal" / "g__app.json").exists()  # planted in time
        assert result.exit_code == 1, result.output
        assert "[FAIL] g/app -> g/app" in result.output
        checks = json.loads(report.read_text())["projects"][0]["checks"]
        name = next(c for c in checks if c["name"] == "name")
        assert name["ok"] is False and name["severity"] == "error"

    def test_default_report_path(self, world: World, config: str) -> None:
        self._migrated(world)
        result = invoke("verify", "-c", config)
        assert result.exit_code == 0
        reports = list((Path(world.cfg.global_config.work_dir) / "reports").glob("verify-*.json"))
        assert len(reports) == 1

    def test_symlinked_report_refused(self, world: World, config: str, tmp_path: Path) -> None:
        self._migrated(world)
        victim = tmp_path / "victim.txt"
        victim.write_text("original")
        report = tmp_path / "v.json"
        report.symlink_to(victim)
        result = invoke("verify", "-c", config, "--report", str(report))
        assert result.exit_code == 1
        assert "symbolic link" in result.output
        assert victim.read_text() == "original"

    def test_symlinked_default_reports_dir_refused(
        self, world: World, config: str, tmp_path: Path
    ) -> None:
        self._migrated(world)
        outside = tmp_path / "outside"
        outside.mkdir()
        reports = Path(world.cfg.global_config.work_dir) / "reports"
        if reports.exists():
            for f in reports.iterdir():
                f.unlink()
            reports.rmdir()
        reports.symlink_to(outside, target_is_directory=True)
        result = invoke("verify", "-c", config)
        assert result.exit_code == 1
        assert "symbolic link" in result.output
        assert list(outside.iterdir()) == []

    def test_mismatch(self, world: World, config: str) -> None:
        self._migrated(world)
        world.dst_refs["refs/heads/main"] = "0" * 40
        result = invoke("verify", "-c", config)
        assert result.exit_code == 1 and "[FAIL]" in result.output

    def test_destination_missing(self, world: World, config: str) -> None:
        result = invoke("verify", "-c", config)
        assert result.exit_code == 1 and "destination project not found" in result.output

    def test_error_during_verification(self, world: World, config: str) -> None:
        self._migrated(world)

        def broken(*a: Any, **k: Any) -> Any:
            raise GitLabAPIError("HTTP 500")

        world.dst.count = broken  # type: ignore[method-assign]
        result = invoke("verify", "-c", config)
        assert result.exit_code == 1 and "HTTP 500" in result.output

    def test_unknown_only(self, config: str) -> None:
        assert invoke("verify", "-c", config, "--only", "x/y").exit_code == 1


class TestRetryAfterLateFailure:
    """Lab: after a failure after the import, the advertised
    'gitbit migrate --retry-failed' was refused (the destination had data)."""

    def test_retry_failed_resumes_without_force_overwrite(self, world: World, config: str) -> None:
        from gitbit.sync import RepoResult

        world.sync.side_effect = lambda repo, *a, **k: RepoResult(repo.name, False, "rejected")
        first = invoke("migrate", "-c", config, "--yes")
        assert first.exit_code == 1
        assert (
            f"Re-run the failed or interrupted projects with: gitbit migrate -c {config} "
            "--retry-failed" in first.output
        )
        world.sync.side_effect = lambda repo, *a, **k: RepoResult(repo.name, True, "ok")
        second = invoke("migrate", "-c", config, "--yes", "--retry-failed")
        assert second.exit_code == 0, second.output
        assert "holds gitbit's own unfinished import" in second.output  # preflight: info
        assert world.dst.calls == ["import"]
        state = json.loads(_state(world).read_text())
        assert state["repos"]["g__app"]["last_sync_status"] == "success"

    def test_preflight_refuses_a_finished_migration(self, world: World, config: str) -> None:
        assert invoke("migrate", "-c", config, "--yes").exit_code == 0
        result = invoke("preflight", "-c", config)
        assert result.exit_code == 1 and "was already migrated by gitbit" in result.output

    def test_messages_name_the_config_file_given(self, world: World, config: str) -> None:
        from gitbit.sync import RepoResult

        world.sync.side_effect = lambda repo, *a, **k: RepoResult(repo.name, False, "rejected")
        result = invoke("migrate", "-c", config, "--yes")
        assert f"gitbit migrate -c {config} --retry-failed - it" in result.output


class TestInterruptedMigration:
    def test_sigint_during_export_saves_state_and_exits_130(
        self, world: World, config: str
    ) -> None:
        import signal

        from gitbit import cancel

        def export_status(project_id: int) -> str:
            cancel.request(signal.SIGINT)
            return "started"

        world.src.export_status = export_status  # type: ignore[method-assign]
        result = invoke("migrate", "-c", config, "--yes")
        assert result.exit_code == 130, result.output
        assert "Interrupted (SIGINT)" in result.output
        assert f"gitbit migrate -c {config} --retry-failed" in result.output
        state = json.loads(_state(world).read_text())
        assert state["repos"]["g__app"]["last_sync_status"] == "interrupted"
        assert world.dst.calls == []

    def test_sigint_while_waiting_for_an_earlier_export_exits_130(
        self, world: World, config: str
    ) -> None:
        import signal

        from gitbit import cancel

        world.src.earlier_export = ["started"]
        original = world.src.export_status

        def export_status(project_id: int) -> str:
            if "schedule-refused" in world.src.calls:
                cancel.request(signal.SIGINT)
            return original(project_id)

        world.src.export_status = export_status  # type: ignore[method-assign]
        result = invoke("migrate", "-c", config, "--yes")
        assert result.exit_code == 130, result.output
        assert "while waiting for an earlier export of g/app to end" in result.output
        assert f"gitbit migrate -c {config} --retry-failed" in result.output
        state = json.loads(_state(world).read_text())
        assert state["repos"]["g__app"]["last_sync_status"] == "interrupted"
        assert world.src.calls == ["schedule-refused"] and world.dst.calls == []


class TestEveryGitCommandIsInterruptible:
    """Review: preflight and verify run git too; a hangup must not leave it running."""

    def test_verify_stops_writes_the_report_and_exits_129(
        self, world: World, config: str, mocker: Any, tmp_path: Path
    ) -> None:
        import signal

        from gitbit import cancel

        assert world.run().success

        def hangup(*a: Any, **k: Any) -> dict:
            cancel.request(signal.SIGHUP)
            raise OperationCancelled("interrupted (SIGHUP)")

        mocker.patch("gitbit.migrate._ls", side_effect=hangup)
        report = tmp_path / "v.json"
        result = invoke("verify", "-c", config, "--report", str(report))
        assert result.exit_code == 129, result.output
        assert "Interrupted (SIGHUP)" in result.output
        assert "Re-run with: gitbit verify -c" in result.output
        assert json.loads(report.read_text())["ok"] is False

    def test_verify_starts_no_project_after_an_interruption(
        self, world: World, config: str, mocker: Any, tmp_path: Path
    ) -> None:
        import signal

        from gitbit import cancel

        verify = mocker.patch("gitbit.cli.verify_project")
        verify.side_effect = lambda ctx, project: cancel.request(signal.SIGQUIT) or (
            __import__("gitbit.verify", fromlist=["VerifyReport"]).VerifyReport(
                project.name, project.source_path, project.target_path
            )
        )
        world.cfg.projects.append(type(world.project)(source_path="g/other"))
        path = tmp_path / "migrate2.json"
        path.write_text(world.cfg.model_dump_json(by_alias=True))
        result = invoke("verify", "-c", str(path))
        assert result.exit_code == 131 and verify.call_count == 1

    def test_preflight_interrupted_exits_with_the_signal_code(
        self, world: World, config: str, mocker: Any
    ) -> None:
        import signal

        from gitbit import cancel

        def interrupted(*a: Any, **k: Any) -> Any:
            cancel.request(signal.SIGTERM)
            raise OperationCancelled("interrupted (SIGTERM)")

        mocker.patch("gitbit.cli.run_preflight", side_effect=interrupted)
        result = invoke("preflight", "-c", config)
        assert result.exit_code == 143 and "Re-run with: gitbit preflight -c" in result.output

    def test_preflight_interrupted_in_an_api_wait_prints_no_error_finding(
        self, world: World, config: str
    ) -> None:
        """WP-SEC3: an interrupted API retry wait while resolving the only
        project was printed as an "[error]" finding and "Pre-flight found
        blocking errors"; it is an interruption, nothing else."""
        import signal

        from gitbit import cancel

        def interrupted(*a: Any, **k: Any) -> Any:
            cancel.request(signal.SIGTERM)
            raise OperationCancelled("interrupted (SIGTERM) before retrying GET /projects/g%2Fapp")

        world.src.project = interrupted  # type: ignore[method-assign]
        result = invoke("preflight", "-c", config)
        assert result.exit_code == 143, result.output
        assert "[error]" not in result.output
        assert "blocking errors" not in result.output
        assert "Interrupted (SIGTERM)" in result.output

    def test_signal_at_the_migrate_prompt_starts_nothing(
        self, world: World, config: str, mocker: Any
    ) -> None:
        import signal

        from gitbit import cancel

        def confirm(*a: Any, **k: Any) -> bool:
            cancel.request(signal.SIGHUP)  # the terminal closed while the prompt waited
            return True

        mocker.patch("gitbit.cli.click.confirm", side_effect=confirm)
        run = mocker.patch("gitbit.cli.run_parallel")
        result = invoke("migrate", "-c", config)
        assert result.exit_code == 129 and not run.called


class TestInterruptedVerifyReport:
    @pytest.mark.parametrize("signum, code", [(15, 143), (1, 129)])
    def test_interrupt_before_any_project_writes_a_failed_report(
        self, world: World, config: str, mocker: Any, tmp_path: Path, signum: int, code: int
    ) -> None:
        """Confirmation review: an interrupted verify wrote "ok": true."""
        import signal

        from gitbit import cancel

        real_install = cancel.install_handlers

        def install_then_interrupt() -> Any:
            restore = real_install()
            cancel.request(signal.Signals(signum))
            return restore

        mocker.patch("gitbit.cli.cancel.install_handlers", side_effect=install_then_interrupt)
        verify = mocker.patch("gitbit.cli.verify_project")
        report = tmp_path / "v.json"
        result = invoke("verify", "-c", config, "--report", str(report))
        assert result.exit_code == code, result.output
        assert not verify.called
        data = json.loads(report.read_text())
        assert data["ok"] is False and data["interrupted"] is True
        assert data["unverified"] == ["g/app"] and data["projects"] == []

    def test_interrupt_while_counting_issue_links_is_never_ok(
        self, world: World, config: str, tmp_path: Path
    ) -> None:
        """Review M1: Ctrl-C during the per-issue link count of verify."""
        import signal

        from gitbit import cancel

        assert world.run().success
        world.src.set(world.sp, "issues", [{"iid": i} for i in range(1, 50)])
        original = world.src.get_or_none
        links: list[str] = []

        def get_or_none(path: str, params: Any = None) -> Any:
            if path.endswith("/links"):
                links.append(path)
                cancel.request(signal.SIGINT)
            return original(path, params)

        world.src.get_or_none = get_or_none  # type: ignore[method-assign]
        report = tmp_path / "v.json"
        result = invoke("verify", "-c", config, "--report", str(report))
        assert result.exit_code == 130, result.output
        assert len(links) == 1  # stopped at the next issue
        data = json.loads(report.read_text())
        assert data["ok"] is False and data["interrupted"] is True

    @pytest.mark.parametrize("where", ["raised", "swallowed"])
    def test_the_project_verify_stopped_in_is_unverified(
        self, world: World, config: str, tmp_path: Path, mocker: Any, where: str
    ) -> None:
        """Review L-a: the project an interruption stopped was listed as checked
        and FAILED (check "verify: interrupted") instead of unverified."""
        import signal

        from gitbit import cancel

        assert world.run().success

        def interrupted(ctx: Any, project: Any) -> Any:
            cancel.request(signal.SIGINT)
            if where == "raised":
                raise OperationCancelled("interrupted (SIGINT): git ls-remote")
            # A check that turned the interruption into a failure must not count either.
            from gitbit.verify import Check, VerifyReport

            report = VerifyReport(project.name, project.source_path, project.target_path)
            report.checks.append(Check("fsck g__app", False, "interrupted (SIGINT)"))
            return report

        mocker.patch("gitbit.cli.verify_project", side_effect=interrupted)
        report = tmp_path / "v.json"
        result = invoke("verify", "-c", config, "--report", str(report))
        assert result.exit_code == 130, result.output
        assert "[FAIL]" not in result.output
        data = json.loads(report.read_text())
        assert data["ok"] is False and data["interrupted"] is True
        assert data["projects"] == [] and data["unverified"] == ["g/app"]

    def test_complete_report_says_not_interrupted(
        self, world: World, config: str, tmp_path: Path
    ) -> None:
        assert world.run().success
        report = tmp_path / "v.json"
        assert invoke("verify", "-c", config, "--report", str(report)).exit_code == 0
        data = json.loads(report.read_text())
        assert data["ok"] is True and data["interrupted"] is False and data["unverified"] == []
