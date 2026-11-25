"""bandit `# nosec` justifications must point at code that exists."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

SOURCES = sorted((Path(__file__).parent.parent / "gitbit").glob("*.py"))


@pytest.mark.parametrize("path", SOURCES, ids=lambda p: p.name)
def test_nosec_references_name_existing_functions(path: Path) -> None:
    """A '# nosec ... see name()' comment names a function defined in the same module."""
    source = path.read_text()
    for line in source.splitlines():
        if "# nosec" in line:
            for name in re.findall(r"see (\w+)\(\)", line):
                assert f"def {name}(" in source, f"{path.name}: {line.strip()}"
