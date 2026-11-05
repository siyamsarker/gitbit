"""
Integrity checks for GitLab project export archives (.tar.gz).

check_archive() reads the whole archive once, in streaming mode:

  - the whole gzip stream is decompressed with the gzip module, which checks
    the CRC32 and length trailer at the end — tarfile's own streaming reader
    does NOT check the CRC, so corruption inside file data would go unnoticed,
  - the archive must contain GitLab's VERSION marker file,
  - the git bundles of the repository and the wiki are copied to temporary
    files and their refs listed with `git bundle list-heads`.

Nothing is ever extracted to a path taken from the archive, so a malicious
archive cannot write outside the temporary files gitbit creates itself.
"""

from __future__ import annotations

import gzip
import os
import posixpath
import shutil
import tarfile
import tempfile
import zlib
from dataclasses import dataclass, field

from . import git_ops
from .exceptions import MigrationError

_BUNDLES = {"project.bundle": "repo", "project.wiki.bundle": "wiki"}


@dataclass
class ArchiveInfo:
    """What check_archive() found in an export archive.

    Attributes:
        version:    Content of the archive's VERSION file (export format version).
        repo_refs:  {refname: sha} from project.bundle; empty if the project
                    repository is empty (GitLab then omits the bundle).
        wiki_refs:  {refname: sha} from project.wiki.bundle; empty if absent.
        members:    Number of entries in the archive.
        newest_mtime: Latest modification time of any file in the archive
                    (Unix time, set by the GitLab server when it wrote the export).
    """

    version: str
    repo_refs: dict[str, str] = field(default_factory=dict)
    wiki_refs: dict[str, str] = field(default_factory=dict)
    members: int = 0
    newest_mtime: float = 0.0


def _bundle_heads(path: str) -> dict[str, str]:
    """Return {refname: sha} listed by `git bundle list-heads` (HEAD excluded)."""
    out = git_ops._run_command(["git", "bundle", "list-heads", "--", path], timeout=600).stdout
    refs: dict[str, str] = {}
    for line in out.splitlines():
        sha, _, name = line.partition(" ")
        if name.startswith("refs/"):
            refs[name] = sha
    return refs


def check_archive(path: str) -> ArchiveInfo:
    """Fully read and validate an export archive.

    Raises:
        MigrationError: If the archive is unreadable, truncated, corrupt, or
                        does not look like a GitLab project export.
    """
    version: str | None = None
    bundles: dict[str, str] = {}
    members = 0
    newest = 0.0
    tmpdir = tempfile.mkdtemp(prefix="gitbit-archive-")
    try:
        try:
            with gzip.open(path, "rb") as gz, tarfile.open(fileobj=gz, mode="r|") as tar:
                for member in tar:
                    members += 1
                    name = posixpath.normpath(member.name.lstrip("./")) if member.name else ""
                    fh = tar.extractfile(member) if member.isfile() else None
                    if fh is None:
                        continue
                    newest = max(newest, float(member.mtime))
                    if name == "VERSION":
                        version = fh.read(64).decode("utf-8", "replace").strip()
                    elif name in _BUNDLES:
                        target = os.path.join(tmpdir, _BUNDLES[name] + ".bundle")
                        with open(target, "wb") as out:
                            shutil.copyfileobj(fh, out, 4 * 1024 * 1024)
                        bundles[_BUNDLES[name]] = target
                    else:
                        # Read (and discard) every byte so gzip integrity is checked.
                        while fh.read(4 * 1024 * 1024):
                            pass
                # Drain to EOF so GzipFile verifies the CRC32/length trailer.
                while gz.read(4 * 1024 * 1024):
                    pass
        except (tarfile.TarError, OSError, EOFError, zlib.error) as e:
            raise MigrationError(f"Export archive {path} is corrupt or truncated: {e}") from e
        if version is None:
            raise MigrationError(f"Export archive {path} has no VERSION file; not a GitLab export")
        return ArchiveInfo(
            version=version,
            repo_refs=_bundle_heads(bundles["repo"]) if "repo" in bundles else {},
            wiki_refs=_bundle_heads(bundles["wiki"]) if "wiki" in bundles else {},
            members=members,
            newest_mtime=newest,
        )
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
