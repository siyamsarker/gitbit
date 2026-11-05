"""Integration tests that run real git against local repositories.

These prove the mirror semantics end to end (no subprocess mocking):
every branch, tag, note and rewritten ref arrives at the destination,
deletions propagate, GitLab hidden namespaces are left alone, and no
credential is ever written into a mirror's config.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from gitbit import git_ops
from gitbit.config import RepoConfig
from gitbit.exceptions import GitOperationError
from gitbit.sync import export_repo, import_repo, sync_repo

_GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, env=_GIT_ENV, check=True, capture_output=True, text=True
    ).stdout.strip()


def refs(repo: Path) -> dict[str, str]:
    return git_ops.local_refs(str(repo))


@pytest.fixture()
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A working repo with branches, tags (light + annotated), notes; an empty bare dest."""
    for key in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM"):
        monkeypatch.setenv(key, _GIT_ENV[key])
    work = tmp_path / "work"
    work.mkdir()
    git(work, "init", "-q", "-b", "main")
    (work / "a.txt").write_text("one")
    git(work, "add", ".")
    git(work, "commit", "-q", "-m", "one")
    git(work, "tag", "v1")
    git(work, "tag", "-a", "v1-annotated", "-m", "annotated")
    git(work, "checkout", "-q", "-b", "feature")
    (work / "b.txt").write_text("two")
    git(work, "add", ".")
    git(work, "commit", "-q", "-m", "two")
    git(work, "notes", "add", "-m", "a note", "HEAD")
    git(work, "checkout", "-q", "main")
    dest = tmp_path / "dest.git"
    git(tmp_path, "init", "-q", "--bare", str(dest))
    mirrors = tmp_path / "mirrors"
    repo = RepoConfig(name="proj", source=str(work), dest=str(dest))
    return work, dest, str(mirrors), repo


def _source_refs(work: Path) -> dict[str, str]:
    return {k: v for k, v in refs(work).items() if not k.startswith("refs/remotes/")}


class TestMirrorRoundTrip:
    def test_first_sync_copies_every_ref(self, world) -> None:
        work, dest, mirrors, repo = world
        result = sync_repo(repo, mirrors, timeout=60, dry_run=False)
        assert result.success, result.message
        assert refs(dest) == _source_refs(work)
        assert "refs/notes/commits" in refs(dest)
        assert "refs/tags/v1-annotated" in refs(dest)

    def test_rewrite_and_deletions_propagate(self, world) -> None:
        work, dest, mirrors, repo = world
        assert sync_repo(repo, mirrors, timeout=60, dry_run=False).success
        # Rewrite history on main, delete a branch and a tag, add a new branch.
        git(work, "commit", "-q", "--amend", "-m", "rewritten")
        git(work, "branch", "-D", "feature")
        git(work, "tag", "-d", "v1")
        git(work, "branch", "new-branch")
        result = sync_repo(repo, mirrors, timeout=60, dry_run=False)
        assert result.success, result.message
        assert refs(dest) == _source_refs(work)
        assert "refs/heads/feature" not in refs(dest)
        assert "refs/tags/v1" not in refs(dest)

    def test_excluded_namespaces_not_pushed_and_not_pruned(self, world) -> None:
        work, dest, mirrors, repo = world
        sha = git(work, "rev-parse", "HEAD")
        git(work, "update-ref", "refs/merge-requests/1/head", sha)
        assert sync_repo(repo, mirrors, timeout=60, dry_run=False).success
        assert "refs/merge-requests/1/head" not in refs(dest)
        # A destination-side GitLab ref must survive later pruning pushes.
        git(dest, "update-ref", "refs/merge-requests/7/head", sha)
        assert sync_repo(repo, mirrors, timeout=60, dry_run=False).success
        assert "refs/merge-requests/7/head" in refs(dest)

    def test_stray_destination_branch_is_pruned(self, world) -> None:
        work, dest, mirrors, repo = world
        assert sync_repo(repo, mirrors, timeout=60, dry_run=False).success
        git(dest, "update-ref", "refs/heads/stray", git(work, "rev-parse", "HEAD"))
        assert sync_repo(repo, mirrors, timeout=60, dry_run=False).success
        assert "refs/heads/stray" not in refs(dest)

    def test_ls_remote_matches_local_mirror(self, world) -> None:
        work, dest, mirrors, repo = world
        assert sync_repo(repo, mirrors, timeout=60, dry_run=False).success
        remote = git_ops.ls_remote(str(dest), env=dict(os.environ), timeout=60)
        assert remote == refs(Path(mirrors) / "proj")

    def test_fsck_passes_on_fresh_mirror(self, world) -> None:
        _, _, mirrors, repo = world
        assert import_repo(repo, mirrors, timeout=60, dry_run=False).success
        git_ops.fsck_mirror(str(Path(mirrors) / "proj"), timeout=60)

    def test_fsck_detects_corruption(self, world) -> None:
        _, _, mirrors, repo = world
        assert import_repo(repo, mirrors, timeout=60, dry_run=False).success
        mirror = Path(mirrors) / "proj"
        git(mirror, "repack", "-a", "-d", "-q")  # put every object in one pack
        packs = list((mirror / "objects" / "pack").glob("*.pack"))
        assert packs
        for pack in packs:
            pack.chmod(0o644)
            data = bytearray(pack.read_bytes())
            data[len(data) // 2] ^= 0xFF
            pack.write_bytes(bytes(data))
        with pytest.raises(GitOperationError):
            git_ops.fsck_mirror(str(mirror), timeout=60)


class TestCredentialHygiene:
    def test_fetch_replaces_legacy_token_url_in_config(self, world) -> None:
        work, _, mirrors, repo = world
        assert import_repo(repo, mirrors, timeout=60, dry_run=False).success
        mirror = Path(mirrors) / "proj"
        # Simulate a mirror created by gitbit <= 0.3.5 with the token in the URL.
        git(mirror, "config", "remote.origin.url", "https://oauth2:old-secret@h/g/p.git")
        assert import_repo(repo, mirrors, timeout=60, dry_run=False).success
        assert "old-secret" not in (mirror / "config").read_text()
        assert git(mirror, "config", "remote.origin.url") == str(work)


class TestPartialClone:
    def test_failed_clone_leaves_nothing_and_retry_succeeds(self, world, mocker) -> None:
        work, _, mirrors, repo = world
        bad = repo.model_copy(update={"source": str(work) + "-missing"})
        assert not import_repo(bad, mirrors, timeout=60, dry_run=False).success
        assert not (Path(mirrors) / "proj").exists()
        assert not (Path(mirrors) / ("proj" + git_ops.PARTIAL_SUFFIX)).exists()
        assert import_repo(repo, mirrors, timeout=60, dry_run=False).success


class TestLfsDetection:
    def test_repo_without_lfs(self, world) -> None:
        _, _, mirrors, repo = world
        assert import_repo(repo, mirrors, timeout=60, dry_run=False).success
        assert git_ops.uses_lfs(str(Path(mirrors) / "proj")) is False

    def test_nested_gitattributes_on_branch_detected(self, world) -> None:
        work, _, mirrors, repo = world
        git(work, "checkout", "-q", "-b", "with-lfs")
        (work / "assets").mkdir()
        (work / "assets" / ".gitattributes").write_text(
            "*.bin filter=lfs diff=lfs merge=lfs -text\n"
        )
        git(work, "add", ".")
        git(work, "commit", "-q", "-m", "track bins")
        git(work, "checkout", "-q", "main")
        assert git_ops.uses_lfs(str(work / ".git")) is True

    def test_lfs_repo_with_lfs_false_fails_import(self, world) -> None:
        work, _, mirrors, repo = world
        (work / ".gitattributes").write_text("*.psd filter=lfs diff=lfs merge=lfs -text\n")
        git(work, "add", ".")
        git(work, "commit", "-q", "-m", "lfs")
        result = import_repo(repo, mirrors, timeout=60, dry_run=False)
        assert not result.success
        assert "lfs" in result.message.lower()

    def test_grep_error_raises(self, tmp_path: Path, mocker) -> None:
        mocker.patch(
            "gitbit.git_ops._run_command",
            side_effect=[
                subprocess.CompletedProcess([], 0, "abc commit \n", ""),
                subprocess.CompletedProcess([], 2, "", "fatal: bad object"),
            ],
        )
        with pytest.raises(GitOperationError, match="git grep failed"):
            git_ops.uses_lfs(str(tmp_path))


class TestExportGuards:
    def test_export_without_mirror_fails(self, world) -> None:
        _, _, mirrors, repo = world
        result = export_repo(repo, mirrors, timeout=60, dry_run=False)
        assert not result.success
        assert "import-all" in result.message
