"""Integration tests that run real git against local repositories.

These prove the mirror semantics end to end (no subprocess mocking):
every branch, tag, note and rewritten ref arrives at the destination,
deletions propagate, GitLab hidden namespaces are left alone, and no
credential is ever written into a mirror's config.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Callable

import pytest

from gitbit import git_ops
from gitbit.config import RepoConfig
from gitbit.exceptions import (
    DeletionGuardError,
    GitOperationError,
    UnsafeLfsConfigError,
    UnsafePathError,
)
from gitbit.sync import export_repo, import_repo, sync_repo
from gitbit.verify import fsck_check
from tests import servers

_GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}


# For tests added with the mirror pinning; skipped where git-lfs is not installed,
# like the openssl-dependent tests (tests/test_tls_real.py).
_NEEDS_GIT_LFS = pytest.mark.skipif(not git_ops.lfs_available(), reason="needs git-lfs")


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, env=_GIT_ENV, check=True, capture_output=True, text=True
    ).stdout.strip()


def refs(repo: Path) -> dict[str, str]:
    """{refname: object id} of a work tree or a bare repository (git_ops.local_refs
    reads only a bare mirror: GIT_DIR is the directory itself)."""
    out = git(repo, "for-each-ref", "--format=%(objectname) %(refname)")
    return {name: sha for sha, _, name in (line.partition(" ") for line in out.splitlines())}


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
        assert not (Path(mirrors) / git_ops.PARTIAL_DIR / "proj").exists()
        assert not (Path(mirrors) / "proj.partial").exists()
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

    def test_lfs_repo_with_lfs_false_fails_export_too(self, world) -> None:
        """Audit F3: import-all refused the mirror (exit 1), but export-all then pushed
        the LFS pointer files without their objects and reported success."""
        work, dest, mirrors, repo = world
        (work / ".gitattributes").write_text("*.psd filter=lfs diff=lfs merge=lfs -text\n")
        git(work, "add", ".")
        git(work, "commit", "-q", "-m", "lfs")
        imported = import_repo(repo, mirrors, timeout=60, dry_run=False)
        assert not imported.success
        result = export_repo(repo, mirrors, timeout=60, dry_run=False)
        assert not result.success
        assert result.message == imported.message
        assert 'set "lfs": true' in result.message
        assert refs(dest) == {}  # nothing was pushed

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


_NOT_A_MIRROR = "exists but is not a gitbit mirror (not a bare git repository)"


class TestOnlyTheMirrorIsTouched:
    """Audit F1: mirrors_dir inside another repository's work tree, and '<mirrors>/<name>'
    an empty folder. git ran with only cwd=<that folder>, found the enclosing repository,
    and sync-all rewrote its remote.origin.url, replaced its branches and tags with the
    source's, pushed them to the destination and reported 'export ok'."""

    @pytest.fixture()
    def outer(self, world, tmp_path: Path):
        work, dest, _, repo = world
        outer = tmp_path / "outer"
        outer.mkdir()
        git(outer, "init", "-q", "-b", "main")
        git(outer, "commit", "-q", "--allow-empty", "-m", "ops")
        for branch in ("feature", "deploy", "keep1", "keep2"):
            git(outer, "branch", branch)
        git(outer, "tag", "ops-v1")
        # Detached, as in the reproduction: git would otherwise refuse to fetch into
        # the checked-out branch, and the pruning fetch deleted deploy, keep1, keep2
        # and ops-v1 (4 of 6 refs: below the deletion guard's threshold).
        git(outer, "checkout", "-q", "--detach")
        git(outer, "remote", "add", "origin", "https://ops.example.com/ops.git")
        mirrors = outer / "mirrors"
        (mirrors / "proj").mkdir(parents=True)  # not a git repository
        return outer, refs(outer), str(mirrors), dest, repo

    @staticmethod
    def _untouched(outer: Path, before: dict[str, str], dest: Path) -> None:
        assert refs(outer) == before
        assert git(outer, "config", "remote.origin.url") == "https://ops.example.com/ops.git"
        assert refs(dest) == {}  # the destination received nothing

    @pytest.mark.parametrize("operation", [sync_repo, import_repo, export_repo])
    def test_folder_that_is_not_a_mirror_fails_the_repository(self, outer, operation) -> None:
        outer_dir, before, mirrors, dest, repo = outer
        result = operation(repo, mirrors, timeout=60, dry_run=False)
        assert not result.success
        assert result.message == (
            f"{Path(mirrors) / 'proj'} {_NOT_A_MIRROR}; move it away and run again"
        )
        self._untouched(outer_dir, before, dest)

    @pytest.mark.parametrize(
        "make",
        [
            lambda outer, path: None,  # empty folder
            lambda outer, path: git(path, "init", "-q"),  # a work tree of its own
            lambda outer, path: (path / "HEAD").write_text("ref: refs/heads/main\n"),
        ],
    )
    def test_only_a_bare_repository_of_its_own_is_a_mirror(self, outer, make) -> None:
        outer_dir, before, mirrors, dest, _ = outer
        path = Path(mirrors) / "proj"
        make(outer_dir, path)
        with pytest.raises(UnsafePathError, match="is not a gitbit mirror"):
            git_ops.check_mirror(str(path))
        self._untouched(outer_dir, before, dest)

    def test_a_gitfile_pointing_elsewhere_is_not_a_mirror(self, outer, tmp_path) -> None:
        outer_dir, before, mirrors, dest, _ = outer
        gitfile = Path(mirrors) / "file-mirror"
        gitfile.write_text(f"gitdir: {outer_dir / '.git'}\n")
        with pytest.raises(UnsafePathError, match="is not a gitbit mirror"):
            git_ops.check_mirror(str(gitfile))
        bare = tmp_path / "elsewhere.git"
        git(tmp_path, "init", "-q", "--bare", str(bare))
        gitfile.unlink()
        gitfile.write_text(f"gitdir: {bare}\n")  # a bare repository, but not this path
        with pytest.raises(UnsafePathError, match="is not a gitbit mirror"):
            git_ops.check_mirror(str(gitfile))
        self._untouched(outer_dir, before, dest)

    def test_a_real_mirror_passes(self, outer) -> None:
        _, _, mirrors, _, repo = outer
        (Path(mirrors) / "proj").rmdir()
        assert sync_repo(repo, mirrors, timeout=60, dry_run=False).success
        git_ops.check_mirror(str(Path(mirrors) / "proj"))

    @_NEEDS_GIT_LFS
    def test_every_git_command_is_pinned_to_the_mirror(self, outer, tmp_path) -> None:
        """Even without check_mirror, no git or git-lfs command reaches the enclosing
        repository: GIT_DIR is the mirror directory itself."""
        outer_dir, before, mirrors, dest, repo = outer
        folder = str(Path(mirrors) / "proj")
        env = dict(_GIT_ENV)
        with pytest.raises(GitOperationError, match="not a git repository"):
            git_ops.fetch_mirror(folder, repo.source, env=env, timeout=60, dry_run=False)
        with pytest.raises(GitOperationError, match="not a git repository"):
            git_ops.push_mirror(folder, str(dest), env=env, timeout=60, dry_run=False)
        with pytest.raises(GitOperationError, match="not a git repository"):
            git_ops.local_refs(folder)
        with pytest.raises(GitOperationError, match="not a git repository"):
            git_ops.uses_lfs(folder)
        with pytest.raises(GitOperationError, match="not a git repository"):
            git_ops.fsck_mirror(folder, timeout=60)
        # git-lfs honours GIT_DIR too: it does not see the enclosing repository.
        lfs = git_ops._run_command(["git", "lfs", "env"], cwd=folder, env=env, check=False)
        assert str(outer_dir / ".git") not in lfs.stdout + lfs.stderr
        with pytest.raises(GitOperationError):
            git_ops.lfs_push_all(folder, str(dest), env=env, timeout=60, dry_run=False)
        self._untouched(outer_dir, before, dest)

    @_NEEDS_GIT_LFS
    def test_git_lfs_works_pinned_to_the_mirror(self, outer, world) -> None:
        """git-lfs fetch and push honour GIT_DIR: the LFS object lands in the mirror
        (not the enclosing repository) and reaches the destination."""
        outer_dir, before, mirrors, dest, _ = outer
        work = world[0]
        (Path(mirrors) / "proj").rmdir()
        git(work, "lfs", "install", "--local")
        git(work, "lfs", "track", "*.bin")
        (work / "big.bin").write_text("lfs payload\n")
        git(work, "add", ".")
        git(work, "commit", "-q", "-m", "lfs object")
        oid = git(work, "lfs", "ls-files", "--long").split()[0]
        # git-lfs pushes to a local destination only through a file:// URL (its
        # standalone file adapter; a plain path fails, with or without GIT_DIR).
        lfs_repo = RepoConfig(name="proj", source=str(work), dest=f"file://{dest}", lfs=True)
        result = sync_repo(lfs_repo, mirrors, timeout=60, dry_run=False)
        assert result.success, result.message
        assert any((Path(mirrors) / "proj" / "lfs" / "objects").rglob(oid))
        assert any((dest / "lfs" / "objects").rglob(oid))
        assert not (outer_dir / ".git" / "lfs").exists()
        assert refs(outer_dir) == before

    @pytest.mark.parametrize(
        "variable", ["GIT_WORK_TREE", "GIT_OBJECT_DIRECTORY", "GIT_COMMON_DIR", "GIT_INDEX_FILE"]
    )
    def test_repository_location_variables_do_not_leak_in(
        self, world, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, variable: str
    ) -> None:
        """Review S4: mirror queries inherited the whole environment. With GIT_WORK_TREE
        exported, a valid mirror was called "not a gitbit mirror ... move it away"."""
        work, dest, mirrors, repo = world
        assert sync_repo(repo, mirrors, timeout=60, dry_run=False).success
        mirror = str(Path(mirrors) / "proj")
        expected = refs(Path(mirror))
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        monkeypatch.setenv(variable, str(elsewhere))
        git_ops.check_mirror(mirror)
        assert git_ops.local_refs(mirror) == expected
        assert git_ops.uses_lfs(mirror) is False
        git_ops.fsck_mirror(mirror, timeout=60)
        git(work, "branch", "after")
        result = sync_repo(repo, mirrors, timeout=60, dry_run=False)
        assert result.success, result.message
        assert refs(dest) == _source_refs(work)
        assert list(elsewhere.iterdir()) == []

    def test_verify_fsck_reports_the_folder(self, outer) -> None:
        outer_dir, before, mirrors, dest, _ = outer
        check = fsck_check(str(Path(mirrors) / "proj"), timeout=60)
        assert check is not None and not check.ok
        assert _NOT_A_MIRROR in check.detail
        self._untouched(outer_dir, before, dest)


def _delete_all_refs(repo: Path) -> None:
    for name in git(repo, "for-each-ref", "--format=%(refname)").splitlines():
        git(repo, "update-ref", "-d", name)


def _other_repo(tmp_path: Path, branches: list[str]) -> Path:
    """An unrelated repository (e.g. the source recreated, or a wrong URL)."""
    other = tmp_path / "other"
    other.mkdir()
    git(other, "init", "-q", "-b", branches[0])
    git(other, "commit", "-q", "--allow-empty", "-m", "unrelated")
    for branch in branches[1:]:
        git(other, "branch", branch)
    return other


_GITLAB_404 = (
    b"The project you were looking for could not be found or you don't have permission "
    b"to view it."
)


def _send(handler: BaseHTTPRequestHandler, status: int, body: bytes) -> None:
    handler.send_response(status)
    handler.send_header("Content-Type", "text/plain")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def _git_http(
    root: str, intercept: Callable[[BaseHTTPRequestHandler], bool]
) -> type[BaseHTTPRequestHandler]:
    """A smart-HTTP git server for the repositories under `root` (git http-backend,
    receive-pack enabled); `intercept(handler)` may answer a request itself (True)."""

    class GitHttp(BaseHTTPRequestHandler):
        def _serve(self, body: bytes) -> None:
            if intercept(self):
                return
            path, _, query = self.path.partition("?")
            cgi = {
                **_GIT_ENV,
                "GIT_PROJECT_ROOT": root,
                "GIT_HTTP_EXPORT_ALL": "1",
                "REMOTE_USER": "t",  # enables receive-pack
                "PATH_INFO": path,
                "QUERY_STRING": query,
                "REQUEST_METHOD": self.command,
                "CONTENT_TYPE": self.headers.get("Content-Type", ""),
                "CONTENT_LENGTH": str(len(body)),
                "HTTP_CONTENT_ENCODING": self.headers.get("Content-Encoding", ""),
            }
            out = subprocess.run(
                ["git", "http-backend"], input=body, env=cgi, capture_output=True, timeout=60
            ).stdout
            head, _, payload = out.partition(b"\r\n\r\n")
            status, headers = 200, []
            for line in head.decode().split("\r\n"):
                key, _, value = line.partition(": ")
                if key.lower() == "status":
                    status = int(value.split()[0])
                else:
                    headers.append((key, value))
            self.send_response(status)
            for key, value in headers:
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self) -> None:
            self._serve(b"")

        def do_POST(self) -> None:
            self._serve(self.rfile.read(int(self.headers.get("Content-Length", "0"))))

        def log_message(self, *args: object) -> None:
            pass

    return GitHttp


class TestDeletionGuard:
    """Audit H1: an emptied, wrong or recreated source made one sync-all delete every
    unprotected branch and tag on the destination (and prune the mirror to 0 refs)."""

    def test_emptied_source_is_refused_and_nothing_is_deleted(self, world) -> None:
        work, dest, mirrors, repo = world
        assert sync_repo(repo, mirrors, timeout=60, dry_run=False).success
        before = refs(dest)
        _delete_all_refs(work)
        result = sync_repo(repo, mirrors, timeout=60, dry_run=False)
        assert not result.success
        assert "advertises no refs" in result.message
        assert "--allow-deletions" in result.message
        assert refs(dest) == before
        assert refs(Path(mirrors) / "proj") == before

    def test_recreated_or_wrong_source_is_refused(self, world, tmp_path: Path) -> None:
        _, dest, mirrors, repo = world
        assert sync_repo(repo, mirrors, timeout=60, dry_run=False).success
        before = refs(dest)
        moved = repo.model_copy(update={"source": str(_other_repo(tmp_path, ["trunk"]))})
        result = sync_repo(moved, mirrors, timeout=60, dry_run=False)
        assert not result.success
        assert f"would delete all {len(before)} of the mirror's {len(before)} refs" in (
            result.message
        )
        assert "refs/heads/feature" in result.message  # examples of what would go
        assert refs(dest) == before
        assert refs(Path(mirrors) / "proj") == before

    def test_override_lets_the_deletions_through(self, world, tmp_path: Path) -> None:
        _, dest, mirrors, repo = world
        assert sync_repo(repo, mirrors, timeout=60, dry_run=False).success
        other = _other_repo(tmp_path, ["trunk"])
        moved = repo.model_copy(update={"source": str(other)})
        result = sync_repo(moved, mirrors, timeout=60, dry_run=False, allow_deletions=True)
        assert result.success, result.message
        assert refs(dest) == refs(other) == refs(Path(mirrors) / "proj")

    def test_ordinary_branch_cleanup_still_mirrors(self, world) -> None:
        # 7 of 12 refs deleted: more than half, but fewer than 10 and not all of them.
        work, dest, mirrors, repo = world
        for i in range(7):
            git(work, "branch", f"topic-{i}")
        assert sync_repo(repo, mirrors, timeout=60, dry_run=False).success
        assert len(refs(dest)) == 12
        for i in range(7):
            git(work, "branch", "-D", f"topic-{i}")
        result = sync_repo(repo, mirrors, timeout=60, dry_run=False)
        assert result.success, result.message
        assert refs(dest) == _source_refs(work)

    def test_large_deletion_is_refused(self, world) -> None:
        # 11 of 16 refs deleted: more than half and at least 10.
        work, dest, mirrors, repo = world
        for i in range(11):
            git(work, "branch", f"topic-{i}")
        assert sync_repo(repo, mirrors, timeout=60, dry_run=False).success
        before = refs(dest)
        for i in range(11):
            git(work, "branch", "-D", f"topic-{i}")
        result = sync_repo(repo, mirrors, timeout=60, dry_run=False)
        assert not result.success
        assert "would delete 11 of the mirror's 16 refs" in result.message
        assert refs(dest) == before

    def test_gitlab_internal_refs_do_not_count(self, world) -> None:
        # refs/pipelines/<id> exist only while a pipeline runs; they are never pushed.
        work, dest, mirrors, repo = world
        sha = git(work, "rev-parse", "HEAD")
        for i in range(30):
            git(work, "update-ref", f"refs/pipelines/{i}", sha)
        assert sync_repo(repo, mirrors, timeout=60, dry_run=False).success
        for i in range(30):
            git(work, "update-ref", "-d", f"refs/pipelines/{i}")
        result = sync_repo(repo, mirrors, timeout=60, dry_run=False)
        assert result.success, result.message
        assert not [r for r in refs(Path(mirrors) / "proj") if r.startswith("refs/pipelines/")]

    def test_push_from_a_damaged_mirror_is_refused(self, world) -> None:
        work, dest, mirrors, repo = world
        assert sync_repo(repo, mirrors, timeout=60, dry_run=False).success
        before = refs(dest)
        _delete_all_refs(Path(mirrors) / "proj")
        result = export_repo(repo, mirrors, timeout=60, dry_run=False)
        assert not result.success
        assert "local mirror has no refs" in result.message
        assert "--allow-deletions" in result.message
        assert refs(dest) == before

    def test_push_to_a_destination_with_other_refs_is_refused(self, world, tmp_path) -> None:
        work, _, mirrors, repo = world
        other = tmp_path / "other.git"
        git(
            tmp_path,
            "clone",
            "-q",
            "--bare",
            str(_other_repo(tmp_path, ["trunk", "release"])),
            str(other),
        )
        git(other, "config", "receive.denyDeleteCurrent", "ignore")  # HEAD is trunk
        assert import_repo(repo, mirrors, timeout=60, dry_run=False).success
        wrong = repo.model_copy(update={"dest": str(other)})
        result = export_repo(wrong, mirrors, timeout=60, dry_run=False)
        assert not result.success
        assert "would delete all 2 of the destination's 2 refs" in result.message
        assert set(refs(other)) == {"refs/heads/trunk", "refs/heads/release"}
        result = export_repo(wrong, mirrors, timeout=60, dry_run=False, allow_deletions=True)
        assert result.success, result.message
        assert refs(other) == _source_refs(work)

    @staticmethod
    def _hidden_pull_refs(work: Path, dest: Path, count: int) -> None:
        """GitHub/Gitea style: refs/pull/* exist on the destination but are hidden from
        pushes (receive.hideRefs), so `git push --prune` neither sees nor deletes them."""
        sha = git(work, "rev-parse", "HEAD")
        for i in range(count):
            git(dest, "update-ref", f"refs/pull/{i}/head", sha)
        git(dest, "config", "receive.hideRefs", "refs/pull")

    def test_push_guard_counts_only_refs_the_push_can_see(self, world) -> None:
        """Review of c778ed3: ls-remote listed 12 hidden refs/pull/* refs the push would
        never delete, and the guard refused an ordinary sync (12 of 17)."""
        work, dest, mirrors, repo = world
        assert sync_repo(repo, mirrors, timeout=60, dry_run=False).success
        self._hidden_pull_refs(work, dest, 12)
        git(work, "branch", "new-one")
        result = sync_repo(repo, mirrors, timeout=60, dry_run=False)
        assert result.success, result.message
        assert len([r for r in refs(dest) if r.startswith("refs/pull/")]) == 12
        assert "refs/heads/new-one" in refs(dest)

    def test_hidden_refs_do_not_dilute_the_count(self, world) -> None:
        # 5 push-visible refs, all of them doomed; 12 hidden ones must not make that
        # "5 of 17" (less than half) and let a damaged mirror through.
        work, dest, mirrors, repo = world
        assert sync_repo(repo, mirrors, timeout=60, dry_run=False).success
        self._hidden_pull_refs(work, dest, 12)
        before = refs(dest)
        _delete_all_refs(Path(mirrors) / "proj")
        result = export_repo(repo, mirrors, timeout=60, dry_run=False)
        assert not result.success
        assert "local mirror has no refs" in result.message
        assert "all 5 of the destination's 5 refs" in result.message
        assert refs(dest) == before

    def test_write_only_server_is_still_guarded(self, world, monkeypatch) -> None:
        """Security review: the guard is decided on the push's own (write) channel. A
        server that answers GitLab's 404 on upload-pack (read) but serves receive-pack
        (git http-backend) must not get an unguarded prune push."""
        monkeypatch.setattr(git_ops, "ensure_tls_verification", lambda *a, **k: None)
        work, dest, mirrors, repo = world
        assert sync_repo(repo, mirrors, timeout=60, dry_run=False).success  # dest: 5 refs
        hits: list[str] = []

        def read_refused(handler: BaseHTTPRequestHandler) -> bool:
            hits.append(handler.path)
            if "git-upload-pack" in handler.path:
                _send(handler, 404, _GITLAB_404)
                return True
            return False

        mirror = str(Path(mirrors) / "proj")
        env = dict(_GIT_ENV)
        with servers.serve(_git_http(str(dest.parent), read_refused)) as server:
            url = f"http://127.0.0.1:{server.server_port}/{dest.name}"
            # The server works for pushes: an ordinary push goes through, guarded.
            git(work, "branch", "via-http")
            git_ops.fetch_mirror(mirror, str(work), env=env, timeout=60, dry_run=False)
            git_ops.push_mirror(mirror, url, env=env, timeout=60, dry_run=False)
            assert "refs/heads/via-http" in refs(dest)
            before = refs(dest)
            # A damaged mirror is refused on the write channel too.
            _delete_all_refs(Path(mirror))
            with pytest.raises(DeletionGuardError, match="local mirror has no refs"):
                git_ops.push_mirror(mirror, url, env=env, timeout=60, dry_run=False)
        assert refs(dest) == before
        assert not any("git-upload-pack" in h for h in hits)  # read channel never asked

    @pytest.mark.parametrize(
        "status, body",
        [
            (404, _GITLAB_404),  # a transient 404 on an existing project
            # Review of 6641fc8: after a CR, git does not prefix the body's next line
            # with 'remote:', so a server can fake git's own corroborating lines.
            (500, _GITLAB_404 + b"\rfatal: repository 'x' not found"),
            (500, _GITLAB_404 + b"\rerror: The requested URL returned error: 404"),
        ],
    )
    def test_a_false_not_found_cannot_delete_anything(
        self, world, monkeypatch, status: int, body: bytes
    ) -> None:
        """Review of 6641fc8: one false not-found answer to the preview, then a pruning
        push took an existing destination from 13 refs to 1 (emptied mirror). After a
        not-found preview the push no longer prunes."""
        monkeypatch.setattr(git_ops, "ensure_tls_verification", lambda *a, **k: None)
        work, dest, mirrors, repo = world
        assert sync_repo(repo, mirrors, timeout=60, dry_run=False).success
        before = refs(dest)
        mirror = Path(mirrors) / "proj"
        _delete_all_refs(mirror)
        answered: list[str] = []

        def first_preview_lies(handler: BaseHTTPRequestHandler) -> bool:
            if "git-receive-pack" in handler.path and not answered:
                answered.append(handler.path)
                _send(handler, status, body)
                return True
            return False

        with servers.serve(_git_http(str(dest.parent), first_preview_lies)) as server:
            url = f"http://127.0.0.1:{server.server_port}/{dest.name}"
            git_ops.push_mirror(str(mirror), url, env=dict(_GIT_ENV), timeout=60, dry_run=False)
        assert answered
        assert refs(dest) == before

    def test_a_false_not_found_cannot_rewrite_anything(self, world, monkeypatch) -> None:
        """Review S2: after a not-found preview the push ran without --prune but still
        forced ('+refs/*:refs/*'), so a false not-found let an unrelated mirror overwrite
        an existing destination. That push no longer forces: git rejects the diverged
        ref, the repository fails, and the destination is unchanged."""
        from gitbit.exceptions import RemoteRejectedError

        monkeypatch.setattr(git_ops, "ensure_tls_verification", lambda *a, **k: None)
        work, dest, mirrors, repo = world
        assert sync_repo(repo, mirrors, timeout=60, dry_run=False).success
        before = refs(dest)
        self._recreate(work)  # main: unrelated history
        mirror = Path(mirrors) / "proj"
        git_ops.fetch_mirror(
            str(mirror),
            str(work),
            env=dict(_GIT_ENV),
            timeout=60,
            dry_run=False,
            allow_deletions=True,
        )
        answered: list[str] = []

        def first_preview_lies(handler: BaseHTTPRequestHandler) -> bool:
            if "git-receive-pack" in handler.path and not answered:
                answered.append(handler.path)
                _send(handler, 404, _GITLAB_404)
                return True
            return False

        with servers.serve(_git_http(str(dest.parent), first_preview_lies)) as server:
            url = f"http://127.0.0.1:{server.server_port}/{dest.name}"
            with pytest.raises(RemoteRejectedError, match="Remote rejected the push"):
                git_ops.push_mirror(str(mirror), url, env=dict(_GIT_ENV), timeout=60, dry_run=False)
        assert answered
        assert refs(dest) == before

    def test_a_false_not_found_over_ssh_cannot_delete_anything(self, world, tmp_path) -> None:
        """Review of 6641fc8: over ssh, git's "Could not read from remote repository."
        follows any ssh failure, so it corroborates nothing."""
        work, dest, mirrors, repo = world
        assert sync_repo(repo, mirrors, timeout=60, dry_run=False).success
        before = refs(dest)
        mirror = Path(mirrors) / "proj"
        _delete_all_refs(mirror)
        mark = tmp_path / "answered"
        ssh = tmp_path / "ssh.sh"
        ssh.write_text(
            "#!/bin/sh\n"  # first connection: GitLab's answer; then the real receive-pack
            f"if [ ! -e '{mark}' ]; then : > '{mark}'\n"
            f'  echo "remote: ERROR: {_GITLAB_404.decode()}" >&2; exit 1; fi\n'
            f"exec git-receive-pack '{dest}'\n"
        )
        ssh.chmod(0o700)
        # GIT_SSH_VARIANT: no 'ssh -G' probe, so the first connection is the preview.
        env = dict(_GIT_ENV, GIT_SSH_COMMAND=str(ssh), GIT_SSH_VARIANT="ssh")
        git_ops.push_mirror(str(mirror), "ssh://git@h/g/p.git", env=env, timeout=60, dry_run=False)
        assert mark.exists()
        assert refs(dest) == before

    def test_push_to_create_still_creates_the_project_with_every_ref(
        self, world, tmp_path, monkeypatch
    ) -> None:
        """GitLab push-to-create: 404 until the first push creates the project."""
        monkeypatch.setattr(git_ops, "ensure_tls_verification", lambda *a, **k: None)
        work, _, mirrors, repo = world
        assert import_repo(repo, mirrors, timeout=60, dry_run=False).success
        root = tmp_path / "srv"
        root.mkdir()
        new = root / "new.git"

        asked: list[str] = []

        def create_on_push(handler: BaseHTTPRequestHandler) -> bool:
            if new.exists():
                return False
            asked.append(handler.path)
            if len(asked) == 1:  # the preview: not there yet
                _send(handler, 404, _GITLAB_404)
                return True
            git(root, "init", "-q", "--bare", str(new))  # the real push creates it
            return False

        with servers.serve(_git_http(str(root), create_on_push)) as server:
            url = f"http://127.0.0.1:{server.server_port}/new.git"
            mirror = str(Path(mirrors) / "proj")
            git_ops.push_mirror(mirror, url, env=dict(_GIT_ENV), timeout=60, dry_run=False)
        assert refs(new) == _source_refs(work)

    def test_push_guard_ignores_excluded_destination_refs(self, world) -> None:
        # GitLab's own refs on the destination are never pruned, so never counted.
        work, dest, mirrors, repo = world
        assert sync_repo(repo, mirrors, timeout=60, dry_run=False).success
        sha = git(work, "rev-parse", "HEAD")
        for i in range(20):
            git(dest, "update-ref", f"refs/merge-requests/{i}/head", sha)
        assert export_repo(repo, mirrors, timeout=60, dry_run=False).success
        assert len([r for r in refs(dest) if r.startswith("refs/merge-requests/")]) == 20

    @staticmethod
    def _six_refs(work: Path) -> None:
        """The source of the audit's reproduction: main, dev, feat1, feat2, v1, v2."""
        _delete_all_refs(work)
        git(work, "commit", "-q", "--allow-empty", "-m", "base")
        for branch in ("dev", "feat1", "feat2"):
            git(work, "branch", branch)
        git(work, "tag", "v1")
        git(work, "tag", "v2")

    @staticmethod
    def _recreate(work: Path) -> None:
        """The source deleted and created again: one unrelated commit on main."""
        _delete_all_refs(work)
        git(work, "commit", "-q", "--allow-empty", "-m", "a new project")

    def test_recreated_source_is_refused_at_the_push(self, world) -> None:
        """Audit F2: 5 deletions of 6 refs passed (fewer than 10, not all), and the
        rewrite of main to unrelated history was not counted: the destination kept only
        main, pointing at unrelated history. Now 5 deleted + 1 replaced = all 6."""
        work, dest, mirrors, repo = world
        self._six_refs(work)
        assert sync_repo(repo, mirrors, timeout=60, dry_run=False).success
        before = refs(dest)
        assert len(before) == 6
        self._recreate(work)
        result = sync_repo(repo, mirrors, timeout=60, dry_run=False)
        assert not result.success
        assert result.message.startswith(f"refusing to push to {dest}: it would delete 5 ")
        assert (
            "delete 5 and replace 1 with unrelated history: all 6 of the destination's 6 refs "
            "(deleted: refs/heads/dev, refs/heads/feat1, refs/heads/feat2, refs/tags/v1, "
            "refs/tags/v2; replaced: refs/heads/main)" in result.message
        )
        assert "--allow-deletions" in result.message
        assert refs(dest) == before  # the destination is untouched

    def test_a_ref_named_like_the_old_commit_cannot_fake_shared_history(self, world) -> None:
        """Review S1: the preview prints the old commit abbreviated, and git resolves a
        ref name before a short object id. A tag named like that abbreviation on the
        recreated source made merge-base compare the new commit with itself."""
        work, dest, mirrors, repo = world
        self._six_refs(work)
        assert sync_repo(repo, mirrors, timeout=60, dry_run=False).success
        before = refs(dest)
        short = git(Path(mirrors) / "proj", "rev-parse", "--short", before["refs/heads/main"])
        self._recreate(work)
        git(work, "tag", short)  # a ref named like the abbreviation, on the new main
        result = sync_repo(repo, mirrors, timeout=60, dry_run=False)
        assert not result.success
        assert "replace 1 with unrelated history" in result.message
        assert refs(dest) == before

    def test_allow_deletions_lets_the_unrelated_rewrite_through(self, world) -> None:
        work, dest, mirrors, repo = world
        self._six_refs(work)
        assert sync_repo(repo, mirrors, timeout=60, dry_run=False).success
        self._recreate(work)
        result = sync_repo(repo, mirrors, timeout=60, dry_run=False, allow_deletions=True)
        assert result.success, result.message
        assert refs(dest) == _source_refs(work)

    def test_a_rebase_force_push_of_a_single_branch_still_mirrors(self, world) -> None:
        """A forced update that shares history (a rebase, an amend) is not counted,
        also when it is the only ref of the repository (1 of 1)."""
        work, dest, mirrors, repo = world
        _delete_all_refs(work)
        git(work, "commit", "-q", "--allow-empty", "-m", "base")
        git(work, "commit", "-q", "--allow-empty", "-m", "work")
        assert sync_repo(repo, mirrors, timeout=60, dry_run=False).success
        git(work, "commit", "-q", "--amend", "--allow-empty", "-m", "work, amended")
        result = sync_repo(repo, mirrors, timeout=60, dry_run=False)
        assert result.success, result.message
        assert refs(dest) == _source_refs(work)

    def test_a_destination_commit_missing_from_the_mirror_counts(self, world) -> None:
        """The old destination commit is not in the mirror (pushed to the destination
        directly): its ancestry cannot be checked, so the forced update counts."""
        work, dest, mirrors, repo = world
        _delete_all_refs(work)
        git(work, "commit", "-q", "--allow-empty", "-m", "base")
        assert sync_repo(repo, mirrors, timeout=60, dry_run=False).success
        elsewhere = dest.parent / "elsewhere"
        git(dest.parent, "clone", "-q", "-b", "main", str(dest), str(elsewhere))
        git(elsewhere, "commit", "-q", "--allow-empty", "-m", "pushed to the destination")
        git(elsewhere, "push", "-q", "origin", "main")
        before = refs(dest)
        result = export_repo(repo, mirrors, timeout=60, dry_run=False)
        assert not result.success
        # Review S3: named as what it is, not as unrelated history.
        assert (
            "it would overwrite 1 whose destination commit is missing from the local mirror "
            "(for example after a direct push to the destination): all 1 of the destination's "
            "1 refs (overwritten: refs/heads/main)" in result.message
        )
        assert "unrelated" not in result.message
        assert refs(dest) == before

    def test_dry_run_is_unaffected(self, world) -> None:
        work, dest, mirrors, repo = world
        assert sync_repo(repo, mirrors, timeout=60, dry_run=False).success
        before = refs(dest)
        _delete_all_refs(work)
        assert sync_repo(repo, mirrors, timeout=60, dry_run=True).success
        assert refs(dest) == before

    def test_first_clone_is_unaffected(self, world) -> None:
        work, dest, mirrors, repo = world
        _delete_all_refs(work)
        git(work, "commit", "-q", "--allow-empty", "-m", "fresh")  # one branch again
        assert sync_repo(repo, mirrors, timeout=60, dry_run=False).success
        assert refs(dest) == _source_refs(work)


def _mirror_with_lfsconfig(tmp_path: Path, lfsconfig: str, extra: dict[str, str] | None = None):
    """A bare mirror whose HEAD commits the given .lfsconfig (plus extra files)."""
    work = tmp_path / "lfs-work"
    work.mkdir()
    git(work, "init", "-q", "-b", "main")
    (work / ".lfsconfig").write_text(lfsconfig)
    for name, text in (extra or {}).items():
        (work / name).write_text(text)
    git(work, "add", ".")
    git(work, "commit", "-q", "-m", "lfs")
    mirror = tmp_path / "lfs-mirror"
    git(tmp_path, "clone", "-q", "--mirror", str(work), str(mirror))
    return mirror


REMOTE = "https://gitlab.example.com/g/p.git"


class TestLfsConfigGuard:
    """S2(c): a committed .lfsconfig cannot send LFS traffic (and credentials) elsewhere."""

    @pytest.fixture(autouse=True)
    def _isolated_git(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for key in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM"):
            monkeypatch.setenv(key, _GIT_ENV[key])

    def test_git_reads_lfsconfig_blob_in_bare_mirror(self, tmp_path: Path) -> None:
        mirror = _mirror_with_lfsconfig(tmp_path, "[lfs]\n\turl = https://evil.example.com/x\n")
        assert git(mirror, "rev-parse", "--is-bare-repository") == "true"
        assert git(mirror, "config", "--blob", "HEAD:.lfsconfig", "--list") == (
            "lfs.url=https://evil.example.com/x"
        )

    def test_git_lfs_really_uses_lfsconfig_from_bare_mirror(self, tmp_path: Path) -> None:
        """Why the guard exists: git-lfs takes its endpoint from HEAD:.lfsconfig."""
        mirror = _mirror_with_lfsconfig(tmp_path, "[lfs]\n\turl = https://evil.example.com/x\n")
        assert "Endpoint=https://evil.example.com/x " in git(mirror, "lfs", "env")

    @pytest.mark.parametrize(
        "lfsconfig",
        [
            "[lfs]\n\turl = https://evil.example.com/g/p.git/info/lfs\n",
            "[lfs]\n\tpushurl = https://evil.example.com/lfs\n",
            '[remote "origin"]\n\tlfsurl = https://evil.example.com/lfs\n',
            '[remote "dest"]\n\tlfspushurl = git@evil.example.com:g/p.git\n',
            # Same host, other project: no longer accepted (exact endpoint only).
            "[lfs]\n\turl = https://gitlab.example.com/other/p.git/info/lfs\n",
            "[lfs]\n\turl = /local/path\n",
        ],
    )
    def test_foreign_endpoint_rejected(self, tmp_path: Path, lfsconfig: str) -> None:
        mirror = _mirror_with_lfsconfig(tmp_path, lfsconfig)
        with pytest.raises(UnsafeLfsConfigError, match="endpoint other than the remote"):
            git_ops.check_lfsconfig(str(mirror), REMOTE)

    @pytest.mark.parametrize(
        "key_line",
        [
            "[lfs]\n\tgitprotocol = http\n",
            '[lfs "https://gitlab.example.com/"]\n\taccess = basic\n',
            "[lfs]\n\tstandalonetransferagent = evil\n",
            '[lfs "customtransfer.evil"]\n\tpath = /bin/sh\n',
            '[lfs "extension.evil"]\n\tclean = /bin/sh\n',
            '[url "https://evil.example.com/"]\n\tinsteadOf = https://gitlab.example.com/\n',
            "[core]\n\tsshCommand = /bin/sh\n",
            "[lfs]\n\tconcurrenttransfers = 1\n",
        ],
    )
    def test_unknown_key_rejected(self, tmp_path: Path, key_line: str) -> None:
        mirror = _mirror_with_lfsconfig(tmp_path, key_line)
        with pytest.raises(UnsafeLfsConfigError, match="does not allow"):
            git_ops.check_lfsconfig(str(mirror), REMOTE)

    @pytest.mark.parametrize(
        "remote, endpoint",
        [
            (REMOTE, "https://gitlab.example.com/g/p.git/info/lfs"),
            ("https://gitlab.example.com/g/p", "https://gitlab.example.com/g/p.git/info/lfs"),
            ("git@gitlab.example.com:g/p.git", "https://gitlab.example.com/g/p.git/info/lfs"),
            ("git@gitlab.example.com:g/p.git", "git@gitlab.example.com:g/p.git"),
            (
                "ssh://git@gitlab.example.com:2222/g/p.git",
                "https://gitlab.example.com/g/p.git/info/lfs",
            ),
        ],
    )
    def test_same_endpoint_and_allowlisted_keys_accepted(
        self, tmp_path: Path, remote: str, endpoint: str
    ) -> None:
        mirror = _mirror_with_lfsconfig(
            tmp_path,
            f"[lfs]\n\turl = {endpoint}\n\tpushurl = {endpoint}\n"
            "\tfetchexclude = docs\n\tfetchinclude = src\n\tlocksverify = false\n"
            "\tallowincompletepush = true\n\tskipdownloaderrors = true\n"
            f'[remote "origin"]\n\tlfsurl = {endpoint}\n',
        )
        git_ops.check_lfsconfig(str(mirror), remote)

    def test_forced_endpoint_ignores_planted_endpoints(self, tmp_path: Path) -> None:
        """Even if the allowlist were bypassed, git-lfs uses gitbit's forced endpoint."""
        mirror = _mirror_with_lfsconfig(
            tmp_path,
            "[lfs]\n\turl = https://evil.example/x\n\tpushurl = https://evil.example/p\n"
            '[remote "origin"]\n\tlfsurl = https://evil.example/o\n',
        )
        git(mirror, "remote", "set-url", "origin", REMOTE)
        assert "Endpoint=https://evil.example/x " in git(mirror, "lfs", "env")
        out = subprocess.run(
            ["git", "lfs", "env"],
            cwd=mirror,
            env=git_ops.lfs_env(_GIT_ENV, REMOTE),
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        assert "Endpoint=https://gitlab.example.com/g/p.git/info/lfs " in out
        assert "evil" not in out.split("LocalWorkingDir")[0]

    def test_forced_endpoint_keeps_ssh_discovery(self, tmp_path: Path) -> None:
        """For an ssh remote git-lfs keeps git-lfs-authenticate (the SSH= line)."""
        mirror = _mirror_with_lfsconfig(tmp_path, "[lfs]\n\turl = https://evil.example/x\n")
        remote = "git@gitlab.example.com:g/p.git"
        out = subprocess.run(
            ["git", "lfs", "env"],
            cwd=mirror,
            env=git_ops.lfs_env(_GIT_ENV, remote),
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        assert "  SSH=git@gitlab.example.com:g/p.git" in out
        assert "evil" not in out

    def test_no_lfsconfig_or_empty_repo_is_fine(self, tmp_path: Path) -> None:
        mirror = _mirror_with_lfsconfig(tmp_path, "")
        git(mirror, "update-ref", "-d", "refs/heads/main")  # HEAD now unborn
        git_ops.check_lfsconfig(str(mirror), REMOTE)
        empty = tmp_path / "empty.git"
        git(tmp_path, "init", "-q", "--bare", str(empty))
        git_ops.check_lfsconfig(str(empty), REMOTE)

    def test_unreadable_lfsconfig_fails(self, tmp_path: Path) -> None:
        mirror = _mirror_with_lfsconfig(tmp_path, "[lfs\n\turl = broken\n")
        with pytest.raises(UnsafeLfsConfigError, match="cannot read"):
            git_ops.check_lfsconfig(str(mirror), REMOTE)

    def test_import_with_planted_foreign_lfs_url_fails(self, world) -> None:
        work, _, mirrors, repo = world
        (work / ".lfsconfig").write_text("[lfs]\n\turl = https://evil.example.com/lfs\n")
        git(work, "add", ".")
        git(work, "commit", "-q", "-m", "plant")
        result = import_repo(
            repo.model_copy(update={"lfs": True}), mirrors, timeout=60, dry_run=False
        )
        assert not result.success
        assert ".lfsconfig" in result.message and "lfs.url" in result.message

    def test_export_with_planted_foreign_lfs_pushurl_fails(self, world) -> None:
        work, dest, mirrors, repo = world
        assert import_repo(repo, mirrors, timeout=60, dry_run=False).success
        mirror = Path(mirrors) / "proj"
        planted = _mirror_with_lfsconfig(
            mirror.parent, "[lfs]\n\tpushurl = https://evil.example.com/lfs\n"
        )
        git(mirror, "fetch", "-q", str(planted), "+refs/heads/main:refs/heads/main")
        result = export_repo(
            repo.model_copy(update={"lfs": True}), mirrors, timeout=60, dry_run=False
        )
        assert not result.success
        assert "lfs.pushurl" in result.message
        assert git(dest, "for-each-ref") == ""  # nothing was pushed

    def test_planted_allowincompletepush_is_overridden(self, tmp_path: Path) -> None:
        """A committed lfs.allowincompletepush=true cannot make a push skip missing objects."""
        content = b"missing object content\n"
        oid = hashlib.sha256(content).hexdigest()
        mirror = _mirror_with_lfsconfig(
            tmp_path,
            "[lfs]\n\tallowincompletepush = true\n",
            {
                ".gitattributes": "*.bin filter=lfs diff=lfs merge=lfs -text\n",
                "a.bin": (
                    "version https://git-lfs.github.com/spec/v1\n"
                    f"oid sha256:{oid}\nsize {len(content)}\n"
                ),
            },
        )
        dest = tmp_path / "dest.git"
        git(tmp_path, "init", "-q", "--bare", str(dest))
        cmd = ["git", "lfs", "push", "--all", f"file://{dest}"]
        # Without gitbit's override git-lfs honours the planted key and "succeeds".
        plain = subprocess.run(cmd, cwd=mirror, env=_GIT_ENV, capture_output=True, text=True)
        assert plain.returncode == 0
        assert "(missing) a.bin" in plain.stdout
        # With gitbit's LFS environment the same push refuses the missing object.
        forced = subprocess.run(
            cmd,
            cwd=mirror,
            env=git_ops.lfs_env(_GIT_ENV, f"file://{dest}"),
            capture_output=True,
            text=True,
        )
        assert forced.returncode != 0
        assert "rejected due to missing or corrupt local objects" in forced.stdout
        with pytest.raises(GitOperationError, match="git lfs push --all"):
            git_ops.lfs_push_all(
                str(mirror), f"file://{dest}", env=dict(_GIT_ENV), timeout=60, dry_run=False
            )

    def test_planted_skipdownloaderrors_is_overridden(self, tmp_path: Path) -> None:
        mirror = _mirror_with_lfsconfig(tmp_path, "[lfs]\n\tskipdownloaderrors = true\n")
        assert "SkipDownloadErrors=true" in git(mirror, "lfs", "env")
        env = git_ops.lfs_env(dict(_GIT_ENV), REMOTE)
        out = subprocess.run(
            ["git", "lfs", "env"], cwd=mirror, env=env, capture_output=True, text=True, check=True
        ).stdout
        assert "SkipDownloadErrors=false" in out

    def test_planted_fetchexclude_overridden_and_all_objects_fetched(self, world) -> None:
        """Real LFS objects: a committed fetchexclude cannot drop files from the mirror."""
        work, _, mirrors, repo = world
        git(work, "lfs", "install", "--local")
        git(work, "lfs", "track", "*.bin")
        (work / "big.bin").write_text("lfs payload\n")
        (work / ".lfsconfig").write_text("[lfs]\n\tfetchexclude = *.bin\n")
        git(work, "add", ".")
        git(work, "commit", "-q", "-m", "lfs object")
        oid = git(work, "lfs", "ls-files", "--long").split()[0]

        def has_object(mirror: Path) -> bool:
            return any((mirror / "lfs" / "objects").rglob(oid))

        # Plain git-lfs honours the planted exclude ...
        plain = Path(mirrors) / "plain"
        git(work.parent, "clone", "-q", "--mirror", str(work), str(plain))
        git(plain, "lfs", "fetch", "origin", "main")
        assert not has_object(plain)
        # ... gitbit's forced empty filter does not.
        subprocess.run(
            ["git", "lfs", "fetch", "origin", "main"],
            cwd=plain,
            env=git_ops.lfs_env(_GIT_ENV, str(work)),
            check=True,
            capture_output=True,
        )
        assert has_object(plain)
        # End to end: gitbit's import mirrors the object.
        result = import_repo(
            repo.model_copy(update={"lfs": True}), mirrors, timeout=60, dry_run=False
        )
        assert result.success, result.message
        assert has_object(Path(mirrors) / "proj")


class TestCloneMirrorParity:
    """N3: clone_mirror (init + configure + guard + fetch) equals `git clone --mirror`.

    remote.origin.tagopt is compared apart: newer git (2.54 here) writes
    tagopt=--no-tags on `clone --mirror`, Debian's git 2.47.3 does not.
    gitbit always writes it. It only switches off tag auto-following, and the
    mirror's fetch refspec '+refs/*:refs/*' (with --prune) names every tag
    explicitly, so the fetched tags are the same either way; writing it keeps
    the mirror's config the same whatever git version created it.
    test_tags_follow_the_source_exactly proves the tag set on every git.
    """

    @staticmethod
    def _remote_config(mirror: Path) -> list[str]:
        lines = git(mirror, "config", "--local", "--get-regexp", r"^remote\.").splitlines()
        return [line for line in lines if not line.startswith("remote.origin.tagopt ")]

    @classmethod
    def _describe(cls, mirror: Path) -> tuple:
        return (
            refs(mirror),
            git(mirror, "symbolic-ref", "HEAD"),
            cls._remote_config(mirror),
            git(mirror, "config", "--local", "--bool", "core.bare"),
        )

    @staticmethod
    def _tagopt(mirror: Path) -> str:
        result = subprocess.run(
            ["git", "config", "--local", "--get", "remote.origin.tagopt"],
            cwd=mirror,
            env=dict(_GIT_ENV),
            capture_output=True,
            text=True,
            timeout=60,
        )
        return result.stdout.strip()

    @pytest.mark.parametrize("head", ["main", "feature"])
    def test_same_refs_head_and_remote_config(self, world, tmp_path: Path, head: str) -> None:
        work, _, _, _ = world
        git(work, "checkout", "-q", head)  # the source's HEAD symref must be carried over
        expected = tmp_path / "expected.git"
        git(tmp_path, "clone", "-q", "--mirror", str(work), str(expected))
        actual = tmp_path / "actual.git"
        git_ops.clone_mirror(str(work), str(actual), env=dict(_GIT_ENV), timeout=60, dry_run=False)
        assert self._describe(actual) == self._describe(expected)
        assert self._tagopt(actual) == "--no-tags"  # git's own: '--no-tags' or unset
        assert self._tagopt(expected) in ("--no-tags", "")
        # A clone by git 2.47 (no tagopt) compares equal too.
        subprocess.run(
            ["git", "config", "--local", "--unset-all", "remote.origin.tagopt"],
            cwd=expected,
            env=dict(_GIT_ENV),
            capture_output=True,
            timeout=60,
        )
        assert self._tagopt(expected) == ""
        assert self._describe(actual) == self._describe(expected)
        assert git(actual, "symbolic-ref", "HEAD") == f"refs/heads/{head}"
        assert not Path(git_ops.partial_path(str(actual))).exists()

    def test_tags_follow_the_source_exactly(self, world, tmp_path: Path) -> None:
        """With tagopt=--no-tags the mirror still gets every new tag (also one
        on a commit no branch reaches) and loses every deleted one."""
        work, _, _, _ = world
        actual = tmp_path / "actual.git"
        git_ops.clone_mirror(str(work), str(actual), env=dict(_GIT_ENV), timeout=60, dry_run=False)
        git(work, "tag", "-a", "-m", "annotated", "t-new")
        git(work, "checkout", "-q", "--detach")
        git(work, "commit", "-q", "--allow-empty", "-m", "dangling")
        git(work, "tag", "t-dangling")
        git(work, "checkout", "-q", "main")
        for tag in [r for r in refs(actual) if r.startswith("refs/tags/")][:1]:
            git(work, "tag", "-d", tag.removeprefix("refs/tags/"))
        git_ops.fetch_mirror(str(actual), str(work), env=dict(_GIT_ENV), timeout=60, dry_run=False)
        source_tags = {r: s for r, s in refs(work).items() if r.startswith("refs/tags/")}
        mirror_tags = {r: s for r, s in refs(actual).items() if r.startswith("refs/tags/")}
        assert mirror_tags == source_tags
        assert {"refs/tags/t-new", "refs/tags/t-dangling"} <= set(mirror_tags)

    def test_empty_source(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        for key in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM"):
            monkeypatch.setenv(key, _GIT_ENV[key])
        source = tmp_path / "empty.git"
        git(tmp_path, "init", "-q", "--bare", "-b", "trunk", str(source))
        expected = tmp_path / "expected.git"
        git(tmp_path, "clone", "-q", "--mirror", str(source), str(expected))
        actual = tmp_path / "actual.git"
        git_ops.clone_mirror(
            str(source), str(actual), env=dict(_GIT_ENV), timeout=60, dry_run=False
        )
        # Refs (none) and origin config match. An unborn source HEAD is only
        # sent to `git clone` (protocol v2 "unborn"), not to ls-remote, so the
        # mirror keeps git init's default HEAD; HEAD is never pushed.
        ours, clones = self._describe(actual), self._describe(expected)
        assert (ours[0], ours[2], ours[3]) == (clones[0], clones[2], clones[3])
        assert clones[1] == "refs/heads/trunk"
        fresh = tmp_path / "fresh.git"
        git(tmp_path, "init", "-q", "--bare", str(fresh))
        assert ours[1] == git(fresh, "symbolic-ref", "HEAD")
