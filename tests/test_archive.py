"""Tests for gitbit.archive using real tar.gz archives and real git bundles."""

from __future__ import annotations

import gzip
import io
import os
import subprocess
import tarfile
from pathlib import Path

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
