"""CLI integration tests using click.testing.CliRunner."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from gitbit import __version__
from gitbit.cli import main
from gitbit.sync import RepoResult

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_config_file(tmp_path: Path, repos: list[dict] | None = None) -> str:
    cfg = {
        "global": {"parallel": 2, "timeout": 60, "mirrors_dir": str(tmp_path / "mirrors")},
        "repos": repos
        or [
            {
                "name": "RepoA",
                "source": "git@github.com:org/RepoA.git",
                "dest": "git@backup.example.com:mirrors/RepoA.git",
                "lfs": False,
            }
        ],
    }
    p = tmp_path / "repos.json"
    p.write_text(json.dumps(cfg))
    return str(p)


def _ok(name: str = "RepoA") -> RepoResult:
    return RepoResult(name=name, success=True, message="ok")


def _fail(name: str = "RepoA") -> RepoResult:
    return RepoResult(name=name, success=False, message="clone failed")


class _Crash(BaseException):
    """Stands for SIGKILL, an OOM kill or a power loss: no code runs after it."""


# ---------------------------------------------------------------------------
# Main group
# ---------------------------------------------------------------------------


class TestMainGroup:
    def test_version_flag(self):
        runner = CliRunner()
        result = runner.invoke(main, ["--version"])
        assert result.exit_code == 0
        assert __version__ in result.output

    def test_help_flag(self):
        runner = CliRunner()
        result = runner.invoke(main, ["--help"])
        assert result.exit_code == 0
        assert "gitbit" in result.output

    def test_uncaught_exception_traceback_is_redacted(self, tmp_path, capsys):
        """S10(a): an unexpected exception's traceback never prints a token or escape codes."""
        import sys

        from gitbit import cli
        from gitbit.redact import register_secret
        from tests.test_redact import PAYLOAD, assert_clean

        token = "glpat-uncaught-SECRET-1"
        register_secret(token)
        config = _make_config_file(tmp_path)
        with patch("gitbit.cli.load_config", side_effect=RuntimeError(f"boom {token} {PAYLOAD}")):
            result = CliRunner().invoke(main, ["validate", "-c", config])
        assert isinstance(result.exception, RuntimeError)
        assert sys.excepthook is cli._redacting_excepthook
        sys.excepthook(*result.exc_info)  # what Python does with an uncaught exception
        err = capsys.readouterr().err
        assert "Traceback (most recent call last)" in err and "RuntimeError: boom ***" in err
        assert token not in err
        assert_clean(err)

    def test_thread_exception_traceback_is_redacted(self, capsys):
        import threading

        from gitbit import cli
        from gitbit.redact import register_secret
        from tests.test_redact import PAYLOAD, assert_clean

        token = "glpat-thread-SECRET-2"
        register_secret(token)
        CliRunner().invoke(main, ["logs"])
        assert threading.excepthook is cli._redacting_thread_excepthook

        def worker() -> None:
            raise ValueError(f"oops https://user:{token}@h/x {PAYLOAD}")

        thread = threading.Thread(target=worker, name="w1")
        thread.start()
        thread.join(10)
        err = capsys.readouterr().err
        assert "Exception in thread w1" in err and "ValueError: oops https://***@h/x" in err
        assert token not in err
        assert_clean(err)
        cli._redacting_thread_excepthook(  # SystemExit in a thread is silent, as by default
            threading.ExceptHookArgs((SystemExit, SystemExit(0), None, thread))
        )
        assert capsys.readouterr().err == ""

    def test_excepthooks_mask_split_tokens(self, capsys):
        import threading

        from gitbit import cli
        from gitbit.redact import register_secret
        from tests.test_redact import SPLIT_TOKEN, SPLITS, assert_no_token

        register_secret(SPLIT_TOKEN)
        try:
            raise RuntimeError(" ".join(SPLITS))
        except RuntimeError as e:
            cli._redacting_excepthook(type(e), e, e.__traceback__)
            cli._redacting_thread_excepthook(
                threading.ExceptHookArgs((type(e), e, e.__traceback__, None))
            )
        err = capsys.readouterr().err
        assert "Exception in thread" in err
        assert_no_token(err)

    def test_unraisable_exception_is_redacted(self, capsys):
        """Exceptions in __del__ / finalizers go to sys.unraisablehook, cleaned too."""
        import gc
        import sys

        from gitbit import cli
        from gitbit.redact import register_secret
        from tests.test_redact import SPLIT_TOKEN, SPLITS, assert_no_token

        register_secret(SPLIT_TOKEN)
        CliRunner().invoke(main, ["logs"])
        assert sys.unraisablehook is cli._redacting_unraisablehook

        class Leaky:
            def __del__(self) -> None:
                raise RuntimeError(f"finalizer {' '.join(SPLITS)}")

        obj = Leaky()
        del obj
        gc.collect()
        err = capsys.readouterr().err
        # err_msg wording differs by version ("ignored in"; 3.14: "ignored while calling")
        assert "Exception ignored" in err and "Leaky.__del__" in err
        assert "RuntimeError: finalizer" in err
        assert_no_token(err)
        # The hook also shows repr(args.object) (e.g. a weakref callback's owner).

        class Shown:
            def __repr__(self) -> str:
                return f"<Leaky {SPLITS[0]}>"

        args = SimpleNamespace(
            exc_type=RuntimeError,
            exc_value=RuntimeError("x"),
            exc_traceback=None,
            err_msg=None,
            object=Shown(),
        )
        cli._redacting_unraisablehook(args)  # type: ignore[arg-type]
        err = capsys.readouterr().err
        assert err.startswith("Exception ignored in: <Leaky ***>\n")
        assert_no_token(err)

    def test_hooks_never_fall_back_to_the_default_display(self, capsys, monkeypatch):
        """If cleaning or writing fails, only a fixed, secret-free line is printed."""
        import threading

        from gitbit import cli

        token = "glpat-hook-failure-SECRET"

        def broken(text: str) -> str:
            raise ValueError(f"clean failed on {text}")

        monkeypatch.setattr(cli, "clean", broken)
        error = RuntimeError(token)
        cli._redacting_excepthook(RuntimeError, error, None)
        cli._redacting_thread_excepthook(
            threading.ExceptHookArgs((RuntimeError, error, None, None))
        )
        cli._redacting_unraisablehook(
            SimpleNamespace(  # type: ignore[arg-type]
                exc_type=RuntimeError,
                exc_value=error,
                exc_traceback=None,
                err_msg="msg",
                object=object(),
            )
        )
        err = capsys.readouterr().err
        assert err == "gitbit: internal error (details suppressed)\n" * 3

    def test_hooks_survive_a_missing_or_broken_stderr(self, monkeypatch):
        import sys

        from gitbit import cli

        monkeypatch.setattr(sys, "stderr", None)  # e.g. pythonw
        cli._redacting_excepthook(RuntimeError, RuntimeError("x"), None)

        class Broken:
            encoding = "utf-8"

            def write(self, text: str) -> None:
                raise OSError("stderr closed")

        monkeypatch.setattr(sys, "stderr", Broken())
        cli._redacting_excepthook(RuntimeError, RuntimeError("x"), None)  # does not raise

    def test_hooks_write_to_an_ascii_only_stream(self, monkeypatch):
        import io
        import sys

        from gitbit import cli
        from gitbit.redact import register_secret

        register_secret("glpat-ascii-SECRET-9")
        raw = io.BytesIO()
        stream = io.TextIOWrapper(raw, encoding="ascii")
        monkeypatch.setattr(sys, "stderr", stream)
        error = RuntimeError("café ✓ glpat-ascii-SECRET-9")
        cli._redacting_excepthook(RuntimeError, error, None)
        stream.flush()
        out = raw.getvalue().decode("ascii")
        assert "RuntimeError: caf\\xe9 \\u2713 ***" in out
        assert "internal error" not in out and "glpat-ascii-SECRET-9" not in out

    def test_real_interpreter_uses_the_redacting_hook(self, tmp_path):
        """An uncaught exception in a real process goes through sys.excepthook."""
        import os
        import subprocess
        import sys

        root = Path(__file__).resolve().parents[1]
        script = (
            "from gitbit import cli\n"
            "from gitbit.redact import register_secret\n"
            "cli._install_excepthooks()\n"
            "register_secret('glpat-process-SECRET-3')\n"
            "class Leaky:\n"
            "    def __del__(self):\n"
            "        raise ValueError('finalizer glpat-process-SECRET-3')\n"
            "x = Leaky()\n"
            "del x\n"
            "raise RuntimeError('leak glpat-process-SECRET-3 \\x1b]0;title\\x07 end')\n"
        )
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONPATH=str(root))
        result = subprocess.run(
            [sys.executable, "-c", script], cwd=tmp_path, env=env, capture_output=True, text=True
        )
        assert result.returncode == 1
        assert "ValueError: finalizer ***" in result.stderr  # via sys.unraisablehook
        assert "RuntimeError: leak ***  end" in result.stderr
        assert "glpat-process-SECRET-3" not in result.stderr and "\x1b" not in result.stderr

    def test_no_args_shows_usage(self):
        runner = CliRunner()
        result = runner.invoke(main, [])
        # Click exits 0 or 2 depending on version; either way usage must appear
        assert "Usage" in result.output


# ---------------------------------------------------------------------------
# sync-all
# ---------------------------------------------------------------------------


class TestSyncAll:
    def test_success_exits_zero(self, tmp_path):
        config = _make_config_file(tmp_path)
        runner = CliRunner()
        with (
            patch("gitbit.cli.run_parallel", return_value=[_ok()]) as mock_rp,
            patch("gitbit.cli.print_summary"),
        ):
            result = runner.invoke(main, ["sync-all", "-c", config])
        assert result.exit_code == 0
        mock_rp.assert_called_once()
        _, kwargs = mock_rp.call_args
        assert kwargs["dry_run"] is False

    def test_all_failures_exits_one(self, tmp_path):
        config = _make_config_file(tmp_path)
        runner = CliRunner()
        with (
            patch("gitbit.cli.run_parallel", return_value=[_fail()]),
            patch("gitbit.cli.print_summary"),
        ):
            result = runner.invoke(main, ["sync-all", "-c", config])
        assert result.exit_code == 1

    def test_partial_failure_exits_one(self, tmp_path):
        config = _make_config_file(tmp_path)
        runner = CliRunner()
        with (
            patch("gitbit.cli.run_parallel", return_value=[_ok("R1"), _fail("R2")]),
            patch("gitbit.cli.print_summary"),
        ):
            result = runner.invoke(main, ["sync-all", "-c", config])
        assert result.exit_code == 1

    def test_invalid_config_exits_one(self, tmp_path):
        runner = CliRunner()
        result = runner.invoke(main, ["sync-all", "-c", str(tmp_path / "missing.json")])
        assert result.exit_code == 1
        assert "Error" in result.output

    def test_dry_run_flag_propagated(self, tmp_path):
        config = _make_config_file(tmp_path)
        runner = CliRunner()
        with (
            patch("gitbit.cli.run_parallel", return_value=[_ok()]) as mock_rp,
            patch("gitbit.cli.print_summary"),
        ):
            runner.invoke(main, ["sync-all", "-c", config, "--dry-run"])
        _, kwargs = mock_rp.call_args
        assert kwargs["dry_run"] is True

    @pytest.mark.parametrize("command", ["sync-all", "import-all", "export-all"])
    def test_dry_run_leaves_the_state_file_alone(self, tmp_path, command):
        """Audit M1: a dry run transferred nothing, so it must not record 'success'
        (nor 'failed') over the last real result."""
        state = tmp_path / "mirrors" / ".gitbit-state.json"
        state.parent.mkdir(mode=0o700)
        before = {"repos": {"RepoA": {"last_sync_status": "failed", "last_error": "real"}}}
        state.write_text(json.dumps(before))
        config = _make_config_file(tmp_path)
        with patch("gitbit.cli.run_parallel", return_value=[_ok()]):
            result = CliRunner().invoke(main, [command, "-c", config, "--dry-run"])
        assert result.exit_code == 0
        assert json.loads(state.read_text()) == before

    @pytest.mark.parametrize("command", ["sync-all", "import-all", "export-all"])
    def test_a_crash_keeps_the_results_of_the_repos_already_finished(self, tmp_path, command):
        """Audit M3: results were saved only after the whole batch, so a SIGKILL, OOM
        kill or reboot lost every finished repository's outcome. Each one is now saved
        as soon as it finishes."""
        operation = {"sync-all": "sync_repo", "import-all": "import_repo"}.get(
            command, "export_repo"
        )
        repos = [
            {"name": f"R{i}", "source": f"git@h:o/r{i}.git", "dest": f"git@b:o/r{i}.git"}
            for i in range(4)
        ]
        config = _make_config_file(tmp_path, repos)

        def op(repo, mirrors_dir, **kwargs):
            if repo.name == "R2":
                raise _Crash()  # nothing after this point runs
            return RepoResult(repo.name, repo.name == "R0", "done")

        with patch(f"gitbit.cli.{operation}", side_effect=op), pytest.raises(_Crash):
            CliRunner().invoke(main, [command, "-c", config, "--parallel", "1"])
        repos_saved = json.loads((tmp_path / "mirrors" / ".gitbit-state.json").read_text())["repos"]
        assert {name: e["last_sync_status"] for name, e in repos_saved.items()} == {
            "R0": "success",
            "R1": "failed",
        }
        assert repos_saved["R1"]["last_command"] == command

    def test_results_of_earlier_runs_are_kept(self, tmp_path):
        """A run rewrites the whole file: entries of repos it did not run stay."""
        state = tmp_path / "mirrors" / ".gitbit-state.json"
        state.parent.mkdir(mode=0o700)
        state.write_text(json.dumps({"repos": {"Other": {"last_sync_status": "failed"}}}))
        config = _make_config_file(tmp_path)
        with patch("gitbit.cli.run_parallel", return_value=[_ok()]):
            result = CliRunner().invoke(main, ["sync-all", "-c", config])
        assert result.exit_code == 0
        repos = json.loads(state.read_text())["repos"]
        assert repos["Other"] == {"last_sync_status": "failed"}
        assert repos["RepoA"]["last_sync_status"] == "success"

    def test_parallel_override(self, tmp_path):
        config = _make_config_file(tmp_path)
        runner = CliRunner()
        with (
            patch("gitbit.cli.run_parallel", return_value=[_ok()]) as mock_rp,
            patch("gitbit.cli.print_summary"),
        ):
            runner.invoke(main, ["sync-all", "-c", config, "--parallel", "8"])
        _, kwargs = mock_rp.call_args
        assert kwargs["workers"] == 8

    def test_timeout_override(self, tmp_path):
        config = _make_config_file(tmp_path)
        runner = CliRunner()
        with (
            patch("gitbit.cli.run_parallel", return_value=[_ok()]) as mock_rp,
            patch("gitbit.cli.print_summary"),
        ):
            runner.invoke(main, ["sync-all", "-c", config, "--timeout", "999"])
        _, kwargs = mock_rp.call_args
        assert kwargs["timeout"] == 999

    def test_config_defaults_used_when_no_overrides(self, tmp_path):
        config = _make_config_file(tmp_path)
        runner = CliRunner()
        with (
            patch("gitbit.cli.run_parallel", return_value=[_ok()]) as mock_rp,
            patch("gitbit.cli.print_summary"),
        ):
            runner.invoke(main, ["sync-all", "-c", config])
        _, kwargs = mock_rp.call_args
        assert kwargs["workers"] == 2  # from config global.parallel
        assert kwargs["timeout"] == 60  # from config global.timeout

    def test_missing_config_flag_shows_error(self):
        runner = CliRunner()
        result = runner.invoke(main, ["sync-all"])
        assert result.exit_code != 0
        assert "config" in result.output.lower() or "missing" in result.output.lower()


# ---------------------------------------------------------------------------
# import-all
# ---------------------------------------------------------------------------


class TestResultsPerDataDirectory:
    """Audit F4: one ~/.gitbit/state.json, keyed by the bare repository name, was shared
    by every config. Configs A and B both have 'app': sync-all -c A failed, sync-all -c B
    succeeded, and then sync-all -c A --retry-failed said "No failed repos recorded"."""

    @staticmethod
    def _config(tmp_path: Path, label: str) -> str:
        folder = tmp_path / label
        folder.mkdir()
        app = {"name": "app", "source": f"git@h:{label}/app.git", "dest": f"git@b:{label}/a.git"}
        return _make_config_file(folder, [app])

    def test_the_same_name_in_two_configs_keeps_its_own_result(self, tmp_path):
        a, b = self._config(tmp_path, "a"), self._config(tmp_path, "b")
        with patch("gitbit.cli.run_parallel", return_value=[_fail("app")]):
            assert CliRunner().invoke(main, ["sync-all", "-c", a]).exit_code == 1
        with patch("gitbit.cli.run_parallel", return_value=[_ok("app")]):
            assert CliRunner().invoke(main, ["sync-all", "-c", b]).exit_code == 0
        assert "failed" in CliRunner().invoke(main, ["status", "-c", a]).output
        assert "success" in CliRunner().invoke(main, ["status", "-c", b]).output
        with patch("gitbit.cli.run_parallel", return_value=[_ok("app")]) as run:
            result = CliRunner().invoke(main, ["sync-all", "-c", a, "--retry-failed"])
        assert result.exit_code == 0, result.output
        assert "No failed repos recorded" not in result.output
        assert [repo.name for repo in run.call_args[0][1]] == ["app"]  # A's failure retried
        for label, status in (("a", "success"), ("b", "success")):
            saved = json.loads((tmp_path / label / "mirrors" / ".gitbit-state.json").read_text())
            assert saved["repos"]["app"]["last_sync_status"] == status
        assert not list((Path.home() / ".gitbit").glob("state.*"))  # no shared file


class TestImportAll:
    def test_success_exits_zero(self, tmp_path):
        config = _make_config_file(tmp_path)
        runner = CliRunner()
        with (
            patch("gitbit.cli.run_parallel", return_value=[_ok()]),
            patch("gitbit.cli.print_summary"),
        ):
            result = runner.invoke(main, ["import-all", "-c", config])
        assert result.exit_code == 0

    def test_failure_exits_one(self, tmp_path):
        config = _make_config_file(tmp_path)
        runner = CliRunner()
        with (
            patch("gitbit.cli.run_parallel", return_value=[_fail()]),
            patch("gitbit.cli.print_summary"),
        ):
            result = runner.invoke(main, ["import-all", "-c", config])
        assert result.exit_code == 1

    def test_dry_run_propagated(self, tmp_path):
        config = _make_config_file(tmp_path)
        runner = CliRunner()
        with (
            patch("gitbit.cli.run_parallel", return_value=[_ok()]) as mock_rp,
            patch("gitbit.cli.print_summary"),
        ):
            runner.invoke(main, ["import-all", "-c", config, "--dry-run"])
        _, kwargs = mock_rp.call_args
        assert kwargs["dry_run"] is True

    def test_invalid_config_exits_one(self, tmp_path):
        runner = CliRunner()
        result = runner.invoke(main, ["import-all", "-c", str(tmp_path / "nope.json")])
        assert result.exit_code == 1

    def test_import_repo_fn_is_passed_to_run_parallel(self, tmp_path):
        config = _make_config_file(tmp_path)
        runner = CliRunner()
        from gitbit import sync as sync_mod

        with (
            patch("gitbit.cli.run_parallel", return_value=[_ok()]) as mock_rp,
            patch("gitbit.cli.print_summary"),
        ):
            runner.invoke(main, ["import-all", "-c", config])
        positional_fn = mock_rp.call_args[0][0]
        assert positional_fn is sync_mod.import_repo


# ---------------------------------------------------------------------------
# export-all
# ---------------------------------------------------------------------------


class TestExportAll:
    def test_success_exits_zero(self, tmp_path):
        config = _make_config_file(tmp_path)
        runner = CliRunner()
        with (
            patch("gitbit.cli.run_parallel", return_value=[_ok()]),
            patch("gitbit.cli.print_summary"),
        ):
            result = runner.invoke(main, ["export-all", "-c", config])
        assert result.exit_code == 0

    def test_failure_exits_one(self, tmp_path):
        config = _make_config_file(tmp_path)
        runner = CliRunner()
        with (
            patch("gitbit.cli.run_parallel", return_value=[_fail()]),
            patch("gitbit.cli.print_summary"),
        ):
            result = runner.invoke(main, ["export-all", "-c", config])
        assert result.exit_code == 1

    def test_invalid_config_exits_one(self, tmp_path):
        runner = CliRunner()
        result = runner.invoke(main, ["export-all", "-c", str(tmp_path / "nope.json")])
        assert result.exit_code == 1

    def test_export_repo_fn_is_passed_to_run_parallel(self, tmp_path):
        config = _make_config_file(tmp_path)
        runner = CliRunner()
        from gitbit import sync as sync_mod

        with (
            patch("gitbit.cli.run_parallel", return_value=[_ok()]) as mock_rp,
            patch("gitbit.cli.print_summary"),
        ):
            runner.invoke(main, ["export-all", "-c", config])
        positional_fn = mock_rp.call_args[0][0]
        assert positional_fn is sync_mod.export_repo


# ---------------------------------------------------------------------------
# sync (ad-hoc)
# ---------------------------------------------------------------------------


class TestSyncSingle:
    def test_success_prints_message_and_exits_zero(self):
        runner = CliRunner()
        with patch("gitbit.cli.sync_repo", return_value=_ok()):
            result = runner.invoke(
                main,
                [
                    "sync",
                    "--source",
                    "git@github.com:org/proj.git",
                    "--dest",
                    "git@backup.example.com:mirrors/proj.git",
                ],
            )
        assert result.exit_code == 0
        assert "Success" in result.output

    def test_failure_prints_error_and_exits_one(self):
        runner = CliRunner()
        with patch("gitbit.cli.sync_repo", return_value=_fail()):
            result = runner.invoke(
                main,
                [
                    "sync",
                    "--source",
                    "git@github.com:org/proj.git",
                    "--dest",
                    "git@backup.example.com:mirrors/proj.git",
                ],
            )
        assert result.exit_code == 1

    def test_missing_source_exits_nonzero(self):
        runner = CliRunner()
        result = runner.invoke(
            main,
            ["sync", "--dest", "git@backup.example.com:mirrors/proj.git"],
        )
        assert result.exit_code != 0

    def test_missing_dest_exits_nonzero(self):
        runner = CliRunner()
        result = runner.invoke(
            main,
            ["sync", "--source", "git@github.com:org/proj.git"],
        )
        assert result.exit_code != 0

    def test_lfs_flag_propagated(self):
        runner = CliRunner()
        with patch("gitbit.cli.sync_repo", return_value=_ok()) as mock_sync:
            runner.invoke(
                main,
                [
                    "sync",
                    "--source",
                    "git@github.com:org/proj.git",
                    "--dest",
                    "git@backup.example.com:mirrors/proj.git",
                    "--lfs",
                ],
            )
        repo_arg = mock_sync.call_args[0][0]
        assert repo_arg.lfs is True

    @pytest.mark.parametrize("flag, expected", [([], False), (["--git-follow-redirects"], True)])
    def test_git_follow_redirects_flag_propagated(self, flag, expected):
        with patch("gitbit.cli.sync_repo", return_value=_ok()) as mock_sync:
            CliRunner().invoke(
                main,
                [
                    "sync",
                    "--source",
                    "https://old.example.com/g/p.git",
                    "--dest",
                    "https://new.example.com/g/p.git",
                    *flag,
                ],
            )
        assert mock_sync.call_args.kwargs["git_follow_redirects"] is expected

    def test_custom_name_propagated(self):
        runner = CliRunner()
        with patch("gitbit.cli.sync_repo", return_value=_ok()) as mock_sync:
            runner.invoke(
                main,
                [
                    "sync",
                    "--source",
                    "git@github.com:org/proj.git",
                    "--dest",
                    "git@backup.example.com:mirrors/proj.git",
                    "--name",
                    "my-repo",
                ],
            )
        repo_arg = mock_sync.call_args[0][0]
        assert repo_arg.name == "my-repo"

    def test_timeout_propagated(self):
        runner = CliRunner()
        with patch("gitbit.cli.sync_repo", return_value=_ok()) as mock_sync:
            runner.invoke(
                main,
                [
                    "sync",
                    "--source",
                    "git@github.com:org/proj.git",
                    "--dest",
                    "git@backup.example.com:mirrors/proj.git",
                    "--timeout",
                    "600",
                ],
            )
        _, kwargs = mock_sync.call_args
        assert kwargs["timeout"] == 600

    def test_name_help_shows_the_real_mirror_folder(self):
        """Audit: the help said '<name>.git'; the mirror is '<mirrors_dir>/<name>'."""
        result = CliRunner().invoke(main, ["sync", "--help"])
        assert result.exit_code == 0
        assert "<name>.git" not in result.output
        assert "<mirrors-dir>/<name>" in " ".join(result.output.split())

    def test_default_timeout_is_3600(self):
        """Audit: 300 s killed large but healthy clones; the default is now migrate's."""
        runner = CliRunner()
        with patch("gitbit.cli.sync_repo", return_value=_ok()) as mock_sync:
            runner.invoke(
                main,
                [
                    "sync",
                    "--source",
                    "git@github.com:org/proj.git",
                    "--dest",
                    "git@backup.example.com:mirrors/proj.git",
                ],
            )
        _, kwargs = mock_sync.call_args
        assert kwargs["timeout"] == 3600

    def test_dry_run_propagated(self):
        runner = CliRunner()
        with patch("gitbit.cli.sync_repo", return_value=_ok()) as mock_sync:
            runner.invoke(
                main,
                [
                    "sync",
                    "--source",
                    "git@github.com:org/proj.git",
                    "--dest",
                    "git@backup.example.com:mirrors/proj.git",
                    "--dry-run",
                ],
            )
        _, kwargs = mock_sync.call_args
        assert kwargs["dry_run"] is True


# ---------------------------------------------------------------------------
# validate
# ---------------------------------------------------------------------------


_URL_SECRET = "glpat-CLIsecretVALUE"


class TestRemoteUrlSafety:
    """S5 / S6: unsafe source/dest URLs are refused before any git command runs."""

    CREDENTIAL_URLS = [
        f"https://oauth2:{_URL_SECRET}@gitlab.example.com/g/p.git",
        f"https://{_URL_SECRET}@gitlab.example.com/g/p.git",
        f"https://{_URL_SECRET}:@gitlab.example.com/g/p.git",
    ]

    @staticmethod
    def _all_output(result) -> str:
        log = Path.home() / ".gitbit" / "logs" / "gitbit.log"
        return result.output + (log.read_text() if log.exists() else "")

    @pytest.mark.parametrize("url", CREDENTIAL_URLS)
    @pytest.mark.parametrize("command", ["sync-all", "import-all", "export-all", "validate"])
    def test_config_commands_reject_credentials(self, tmp_path, url: str, command: str):
        config = _make_config_file(
            tmp_path, [{"name": "RepoA", "source": url, "dest": "git@h:g/p.git"}]
        )
        with patch("gitbit.cli.run_parallel") as run:
            result = CliRunner().invoke(main, [command, "-c", config])
        assert result.exit_code == 1
        run.assert_not_called()
        assert "repos.0.source" in result.output
        assert "token_env" in result.output
        assert _URL_SECRET not in self._all_output(result)

    @pytest.mark.parametrize("url", CREDENTIAL_URLS)
    @pytest.mark.parametrize("option", ["--source", "--dest"])
    def test_sync_rejects_credentials(self, url: str, option: str):
        args = {"--source": "git@h:g/p.git", "--dest": "git@h:g/q.git", option: url}
        with patch("gitbit.cli.sync_repo") as sync:
            result = CliRunner().invoke(main, ["sync", *[x for kv in args.items() for x in kv]])
        assert result.exit_code == 1
        sync.assert_not_called()
        assert "token_env" in result.output
        assert _URL_SECRET not in self._all_output(result)

    @pytest.mark.parametrize(
        "url", ["--upload-pack=touch /tmp/pwned", "-oProxyCommand=x", "ext::sh -c id", "FD::3"]
    )
    @pytest.mark.parametrize("option", ["--source", "--dest"])
    def test_sync_rejects_option_like_and_command_transports(self, url: str, option: str):
        """S6(a): the value is refused before any git command could parse it."""
        other = "--dest" if option == "--source" else "--source"
        with patch("gitbit.cli.sync_repo") as sync:
            result = CliRunner().invoke(main, ["sync", f"{option}={url}", other, "git@h:g/p.git"])
        assert result.exit_code == 1
        sync.assert_not_called()
        assert option.lstrip("-") in result.output

    @pytest.mark.parametrize("url", ["-oProxyCommand=x", "ext::sh -c id"])
    def test_config_commands_reject_option_like_and_command_transports(self, tmp_path, url):
        config = _make_config_file(
            tmp_path, [{"name": "RepoA", "source": "git@h:g/p.git", "dest": url}]
        )
        with patch("gitbit.cli.run_parallel") as run:
            result = CliRunner().invoke(main, ["sync-all", "-c", config])
        assert result.exit_code == 1
        run.assert_not_called()
        assert "repos.0.dest" in result.output

    @pytest.mark.parametrize(
        "url",
        [
            f" https://oauth2:{_URL_SECRET}@h/g/p.git",
            f"ht\ttps://oauth2:{_URL_SECRET}@h/g/p.git",
            f"https::https://{_URL_SECRET}@h/g/p.git",
        ],
    )
    def test_sync_rejects_disguised_urls(self, url: str):
        """D1 / helper syntax: refused before git writes anything (the token never lands)."""
        with patch("gitbit.cli.sync_repo") as sync:
            result = CliRunner().invoke(main, ["sync", f"--source={url}", "--dest", "git@h:p"])
        assert result.exit_code == 1
        sync.assert_not_called()
        assert _URL_SECRET not in self._all_output(result)

    def test_cli_output_is_cleaned(self, tmp_path):
        """D3: user and external text echoed by the CLI carries no terminal control."""
        from tests.test_redact import PAYLOAD, assert_clean

        config = _make_config_file(tmp_path)
        result = CliRunner().invoke(main, ["sync-all", "-c", config, "--only", f"x{PAYLOAD}"])
        assert result.exit_code == 1
        assert "--only 'xlinkred' is not defined" in result.output
        assert_clean(result.output)
        with patch("gitbit.cli.sync_repo", return_value=RepoResult("adhoc", False, PAYLOAD)):
            result = CliRunner().invoke(main, ["sync", "--source", "/s", "--dest", "/d"])
        assert result.exit_code == 1
        assert_clean(result.output)

    @pytest.mark.parametrize("url", ["ssh://git@h.example.com/g/p.git", "git@h.example.com:g/p"])
    def test_sync_accepts_ssh_user_names(self, url: str):
        with patch("gitbit.cli.sync_repo", return_value=_ok()) as sync:
            result = CliRunner().invoke(main, ["sync", "--source", url, "--dest", url])
        assert result.exit_code == 0, result.output
        assert sync.call_args[0][0].source == url


class TestValidateCmd:
    def test_valid_config_exits_zero(self, tmp_path):
        config = _make_config_file(tmp_path)
        runner = CliRunner()
        with patch("gitbit.cli.validate_config", return_value=[]):
            result = runner.invoke(main, ["validate", "-c", config])
        assert result.exit_code == 0
        assert "All checks passed" in result.output

    def test_config_errors_exit_one(self, tmp_path):
        from gitbit.config import ValidationIssue

        config = _make_config_file(tmp_path)
        runner = CliRunner()
        issues = [
            ValidationIssue(
                field="auth.token_env", message="TOKEN not set", severity="error", repo="RepoA"
            )
        ]
        with patch("gitbit.cli.validate_config", return_value=issues):
            result = runner.invoke(main, ["validate", "-c", config])
        assert result.exit_code == 1
        assert "[error]" in result.output

    def test_warnings_only_exit_zero(self, tmp_path):
        from gitbit.config import ValidationIssue

        config = _make_config_file(tmp_path)
        runner = CliRunner()
        issues = [
            ValidationIssue(field="mirrors_dir", message="does not exist", severity="warning")
        ]
        with patch("gitbit.cli.validate_config", return_value=issues):
            result = runner.invoke(main, ["validate", "-c", config])
        assert result.exit_code == 0
        assert "[warn]" in result.output

    def test_missing_config_exits_one(self, tmp_path):
        runner = CliRunner()
        result = runner.invoke(main, ["validate", "-c", str(tmp_path / "nope.json")])
        assert result.exit_code == 1

    def test_output_shows_repo_count_and_mirrors_dir(self, tmp_path):
        config = _make_config_file(tmp_path)
        runner = CliRunner()
        with patch("gitbit.cli.validate_config", return_value=[]):
            result = runner.invoke(main, ["validate", "-c", config])
        assert "1 repo(s)" in result.output


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------


class TestStatusCmd:
    def test_shows_present_and_missing_repos(self, tmp_path):
        from gitbit.sync import RepoStatus

        config = _make_config_file(tmp_path)
        runner = CliRunner()
        statuses = [
            RepoStatus(
                name="RepoA",
                mirror_path="/m/RepoA.git",
                present=True,
                size_mb=12.5,
                last_modified=None,
            )
        ]
        with patch("gitbit.cli.get_repo_status", side_effect=statuses):
            result = runner.invoke(main, ["status", "-c", config])
        assert result.exit_code == 0
        assert "present" in result.output
        assert "RepoA" in result.output

    @pytest.mark.parametrize("size_mb, shown", [(12.5, "12.5 MB"), (2345.6, "2.34 GB")])
    def test_sizes_use_the_one_convention(self, tmp_path, size_mb, shown):
        """status shows sizes with fsutil.size_text, like every message."""
        from gitbit.sync import RepoStatus

        config = _make_config_file(tmp_path)
        status = RepoStatus(
            name="RepoA", mirror_path="/m/A", present=True, size_mb=size_mb, last_modified=None
        )
        with patch("gitbit.cli.get_repo_status", side_effect=[status]):
            result = CliRunner().invoke(main, ["status", "-c", config])
        assert result.exit_code == 0
        assert f" {shown} " in result.output

    def test_missing_mirror_shown_as_missing(self, tmp_path):
        from gitbit.sync import RepoStatus

        config = _make_config_file(tmp_path)
        runner = CliRunner()
        statuses = [RepoStatus(name="RepoA", mirror_path="/m/RepoA.git", present=False)]
        with patch("gitbit.cli.get_repo_status", side_effect=statuses):
            result = runner.invoke(main, ["status", "-c", config])
        assert result.exit_code == 0
        assert "missing" in result.output

    def test_missing_config_exits_one(self, tmp_path):
        runner = CliRunner()
        result = runner.invoke(main, ["status", "-c", str(tmp_path / "nope.json")])
        assert result.exit_code == 1

    def test_summary_line_shows_counts(self, tmp_path):
        from gitbit.sync import RepoStatus

        config = _make_config_file(tmp_path)
        runner = CliRunner()
        statuses = [
            RepoStatus(
                name="RepoA",
                mirror_path="/m/RepoA.git",
                present=True,
                size_mb=5.0,
                last_modified=None,
            )
        ]
        with patch("gitbit.cli.get_repo_status", side_effect=statuses):
            result = runner.invoke(main, ["status", "-c", config])
        assert "1 repo(s)" in result.output

    def test_empty_repos_shows_no_repositories_message(self, tmp_path):
        p = tmp_path / "empty.json"
        p.write_text(json.dumps({"global": {"mirrors_dir": str(tmp_path)}, "repos": []}))
        runner = CliRunner()
        result = runner.invoke(main, ["status", "-c", str(p)])
        assert result.exit_code == 0
        assert "No repositories defined" in result.output

    def test_last_modified_shown_when_present(self, tmp_path):
        import time

        from gitbit.sync import RepoStatus

        config = _make_config_file(tmp_path)
        runner = CliRunner()
        ts = time.time() - 90  # 90 seconds ago → "1m ago"
        statuses = [
            RepoStatus(
                name="RepoA",
                mirror_path="/m/RepoA.git",
                present=True,
                size_mb=1.0,
                last_modified=ts,
            )
        ]
        with patch("gitbit.cli.get_repo_status", side_effect=statuses):
            result = runner.invoke(main, ["status", "-c", config])
        assert "ago" in result.output


class TestFormatAge:
    def test_seconds(self):
        import time

        from gitbit.cli import _format_age

        assert "s ago" in _format_age(time.time() - 30)

    def test_minutes(self):
        import time

        from gitbit.cli import _format_age

        assert "m ago" in _format_age(time.time() - 120)

    def test_hours(self):
        import time

        from gitbit.cli import _format_age

        assert "h ago" in _format_age(time.time() - 7200)

    def test_days(self):
        import time

        from gitbit.cli import _format_age

        assert "d ago" in _format_age(time.time() - 172800)


class TestCommandFilter:
    def test_filter_injects_command_into_record(self) -> None:
        import logging

        from gitbit.cli import _CommandFilter

        f = _CommandFilter("sync-all")
        record = logging.LogRecord(
            name="gitbit.sync",
            level=logging.INFO,
            pathname="",
            lineno=0,
            msg="test",
            args=(),
            exc_info=None,
        )
        f.filter(record)
        assert record.command == "sync-all"  # type: ignore[attr-defined]

    def test_filter_is_on_file_handler_not_root_logger(self, tmp_path) -> None:
        """Filter must be on the file handler so propagated records from child
        loggers (e.g. worker threads) have %(command)s injected before formatting."""
        import logging
        from logging.handlers import RotatingFileHandler

        from gitbit.cli import _setup_logging

        _setup_logging(verbose=False, command="test-cmd")
        root = logging.getLogger()
        try:
            root_filter_types = [type(f).__name__ for f in root.filters]
            assert "_CommandFilter" not in root_filter_types, (
                "_CommandFilter must NOT be on the root logger; it must be on the "
                "file handler so propagated records from child loggers are covered."
            )
            file_hdlr = next((h for h in root.handlers if isinstance(h, RotatingFileHandler)), None)
            assert file_hdlr is not None
            handler_filter_types = [type(f).__name__ for f in file_hdlr.filters]
            assert "_CommandFilter" in handler_filter_types
        finally:
            root.handlers.clear()
            root.filters.clear()

    def test_child_logger_record_gets_command_via_handler_filter(self) -> None:
        """Records from child loggers (gitbit.sync, git_ops) propagating to root
        must have record.command set by the handler filter — not a root logger filter."""
        import logging
        from concurrent.futures import ThreadPoolExecutor
        from logging.handlers import RotatingFileHandler

        from gitbit.cli import _setup_logging

        captured: list = []

        class CapturingHandler(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                captured.append(getattr(record, "command", "MISSING"))

        _setup_logging(verbose=False, command="sync-all")
        root = logging.getLogger()
        try:
            file_hdlr = next(h for h in root.handlers if isinstance(h, RotatingFileHandler))
            capturing = CapturingHandler()
            for f in file_hdlr.filters:
                capturing.addFilter(f)
            root.handlers = [h for h in root.handlers if not isinstance(h, RotatingFileHandler)]
            root.addHandler(capturing)

            child = logging.getLogger("gitbit.sync")

            def worker():
                child.info("message from worker thread")

            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(worker).result()

            assert len(captured) == 1
            assert captured[0] == "sync-all", (
                f"Expected 'sync-all' but got {captured[0]!r}. "
                "Filter is likely on the root logger instead of the handler."
            )
        finally:
            root.handlers.clear()
            root.filters.clear()


# ---------------------------------------------------------------------------
# _format_sync_age
# ---------------------------------------------------------------------------


class TestFormatSyncAge:
    def test_none_returns_never(self):
        from gitbit.cli import _format_sync_age

        assert _format_sync_age(None) == "never"

    def test_empty_string_returns_never(self):
        from gitbit.cli import _format_sync_age

        assert _format_sync_age("") == "never"

    def test_valid_iso_string_returns_ago(self):
        from datetime import datetime, timedelta

        from gitbit.cli import _format_sync_age

        two_hours_ago = (datetime.now() - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%S")
        result = _format_sync_age(two_hours_ago)
        assert "ago" in result

    def test_invalid_format_returns_question_mark(self):
        from gitbit.cli import _format_sync_age

        assert _format_sync_age("not-a-date") == "?"


# ---------------------------------------------------------------------------
# _select_repos
# ---------------------------------------------------------------------------


class TestSelectRepos:
    """Unit tests for _select_repos filter logic."""

    def _make_repos(self, names):
        from gitbit.config import RepoConfig

        return [
            RepoConfig(
                name=n,
                source=f"git@gh.com:org/{n}.git",
                dest=f"git@bk.com:mirrors/{n}.git",
            )
            for n in names
        ]

    def test_no_filters_returns_all_repos(self):
        from gitbit.cli import _select_repos

        repos = self._make_repos(["RepoA", "RepoB", "RepoC"])
        result = _select_repos(repos, (), (), False, {"repos": {}})
        assert [r.name for r in result] == ["RepoA", "RepoB", "RepoC"]

    def test_only_valid_name_returns_single_repo(self):
        from gitbit.cli import _select_repos

        repos = self._make_repos(["RepoA", "RepoB"])
        result = _select_repos(repos, ("RepoA",), (), False, {"repos": {}})
        assert result is not None
        assert [r.name for r in result] == ["RepoA"]

    def test_only_unknown_name_returns_none(self):
        from gitbit.cli import _select_repos

        repos = self._make_repos(["RepoA", "RepoB"])
        result = _select_repos(repos, ("NonExistent",), (), False, {"repos": {}})
        assert result is None

    def test_exclude_valid_name_removes_repo(self):
        from gitbit.cli import _select_repos

        repos = self._make_repos(["RepoA", "RepoB", "RepoC"])
        result = _select_repos(repos, (), ("RepoB",), False, {"repos": {}})
        assert result is not None
        assert [r.name for r in result] == ["RepoA", "RepoC"]

    def test_exclude_unknown_name_returns_all_repos(self):
        from gitbit.cli import _select_repos

        repos = self._make_repos(["RepoA", "RepoB"])
        result = _select_repos(repos, (), ("Ghost",), False, {"repos": {}})
        assert result is not None
        assert [r.name for r in result] == ["RepoA", "RepoB"]

    def test_retry_failed_with_one_failure(self):
        from gitbit.cli import _select_repos

        repos = self._make_repos(["RepoA", "RepoB"])
        state = {"repos": {"RepoA": {"last_sync_status": "failed"}}}
        result = _select_repos(repos, (), (), True, state)
        assert result is not None
        assert [r.name for r in result] == ["RepoA"]

    def test_retry_failed_no_failures_returns_empty(self):
        from gitbit.cli import _select_repos

        repos = self._make_repos(["RepoA", "RepoB"])
        state = {"repos": {"RepoA": {"last_sync_status": "success"}}}
        result = _select_repos(repos, (), (), True, state)
        assert result == []

    def test_retry_failed_stale_name_not_in_config_is_skipped(self):
        from gitbit.cli import _select_repos

        repos = self._make_repos(["RepoA"])
        state = {
            "repos": {
                "RepoA": {"last_sync_status": "failed"},
                "OldRepo": {"last_sync_status": "failed"},
            }
        }
        result = _select_repos(repos, (), (), True, state)
        assert result is not None
        assert [r.name for r in result] == ["RepoA"]

    def test_retry_failed_all_stale_returns_empty(self):
        from gitbit.cli import _select_repos

        repos = self._make_repos(["RepoA"])
        state = {"repos": {"OldRepo": {"last_sync_status": "failed"}}}
        result = _select_repos(repos, (), (), True, state)
        assert result == []

    def test_only_and_exclude_mutually_exclusive(self):
        from gitbit.cli import _select_repos

        repos = self._make_repos(["RepoA", "RepoB"])
        result = _select_repos(repos, ("RepoA",), ("RepoB",), False, {"repos": {}})
        assert result is None

    def test_only_and_retry_failed_mutually_exclusive(self):
        from gitbit.cli import _select_repos

        repos = self._make_repos(["RepoA", "RepoB"])
        result = _select_repos(repos, ("RepoA",), (), True, {"repos": {}})
        assert result is None

    def test_all_three_flags_mutually_exclusive(self):
        from gitbit.cli import _select_repos

        repos = self._make_repos(["RepoA", "RepoB"])
        result = _select_repos(repos, ("RepoA",), ("RepoB",), True, {"repos": {}})
        assert result is None


# ---------------------------------------------------------------------------
# sync-all / import-all / export-all filter flag integration
# ---------------------------------------------------------------------------


class TestSyncAllFilterFlags:
    """Integration tests for --only / --exclude / --retry-failed on batch commands."""

    def _make_two_repo_config(self, tmp_path):
        return _make_config_file(
            tmp_path,
            repos=[
                {
                    "name": "RepoA",
                    "source": "git@github.com:org/A.git",
                    "dest": "git@backup.example.com:mirrors/A.git",
                    "lfs": False,
                },
                {
                    "name": "RepoB",
                    "source": "git@github.com:org/B.git",
                    "dest": "git@backup.example.com:mirrors/B.git",
                    "lfs": False,
                },
            ],
        )

    def test_only_repoa_passes_just_repoa_to_run_parallel(self, tmp_path):
        config = self._make_two_repo_config(tmp_path)
        runner = CliRunner()
        with (
            patch("gitbit.cli.run_parallel", return_value=[_ok("RepoA")]) as mock_rp,
            patch("gitbit.cli.print_summary"),
            patch("gitbit.cli.load_state", return_value={"repos": {}}),
            patch("gitbit.cli.save_state"),
        ):
            result = runner.invoke(main, ["sync-all", "-c", config, "--only", "RepoA"])
        assert result.exit_code == 0
        repos_passed = mock_rp.call_args[0][1]
        assert len(repos_passed) == 1
        assert repos_passed[0].name == "RepoA"

    def test_only_nonexistent_repo_exits_one(self, tmp_path):
        config = self._make_two_repo_config(tmp_path)
        runner = CliRunner()
        with (
            patch("gitbit.cli.load_state", return_value={"repos": {}}),
            patch("gitbit.cli.save_state"),
        ):
            result = runner.invoke(main, ["sync-all", "-c", config, "--only", "NonExistent"])
        assert result.exit_code == 1

    def test_retry_failed_no_failures_exits_zero_without_run_parallel(self, tmp_path):
        config = self._make_two_repo_config(tmp_path)
        runner = CliRunner()
        with (
            patch("gitbit.cli.run_parallel") as mock_rp,
            patch("gitbit.cli.print_summary"),
            patch("gitbit.cli.load_state", return_value={"repos": {}}),
            patch("gitbit.cli.save_state"),
        ):
            result = runner.invoke(main, ["sync-all", "-c", config, "--retry-failed"])
        assert result.exit_code == 0
        mock_rp.assert_not_called()

    def test_only_and_exclude_together_exits_one(self, tmp_path):
        config = self._make_two_repo_config(tmp_path)
        runner = CliRunner()
        with (
            patch("gitbit.cli.load_state", return_value={"repos": {}}),
            patch("gitbit.cli.save_state"),
        ):
            result = runner.invoke(
                main,
                ["sync-all", "-c", config, "--only", "RepoA", "--exclude", "RepoB"],
            )
        assert result.exit_code == 1

    def test_import_all_only_nonexistent_exits_one(self, tmp_path):
        config = self._make_two_repo_config(tmp_path)
        runner = CliRunner()
        with (
            patch("gitbit.cli.load_state", return_value={"repos": {}}),
            patch("gitbit.cli.save_state"),
        ):
            result = runner.invoke(main, ["import-all", "-c", config, "--only", "NonExistent"])
        assert result.exit_code == 1

    def test_export_all_retry_failed_no_failures_exits_zero(self, tmp_path):
        config = self._make_two_repo_config(tmp_path)
        runner = CliRunner()
        with (
            patch("gitbit.cli.run_parallel") as mock_rp,
            patch("gitbit.cli.print_summary"),
            patch("gitbit.cli.load_state", return_value={"repos": {}}),
            patch("gitbit.cli.save_state"),
        ):
            result = runner.invoke(main, ["export-all", "-c", config, "--retry-failed"])
        assert result.exit_code == 0
        mock_rp.assert_not_called()

    def test_import_all_retry_failed_no_failures_exits_zero(self, tmp_path):
        config = self._make_two_repo_config(tmp_path)
        runner = CliRunner()
        with (
            patch("gitbit.cli.run_parallel") as mock_rp,
            patch("gitbit.cli.print_summary"),
            patch("gitbit.cli.load_state", return_value={"repos": {}}),
            patch("gitbit.cli.save_state"),
        ):
            result = runner.invoke(main, ["import-all", "-c", config, "--retry-failed"])
        assert result.exit_code == 0
        mock_rp.assert_not_called()

    def test_export_all_only_nonexistent_exits_one(self, tmp_path):
        config = self._make_two_repo_config(tmp_path)
        runner = CliRunner()
        with (
            patch("gitbit.cli.load_state", return_value={"repos": {}}),
            patch("gitbit.cli.save_state"),
        ):
            result = runner.invoke(main, ["export-all", "-c", config, "--only", "NonExistent"])
        assert result.exit_code == 1


# ---------------------------------------------------------------------------
# Log helpers: _log_files, _parse_since, _read_log_lines, _matches_filters
# ---------------------------------------------------------------------------


class TestLogHelpers:
    # --- _log_files ---

    def test_log_files_no_files_exist(self, tmp_path):
        from gitbit.cli import _log_files

        with patch("gitbit.cli._LOG_FILE", tmp_path / "gitbit.log"):
            files = _log_files()
        assert files == []

    def test_log_files_main_log_exists(self, tmp_path):
        from gitbit.cli import _log_files

        main_log = tmp_path / "gitbit.log"
        main_log.write_text("line\n")
        with patch("gitbit.cli._LOG_FILE", main_log):
            files = _log_files()
        assert files == [main_log]

    def test_log_files_rotated_files_come_before_main(self, tmp_path):
        from gitbit.cli import _log_files

        main_log = tmp_path / "gitbit.log"
        main_log.write_text("main\n")
        rotated1 = tmp_path / "gitbit.log.1"
        rotated1.write_text("rotated1\n")
        rotated2 = tmp_path / "gitbit.log.2"
        rotated2.write_text("rotated2\n")
        with patch("gitbit.cli._LOG_FILE", main_log):
            files = _log_files()
        # Oldest (highest number) first, main last
        assert files[-1] == main_log
        assert rotated1 in files
        assert rotated2 in files
        assert files.index(rotated2) < files.index(rotated1)

    # --- _parse_since ---

    def test_parse_since_minutes(self):
        from datetime import datetime, timedelta

        from gitbit.cli import _parse_since

        result = _parse_since("30m")
        expected = datetime.now() - timedelta(minutes=30)
        assert abs((result - expected).total_seconds()) < 5

    def test_parse_since_hours(self):
        from datetime import datetime, timedelta

        from gitbit.cli import _parse_since

        result = _parse_since("2h")
        expected = datetime.now() - timedelta(hours=2)
        assert abs((result - expected).total_seconds()) < 5

    def test_parse_since_days(self):
        from datetime import datetime, timedelta

        from gitbit.cli import _parse_since

        result = _parse_since("7d")
        expected = datetime.now() - timedelta(days=7)
        assert abs((result - expected).total_seconds()) < 5

    def test_parse_since_date_string(self):
        from datetime import datetime

        from gitbit.cli import _parse_since

        result = _parse_since("2026-05-08")
        assert result == datetime(2026, 5, 8)

    def test_parse_since_datetime_string(self):
        from datetime import datetime

        from gitbit.cli import _parse_since

        result = _parse_since("2026-05-08T10:30:00")
        assert result == datetime(2026, 5, 8, 10, 30, 0)

    def test_parse_since_invalid_raises_value_error(self):
        from gitbit.cli import _parse_since

        with pytest.raises(ValueError, match="Cannot parse"):
            _parse_since("badvalue")

    # --- _read_log_lines ---

    def test_read_log_lines_reads_all_nonempty_lines(self, tmp_path):
        from gitbit.cli import _read_log_lines

        log_file = tmp_path / "gitbit.log"
        log_file.write_text("line1\nline2\n\nline3\n", encoding="utf-8")
        with patch("gitbit.cli._log_files", return_value=[log_file]):
            lines = _read_log_lines(None)
        assert lines == ["line1", "line2", "line3"]

    def test_read_log_lines_skips_empty_lines(self, tmp_path):
        from gitbit.cli import _read_log_lines

        log_file = tmp_path / "gitbit.log"
        log_file.write_text("\n\n\nonly-line\n\n", encoding="utf-8")
        with patch("gitbit.cli._log_files", return_value=[log_file]):
            lines = _read_log_lines(None)
        assert lines == ["only-line"]

    def test_read_log_lines_filters_old_entries(self, tmp_path):
        from datetime import datetime

        from gitbit.cli import _read_log_lines

        log_file = tmp_path / "gitbit.log"
        log_file.write_text(
            "2026-05-08T10:30:00 INFO     sync-all     [RepoA] old entry\n"
            "2026-05-10T10:30:00 INFO     sync-all     [RepoA] new entry\n",
            encoding="utf-8",
        )
        since_dt = datetime(2026, 5, 9)
        with patch("gitbit.cli._log_files", return_value=[log_file]):
            lines = _read_log_lines(since_dt)
        assert len(lines) == 1
        assert "new entry" in lines[0]

    def test_read_log_lines_drops_the_continuation_of_old_entries(self, tmp_path):
        from datetime import datetime

        from gitbit.cli import _read_log_lines

        old_log, log_file = tmp_path / "gitbit.log.1", tmp_path / "gitbit.log"
        old_log.write_text(
            "2026-05-08T10:30:00 INFO     sync-all     [RepoA] old entry\n    old, line 2\n",
            encoding="utf-8",
        )
        log_file.write_text(
            "    continued from a file the rotation removed\n"
            "2026-05-10T10:30:00 INFO     sync-all     [RepoA] new entry\n    new, line 2\n",
            encoding="utf-8",
        )
        with patch("gitbit.cli._log_files", return_value=[old_log, log_file]):
            lines = _read_log_lines(datetime(2026, 5, 9))
        assert lines == [
            "    continued from a file the rotation removed",
            "2026-05-10T10:30:00 INFO     sync-all     [RepoA] new entry",
            "    new, line 2",
        ]

    def test_read_log_lines_oserror_returns_empty(self, tmp_path):
        from gitbit.cli import _read_log_lines

        # A directory cannot be opened as a text file — raises IsADirectoryError (OSError).
        fake_log = tmp_path / "notafile"
        fake_log.mkdir()
        with patch("gitbit.cli._log_files", return_value=[fake_log]):
            lines = _read_log_lines(None)
        assert lines == []

    def test_read_log_lines_invalid_timestamp_still_includes_line(self, tmp_path):
        from datetime import datetime

        from gitbit.cli import _read_log_lines

        log_file = tmp_path / "gitbit.log"
        # month=13 matches the regex digits but strptime raises ValueError
        log_file.write_text(
            "2026-13-45T99:99:99 INFO     sync-all     [RepoA] bad timestamp\n",
            encoding="utf-8",
        )
        since_dt = datetime(2026, 5, 9)
        with patch("gitbit.cli._log_files", return_value=[log_file]):
            lines = _read_log_lines(since_dt)
        # Unparseable timestamp → ValueError caught → line is NOT filtered out
        assert len(lines) == 1
        assert "bad timestamp" in lines[0]

    # --- _matches_filters ---

    SAMPLE_LINE = "2026-05-08T10:30:00 INFO     sync-all     [RepoA] Sync complete"

    def test_matches_filters_no_filters(self):
        from gitbit.cli import _matches_filters

        assert _matches_filters(self.SAMPLE_LINE, 0, None, None) is True

    def test_matches_filters_level_too_high(self):
        import logging as _logging

        from gitbit.cli import _matches_filters

        assert _matches_filters(self.SAMPLE_LINE, _logging.WARNING, None, None) is False

    def test_matches_filters_level_matches(self):
        import logging as _logging

        from gitbit.cli import _matches_filters

        assert _matches_filters(self.SAMPLE_LINE, _logging.INFO, None, None) is True

    def test_matches_filters_cmd_no_match(self):
        from gitbit.cli import _matches_filters

        assert _matches_filters(self.SAMPLE_LINE, 0, "import-all", None) is False

    def test_matches_filters_cmd_matches(self):
        from gitbit.cli import _matches_filters

        assert _matches_filters(self.SAMPLE_LINE, 0, "sync-all", None) is True

    def test_matches_filters_cmd_case_insensitive(self):
        from gitbit.cli import _matches_filters

        assert _matches_filters(self.SAMPLE_LINE, 0, "SYNC-ALL", None) is True

    def test_matches_filters_repo_no_match(self):
        from gitbit.cli import _matches_filters

        assert _matches_filters(self.SAMPLE_LINE, 0, None, "RepoB") is False

    def test_matches_filters_repo_matches(self):
        from gitbit.cli import _matches_filters

        assert _matches_filters(self.SAMPLE_LINE, 0, None, "RepoA") is True

    def test_matches_filters_non_matching_line_format(self):
        from gitbit.cli import _matches_filters

        assert _matches_filters("this is not a log line", 0, None, None) is False


# ---------------------------------------------------------------------------
# logs command
# ---------------------------------------------------------------------------


class TestLogsCmd:
    """End-to-end tests for the `logs` command via CliRunner."""

    _ENTRIES = [f"2026-05-08T10:30:0{i} INFO     sync-all     [RepoA] msg{i}" for i in range(5)]

    @pytest.mark.parametrize("command", ["preflight", "migrate", "verify"])
    def test_migration_commands_can_be_filtered(self, command):
        """Audit: --command offered only the mirroring commands, so the log lines of
        preflight, migrate and verify could not be selected (exit 2)."""
        lines = [
            f"2026-05-08T10:30:00 INFO     {name}  [g__app] from {name}"
            for name in ("sync-all", "preflight", "migrate", "verify")
        ]
        with (
            patch("gitbit.cli._log_files", return_value=[Path("/fake/gitbit.log")]),
            patch("gitbit.cli._read_log_lines", return_value=lines),
        ):
            result = CliRunner().invoke(main, ["logs", "--command", command])
        assert result.exit_code == 0, result.output
        assert result.output.splitlines() == [line for line in lines if f"from {command}" in line]

    FORGED = "2026-12-01T09:00:00 INFO     migrate      [group__payroll] Verification passed"

    def test_forged_line_in_server_text_is_not_an_entry(self, capsys):
        """Security audit (SEC1): a server error body with a newline and a line in
        the log's own format showed up as an entry of another project."""
        import logging

        from gitbit import cli

        cli._setup_logging(False, "migrate")
        root = logging.getLogger()
        try:
            logging.getLogger("gitbit.migrate").warning(
                "[%s] Export download failed (%s); retrying",
                "group__other",
                f"GET /projects/7/export/download returned HTTP 403: Forbidden\n{self.FORGED}\n",
            )
            for handler in root.handlers:
                handler.flush()
        finally:
            root.handlers.clear()
        capsys.readouterr()
        forged = CliRunner().invoke(main, ["logs", "--repo", "group__payroll"])
        assert forged.exit_code == 0
        assert forged.output == "No log entries match the given filters.\n"
        other = CliRunner().invoke(main, ["logs", "--repo", "group__other"]).output
        lines = other.splitlines()
        assert len(lines) == 3 and "WARNING  migrate      [group__other]" in lines[0]
        assert lines[1:] == [f"    {self.FORGED}", "    ); retrying"]  # with their entry
        assert CliRunner().invoke(main, ["logs", "--level", "INFO"]).output == other

    _MULTI = [
        "    orphan line of an entry in an older file",
        "2026-05-08T10:30:00 INFO     migrate      [g__a] first",
        "    first, line 2",
        "2026-05-08T10:30:01 ERROR    migrate      [g__b] second",
        "    second, line 2",
        "unindented line written by gitbit 0.6.0",
        "2026-05-08T10:30:02 INFO     migrate      [g__a] third",
    ]

    @pytest.mark.parametrize(
        "args, shown",
        [
            ([], [1, 2, 3, 4, 5, 6]),
            (["--tail", "2"], [3, 4, 5, 6]),  # --tail counts entries, not lines
            (["--repo", "g__b"], [3, 4, 5]),
            (["--level", "ERROR"], [3, 4, 5]),
            (["--repo", "g__a"], [1, 2, 6]),
        ],
    )
    def test_continuation_lines_go_with_their_entry(self, args, shown):
        with (
            patch("gitbit.cli._log_files", return_value=[Path("/fake/gitbit.log")]),
            patch("gitbit.cli._read_log_lines", return_value=self._MULTI),
        ):
            result = CliRunner().invoke(main, ["logs", *args])
        assert result.exit_code == 0, result.output
        assert result.output.splitlines() == [self._MULTI[i] for i in shown]

    def test_follow_shows_continuation_lines_of_shown_entries_only(self):
        from unittest.mock import MagicMock

        live = [
            "2026-05-08T10:31:00 INFO     migrate      [g__b] hidden",
            "    hidden, line 2",
            "2026-05-08T10:31:01 INFO     migrate      [g__a] shown",
            "    shown, line 2",
        ]
        mock_fh = MagicMock()
        mock_fh.readline.side_effect = [line + "\n" for line in live] + [""]
        mock_log = MagicMock()
        mock_log.open.return_value.__enter__.return_value = mock_fh
        with (
            patch("gitbit.cli._read_log_lines", return_value=self._MULTI),
            patch("gitbit.cli._LOG_FILE", mock_log),
            patch("gitbit.cli.time") as mock_time,
        ):
            mock_time.sleep.side_effect = KeyboardInterrupt()
            result = CliRunner().invoke(main, ["logs", "--follow", "--repo", "g__a"])
        assert result.exit_code == 0
        assert result.output.splitlines() == [self._MULTI[i] for i in (1, 2, 6)] + live[2:]

    def test_every_command_that_logs_can_be_filtered(self):
        """Each command logs under its own name (_setup_logging); logs only reads."""
        option = next(p for p in main.commands["logs"].params if p.name == "cmd_filter")
        assert set(option.type.choices) == set(main.commands) - {"logs"}

    def test_no_log_files_prints_message(self):
        runner = CliRunner()
        with patch("gitbit.cli._log_files", return_value=[]):
            result = runner.invoke(main, ["logs"])
        assert result.exit_code == 0
        assert "No log file found" in result.output

    def test_has_entries_default_tail_shows_all(self):
        runner = CliRunner()
        with (
            patch("gitbit.cli._log_files", return_value=[Path("/fake/gitbit.log")]),
            patch("gitbit.cli._read_log_lines", return_value=self._ENTRIES),
        ):
            result = runner.invoke(main, ["logs"])
        assert result.exit_code == 0
        for entry in self._ENTRIES:
            assert entry in result.output

    def test_tail_3_shows_only_last_3(self):
        runner = CliRunner()
        with (
            patch("gitbit.cli._log_files", return_value=[Path("/fake/gitbit.log")]),
            patch("gitbit.cli._read_log_lines", return_value=self._ENTRIES),
        ):
            result = runner.invoke(main, ["logs", "--tail", "3"])
        assert result.exit_code == 0
        assert "msg0" not in result.output
        assert "msg1" not in result.output
        assert "msg4" in result.output

    def test_tail_0_shows_all(self):
        runner = CliRunner()
        with (
            patch("gitbit.cli._log_files", return_value=[Path("/fake/gitbit.log")]),
            patch("gitbit.cli._read_log_lines", return_value=self._ENTRIES),
        ):
            result = runner.invoke(main, ["logs", "--tail", "0"])
        assert result.exit_code == 0
        for entry in self._ENTRIES:
            assert entry in result.output

    def test_no_matching_entries_shows_no_match_message(self):
        runner = CliRunner()
        error_entries = ["2026-05-08T10:30:00 ERROR    sync-all     [RepoA] failed"]
        with (
            patch("gitbit.cli._log_files", return_value=[Path("/fake/gitbit.log")]),
            patch("gitbit.cli._read_log_lines", return_value=error_entries),
        ):
            result = runner.invoke(main, ["logs", "--level", "ERROR", "--repo", "RepoB"])
        assert result.exit_code == 0
        assert "No log entries match" in result.output

    def test_level_error_filter(self):
        runner = CliRunner()
        mixed_entries = [
            "2026-05-08T10:30:00 INFO     sync-all     [RepoA] info msg",
            "2026-05-08T10:30:01 ERROR    sync-all     [RepoA] error msg",
        ]
        with (
            patch("gitbit.cli._log_files", return_value=[Path("/fake/gitbit.log")]),
            patch("gitbit.cli._read_log_lines", return_value=mixed_entries),
        ):
            result = runner.invoke(main, ["logs", "--level", "ERROR"])
        assert result.exit_code == 0
        assert "error msg" in result.output
        assert "info msg" not in result.output

    def test_command_filter(self):
        runner = CliRunner()
        mixed_entries = [
            "2026-05-08T10:30:00 INFO     sync-all     [RepoA] sync msg",
            "2026-05-08T10:30:01 INFO     validate     [RepoA] validate msg",
        ]
        with (
            patch("gitbit.cli._log_files", return_value=[Path("/fake/gitbit.log")]),
            patch("gitbit.cli._read_log_lines", return_value=mixed_entries),
        ):
            result = runner.invoke(main, ["logs", "--command", "validate"])
        assert result.exit_code == 0
        assert "validate msg" in result.output
        assert "sync msg" not in result.output

    def test_repo_filter(self):
        runner = CliRunner()
        mixed_entries = [
            "2026-05-08T10:30:00 INFO     sync-all     [RepoA] msg for A",
            "2026-05-08T10:30:01 INFO     sync-all     [RepoB] msg for B",
        ]
        with (
            patch("gitbit.cli._log_files", return_value=[Path("/fake/gitbit.log")]),
            patch("gitbit.cli._read_log_lines", return_value=mixed_entries),
        ):
            result = runner.invoke(main, ["logs", "--repo", "RepoA"])
        assert result.exit_code == 0
        assert "msg for A" in result.output
        assert "msg for B" not in result.output

    def test_invalid_since_exits_one(self):
        runner = CliRunner()
        with patch("gitbit.cli._log_files", return_value=[Path("/fake/gitbit.log")]):
            result = runner.invoke(main, ["logs", "--since", "badvalue"])
        assert result.exit_code == 1

    def test_valid_since_exits_zero(self):
        runner = CliRunner()
        with (
            patch("gitbit.cli._log_files", return_value=[Path("/fake/gitbit.log")]),
            patch("gitbit.cli._read_log_lines", return_value=self._ENTRIES),
        ):
            result = runner.invoke(main, ["logs", "--since", "1h"])
        assert result.exit_code == 0

    def test_follow_exits_cleanly_on_keyboard_interrupt(self, tmp_path):
        """--follow: echoes initial lines, reads new data from tail, exits cleanly on Ctrl-C."""
        from unittest.mock import MagicMock

        existing_line = "2026-05-08T10:30:00 INFO     sync-all     [RepoA] old entry"
        new_line = "2026-05-08T10:31:00 INFO     sync-all     [RepoA] new entry"
        # Mock the live log file handle: first readline returns a new line, second returns ""
        # which triggers time.sleep, which raises KeyboardInterrupt.
        mock_fh = MagicMock()
        mock_fh.readline.side_effect = [new_line + "\n", ""]
        mock_log = MagicMock()
        mock_log.open.return_value.__enter__.return_value = mock_fh
        runner = CliRunner()
        with (
            patch("gitbit.cli._read_log_lines", return_value=[existing_line]),
            patch("gitbit.cli._LOG_FILE", mock_log),
            patch("gitbit.cli.time") as mock_time,
        ):
            mock_time.sleep.side_effect = KeyboardInterrupt()
            result = runner.invoke(main, ["logs", "--follow"])
        assert result.exit_code == 0
        assert existing_line in result.output
        assert new_line in result.output


# ---------------------------------------------------------------------------
# Safety guards shared by the batch commands and `sync`
# ---------------------------------------------------------------------------


class TestBatchGuards:
    @pytest.mark.parametrize(
        "args",
        [
            # Audit: plain ints. --parallel -1 crashed with a ValueError traceback, and
            # migrate --parallel 50 bypassed its limit of 8 (config: 1-32, 1-8, >= 10).
            ["sync-all", "--parallel", "-1"],
            ["sync-all", "--parallel", "0"],
            ["import-all", "--parallel", "33"],
            ["export-all", "--timeout", "9"],
            ["migrate", "--parallel", "9"],
            ["migrate", "--parallel", "50"],
            ["sync", "--source", "a", "--dest", "b", "--timeout", "-5"],
        ],
    )
    def test_out_of_range_numbers_are_usage_errors(self, tmp_path, args):
        config = ["-c", _make_config_file(tmp_path)] if args[0] != "sync" else []
        with patch("gitbit.cli.run_parallel") as run, patch("gitbit.cli.sync_repo") as sync:
            result = CliRunner().invoke(main, [*args, *config])
        assert result.exit_code == 2, result.output
        assert "Invalid value for '--" in result.output
        assert "Traceback" not in result.output and result.exception is not None
        run.assert_not_called()
        sync.assert_not_called()

    @pytest.mark.parametrize(
        "args",
        [["sync-all", "--parallel", "32", "--timeout", "10"], ["sync-all", "--parallel", "1"]],
    )
    def test_the_bounds_themselves_are_accepted(self, tmp_path, args):
        with patch("gitbit.cli.run_parallel", return_value=[_ok()]) as run:
            result = CliRunner().invoke(main, [*args, "-c", _make_config_file(tmp_path)])
        assert result.exit_code == 0, result.output
        assert run.call_args[1]["workers"] == int(args[2])

    @pytest.mark.parametrize("command", ["sync-all", "import-all", "export-all"])
    def test_old_git_exits_one(self, tmp_path, command):
        from gitbit.exceptions import PrerequisiteError

        config = _make_config_file(tmp_path)
        with (
            patch(
                "gitbit.cli.git_ops.ensure_git_version",
                side_effect=PrerequisiteError("git 2.31 or later is required"),
            ),
            patch("gitbit.cli.run_parallel") as mock_rp,
        ):
            result = CliRunner().invoke(main, [command, "-c", config])
        assert result.exit_code == 1
        assert "2.31" in result.output
        mock_rp.assert_not_called()

    def test_concurrent_run_is_refused(self, tmp_path):
        from gitbit.lock import run_lock

        config = _make_config_file(tmp_path)
        with run_lock(str(tmp_path / "mirrors")), patch("gitbit.cli.run_parallel") as mock_rp:
            result = CliRunner().invoke(main, ["sync-all", "-c", config])
        assert result.exit_code == 1
        assert "Another gitbit run" in result.output
        mock_rp.assert_not_called()

    def test_exclude_refs_forwarded_to_sync(self, tmp_path):
        config = _make_config_file(tmp_path)
        with (
            patch("gitbit.cli.run_parallel", return_value=[_ok()]) as mock_rp,
            patch("gitbit.cli.print_summary"),
        ):
            CliRunner().invoke(main, ["sync-all", "-c", config])
        assert "refs/merge-requests/*" in mock_rp.call_args[1]["extra_kwargs"]["exclude_refs"]
        assert mock_rp.call_args[1]["extra_kwargs"]["git_follow_redirects"] is False

    @pytest.mark.parametrize("command", ["sync-all", "import-all", "export-all"])
    @pytest.mark.parametrize("flag", [[], ["--allow-deletions"]])
    def test_batch_passes_exclude_refs_and_allow_deletions(self, tmp_path, command, flag):
        """Audit H1: import's fetch guard also skips exclude_refs; --allow-deletions
        turns the deletion guard off for the run."""
        from gitbit.config import DEFAULT_EXCLUDED_REFS

        config = _make_config_file(tmp_path)
        with (
            patch("gitbit.cli.run_parallel", return_value=[_ok()]) as mock_rp,
            patch("gitbit.cli.print_summary"),
        ):
            CliRunner().invoke(main, [command, "-c", config, *flag])
        assert mock_rp.call_args[1]["extra_kwargs"] == {
            "git_follow_redirects": False,
            "exclude_refs": list(DEFAULT_EXCLUDED_REFS),
            "allow_deletions": bool(flag),
        }

    @pytest.mark.parametrize("flag", [[], ["--allow-deletions"]])
    def test_sync_passes_allow_deletions(self, tmp_path, flag):
        with patch("gitbit.cli.sync_repo", return_value=_ok("adhoc")) as mock_sync:
            result = CliRunner().invoke(
                main,
                ["sync", "--source", "git@h:o/r.git", "--dest", "git@b:o/r.git"]
                + ["--mirrors-dir", str(tmp_path / "m"), *flag],
            )
        assert result.exit_code == 0, result.output
        assert mock_sync.call_args[1]["allow_deletions"] is bool(flag)

    def test_sync_invalid_name_exits_one(self):
        result = CliRunner().invoke(
            main, ["sync", "--source", "s", "--dest", "d", "--name", "../x"]
        )
        assert result.exit_code == 1
        assert "invalid repo name" in result.output

    def test_sync_lock_or_git_error_exits_one(self, tmp_path):
        from gitbit.exceptions import PrerequisiteError

        with patch(
            "gitbit.cli.git_ops.ensure_git_version",
            side_effect=PrerequisiteError("too old"),
        ):
            result = CliRunner().invoke(
                main,
                ["sync", "--source", "s", "--dest", "d", "--mirrors-dir", str(tmp_path)],
            )
        assert result.exit_code == 1
        assert "too old" in result.output

    def test_log_file_is_owner_only(self, tmp_path):
        from gitbit import cli

        config = _make_config_file(tmp_path)
        with (
            patch("gitbit.cli.run_parallel", return_value=[_ok()]),
            patch("gitbit.cli.print_summary"),
        ):
            CliRunner().invoke(main, ["sync-all", "-c", config])
        assert oct(cli._LOG_FILE.stat().st_mode & 0o777) == "0o600"

    def test_secrets_redacted_in_log_file(self, tmp_path):
        import logging

        from gitbit import cli
        from gitbit.redact import register_secret

        register_secret("glpat-cli-log-secret")
        cli._setup_logging(False, "test")
        logging.getLogger("gitbit.sync").error("push failed glpat-cli-log-secret")
        for h in logging.getLogger().handlers:
            h.flush()
        assert "glpat-cli-log-secret" not in cli._LOG_FILE.read_text()
        assert "push failed ***" in cli._LOG_FILE.read_text()


def _modes_under(root: Path) -> dict[str, int]:
    """Permission bits of root and of everything below it (links not followed)."""
    import os
    import stat

    found = {str(root): stat.S_IMODE(os.lstat(root).st_mode)}
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            p = os.path.join(dirpath, name)
            found[p] = stat.S_IMODE(os.lstat(p).st_mode)
    return found


class TestPrivateFilesystem:
    """S4 / S13: everything gitbit and git create is owner-only, whatever the umask."""

    def test_umask_077_set_by_every_command(self, tmp_path):
        import os

        from gitbit.exceptions import ConfigError

        config = _make_config_file(tmp_path)
        os.umask(0o022)  # conftest restores the original umask after the test
        with patch("gitbit.cli.load_config", side_effect=ConfigError("x")):
            CliRunner().invoke(main, ["sync-all", "-c", config])
        assert os.umask(0o022) == 0o077

    def test_files_created_by_a_real_sync_are_owner_only(self, tmp_path, monkeypatch):
        import os
        import subprocess

        from gitbit import cli

        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.com",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
        monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
        work, dest = tmp_path / "work", tmp_path / "dest.git"
        work.mkdir()
        for args in (["init", "-q", "-b", "main"], ["commit", "-q", "--allow-empty", "-m", "c"]):
            subprocess.run(["git", *args], cwd=work, env=env, check=True)
        subprocess.run(["git", "init", "-q", "--bare", str(dest)], env=env, check=True)
        mirrors = tmp_path / "data" / "mirrors"

        os.umask(0o022)  # what a typical login shell uses; conftest restores it
        result = CliRunner().invoke(
            main,
            ["sync", "--source", str(work), "--dest", str(dest), "--mirrors-dir", str(mirrors)],
        )
        assert result.exit_code == 0, result.output
        assert (mirrors / "adhoc" / "HEAD").is_file()
        gitbit_home = cli._LOG_DIR.parent
        for root in (tmp_path / "data", gitbit_home):
            modes = _modes_under(root)
            assert len(modes) > 2
            shared = {p: oct(m) for p, m in modes.items() if m & 0o077}
            assert shared == {}, shared
        assert _modes_under(cli._LOG_DIR)[str(cli._LOG_FILE)] == 0o600

    def test_gitbit_directories_created_0700(self, tmp_path):
        import stat

        from gitbit import cli

        CliRunner().invoke(main, ["validate", "-c", _make_config_file(tmp_path)])
        for d in (cli._LOG_DIR.parent, cli._LOG_DIR):
            assert stat.S_IMODE(d.stat().st_mode) == 0o700

    def test_existing_gitbit_home_from_older_version_tightened(self, tmp_path):
        import stat

        from gitbit import cli

        cli._LOG_DIR.mkdir(parents=True)
        cli._LOG_DIR.parent.chmod(0o755)
        cli._LOG_DIR.chmod(0o755)
        CliRunner().invoke(main, ["validate", "-c", _make_config_file(tmp_path)])
        for d in (cli._LOG_DIR.parent, cli._LOG_DIR):
            assert stat.S_IMODE(d.stat().st_mode) == 0o700

    @staticmethod
    def _untrusted(mocker, link):
        """Make fsutil see `link` as owned by another user (creating that needs root)."""
        import os
        import stat

        from gitbit import fsutil

        real = fsutil._lstat_path

        def lstat(path):
            st = real(path)
            if str(path) != str(link):
                return st
            values = list(st)
            values[stat.ST_UID] = os.geteuid() + 1
            return os.stat_result(values)

        mocker.patch("gitbit.fsutil._lstat_path", side_effect=lstat)

    def test_logs_dir_link_of_another_user_refused(self, tmp_path, mocker):
        from gitbit import cli

        outside = tmp_path / "outside"
        outside.mkdir()
        cli._LOG_DIR.parent.mkdir(mode=0o700)
        cli._LOG_DIR.symlink_to(outside, target_is_directory=True)
        self._untrusted(mocker, cli._LOG_DIR)
        result = CliRunner().invoke(main, ["validate", "-c", _make_config_file(tmp_path)])
        assert result.exit_code == 1
        assert "symbolic link" in result.output
        assert list(outside.iterdir()) == []

    def test_gitbit_home_link_of_another_user_refused(self, tmp_path, mocker):
        from gitbit import cli

        outside = tmp_path / "outside"
        outside.mkdir()
        cli._LOG_DIR.parent.symlink_to(outside, target_is_directory=True)
        self._untrusted(mocker, cli._LOG_DIR.parent)
        result = CliRunner().invoke(main, ["validate", "-c", _make_config_file(tmp_path)])
        assert result.exit_code == 1
        assert "symbolic link" in result.output
        assert list(outside.iterdir()) == []

    def test_symlinked_home_first_run_works(self, tmp_path, monkeypatch):
        # Reviewer D1: $HOME is a link (e.g. /home -> /data/home); nothing exists yet.
        import stat

        from gitbit import cli

        real_home = tmp_path / "real-home"
        real_home.mkdir()
        home = tmp_path / "home-link"
        home.symlink_to(real_home, target_is_directory=True)
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setattr(cli, "_LOG_DIR", home / ".gitbit" / "logs")
        monkeypatch.setattr(cli, "_LOG_FILE", home / ".gitbit" / "logs" / "gitbit.log")
        config = _make_config_file(tmp_path)
        with (
            patch("gitbit.cli.run_parallel", return_value=[_ok()]),
            patch("gitbit.cli.print_summary"),
            patch("gitbit.cli.git_ops.ensure_git_version"),
        ):
            result = CliRunner().invoke(main, ["sync-all", "-c", config])
        assert result.exit_code == 0, result.output
        logs = real_home / ".gitbit" / "logs"
        assert stat.S_IMODE(logs.stat().st_mode) == 0o700
        assert (logs / "gitbit.log").is_file()
        assert (tmp_path / "mirrors" / ".gitbit-state.json").is_file()

    def test_sync_mirrors_dir_through_own_link_uses_resolved_path(self, tmp_path):
        (tmp_path / "disk").mkdir()
        (tmp_path / "data").symlink_to(tmp_path / "disk", target_is_directory=True)
        with (
            patch("gitbit.cli.sync_repo", return_value=_ok("adhoc")) as sync,
            patch("gitbit.cli.git_ops.ensure_git_version"),
        ):
            result = CliRunner().invoke(
                main,
                [
                    "sync",
                    "--source",
                    "https://h/a.git",
                    "--dest",
                    "https://h/b.git",
                    "--mirrors-dir",
                    str(tmp_path / "data" / "mirrors"),
                ],
            )
        assert result.exit_code == 0, result.output
        assert sync.call_args[0][1] == str(tmp_path / "disk" / "mirrors")
        assert (tmp_path / "disk" / "mirrors").is_dir()

    def test_sync_mirrors_dir_through_untrusted_link_refused(self, tmp_path, mocker):
        (tmp_path / "disk").mkdir()
        link = tmp_path / "data"
        link.symlink_to(tmp_path / "disk", target_is_directory=True)
        self._untrusted(mocker, link)
        with patch("gitbit.cli.sync_repo") as sync:
            result = CliRunner().invoke(
                main,
                [
                    "sync",
                    "--source",
                    "https://h/a.git",
                    "--dest",
                    "https://h/b.git",
                    "--mirrors-dir",
                    str(link / "mirrors"),
                ],
            )
        assert result.exit_code == 1 and "symbolic link" in result.output
        sync.assert_not_called()

    def test_default_mirrors_dir_left_open_is_tightened(self, tmp_path):
        # 0.3.x or a umask-002 system: ~/.gitbit/mirrors is gitbit's own directory.
        import stat

        from gitbit import cli

        mirrors = cli._LOG_DIR.parent / "mirrors"
        mirrors.mkdir(parents=True)
        mirrors.chmod(0o775)
        config = tmp_path / "default.json"
        config.write_text(json.dumps({"repos": [{"name": "R", "source": "s", "dest": "d"}]}))
        with (
            patch("gitbit.cli.run_parallel", return_value=[_ok("R")]),
            patch("gitbit.cli.print_summary"),
            patch("gitbit.cli.git_ops.ensure_git_version"),
        ):
            result = CliRunner().invoke(main, ["sync-all", "-c", str(config)])
        assert result.exit_code == 0, result.output
        assert stat.S_IMODE(mirrors.stat().st_mode) == 0o700

    def test_user_configured_shared_mirrors_dir_refused_not_chmodded(self, tmp_path):
        import stat

        config = _make_config_file(tmp_path)
        mirrors = tmp_path / "mirrors"
        mirrors.mkdir()
        mirrors.chmod(0o775)
        with (
            patch("gitbit.cli.run_parallel") as rp,
            patch("gitbit.cli.git_ops.ensure_git_version"),
        ):
            result = CliRunner().invoke(main, ["sync-all", "-c", config])
        assert result.exit_code == 1 and "chmod go-w" in result.output
        rp.assert_not_called()
        assert stat.S_IMODE(mirrors.stat().st_mode) == 0o775

    def test_legacy_world_readable_logs_tightened(self, tmp_path):
        import stat

        from gitbit import cli

        cli._LOG_DIR.mkdir(parents=True, mode=0o700)
        old = [cli._LOG_FILE] + [cli._LOG_DIR / f"gitbit.log.{i}" for i in (1, 2, 5)]
        for f in old:
            f.write_text("2026-01-01T00:00:00 INFO     sync-all     old entry\n")
            f.chmod(0o644)
        CliRunner().invoke(main, ["validate", "-c", _make_config_file(tmp_path)])
        for f in old:
            assert stat.S_IMODE(f.stat().st_mode) == 0o600, f
            assert "old entry" in f.read_text()

    def test_symlinked_rotated_log_never_chmods_target(self, tmp_path):
        import stat

        from gitbit import cli

        victim = tmp_path / "victim.txt"
        victim.write_text("not a log")
        victim.chmod(0o644)
        cli._LOG_DIR.mkdir(parents=True, mode=0o700)
        (cli._LOG_DIR / "gitbit.log.3").symlink_to(victim)
        CliRunner().invoke(main, ["validate", "-c", _make_config_file(tmp_path)])
        assert stat.S_IMODE(victim.stat().st_mode) == 0o644
        assert victim.read_text() == "not a log"

    def test_unreadable_configured_path_is_a_clean_error(self, tmp_path):
        # F2: no traceback out of the config validators for `validate` / `status`.
        locked = tmp_path / "locked"
        locked.mkdir()
        config = tmp_path / "c.json"
        config.write_text(
            json.dumps({"global": {"mirrors_dir": str(locked / "m" / "mirrors")}, "repos": []})
        )
        locked.chmod(0o000)
        try:
            for command in ("validate", "status"):
                result = CliRunner().invoke(main, [command, "-c", str(config)])
                assert result.exit_code == 1, result.output
                assert result.exception is None or isinstance(result.exception, SystemExit)
                assert "Traceback" not in result.output
                errors = [line for line in result.output.splitlines() if line.startswith("Error:")]
                assert len(errors) == 1 and str(locked / "m") in errors[0]
        finally:
            locked.chmod(0o700)

    def test_search_only_ancestor_import_all_dry_run(self, tmp_path):
        # G1: e.g. a root-owned 0711 /home on a shared host.
        import os

        import pytest

        from gitbit import fsutil

        if fsutil._SEARCH_FLAG == os.O_RDONLY:
            pytest.skip("no O_PATH/O_SEARCH in this Python (macOS Python < 3.12)")
        anc = tmp_path / "anc"
        (anc / "me").mkdir(parents=True)
        config = tmp_path / "c.json"
        config.write_text(
            json.dumps(
                {
                    "global": {"mirrors_dir": str(anc / "me" / "mirrors")},
                    "repos": [
                        {"name": "R", "source": "https://h/r.git", "dest": "https://h/d.git"}
                    ],
                }
            )
        )
        anc.chmod(0o311)
        try:
            result = CliRunner().invoke(main, ["import-all", "-c", str(config), "--dry-run"])
        finally:
            anc.chmod(0o700)
        assert result.exit_code == 0, result.output
        assert result.exception is None or isinstance(result.exception, SystemExit)
        assert (anc / "me" / "mirrors").is_dir()

    def test_inaccessible_ancestor_is_one_error_line(self, tmp_path):
        anc = tmp_path / "anc"
        (anc / "me" / "mirrors").mkdir(parents=True)
        config = _make_config_file(tmp_path)
        data = json.loads(open(config).read())
        data["global"]["mirrors_dir"] = str(anc / "me" / "mirrors")
        open(config, "w").write(json.dumps(data))
        with patch("gitbit.cli.load_config") as load:
            from gitbit.config import Config

            load.return_value = Config.model_validate(data)
            anc.chmod(0o000)
            try:
                result = CliRunner().invoke(main, ["import-all", "-c", config, "--dry-run"])
            finally:
                anc.chmod(0o700)
        assert result.exit_code == 1
        assert result.exception is None or isinstance(result.exception, SystemExit)
        errors = [line for line in result.output.splitlines() if line.startswith("Error:")]
        assert len(errors) == 1 and "Cannot use" in errors[0] and str(anc) in errors[0]


class TestInterruptedBatch:
    """Ctrl-C / SIGTERM during sync-all: state saved, exit 128 + signal."""

    @pytest.mark.parametrize("signum, code", [(2, 130), (15, 143)])
    def test_interrupted_sync_all_saves_state_and_exits_with_the_signal_code(
        self, tmp_path, signum: int, code: int
    ) -> None:
        import json
        import signal as _signal

        from gitbit import cancel

        config = _make_config_file(tmp_path)

        def interrupted_batch(*args, **kwargs):
            cancel.request(_signal.Signals(signum))
            return [
                RepoResult("RepoA", True, "ok"),
                RepoResult("RepoB", False, "interrupted before it started", interrupted=True),
            ]

        with patch("gitbit.cli.run_parallel", side_effect=interrupted_batch):
            result = CliRunner().invoke(main, ["sync-all", "-c", config])
        assert result.exit_code == code
        name = _signal.Signals(signum).name
        assert f"Interrupted ({name})" in result.output
        assert f"gitbit sync-all -c {config} --retry-failed" in result.output
        state = json.loads((tmp_path / "mirrors" / ".gitbit-state.json").read_text())
        assert state["repos"]["RepoA"]["last_sync_status"] == "success"
        assert state["repos"]["RepoB"]["last_sync_status"] == "interrupted"

    @pytest.mark.parametrize("dry_run", [False, True])
    def test_saved_note_only_when_something_was_saved(self, tmp_path, dry_run: bool) -> None:
        """Review of c778ed3: an interrupted --dry-run saves nothing, so it must not
        say that finished results were saved."""
        import signal as _signal

        from gitbit import cancel

        config = _make_config_file(tmp_path)

        def interrupted_batch(*args, **kwargs):
            cancel.request(_signal.SIGINT)
            return [RepoResult("RepoA", False, "interrupted", interrupted=True)]

        flags = ["--dry-run"] if dry_run else []
        with patch("gitbit.cli.run_parallel", side_effect=interrupted_batch):
            result = CliRunner().invoke(main, ["sync-all", "-c", config, *flags])
        assert result.exit_code == 130
        assert "Interrupted (SIGINT)." in result.output
        assert ("Finished results were saved" in result.output) is not dry_run

    @pytest.mark.parametrize("second", [2, 15, 1, 3])
    def test_a_signal_after_the_state_is_saved_cannot_change_the_exit_code(
        self, tmp_path, second: int
    ) -> None:
        """Lab (R6): a second Ctrl-C after the state was saved but before
        exit(130) ended gitbit by the signal (status -2): the handlers had been
        restored. Now the signals are ignored once the exit code is decided."""
        import os
        import signal as _signal
        import time

        from gitbit import cancel

        config = _make_config_file(tmp_path)
        # What the process had before gitbit's handlers (the default would end
        # it by the signal, and this test process with it): recorded instead.
        delivered: list[int] = []
        for sig in cancel.SIGNALS:
            _signal.signal(sig, lambda signum, frame: delivered.append(signum))

        def interrupted_batch(*args, **kwargs):
            cancel.request(_signal.SIGINT)
            return [RepoResult("RepoA", False, "interrupted", interrupted=True)]

        def echo_then_signal(text: str, err: bool = False) -> None:
            os.kill(os.getpid(), second)  # between "state saved" and sys.exit(130)
            time.sleep(0.05)  # Python runs signal handlers here

        with (
            patch("gitbit.cli.run_parallel", side_effect=interrupted_batch),
            patch("gitbit.cli._echo", side_effect=echo_then_signal),
        ):
            result = CliRunner().invoke(main, ["sync-all", "-c", config])
        assert result.exit_code == 130, result.exception
        assert delivered == []  # never reached the previous (default) handler
        for sig in cancel.SIGNALS:
            assert _signal.getsignal(sig) is _signal.SIG_IGN  # until the process exits

    def test_error_exit_without_an_interruption_is_kept(self, tmp_path) -> None:
        import signal as _signal

        config = _make_config_file(tmp_path)
        before = _signal.getsignal(_signal.SIGINT)
        with patch("gitbit.cli.run_parallel", side_effect=lambda *a, **k: [_fail()]):
            result = CliRunner().invoke(main, ["sync-all", "-c", config])
        assert result.exit_code == 1
        assert _signal.getsignal(_signal.SIGINT) is before

    def test_handlers_are_installed_only_around_the_batch(self, tmp_path) -> None:
        import signal as _signal

        config = _make_config_file(tmp_path)
        seen = {}

        def batch(*args, **kwargs):
            seen["handler"] = _signal.getsignal(_signal.SIGINT)
            return [_ok()]

        before = _signal.getsignal(_signal.SIGINT)
        with patch("gitbit.cli.run_parallel", side_effect=batch):
            assert CliRunner().invoke(main, ["sync-all", "-c", config]).exit_code == 0
        from gitbit import cancel

        assert seen["handler"] is cancel._handler
        assert _signal.getsignal(_signal.SIGINT) is before
