"""Real-process interruption tests: SIGINT / SIGTERM sent to a running gitbit CLI.

Lab: with --parallel 1, Ctrl-C during project 1's export let project 1 AND the
queued project 2 run to the end, then printed 'Aborted!' with no summary and
no state update. These tests run the CLI as its own process and signal it.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

_GIT_ID = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
}


def _env(home: Path) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("GIT_", "XDG_", "COV_CORE", "COVERAGE"))
    }
    env.update(HOME=str(home), PYTHONPATH=str(ROOT), PYTHONDONTWRITEBYTECODE="1")
    return env


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _wait_for(predicate, seconds: float = 30.0) -> None:  # type: ignore[no-untyped-def]
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError("condition not reached")


def _start(args: list[str], home: Path, log: Path) -> subprocess.Popen:
    with open(log, "wb") as out:
        return subprocess.Popen(
            [sys.executable, *args],
            cwd=ROOT,
            env=_env(home),
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=subprocess.STDOUT,
        )


@pytest.fixture()
def slow_remote(tmp_path: Path) -> tuple[Path, Path, Path]:
    """A source repository whose upload-pack hangs (and starts a grandchild)."""
    home = tmp_path / "home"
    home.mkdir()
    pidfile = tmp_path / "upload-pack.pids"
    slow = tmp_path / "slow-upload-pack"
    slow.write_text(
        "#!/bin/sh\n"
        f"echo $$ >> '{pidfile}'\n"
        "sleep 300 &\n"
        f"echo $! >> '{pidfile}'\n"
        "wait\n"
    )
    slow.chmod(0o755)
    # git runs remote.origin.uploadpack for a local-path remote.
    (home / ".gitconfig").write_text(f'[remote "origin"]\n\tuploadpack = {slow}\n')
    source = tmp_path / "source"
    env = {**os.environ, **_GIT_ID, "GIT_CONFIG_GLOBAL": os.devnull}
    subprocess.run(["git", "init", "-q", "-b", "main", str(source)], check=True, env=env)
    (source / "a.txt").write_text("a")
    subprocess.run(["git", "-C", str(source), "add", "."], check=True, env=env)
    subprocess.run(["git", "-C", str(source), "commit", "-qm", "a"], check=True, env=env)
    for name in ("dest-a.git", "dest-b.git"):
        subprocess.run(["git", "init", "-q", "--bare", str(tmp_path / name)], check=True, env=env)
    config = tmp_path / "repos.json"
    config.write_text(
        json.dumps(
            {
                "global": {"parallel": 1, "timeout": 600, "mirrors_dir": str(tmp_path / "m")},
                "repos": [
                    {"name": "RepoA", "source": str(source), "dest": str(tmp_path / "dest-a.git")},
                    {"name": "RepoB", "source": str(source), "dest": str(tmp_path / "dest-b.git")},
                ],
            }
        )
    )
    return home, config, pidfile


@pytest.mark.parametrize("signum, code", [(signal.SIGINT, 130), (signal.SIGTERM, 143)])
def test_sync_all_stops_git_and_saves_state(
    tmp_path: Path, slow_remote: tuple[Path, Path, Path], signum: int, code: int
) -> None:
    home, config, pidfile = slow_remote
    log = tmp_path / "out.log"
    process = _start(["-m", "gitbit", "sync-all", "-c", str(config)], home, log)
    try:
        _wait_for(lambda: pidfile.exists() and len(pidfile.read_text().split()) >= 2)
        pids = [int(p) for p in pidfile.read_text().split()]
        assert all(_alive(p) for p in pids)
        process.send_signal(signum)
        assert process.wait(timeout=60) == code, log.read_text()
    finally:
        if process.poll() is None:
            process.kill()
    # No orphan: the upload-pack script and its grandchild are gone.
    _wait_for(lambda: not any(_alive(p) for p in pids), seconds=15)
    output = log.read_text()
    assert f"Interrupted ({signal.Signals(signum).name})" in output
    state = json.loads((tmp_path / "m" / ".gitbit-state.json").read_text())["repos"]
    assert state["RepoA"]["last_sync_status"] == "interrupted"
    assert state["RepoB"]["last_sync_status"] == "interrupted"
    assert "before it started" in state["RepoB"]["last_error"]
    # RepoB never started: its upload-pack never ran (only RepoA's two pids).
    assert len(pidfile.read_text().split()) == 2


@pytest.mark.parametrize("signum, code", [(signal.SIGINT, 130), (signal.SIGTERM, 143)])
def test_migrate_stops_during_export_and_records_every_project(
    tmp_path: Path, signum: int, code: int
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    log = tmp_path / "out.log"
    process = _start(["-m", "tests.interrupt_harness", str(tmp_path)], home, log)
    try:
        _wait_for(lambda: (tmp_path / "exporting").exists())
        started = time.monotonic()
        process.send_signal(signum)
        assert process.wait(timeout=60) == code, log.read_text()
        assert time.monotonic() - started < 15
    finally:
        if process.poll() is None:
            process.kill()
    output = log.read_text()
    assert "Summary: 0 succeeded, 2 failed" in output
    state = json.loads((tmp_path / "work" / ".gitbit-state.json").read_text())["repos"]
    assert state["g__one"]["last_sync_status"] == "interrupted"
    assert state["g__two"]["last_sync_status"] == "interrupted"
    assert "before it started" in state["g__two"]["last_error"]
    journal = json.loads((tmp_path / "work" / "journal" / "g__one.json").read_text())
    assert journal["status"] == "interrupted" and journal["failed_stage"] == "export"
    assert not (tmp_path / "work" / "journal" / "g__two.json").exists()


def _start_session(args: list[str], home: Path, log: Path) -> subprocess.Popen:
    """Like a terminal job: the CLI leads its own session and process group."""
    with open(log, "wb") as out:
        return subprocess.Popen(
            [sys.executable, *args],
            cwd=ROOT,
            env=_env(home),
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )


@pytest.mark.parametrize("signum, code", [(signal.SIGHUP, 129), (signal.SIGQUIT, 131)])
def test_hangup_of_the_terminal_stops_git_and_saves_state(
    tmp_path: Path, slow_remote: tuple[Path, Path, Path], signum: int, code: int
) -> None:
    """Review: git runs in its own session, so a terminal hangup (SIGHUP to
    gitbit's process group) killed gitbit and left git running, state unsaved."""
    home, config, pidfile = slow_remote
    log = tmp_path / "out.log"
    process = _start_session(["-m", "gitbit", "sync-all", "-c", str(config)], home, log)
    try:
        _wait_for(lambda: pidfile.exists() and len(pidfile.read_text().split()) >= 2)
        pids = [int(p) for p in pidfile.read_text().split()]
        os.killpg(process.pid, signum)  # what the tty driver does on hangup
        assert process.wait(timeout=60) == code, log.read_text()
    finally:
        if process.poll() is None:
            process.kill()
    _wait_for(lambda: not any(_alive(p) for p in pids), seconds=15)
    state = json.loads((tmp_path / "m" / ".gitbit-state.json").read_text())["repos"]
    assert state["RepoA"]["last_sync_status"] == "interrupted"


def test_hangup_during_single_sync(tmp_path: Path, slow_remote: tuple[Path, Path, Path]) -> None:
    home, config, pidfile = slow_remote
    source = tmp_path / "source"
    log = tmp_path / "out.log"
    args = ["-m", "gitbit", "sync", "--source", str(source), "--dest"]
    args += [str(tmp_path / "dest-a.git"), "--mirrors-dir", str(tmp_path / "single")]
    process = _start_session(args, home, log)
    try:
        _wait_for(lambda: pidfile.exists() and len(pidfile.read_text().split()) >= 2)
        pids = [int(p) for p in pidfile.read_text().split()]
        os.killpg(process.pid, signal.SIGHUP)
        assert process.wait(timeout=60) == 129, log.read_text()
    finally:
        if process.poll() is None:
            process.kill()
    _wait_for(lambda: not any(_alive(p) for p in pids), seconds=15)
    assert "Interrupted (SIGHUP)" in log.read_text()


@pytest.mark.parametrize("harness", ["sync-all", "migrate"])
def test_second_ctrl_c_cannot_lose_the_state(
    tmp_path: Path, slow_remote: tuple[Path, Path, Path], harness: str
) -> None:
    """Review: the handlers were removed before the state was saved, so a second
    Ctrl-C raised KeyboardInterrupt there and the state file was never written.
    Lab (Linux, 2 of 6 runs): a second Ctrl-C after the state was saved but
    before exit(130) ended gitbit by the signal (-2).

    Deterministic: after the first Ctrl-C, Ctrl-C is sent again every 10 ms
    until gitbit exits, so a signal reaches every stage of the shutdown -
    while git is stopped, while the state is saved, and between the save and
    the exit. The outcome must always be exit code 130 with the state saved.
    """
    home, config, pidfile = slow_remote
    log = tmp_path / "out.log"
    if harness == "sync-all":
        process = _start(["-m", "gitbit", "sync-all", "-c", str(config)], home, log)
        ready = lambda: pidfile.exists() and len(pidfile.read_text().split()) >= 2  # noqa: E731
    else:
        process = _start(["-m", "tests.interrupt_harness", str(tmp_path)], home, log)
        ready = lambda: (tmp_path / "exporting").exists()  # noqa: E731
    try:
        _wait_for(ready)
        process.send_signal(signal.SIGINT)
        deadline = time.monotonic() + 60
        while process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.01)
            with contextlib.suppress(ProcessLookupError):
                process.send_signal(signal.SIGINT)
        assert process.wait(timeout=5) == 130, log.read_text()
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)
    assert "Traceback" not in log.read_text()
    data = "m" if harness == "sync-all" else "work"  # mirrors_dir or work_dir
    state = json.loads((tmp_path / data / ".gitbit-state.json").read_text())["repos"]
    assert all(entry["last_sync_status"] == "interrupted" for entry in state.values())
    assert len(state) == 2
