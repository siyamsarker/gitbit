"""Coverage.py plugin: leave out code that cannot run on this platform.

gitbit waits for a child's exit without reaping it with kqueue where
select.kqueue exists (macOS, BSD) and with waitid(WNOWAIT) elsewhere (Linux);
cancel.wait_exit() chooses by `hasattr(select, "kqueue")`. Only one of the two
paths can run on a given machine, so the 100% coverage gate excludes the
other one, keyed on exactly that guard:

    # pragma: with kqueue      excluded where select has no kqueue (Linux)
    # pragma: without kqueue   excluded where select has kqueue (macOS, BSD)

On a `def` line the pragma excludes the whole function. Nothing else is
excluded, and on each platform the path that can run is measured. Enabled
by `plugins` in pyproject.toml ([tool.coverage.run]).
"""

from __future__ import annotations

import select
from typing import Any

from coverage import CoveragePlugin

# Regexes added to coverage's exclude_lines on this platform.
WITH_KQUEUE = r"#\s*pragma: with kqueue\b"
WITHOUT_KQUEUE = r"#\s*pragma: without kqueue\b"


def excluded_here() -> str:
    """The pragma of the path that cannot run on this platform."""
    return WITHOUT_KQUEUE if hasattr(select, "kqueue") else WITH_KQUEUE


class PlatformExclusions(CoveragePlugin):  # type: ignore[misc]
    """A configurer plugin: adds excluded_here() to report:exclude_lines."""

    def configure(self, config: Any) -> None:
        lines = list(config.get_option("report:exclude_lines"))
        lines.append(excluded_here())
        config.set_option("report:exclude_lines", lines)


def coverage_init(reg: Any, options: Any) -> None:
    """Coverage.py's plugin entry point."""
    reg.add_configurer(PlatformExclusions())
