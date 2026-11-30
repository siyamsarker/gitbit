"""Tests for gitbit.state — load_state, save_state, record_results, get_failed_repos."""

from __future__ import annotations

import json
import logging
import os
import stat
from pathlib import Path
from unittest.mock import patch

from gitbit.state import get_failed_repos, load_state, record_results, save_state, state_path
from gitbit.sync import RepoResult

# ---------------------------------------------------------------------------
# load_state
# ---------------------------------------------------------------------------


class TestLoadState:
    def test_returns_empty_when_file_missing(self, tmp_path: Path) -> None:
        result = load_state(tmp_path / "nonexistent.json")
        assert result == {"repos": {}}

    def test_returns_data_when_file_valid(self, tmp_path: Path) -> None:
        state_file = tmp_path / "state.json"
        data = {
            "repos": {
                "RepoA": {
                    "last_sync_at": "2026-05-08T10:30:00",
                    "last_sync_status": "success",
                    "last_error": None,
                    "last_command": "sync-all",
                }
            }
        }
        state_file.write_text(json.dumps(data), encoding="utf-8")
        result = load_state(state_file)
        assert result == data

    def test_returns_empty_when_json_not_a_dict(self, tmp_path: Path) -> None:
        state_file = tmp_path / "state.json"
        state_file.write_text(json.dumps([1, 2, 3]), encoding="utf-8")
        result = load_state(state_file)
        assert result == {"repos": {}}

    def test_returns_empty_when_no_repos_key(self, tmp_path: Path, caplog) -> None:
        state_file = tmp_path / "state.json"
        state_file.write_text(json.dumps({"other": "value"}), encoding="utf-8")
        with caplog.at_level(logging.WARNING, logger="gitbit.state"):
            result = load_state(state_file)
        assert result == {"repos": {}}
        assert "unexpected format" in caplog.text.lower()

    def test_returns_empty_when_repos_not_a_dict(self, tmp_path: Path) -> None:
        state_file = tmp_path / "state.json"
        state_file.write_text(json.dumps({"repos": ["A"]}), encoding="utf-8")
        assert load_state(state_file) == {"repos": {}}

    def test_returns_empty_on_json_decode_error(self, tmp_path: Path, caplog) -> None:
        state_file = tmp_path / "state.json"
        state_file.write_text("not valid json!!!", encoding="utf-8")
        with caplog.at_level(logging.WARNING, logger="gitbit.state"):
            result = load_state(state_file)
        assert result == {"repos": {}}
        assert "state file" in caplog.text.lower()

    def test_legacy_credentials_in_last_error_are_redacted(self, tmp_path: Path) -> None:
        # gitbit <= 0.3.x stored raw git error output, which could contain
        # credentials embedded in remote URLs.
        state_file = tmp_path / "state.json"
        leaked = "fatal: unable to access 'https://oauth2:glpat-SECRET123@gitlab.example/g/p.git/'"
        data = {
            "repos": {
                "A": {"last_sync_status": "failed", "last_error": leaked},
                "B": {"last_sync_status": "success", "last_error": None},
                "C": "not-a-dict",
            }
        }
        state_file.write_text(json.dumps(data), encoding="utf-8")
        state = load_state(state_file)
        assert "glpat-SECRET123" not in state["repos"]["A"]["last_error"]
        assert "https://***@gitlab.example/g/p.git/" in state["repos"]["A"]["last_error"]
        assert state["repos"]["B"]["last_error"] is None
        assert state["repos"]["C"] == "not-a-dict"
        # Persisted on the next save.
        save_state(state, state_file)
        assert "glpat-SECRET123" not in state_file.read_text(encoding="utf-8")

    def test_legacy_token_as_url_user_name_is_redacted(self, tmp_path: Path) -> None:
        state_file = tmp_path / "state.json"
        leaked = "fatal: repository 'https://glpat-NOCOLON42@h/g/p.git/' not found"
        state_file.write_text(json.dumps({"repos": {"A": {"last_error": leaked}}}))
        assert load_state(state_file)["repos"]["A"]["last_error"] == (
            "fatal: repository 'https://***@h/g/p.git/' not found"
        )

    def test_legacy_registered_secret_in_last_error_is_redacted(self, tmp_path: Path) -> None:
        from gitbit.redact import register_secret

        register_secret("tok-registered-9876")
        state_file = tmp_path / "state.json"
        state_file.write_text(
            json.dumps({"repos": {"A": {"last_error": "bad token tok-registered-9876"}}}),
            encoding="utf-8",
        )
        assert load_state(state_file)["repos"]["A"]["last_error"] == "bad token ***"

    def test_returns_empty_on_oserror(self, tmp_path: Path, caplog) -> None:
        state_file = tmp_path / "state.json"
        state_file.write_text("{}", encoding="utf-8")
        with patch("gitbit.state.json.load", side_effect=OSError("permission denied")):
            with caplog.at_level(logging.WARNING, logger="gitbit.state"):
                result = load_state(state_file)
        assert result == {"repos": {}}
        assert "state file" in caplog.text.lower()


# ---------------------------------------------------------------------------
# save_state
# ---------------------------------------------------------------------------


class TestSaveState:
    def test_writes_correct_json(self, tmp_path: Path) -> None:
        state_file = tmp_path / "state.json"
        state = {"repos": {"RepoA": {"last_sync_status": "success"}}}
        save_state(state, state_file)
        loaded = json.loads(state_file.read_text(encoding="utf-8"))
        assert loaded == state

    def test_creates_parent_directories(self, tmp_path: Path) -> None:
        state_file = tmp_path / "nested" / "dir" / "state.json"
        save_state({"repos": {}}, state_file)
        assert state_file.exists()

    def test_no_tmp_file_leftover(self, tmp_path: Path) -> None:
        state_file = tmp_path / "state.json"
        save_state({"repos": {}}, state_file)
        tmp_file = state_file.with_suffix(".tmp")
        assert not tmp_file.exists()
        assert sorted(p.name for p in tmp_path.iterdir()) == ["state.json"]

    def test_file_and_new_directories_are_owner_only(self, tmp_path: Path) -> None:
        state_file = tmp_path / "home" / ".gitbit" / "state.json"
        old = os.umask(0o022)
        try:
            save_state({"repos": {}}, state_file)
        finally:
            os.umask(old)
        assert stat.S_IMODE(state_file.stat().st_mode) == 0o600
        assert stat.S_IMODE(state_file.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(state_file.parent.parent.stat().st_mode) == 0o700

    def test_planted_fixed_tmp_name_is_irrelevant(self, tmp_path: Path) -> None:
        # The old code always wrote '<state>.tmp' (O_TRUNC, following links).
        victim = tmp_path / "victim.txt"
        victim.write_text("original")
        (tmp_path / "state.tmp").symlink_to(victim)
        save_state({"repos": {}}, tmp_path / "state.json")
        assert victim.read_text() == "original"
        assert json.loads((tmp_path / "state.json").read_text()) == {"repos": {}}

    def test_symlinked_state_file_refused_and_target_unchanged(
        self, tmp_path: Path, caplog
    ) -> None:
        victim = tmp_path / "outside" / "victim.txt"
        victim.parent.mkdir()
        victim.write_text("original")
        state_file = tmp_path / "state.json"
        state_file.symlink_to(victim)
        with caplog.at_level(logging.ERROR, logger="gitbit.state"):
            save_state({"repos": {"A": {}}}, state_file)
        assert "symbolic link" in caplog.text
        assert victim.read_text() == "original"
        assert state_file.is_symlink()

    def test_state_directory_through_own_link_is_followed(self, tmp_path: Path) -> None:
        # e.g. $HOME -> /data/home: trusted links are resolved once.
        real = tmp_path / "real"
        real.mkdir()
        (tmp_path / ".gitbit").symlink_to(real, target_is_directory=True)
        save_state({"repos": {}}, tmp_path / ".gitbit" / "state.json")
        assert json.loads((real / "state.json").read_text()) == {"repos": {}}

    def test_state_directory_through_untrusted_link_refused(self, tmp_path: Path, caplog) -> None:
        outside = tmp_path / "outside"
        outside.mkdir()
        shared = tmp_path / "shared"
        shared.mkdir()
        (shared / ".gitbit").symlink_to(outside, target_is_directory=True)
        shared.chmod(0o777)  # anyone could have planted or replaced that link
        try:
            with caplog.at_level(logging.ERROR, logger="gitbit.state"):
                save_state({"repos": {}}, shared / ".gitbit" / "state.json")
        finally:
            shared.chmod(0o700)
        assert "writable by other users" in caplog.text
        assert list(outside.iterdir()) == []

    def test_oserror_is_logged_not_raised(self, tmp_path: Path, caplog) -> None:
        state_file = tmp_path / "state.json"
        with patch("gitbit.fsutil.os.fsync", side_effect=OSError("disk full")):
            with caplog.at_level(logging.ERROR, logger="gitbit.state"):
                # Should NOT raise
                save_state({"repos": {}}, state_file)
        assert "failed to save" in caplog.text.lower()


class TestOneWriterPerFile:
    """Audit F4: the state file belongs to one data directory, and every writer holds
    that directory's run lock, so save_state writes the whole state it is given."""

    def test_state_path_is_inside_the_data_directory(self, tmp_path: Path) -> None:
        assert state_path(str(tmp_path)) == tmp_path / ".gitbit-state.json"

    def test_the_whole_state_is_written(self, tmp_path: Path) -> None:
        path = state_path(str(tmp_path))
        save_state({"repos": {"Old": {"last_sync_status": "failed"}}}, path)
        state = load_state(path)
        record_results(state, [RepoResult("A", True, "ok")], "sync-all")
        save_state(state, path)
        repos = json.loads(path.read_text())["repos"]
        assert set(repos) == {"Old", "A"}
        save_state({"repos": {}}, path)  # nothing is merged in from the file
        assert json.loads(path.read_text()) == {"repos": {}}
        assert sorted(p.name for p in tmp_path.iterdir()) == [".gitbit-state.json"]


# ---------------------------------------------------------------------------
# record_results
# ---------------------------------------------------------------------------


class TestRecordResults:
    def test_success_result_written_correctly(self) -> None:
        state: dict = {"repos": {}}
        result = RepoResult(name="RepoA", success=True, message="ok")
        record_results(state, [result], "sync-all")
        entry = state["repos"]["RepoA"]
        assert entry["last_sync_status"] == "success"
        assert entry["last_error"] is None
        assert entry["last_command"] == "sync-all"
        assert "last_sync_at" in entry

    def test_failure_result_stores_error_message(self) -> None:
        state: dict = {"repos": {}}
        result = RepoResult(name="RepoB", success=False, message="clone failed")
        record_results(state, [result], "import-all")
        entry = state["repos"]["RepoB"]
        assert entry["last_sync_status"] == "failed"
        assert entry["last_error"] == "clone failed"
        assert entry["last_command"] == "import-all"

    def test_split_token_never_reaches_the_state_file(self, tmp_path: Path) -> None:
        from gitbit.redact import register_secret
        from tests.test_redact import SPLIT_TOKEN, SPLITS, assert_no_token

        register_secret(SPLIT_TOKEN)
        state: dict = {"repos": {}}
        results = [RepoResult(f"R{i}", False, f"fail {s}") for i, s in enumerate(SPLITS)]
        record_results(state, results, "sync-all")
        path = tmp_path / "state.json"
        save_state(state, path)
        assert_no_token(path.read_text())
        path.write_text(json.dumps({"repos": {"Old": {"last_error": SPLITS[0]}}}))
        assert_no_token(load_state(path)["repos"]["Old"]["last_error"])

    def test_error_message_is_sanitised(self, tmp_path: Path) -> None:
        """S10(b): stored errors (and old ones read back) carry no terminal sequences."""
        from tests.test_redact import PAYLOAD, assert_clean

        state: dict = {"repos": {}}
        record_results(state, [RepoResult("R", False, f"fail {PAYLOAD}")], "sync-all")
        assert state["repos"]["R"]["last_error"] == "fail linkred"
        path = tmp_path / "state.json"
        path.write_text(json.dumps({"repos": {"Old": {"last_error": PAYLOAD}}}))
        assert_clean(load_state(path)["repos"]["Old"]["last_error"])

    def test_overwrites_existing_entry(self) -> None:
        state: dict = {
            "repos": {
                "RepoA": {
                    "last_sync_at": "2026-01-01T00:00:00",
                    "last_sync_status": "failed",
                    "last_error": "old error",
                    "last_command": "sync-all",
                }
            }
        }
        result = RepoResult(name="RepoA", success=True, message="ok")
        record_results(state, [result], "sync-all")
        assert state["repos"]["RepoA"]["last_sync_status"] == "success"
        assert state["repos"]["RepoA"]["last_error"] is None

    def test_multiple_results_all_written(self) -> None:
        state: dict = {"repos": {}}
        results = [
            RepoResult(name="R1", success=True, message="ok"),
            RepoResult(name="R2", success=False, message="err"),
            RepoResult(name="R3", success=True, message="ok"),
        ]
        record_results(state, results, "export-all")
        assert len(state["repos"]) == 3
        assert state["repos"]["R1"]["last_sync_status"] == "success"
        assert state["repos"]["R2"]["last_sync_status"] == "failed"
        assert state["repos"]["R3"]["last_sync_status"] == "success"

    def test_empty_results_leaves_state_unchanged(self) -> None:
        state: dict = {"repos": {"existing": {"last_sync_status": "success"}}}
        record_results(state, [], "sync-all")
        assert list(state["repos"].keys()) == ["existing"]

    def test_sets_last_sync_at_timestamp(self) -> None:
        state: dict = {"repos": {}}
        result = RepoResult(name="R1", success=True, message="ok")
        record_results(state, [result], "sync-all")
        ts = state["repos"]["R1"]["last_sync_at"]
        # Should parse as ISO-8601 without error
        from datetime import datetime

        parsed = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%S")
        assert parsed is not None


# ---------------------------------------------------------------------------
# get_failed_repos
# ---------------------------------------------------------------------------


class TestGetFailedRepos:
    def test_returns_failed_repo_names(self) -> None:
        state = {
            "repos": {
                "RepoA": {"last_sync_status": "success"},
                "RepoB": {"last_sync_status": "failed"},
                "RepoC": {"last_sync_status": "failed"},
            }
        }
        failed = get_failed_repos(state)
        assert failed == ["RepoB", "RepoC"]

    def test_returns_empty_when_no_failures(self) -> None:
        state = {
            "repos": {
                "RepoA": {"last_sync_status": "success"},
                "RepoB": {"last_sync_status": "success"},
            }
        }
        assert get_failed_repos(state) == []

    def test_skips_non_dict_entries(self) -> None:
        state = {
            "repos": {
                "RepoA": "not-a-dict",
                "RepoB": {"last_sync_status": "failed"},
            }
        }
        failed = get_failed_repos(state)
        assert failed == ["RepoB"]

    def test_empty_state_returns_empty_list(self) -> None:
        assert get_failed_repos({"repos": {}}) == []

    def test_preserves_insertion_order(self) -> None:
        state = {
            "repos": {
                "C": {"last_sync_status": "failed"},
                "A": {"last_sync_status": "failed"},
                "B": {"last_sync_status": "failed"},
            }
        }
        failed = get_failed_repos(state)
        assert failed == ["C", "A", "B"]


class TestInterrupted:
    def test_interrupted_results_are_recorded_and_retried(self) -> None:
        from gitbit.state import get_failed_repos, record_results
        from gitbit.sync import RepoResult

        state: dict = {"repos": {}}
        record_results(
            state,
            [
                RepoResult("a", True, "ok"),
                RepoResult("b", False, "boom"),
                RepoResult("c", False, "interrupted", interrupted=True),
            ],
            "migrate",
        )
        statuses = {k: v["last_sync_status"] for k, v in state["repos"].items()}
        assert statuses == {"a": "success", "b": "failed", "c": "interrupted"}
        assert get_failed_repos(state) == ["b", "c"]
