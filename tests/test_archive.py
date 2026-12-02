"""Tests for gitbit.archive using real tar.gz archives and real git bundles."""

from __future__ import annotations

import gzip
import io
import os
import subprocess
import tarfile
from pathlib import Path
from typing import Any

import pytest

from gitbit.archive import check_archive
from gitbit.exceptions import MigrationError

_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@e",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@e",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, env=_ENV, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture()
def bundle(tmp_path: Path) -> tuple[Path, str]:
    work = tmp_path / "w"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    _git(work, "commit", "-q", "--allow-empty", "-m", "c")
    _git(work, "tag", "v1")
    path = tmp_path / "project.bundle"
    _git(work, "bundle", "create", str(path), "--all")
    return path, _git(work, "rev-parse", "HEAD")


def _make_archive(path: Path, files: dict[str, bytes], prefix: str = "./") -> None:
    with tarfile.open(path, "w:gz") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(prefix + name)
            info.size = len(data)
            info.mtime = 1_800_000_000
            tar.addfile(info, io.BytesIO(data))
        d = tarfile.TarInfo(prefix + "tree")
        d.type = tarfile.DIRTYPE
        tar.addfile(d)


class TestCheckArchive:
    def test_reads_version_bundles_and_mtime(self, tmp_path: Path, bundle) -> None:
        bundle_path, sha = bundle
        data = bundle_path.read_bytes()
        archive = tmp_path / "e.tar.gz"
        _make_archive(
            archive,
            {
                "VERSION": b"0.2.4\n",
                "project.bundle": data,
                "project.wiki.bundle": data,
                "tree/project.json": b"{}",
            },
        )
        info = check_archive(str(archive))
        assert info.version == "0.2.4"
        assert info.repo_refs == {"refs/heads/main": sha, "refs/tags/v1": sha}
        assert info.wiki_refs == info.repo_refs
        assert info.newest_mtime == 1_800_000_000
        assert info.members == 5

    def test_empty_repository_has_no_bundle(self, tmp_path: Path) -> None:
        archive = tmp_path / "e.tar.gz"
        _make_archive(archive, {"VERSION": b"0.2.4"}, prefix="")
        info = check_archive(str(archive))
        assert info.repo_refs == {} and info.wiki_refs == {}

    def test_missing_version_rejected(self, tmp_path: Path) -> None:
        archive = tmp_path / "e.tar.gz"
        _make_archive(archive, {"other": b"x"})
        with pytest.raises(MigrationError, match="no VERSION"):
            check_archive(str(archive))

    def test_truncated_archive_rejected(self, tmp_path: Path, bundle) -> None:
        archive = tmp_path / "e.tar.gz"
        _make_archive(archive, {"VERSION": b"1", "project.bundle": bundle[0].read_bytes()})
        data = archive.read_bytes()
        archive.write_bytes(data[: len(data) // 2])
        with pytest.raises(MigrationError, match="corrupt or truncated"):
            check_archive(str(archive))

    def test_corrupt_gzip_rejected(self, tmp_path: Path) -> None:
        archive = tmp_path / "e.tar.gz"
        _make_archive(archive, {"VERSION": b"1", "big": os.urandom(200_000)})
        data = bytearray(archive.read_bytes())
        data[len(data) // 2] ^= 0xFF
        archive.write_bytes(bytes(data))
        with pytest.raises(MigrationError, match="corrupt or truncated"):
            check_archive(str(archive))

    def test_not_gzip_rejected(self, tmp_path: Path) -> None:
        archive = tmp_path / "e.tar.gz"
        archive.write_bytes(gzip.compress(b"not a tar") + b"")
        with pytest.raises(MigrationError):
            check_archive(str(archive))

    def test_data_after_tar_end_is_still_crc_checked(self, tmp_path: Path) -> None:
        tar_bytes = io.BytesIO()
        with tarfile.open(fileobj=tar_bytes, mode="w") as tar:
            info = tarfile.TarInfo("VERSION")
            info.size = 1
            tar.addfile(info, io.BytesIO(b"1"))
        payload = tar_bytes.getvalue() + b"\0" * 5_000_000  # trailing padding
        archive = tmp_path / "e.tar.gz"
        archive.write_bytes(gzip.compress(payload))
        assert check_archive(str(archive)).version == "1"
        data = bytearray(archive.read_bytes())
        data[-6] ^= 0xFF  # corrupt the CRC32 trailer
        archive.write_bytes(bytes(data))
        with pytest.raises(MigrationError, match="corrupt or truncated"):
            check_archive(str(archive))


# -- bundle refs read from the stream (no temporary copy, no git) ----------------


def _list_heads(path: Path) -> dict[str, str]:
    """What gitbit 0.5 reported: `git bundle list-heads` output, refs/ only."""
    refs: dict[str, str] = {}
    for line in _git(path.parent, "bundle", "list-heads", str(path)).splitlines():
        sha, _, name = line.partition(" ")
        if name.startswith("refs/"):
            refs[name] = sha
    return refs


def _repo(tmp_path: Path, *init: str) -> Path:
    work = tmp_path / "repo"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main", *init)
    for n in range(3):
        _git(work, "commit", "-q", "--allow-empty", "-m", f"c{n}")
    _git(work, "tag", "light")
    _git(work, "tag", "-a", "-m", "annotated", "v1.0")
    _git(work, "branch", "feature/x", "HEAD~1")
    # GitLab's hidden refs are in its bundles too.
    _git(work, "update-ref", "refs/merge-requests/1/head", "HEAD~2")
    _git(work, "update-ref", "refs/keep-around/" + _git(work, "rev-parse", "HEAD~1"), "HEAD~1")
    return work


def _archive_with(tmp_path: Path, bundle_bytes: bytes) -> Path:
    archive = tmp_path / "e.tar.gz"
    _make_archive(
        archive,
        {"VERSION": b"0.2.4", "project.bundle": bundle_bytes, "tree/project.json": b"{}"},
    )
    return archive


class TestBundleHeader:
    """check_archive reads the refs from the bundle header in the archive stream
    (gitformat-bundle; git's bundle.c read_bundle_header_fd) and must report
    exactly what `git bundle list-heads` reports, HEAD left out."""

    @pytest.mark.parametrize(
        "init, options, revs, signature",
        [
            # v2, tags (light and annotated), merge request and keep-around refs
            ((), (), ("--all",), b"# v2 git bundle\n"),
            # v3 with @object-format=sha1
            ((), ("--version=3",), ("--all",), b"# v3 git bundle\n@object-format=sha1\n"),
            # prerequisites ("-<oid> <subject>")
            ((), (), ("main~1..main", "light"), b"# v2 git bundle\n-"),
            # HEAD in the header: left out
            ((), (), ("main", "HEAD"), b"# v2 git bundle\n"),
            # a SHA-256 repository: v3 with @object-format=sha256
            (
                ("--object-format=sha256",),
                (),
                ("--all",),
                b"# v3 git bundle\n@object-format=sha256\n",
            ),
        ],
    )
    def test_same_refs_as_git_bundle_list_heads(
        self,
        tmp_path: Path,
        init: tuple[str, ...],
        options: tuple[str, ...],
        revs: tuple[str, ...],
        signature: bytes,
    ) -> None:
        work = _repo(tmp_path, *init)
        path = tmp_path / "project.bundle"
        _git(work, "bundle", "create", *options, str(path), *revs)
        assert path.read_bytes().startswith(signature)  # the case is what it claims
        expected = _list_heads(path)
        assert expected  # and not vacuous
        info = check_archive(str(_archive_with(tmp_path, path.read_bytes())))
        assert info.repo_refs == expected
        assert "HEAD" not in info.repo_refs

    def test_header_with_every_line_kind(self, tmp_path: Path) -> None:
        """Capabilities, prerequisites with and without a comment, a tab
        separator, trailing whitespace and upper-case hex are read the way git
        reads them."""
        a, b = "a" * 40, "B" * 40
        header = (
            "# v3 git bundle\n"
            "@object-format=sha1\n"
            "@filter=blob:none\n"
            f"-{a}\n"
            f"-{a} some subject\n"
            f"{a} refs/heads/main \r\n"
            f"{b}\trefs/tags/v1\n"
            f"{a} HEAD\n"
            "\n"
        ).encode()
        path = tmp_path / "project.bundle"
        path.write_bytes(header + b"PACK not read")
        expected = {"refs/heads/main": a, "refs/tags/v1": b.lower()}
        assert _list_heads(path) == expected
        assert check_archive(str(_archive_with(tmp_path, path.read_bytes()))).repo_refs == expected

    def test_header_without_refs(self, tmp_path: Path) -> None:
        path = tmp_path / "project.bundle"
        path.write_bytes(b"# v2 git bundle\n\nPACK")
        assert _list_heads(path) == {}
        assert check_archive(str(_archive_with(tmp_path, path.read_bytes()))).repo_refs == {}

    @pytest.mark.parametrize(
        "header, reason",
        [
            (b"# v4 git bundle\n\n", "unknown signature"),
            (b"PACK\x00\x00\x00\x02", "unknown signature"),
            (b"", "unknown signature"),
            (b"# v2 git bundle\n" + b"z" * 40 + b" refs/heads/x\n\n", "header line"),
            (b"# v2 git bundle\n" + b"a" * 40 + b"\n\n", "header line"),  # ref without a name
            (b"# v2 git bundle\n" + b"a" * 41 + b" refs/heads/x\n\n", "header line"),
            (b"# v2 git bundle\n@object-format=sha1\n\n", "header line"),  # v2: no capabilities
            (b"# v3 git bundle\n@object-format=md5\n\n", "capability"),
            (b"# v3 git bundle\n@shallow\n\n", "capability"),
            (b"# v3 git bundle\n@object-format=sha256\n" + b"a" * 40 + b" refs/x\n\n", "line"),
            (b"# v2 git bundle\n" + b"a" * 40 + b" refs/heads/x\n", "ends before"),
        ],
    )
    def test_malformed_header_is_not_a_valid_export(
        self, tmp_path: Path, header: bytes, reason: str
    ) -> None:
        with pytest.raises(MigrationError, match="is not a valid git bundle") as err:
            check_archive(str(_archive_with(tmp_path, header)))
        assert reason in str(err.value)
        assert "corrupt" not in str(err.value)

    def test_header_size_is_capped(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from gitbit import archive as module

        monkeypatch.setattr(module, "_HEADER_MAX", 200)
        lines = b"".join(b"a" * 40 + b" refs/heads/b%d\n" % n for n in range(10))
        with pytest.raises(MigrationError, match=r"more refs than gitbit reads \(header over"):
            check_archive(str(_archive_with(tmp_path, b"# v2 git bundle\n" + lines + b"\n")))
        long_line = b"a" * 40 + b" refs/heads/" + b"x" * 300 + b"\n"
        monkeypatch.setattr(module, "_HEADER_MAX", 10**6)
        monkeypatch.setattr(module, "_LINE_MAX", 100)
        with pytest.raises(MigrationError, match="line longer than 100 bytes"):
            check_archive(str(_archive_with(tmp_path, b"# v2 git bundle\n" + long_line + b"\n")))

    def test_header_limit_is_128_mib_and_exact(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """128 MiB: about 1.3 million refs/keep-around/<sha> lines (99 bytes
        each), far beyond real repositories, with a bounded amount of memory
        per parallel migration. A header of exactly the limit is read; one
        byte more is refused with a message that says what it means. The
        limit is lowered to 1 MiB here to keep the test fast; the arithmetic
        is the same."""
        from gitbit import archive as module

        assert module._HEADER_MAX == 128 * 1024 * 1024
        assert len(b"a" * 40 + b" refs/keep-around/" + b"a" * 40 + b"\n") == 99
        monkeypatch.setattr(module, "_HEADER_MAX", 1024 * 1024)
        ref = b"a" * 40 + b" refs/merge-requests/%07d/head\n"
        head = b"# v2 git bundle\n"
        count = (module._HEADER_MAX - len(head) - 1 - 200) // len(ref % 0)  # room for `last`
        lines = b"".join(ref % n for n in range(count))
        pad = module._HEADER_MAX - len(head) - len(lines) - 1  # one more line fills it
        last = b"a" * 40 + b" refs/heads/" + b"x" * (pad - 53) + b"\n"
        exact = head + lines + last + b"\n"
        assert len(exact) == module._HEADER_MAX
        refs = check_archive(str(_archive_with(tmp_path, exact))).repo_refs
        assert len(refs) == count + 1
        over = head + lines + last[:-1] + b"x\n\n"  # one byte more: a longer last ref
        with pytest.raises(MigrationError) as e:
            check_archive(str(_archive_with(tmp_path, over)))
        assert str(e.value) == (
            f"project.bundle in export archive {tmp_path / 'e.tar.gz'}: the repository's "
            "bundle lists more refs than gitbit reads (header over 1 MiB); this project is too "
            "large for gitbit's archive check"
        )

    def test_needs_no_temporary_folder_and_no_git(
        self, tmp_path: Path, bundle: tuple[Path, str], mocker: Any
    ) -> None:
        """A full system temp folder used to look like a corrupt archive: the
        bundles were copied there before `git bundle list-heads` ran."""
        import errno

        full = OSError(errno.ENOSPC, "No space left on device")
        mocker.patch("tempfile.mkdtemp", side_effect=full)
        mocker.patch("tempfile.mkstemp", side_effect=full)
        mocker.patch("gitbit.git_ops._run_command", side_effect=AssertionError("git ran"))
        bundle_path, sha = bundle
        info = check_archive(str(_archive_with(tmp_path, bundle_path.read_bytes())))
        assert info.repo_refs == {"refs/heads/main": sha, "refs/tags/v1": sha}


def _block(name: str, kind: bytes, size: int) -> bytes:
    """One header block declaring `size` bytes of data of type `kind` (GNU format:
    a size of 8 GiB or more is written in base-256)."""
    info = tarfile.TarInfo(name)
    info.type = kind
    info.size = size
    return info.tobuf(format=tarfile.GNU_FORMAT)


def _padded(data: bytes) -> bytes:
    return data + b"\0" * (-len(data) % 512)


def _pax(record: bytes, kind: bytes = tarfile.XHDTYPE) -> bytes:
    return _block("pax", kind, len(record)) + _padded(record)


def _record(keyword: str, value: str) -> bytes:
    """One pax record: '<length> <keyword>=<value>\\n', the length counting itself."""
    body = f" {keyword}={value}\n".encode()
    length = len(body) + 1
    while len(str(length)) + len(body) != length:
        length += 1
    return str(length).encode() + body


_VERSION_MEMBER = _block("VERSION", tarfile.REGTYPE, 5) + _padded(b"0.2.4")


def _write(tmp_path: Path, *parts: bytes) -> str:
    """A gzip'd tar of `parts` then VERSION; the end blocks only when complete."""
    path = tmp_path / "e.tar.gz"
    path.write_bytes(gzip.compress(b"".join(parts) + _VERSION_MEMBER + b"\0" * 1024))
    return str(path)


class TestTarMetadataHeaders:
    """Security audit (SEC1): tarfile reads a GNU long-name or long-link member
    and a pax header whole into memory, whatever size its header declares, and
    an old GNU sparse member's map without limit; chained metadata headers
    recurse. A small gzip'd archive could make check_archive allocate gigabytes
    or crash with RecursionError. Such headers are refused before tarfile
    buffers them. The fixtures here are small: a refused header is never read."""

    @pytest.mark.parametrize(
        "kind",
        [
            tarfile.GNUTYPE_LONGNAME,
            tarfile.GNUTYPE_LONGLINK,
            tarfile.XHDTYPE,
            tarfile.SOLARIS_XHDTYPE,
        ],
    )
    def test_oversized_metadata_member_refused(self, tmp_path: Path, kind: bytes) -> None:
        # 1 MiB of zeros gzips to about 1 KiB; the limit is 64 KiB.
        path = _write(tmp_path, _block("meta", kind, 2**20) + b"\0" * 2**20)
        with pytest.raises(MigrationError, match="tar metadata header of 1048576 bytes"):
            check_archive(path)

    def test_huge_declared_size_is_refused_before_it_is_read(self, tmp_path: Path) -> None:
        path = _write(tmp_path, _block("meta", tarfile.GNUTYPE_LONGNAME, 2**40))
        with pytest.raises(MigrationError, match=f"tar metadata header of {2**40} bytes"):
            check_archive(path)

    @pytest.mark.parametrize("size", [20, 2**20])
    def test_global_pax_header_refused(self, tmp_path: Path, size: int) -> None:
        """Review (SEC1 round 1): global pax headers merge into one dict tarfile
        keeps for the whole archive, so many small ones between members still
        grow it without limit. GitLab exports have none."""
        record = _record("comment", "x" * (size - 11)) if size < 512 else b"\0" * size
        member = _block("f", tarfile.REGTYPE, 1) + _padded(b"x")
        path = _write(tmp_path, (_pax(record, tarfile.XGLTYPE) + member) * 3)
        with pytest.raises(MigrationError, match=r"is not a GitLab export \(global pax header\)$"):
            check_archive(path)

    def test_refusals_say_the_archive_is_not_a_gitlab_export(self, tmp_path: Path) -> None:
        path = _write(tmp_path, _block("sparse", tarfile.GNUTYPE_SPARSE, 0))
        with pytest.raises(MigrationError) as error:
            check_archive(path)
        assert str(error.value) == (f"Export archive {path} is not a GitLab export (sparse member)")

    def test_metadata_within_the_limit_is_read(self, tmp_path: Path) -> None:
        long_name = ("d/" * 200 + "file").encode()
        path = _write(
            tmp_path,
            _pax(_record("comment", "x" * 1000))
            + _block("././@LongLink", tarfile.GNUTYPE_LONGNAME, len(long_name) + 1)
            + _padded(long_name + b"\0")
            + _block("short", tarfile.REGTYPE, 1)
            + _padded(b"x"),
        )
        info = check_archive(path)
        assert info.version == "0.2.4" and info.members == 2  # the long-named file, VERSION

    def test_old_gnu_sparse_member_refused(self, tmp_path: Path) -> None:
        path = _write(tmp_path, _block("sparse", tarfile.GNUTYPE_SPARSE, 0))
        with pytest.raises(MigrationError, match="sparse member"):
            check_archive(path)

    @pytest.mark.parametrize(
        "records",
        [
            [("GNU.sparse.major", "1"), ("GNU.sparse.minor", "0"), ("GNU.sparse.name", "f")],
            [("GNU.sparse.map", "0,1")],
            [("GNU.sparse.size", "1"), ("GNU.sparse.offset", "0"), ("GNU.sparse.numbytes", "1")],
        ],
    )
    def test_pax_sparse_member_refused(self, tmp_path: Path, records: list) -> None:
        """GNU sparse 1.0 reads its map from the member's data with no limit."""
        pax = _pax(b"".join(_record(k, v) for k, v in records))
        path = _write(tmp_path, pax + _block("f", tarfile.REGTYPE, 512) + b"\0" * 512)
        with pytest.raises(MigrationError, match="sparse member"):
            check_archive(path)

    @pytest.mark.parametrize("count", [9, 3000])
    def test_long_chain_of_metadata_headers_refused(self, tmp_path: Path, count: int) -> None:
        """3000 chained pax headers made tarfile recurse until RecursionError."""
        path = _write(tmp_path, _pax(_record("comment", "x")) * count)
        with pytest.raises(MigrationError, match="more than 8 tar metadata headers in a row"):
            check_archive(path)

    def test_short_chains_are_counted_per_member(self, tmp_path: Path) -> None:
        file_member = _block("other", tarfile.REGTYPE, 1) + _padded(b"x")
        path = _write(tmp_path, (_pax(_record("comment", "x")) * 8 + file_member) * 3)
        assert check_archive(path).members == 4
