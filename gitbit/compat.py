"""
GitLab export/import version compatibility.

GitLab documents the rule for file-based project export/import (and Direct
Transfer) as: the destination must run the same version as the source or a
newer one, and may be at most TWO MINOR versions ahead of it — counting across
major releases (destination 13.0 accepts exports from 13.0, 12.10 and 12.9).
Source: https://docs.gitlab.com/user/project/settings/import_export/

Counting across a major release requires the last minor version of each
major series. Versions outside this table are treated as UNKNOWN and rejected
(fail closed) rather than guessed.
"""

from __future__ import annotations

from typing import Optional

from .gitlab_api import Version

# Last minor release of each GitLab major version.
LAST_MINOR: dict[int, int] = {
    8: 17,
    9: 5,
    10: 8,
    11: 11,
    12: 10,
    13: 12,
    14: 10,
    15: 11,
    16: 11,
    17: 11,
    18: 11,
}

MAX_MINOR_DISTANCE = 2


def minor_distance(src: Version, dst: Version) -> Optional[int]:
    """Number of minor releases from src to dst (negative if dst is older).

    Returns None when the distance crosses a major series not in LAST_MINOR.
    """
    if src.major == dst.major:
        return dst.minor - src.minor
    if dst.major < src.major:
        return -1
    if any(major not in LAST_MINOR for major in range(src.major, dst.major)):
        return None
    distance = LAST_MINOR[src.major] - src.minor + 1  # up to and including <src.major+1>.0
    for major in range(src.major + 1, dst.major):
        distance += LAST_MINOR[major] + 1
    return distance + dst.minor


def check_compatibility(src: Version, dst: Version) -> Optional[str]:
    """Return None if an export from src can be imported into dst, else the reason."""
    if dst < src:
        return (
            f"destination GitLab {dst} is older than source {src}; GitLab cannot import "
            "exports from a newer version"
        )
    distance = minor_distance(src, dst)
    if distance is None:
        return (
            f"cannot determine the release distance between {src} and {dst} "
            "(unknown major series); refusing to guess"
        )
    if distance > MAX_MINOR_DISTANCE:
        return (
            f"destination GitLab {dst} is {distance} minor versions ahead of source {src}; "
            f"GitLab supports at most {MAX_MINOR_DISTANCE}. Upgrade the source server along "
            "GitLab's upgrade path (or run the destination at a matching version) first"
        )
    return None
