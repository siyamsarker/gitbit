"""Tests for the packaging metadata in pyproject.toml."""

from __future__ import annotations

import tomllib
from pathlib import Path

PYPROJECT = tomllib.loads((Path(__file__).parent.parent / "pyproject.toml").read_text())


def test_license_is_a_pep_639_expression() -> None:
    """The license table and License classifiers are deprecated since setuptools 77."""
    project = PYPROJECT["project"]
    assert project["license"] == "MIT"
    assert project["license-files"] == ["LICENSE"]
    assert not [c for c in project["classifiers"] if c.startswith("License ::")]


def test_build_backend_is_bounded() -> None:
    """setuptools 77 is the first release with PEP 639; the range stops before the
    next major release after the locked one (requirements/dev.txt)."""
    assert PYPROJECT["build-system"]["requires"] == ["setuptools>=77.0.3,<85"]
    lock = (Path(__file__).parent.parent / "requirements" / "dev.txt").read_text()
    assert "\nsetuptools==84." in lock
