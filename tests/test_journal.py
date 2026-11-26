"""Tests for gitbit.journal (the per-project migration journal)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from gitbit.journal import Journal, journal_path, load_journal, save_journal


def _write(tmp_path: Path, data: object) -> None:
    path = Path(journal_path(str(tmp_path), "p"))
    path.parent.mkdir(mode=0o700, exist_ok=True)
    path.write_text(json.dumps(data))


class TestLoad:
    def test_missing_journal(self, tmp_path: Path) -> None:
        assert load_journal(str(tmp_path), "p") is None

    def test_round_trip_and_unknown_keys(self, tmp_path: Path) -> None:
        directory = tmp_path / "journal"
        directory.mkdir(mode=0o700)
        journal = Journal("p", "g/p", "g/p", stages=["snapshot"], imported={"5": "t"})
        save_journal(str(directory), journal)
        data = json.loads((directory / "p.json").read_text())
        data["from_a_newer_gitbit"] = 1
        (directory / "p.json").write_text(json.dumps(data))
        loaded = load_journal(str(tmp_path), "p")
        assert loaded is not None and loaded.imported == {"5": "t"} and loaded.done("snapshot")

    @pytest.mark.parametrize(
        "data",
        [
            [],
            {"version": 99, "name": "p", "source_path": "g/p", "target_path": "g/p"},
            {"version": 1, "name": "p"},  # required fields missing
            {"version": 1, "name": "p", "source_path": "a", "target_path": "a", "stages": "x"},
            {"version": 1, "name": "p", "source_path": "a", "target_path": "a", "imported": []},
            {"version": 1, "name": "p", "source_path": "a", "target_path": "a", "uploads": "1"},
            {"version": 1, "name": "p", "source_path": "a", "target_path": "a", "uploads": ["1"]},
            {"version": 1, "name": "p", "source_path": "a", "target_path": "a", "uploads": [True]},
            # dest_name is sent to the server as the project's name: a string or null.
            {"version": 1, "name": "p", "source_path": "a", "target_path": "a", "dest_name": 5},
            {"version": 1, "name": "p", "source_path": "a", "target_path": "a", "dest_name": []},
        ],
    )
    def test_wrong_shape_is_ignored(self, tmp_path: Path, data: object, caplog) -> None:
        _write(tmp_path, data)
        assert load_journal(str(tmp_path), "p") is None
        assert "Ignoring unreadable migration journal" in caplog.text

    def test_symlinked_journal_is_ignored(self, tmp_path: Path) -> None:
        target = tmp_path / "elsewhere.json"
        target.write_text(json.dumps({"version": 1, "name": "p"}))
        (tmp_path / "journal").mkdir()
        (tmp_path / "journal" / "p.json").symlink_to(target)
        assert load_journal(str(tmp_path), "p") is None


class TestOwnership:
    def test_owns_needs_the_same_id_and_created_at(self) -> None:
        journal = Journal("p", "g/p", "g/p")
        journal.record_import({"id": 7, "created_at": "2026-01-01T00:00:00Z"})
        assert journal.owns({"id": 7, "created_at": "2026-01-01T00:00:00Z"})
        assert not journal.owns({"id": 7, "created_at": "2026-02-02T00:00:00Z"})
        assert not journal.owns({"id": 8, "created_at": "2026-01-01T00:00:00Z"})
        assert not journal.owns(None)
        journal.record_import({"id": 9})  # a server that sends no created_at
        assert not journal.owns({"id": 9, "created_at": "anything"})  # both must match
        journal.record_import({"id": 10, "created_at": "t"})
        assert not journal.owns({"id": 10})

    def test_error_text_is_cleaned_when_saved(self, tmp_path: Path) -> None:
        from gitbit.redact import register_secret

        register_secret("glpat-journal-SECRET-1")
        journal = Journal("p", "g/p", "g/p", error="failed: glpat-journal-SECRET-1 \x1b]8;;x\x07")
        save_journal(str(tmp_path), journal)
        text = (tmp_path / "p.json").read_text()
        assert "glpat-journal-SECRET-1" not in text and "\\u001b" not in text
