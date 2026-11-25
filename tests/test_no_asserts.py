"""S10(c): the package never relies on `assert` at runtime.

`python -O` strips assert statements, so a check written as one would
silently disappear; runtime checks raise GitMirrorError subclasses instead.
"""

from __future__ import annotations

import ast
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[1] / "gitbit"


def test_no_assert_statements_in_the_package() -> None:
    found = []
    for path in sorted(PACKAGE.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        found += [
            f"{path.name}:{node.lineno}" for node in ast.walk(tree) if isinstance(node, ast.Assert)
        ]
    assert len(list(PACKAGE.rglob("*.py"))) > 10  # really scanned the package
    assert found == []
