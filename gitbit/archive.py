"""
Integrity checks for GitLab project export archives (.tar.gz).

check_archive() reads the whole archive once, in streaming mode:

  - the whole gzip stream is decompressed with the gzip module, which checks
    the CRC32 and length trailer at the end — tarfile's own streaming reader
    does NOT check the CRC, so corruption inside file data would go unnoticed,
  - the archive must contain GitLab's VERSION marker file,
  - the refs of the repository's and the wiki's git bundle are read from
    the bundle header in the stream (_bundle_refs), and the rest of each
    bundle is read too, so the gzip check covers it.

Nothing is written to disk: no member is extracted or copied (neither to the
system temp folder nor anywhere else), so a full disk cannot make a good
archive look corrupt, and a malicious archive cannot write anywhere. Nor can
it make gitbit hold much of it in memory: tar metadata headers are capped
and sparse members refused before tarfile reads them (_BoundedTarInfo), and
a bundle header is capped (_bundle_refs).

Bundle header
-------------
The format is git's (https://git-scm.com/docs/gitformat-bundle):

    bundle       = signature *capability *prerequisite *reference LF pack
    signature    = "# v2 git bundle" LF / "# v3 git bundle" LF
    capability   = "@" key ["=" value] LF          ; v3 only
    prerequisite = "-" obj-id SP comment LF
    reference    = obj-id SP refname LF

_bundle_refs() reads it as git's bundle.c read_bundle_header_fd() does, so
it returns what `git bundle list-heads` printed (gitbit 0.5 ran that command):
trailing whitespace is trimmed from each line; after the object ID (40 hex
digits, or 64 with "@object-format=sha256") comes one whitespace character
and the refname; a prerequisite may stop after its object ID. git knows two
capabilities, object-format (sha1, sha256) and filter, and aborts on any
other ("unknown capabilities cause git bundle to abort"); so does gitbit.
Object IDs are reported in lower case, as git prints them. Unlike git, a
header that ends without its empty line is refused (a real bundle always
has one: the pack follows it). The header is capped (_HEADER_MAX, _LINE_MAX),
so a hostile archive cannot make gitbit hold an unbounded amount of it.
"""

from __future__ import annotations

import gzip
import posixpath
import tarfile
import zlib
from dataclasses import dataclass, field
from typing import IO, Any, NoReturn

from .exceptions import MigrationError

_BUNDLES = {"project.bundle": "repo", "project.wiki.bundle": "wiki"}
_CHUNK = 4 * 1024 * 1024

_SIGNATURES = {b"# v2 git bundle\n": 2, b"# v3 git bundle\n": 3}
# Hex digits of an object ID for each @object-format git accepts (hash_algo_by_name).
_OID_HEX = {b"sha1": 40, b"sha256": 64}
_HEX = frozenset(b"0123456789abcdefABCDEF")
# git's isspace() (git-compat-util.h, GIT_SPACE in ctype.c): \t \n \r and space only.
_GIT_SPACE = b" \t\n\r"
# Longest header line, and largest header, read. GitLab bundles every ref of
# the repository, merge request and keep-around refs included. A
# 'refs/keep-around/<sha>' line is 99 bytes, so 128 MiB is about 1.3 million
# such refs, far beyond real repositories. The refs read are kept in memory
# (a review measured about 570 MB peak for a full 128 MiB header), once per
# project migrated in parallel, so the cap keeps a hostile header from using
# unbounded memory. A larger header is refused as too large to check.
_LINE_MAX = 64 * 1024
_HEADER_MAX = 128 * 1024 * 1024

# Tar metadata members (see _BoundedTarInfo): GNU long name and long link, and
# pax extended headers (also Solaris's). tarfile reads each one whole into
# memory, whatever size its header declares. Those of a GitLab export hold a
# path or a few attributes; larger ones are refused before tarfile reads them.
# tarfile also handles each one by recursion, so a long chain of them before a
# member ends in RecursionError; more than a few are refused. A pax global
# header (XGLTYPE) is refused outright: its records stay in one dict for the
# whole archive, so many small ones between members would still add up.
_META_TYPES = (
    tarfile.GNUTYPE_LONGNAME,
    tarfile.GNUTYPE_LONGLINK,
    tarfile.XHDTYPE,
    tarfile.SOLARIS_XHDTYPE,
)
_META_MAX = 64 * 1024
_META_CHAIN_MAX = 8
_CHAIN_ATTR = "_gitbit_metadata_chain"  # set on the TarFile being read
# Starts the text of every HeaderError _BoundedTarInfo raises. tarfile may wrap
# it (SubsequentHeaderError, ReadError) but keeps the text, so check_archive
# finds it there and reports the archive as not a GitLab export.
_NOT_GITLAB = "not a GitLab export: "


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


class _BoundedTarInfo(tarfile.TarInfo):
    """TarInfo that refuses what tarfile would read without bound, before it reads it.

    tarfile calls _proc_member() on every header block it has just parsed,
    before reading anything that follows it, and builds the header after a
    metadata member with this same class, so chains are checked too
    (Python 3.11 to 3.14: TarInfo.fromtarfile / _fromtarfile). Refused, with
    HeaderError (a TarError, so check_archive reports the archive as unusable;
    not one of its subclasses, which TarFile.next() may read as the end of the
    archive):

      - a pax global header (XGLTYPE), whatever its size,
      - a metadata member (_META_TYPES) larger than _META_MAX,
      - more than _META_CHAIN_MAX metadata members in a row,
      - a sparse member: GNU's old format ('S', whose map tarfile reads
        block by block without limit) and the pax formats GNU.sparse.* (1.0
        reads its map from the data without limit). GitLab writes none.
    """

    def _proc_member(self, archive: tarfile.TarFile) -> tarfile.TarInfo:
        if self.type == tarfile.XGLTYPE:
            _refuse("global pax header")
        if self.type in _META_TYPES:
            if self.size > _META_MAX:
                _refuse(
                    f"tar metadata header of {self.size} bytes, over gitbit's limit of "
                    f"{_META_MAX}"
                )
            chain = getattr(archive, _CHAIN_ATTR, 0) + 1
            if chain > _META_CHAIN_MAX:
                _refuse(f"more than {_META_CHAIN_MAX} tar metadata headers in a row")
            setattr(archive, _CHAIN_ATTR, chain)
        else:
            setattr(archive, _CHAIN_ATTR, 0)
        if self.type == tarfile.GNUTYPE_SPARSE:
            _refuse("sparse member")
        # Not in typeshed (a private method of every supported Python).
        member: tarfile.TarInfo = super()._proc_member(archive)  # type: ignore[misc]
        return member

    def _proc_gnusparse_00(self, *args: Any, **kwargs: Any) -> NoReturn:
        _refuse("sparse member")

    def _proc_gnusparse_01(self, *args: Any, **kwargs: Any) -> NoReturn:
        _refuse("sparse member")

    def _proc_gnusparse_10(self, *args: Any, **kwargs: Any) -> NoReturn:
        _refuse("sparse member")


def _refuse(reason: str) -> NoReturn:
    raise tarfile.HeaderError(_NOT_GITLAB + reason)


def _bundle_refs(fh: IO[bytes], where: str) -> dict[str, str]:
    """Read a bundle header from `fh`; return {refname: sha} of its refs/ entries.

    HEAD (and any other name outside refs/) is left out. Only the header is
    read; the caller reads the rest. See "Bundle header" in the module docstring.

    Raises:
        MigrationError: If the signature is unknown, a header line or
                        capability is not valid, the header ends before its
                        empty line or has a line over _LINE_MAX (not a valid
                        bundle), or it is over _HEADER_MAX (too large to check).
    """

    def invalid(reason: str) -> MigrationError:
        return MigrationError(f"{where} is not a valid git bundle ({reason}); not a valid export")

    total = 0

    def line() -> bytes:
        nonlocal total
        data = fh.readline(_LINE_MAX + 1)
        total += len(data)
        if len(data) > _LINE_MAX:
            raise invalid(f"header line longer than {_LINE_MAX} bytes")
        if total > _HEADER_MAX:
            raise MigrationError(
                f"{where}: the repository's bundle lists more refs than gitbit reads (header "
                f"over {_HEADER_MAX // 2**20} MiB); this project is too large for gitbit's "
                "archive check"
            )
        return data

    version = _SIGNATURES.get(line())
    if version is None:
        raise invalid("unknown signature; expected '# v2 git bundle' or '# v3 git bundle'")
    hex_len = _OID_HEX[b"sha1"]  # git's default without @object-format
    refs: dict[str, str] = {}
    while True:
        raw = line()
        if not raw:
            raise invalid("the header ends before its empty line")
        if raw == b"\n":
            return refs
        text = raw.rstrip(_GIT_SPACE)
        if version == 3 and text.startswith(b"@"):
            key, equals, value = text[1:].partition(b"=")
            if key == b"object-format" and value in _OID_HEX:
                hex_len = _OID_HEX[value]
            elif key != b"filter" or not equals:
                raise invalid(f"unknown capability {text[1:80]!r}")
            continue
        prerequisite = text.startswith(b"-")
        if prerequisite:
            text = text[1:]
        oid, rest = text[:hex_len], text[hex_len:]
        if (
            len(oid) != hex_len
            or not _HEX.issuperset(oid)
            or (rest and rest[0] not in _GIT_SPACE)
            or (not prerequisite and not rest)
        ):
            raise invalid(f"unrecognised header line {raw[:120]!r}")
        if not prerequisite:
            name = rest[1:].decode("utf-8", "replace")
            if name.startswith("refs/"):
                refs[name] = oid.decode("ascii").lower()


def check_archive(path: str) -> ArchiveInfo:
    """Fully read and validate an export archive.

    Raises:
        MigrationError: If the archive is unreadable, truncated, corrupt, or
                        does not look like a GitLab project export.
    """
    version: str | None = None
    refs: dict[str, dict[str, str]] = {}
    members = 0
    newest = 0.0
    try:
        with (
            gzip.open(path, "rb") as gz,
            tarfile.open(fileobj=gz, mode="r|", tarinfo=_BoundedTarInfo) as tar,
        ):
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
                    refs[_BUNDLES[name]] = _bundle_refs(fh, f"{name} in export archive {path}")
                # Read (and discard) every remaining byte so gzip integrity is checked.
                while fh.read(_CHUNK):
                    pass
            # Drain to EOF so GzipFile verifies the CRC32/length trailer.
            while gz.read(_CHUNK):
                pass
    except (tarfile.TarError, OSError, EOFError, zlib.error) as e:
        refused = str(e).partition(_NOT_GITLAB)[2]
        if isinstance(e, tarfile.TarError) and refused:
            raise MigrationError(f"Export archive {path} is not a GitLab export ({refused})") from e
        raise MigrationError(f"Export archive {path} is corrupt or truncated: {e}") from e
    if version is None:
        raise MigrationError(f"Export archive {path} has no VERSION file; not a GitLab export")
    return ArchiveInfo(
        version=version,
        repo_refs=refs.get("repo", {}),
        wiki_refs=refs.get("wiki", {}),
        members=members,
        newest_mtime=newest,
    )
