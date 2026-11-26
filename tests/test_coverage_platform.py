"""The platform exclusions of the coverage gate (tests/coverage_platform.py) stay precise."""

from __future__ import annotations

import select
from pathlib import Path
from typing import Any

import pytest
from coverage.python import PythonParser

from gitbit import cancel
from tests import coverage_platform

CANCEL = Path(cancel.__file__)


def _excluded(regex: str) -> set[int]:
    """Statement lines of gitbit/cancel.py that `regex` excludes."""
    parser = PythonParser(filename=str(CANCEL), exclude=regex)
    parser.parse_source()
    return set(parser.raw_statements) & set(parser.excluded)


def _lines_of(text: str) -> set[int]:
    lines = CANCEL.read_text().splitlines()
    return {n for n, line in enumerate(lines, 1) if text in line}


def test_the_running_platform_excludes_only_the_path_it_cannot_run() -> None:
    import sys

    expected = {
        "darwin": coverage_platform.WITHOUT_KQUEUE,  # macOS has kqueue
        "linux": coverage_platform.WITH_KQUEUE,  # Linux has none
    }
    if sys.platform not in expected:
        pytest.skip(f"no expectation for {sys.platform}")
    assert coverage_platform.excluded_here() == expected[sys.platform]
    assert hasattr(select, "kqueue") is (sys.platform == "darwin")


def test_without_kqueue_excludes_only_the_waitid_call() -> None:
    assert _excluded(coverage_platform.WITHOUT_KQUEUE) == _lines_of(
        "return _wait_exit_waitid(process, timeout)"
    )


def test_with_kqueue_excludes_the_kqueue_function_and_its_call_only() -> None:
    excluded = _excluded(coverage_platform.WITH_KQUEUE)
    source = CANCEL.read_text().splitlines()
    start = min(_lines_of("def _wait_exit_kqueue("))
    end = min(_lines_of("def _wait_exit_waitid("))
    body = {n for n in range(start, end) if source[n - 1].strip()}
    call = _lines_of("return _wait_exit_kqueue(process, timeout)")
    assert call <= excluded and start in excluded
    assert excluded <= body | call  # nothing outside the kqueue path
    assert _lines_of("queue.close()") <= excluded


def test_plugin_adds_the_exclusion_to_the_configuration() -> None:
    class Config:
        def __init__(self) -> None:
            self.options: dict[str, Any] = {"report:exclude_lines": ["# pragma: no cover"]}

        def get_option(self, name: str) -> Any:
            return self.options[name]

        def set_option(self, name: str, value: Any) -> None:
            self.options[name] = value

    registered: list[Any] = []
    reg = type("Reg", (), {"add_configurer": lambda self, plugin: registered.append(plugin)})()
    coverage_platform.coverage_init(reg, {})
    config = Config()
    registered[0].configure(config)
    assert config.options["report:exclude_lines"] == [
        "# pragma: no cover",
        coverage_platform.excluded_here(),
    ]


@pytest.mark.parametrize("regex", [coverage_platform.WITH_KQUEUE, coverage_platform.WITHOUT_KQUEUE])
def test_no_other_gitbit_module_uses_the_platform_pragmas(regex: str) -> None:
    import re

    package = CANCEL.parent
    users = [p.name for p in package.glob("*.py") if re.search(regex, p.read_text())]
    assert users == ["cancel.py"]
