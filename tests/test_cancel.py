"""Tests for gitbit.cancel and the interruptible git runner (real child processes)."""

from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from gitbit import cancel
from gitbit.exceptions import GitOperationError, OperationCancelled
from gitbit.git_ops import _run_command


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _wait_dead(pids: list[int], seconds: float = 10.0) -> list[int]:
    """The pids still alive after up to `seconds` (zombies of ours are reaped by Popen)."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        alive = [p for p in pids if _alive(p)]
        if not alive:
            return []
        time.sleep(0.05)
    return [p for p in pids if _alive(p)]


def _wait_for_lines(path: Path, count: int, seconds: float = 10.0) -> list[int]:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if path.exists():
            lines = path.read_text().split()
            if len(lines) >= count:
                return [int(x) for x in lines]
        time.sleep(0.02)
    raise AssertionError(f"{path} did not get {count} lines")


class TestState:
    def test_nothing_requested(self) -> None:
        assert not cancel.requested()
        cancel.check()
        cancel.sleep(0)
        assert cancel.signal_name() == "interrupt" and cancel.exit_code() == 130

    @pytest.mark.parametrize(
        "signum, name, code", [(signal.SIGINT, "SIGINT", 130), (signal.SIGTERM, "SIGTERM", 143)]
    )
    def test_request(self, signum: int, name: str, code: int) -> None:
        cancel.request(signum)
        assert cancel.requested() and cancel.signal_name() == name and cancel.exit_code() == code
        with pytest.raises(OperationCancelled, match=f"interrupted \\({name}\\) during x"):
            cancel.check("during x")
        with pytest.raises(OperationCancelled):
            cancel.sleep(60)  # returns at once
        cancel.reset()
        assert not cancel.requested()

    def test_spawn_after_request_starts_nothing(self, tmp_path: Path) -> None:
        cancel.request(signal.SIGINT)
        marker = tmp_path / "started"
        with pytest.raises(OperationCancelled):
            cancel.spawn(["sh", "-c", f"touch {marker}"])
        time.sleep(0.2)
        assert not marker.exists()


class TestChildren:
    def test_request_stops_the_whole_process_group(self, tmp_path: Path) -> None:
        pidfile = tmp_path / "pids"
        process = cancel.spawn(
            ["sh", "-c", f"echo $$ >> {pidfile}; sleep 60 & echo $! >> {pidfile}; wait"]
        )
        pids = _wait_for_lines(pidfile, 2)
        cancel.request(signal.SIGTERM)
        process.wait(10)
        cancel.release(process)
        assert _wait_dead(pids) == []

    def test_child_ignoring_sigterm_is_killed_after_the_grace_period(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(cancel, "GRACE_SECONDS", 0.3)
        pidfile = tmp_path / "pids"
        process = cancel.spawn(["sh", "-c", f"trap '' TERM; echo $$ > {pidfile}; sleep 60"])
        _wait_for_lines(pidfile, 1)
        start = time.monotonic()
        cancel.request(signal.SIGINT)
        process.wait(10)
        cancel.release(process)
        assert 0.25 <= time.monotonic() - start < 5

    def test_second_request_kills_at_once(self, tmp_path: Path) -> None:
        pidfile = tmp_path / "pids"
        process = cancel.spawn(["sh", "-c", f"trap '' TERM; echo $$ > {pidfile}; sleep 60"])
        _wait_for_lines(pidfile, 1)
        cancel.request(signal.SIGINT)
        cancel.request(signal.SIGINT)
        process.wait(5)
        cancel.release(process)

    def test_signalling_a_finished_child_is_harmless(self) -> None:
        process = cancel.spawn(["true"])
        process.wait(10)
        cancel.kill_group(process)  # already gone: no error
        cancel.release(process)


class TestHandlers:
    @pytest.mark.parametrize("signum, code", [(signal.SIGINT, 130), (signal.SIGTERM, 143)])
    def test_signal_requests_and_restore(self, signum: int, code: int, caplog) -> None:
        before = signal.getsignal(signum)
        restore = cancel.install_handlers()
        try:
            os.kill(os.getpid(), signum)
            deadline = time.monotonic() + 5
            while not cancel.requested() and time.monotonic() < deadline:
                time.sleep(0.01)
            os.kill(os.getpid(), signum)  # a second signal: no second message
        finally:
            restore()
        assert cancel.requested() and cancel.exit_code() == code
        assert signal.getsignal(signum) is before
        assert caplog.text.count("received: stopping") == 1


class TestRunCommand:
    def test_running_command_is_stopped_and_raises(self, tmp_path: Path) -> None:
        pidfile = tmp_path / "pids"
        outcome: dict[str, Any] = {}

        def run() -> None:
            try:
                _run_command(
                    ["sh", "-c", f"echo $$ >> {pidfile}; sleep 60 & echo $! >> {pidfile}; wait"]
                )
            except BaseException as e:  # noqa: B036 - recorded for the assertion
                outcome["error"] = e

        thread = threading.Thread(target=run)
        thread.start()
        pids = _wait_for_lines(pidfile, 2)
        cancel.request(signal.SIGINT)
        thread.join(10)
        assert isinstance(outcome.get("error"), OperationCancelled)
        assert "interrupted (SIGINT)" in str(outcome["error"])
        assert _wait_dead(pids) == []

    def test_timeout_kills_the_whole_group(self, tmp_path: Path) -> None:
        pidfile = tmp_path / "pids"
        with pytest.raises(GitOperationError, match="timed out after 1s"):
            _run_command(
                ["sh", "-c", f"sleep 60 & echo $! > {pidfile}; wait"],
                timeout=1,
            )
        assert _wait_dead(_wait_for_lines(pidfile, 1)) == []

    def test_request_while_starting_stops_the_new_child(self, mocker: Any) -> None:
        real_spawn = cancel.spawn

        def spawn_then_interrupt(cmd: list[str], **kwargs: Any) -> subprocess.Popen:
            process = real_spawn(cmd, **kwargs)
            cancel.request(signal.SIGTERM)  # arrives just after the start
            return process

        mocker.patch("gitbit.git_ops.cancel.spawn", side_effect=spawn_then_interrupt)
        start = time.monotonic()
        with pytest.raises(OperationCancelled, match="SIGTERM"):
            _run_command(["sh", "-c", "sleep 60"])
        assert time.monotonic() - start < 10

    def test_successful_command_is_not_affected_by_a_later_request(self) -> None:
        result = _run_command(["sh", "-c", "echo ok"])
        assert result.stdout.strip() == "ok"
        cancel.request(signal.SIGINT)
        result = _run_command(["sh", "-c", "exit 0"], dry_run=True)  # nothing spawned
        assert result.returncode == 0


class TestTimerScope:
    def test_old_timer_never_kills_a_later_child(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A grace-period SIGKILL only targets the children signalled with it; a
        reset() cancels it (found when a timer of one test killed another's git)."""
        monkeypatch.setattr(cancel, "GRACE_SECONDS", 0.3)
        first = cancel.spawn(["sh", "-c", "trap '' TERM; sleep 60"])
        time.sleep(0.2)
        cancel.request(signal.SIGINT)
        cancel.reset()
        later = cancel.spawn(["sleep", "60"])
        try:
            time.sleep(0.8)
            assert later.poll() is None and first.poll() is None
        finally:
            for process in (first, later):
                cancel.kill_group(process)
                process.wait(10)
                cancel.release(process)

    def test_survivor_kill_targets_only_the_given_children(self) -> None:
        bystander = cancel.spawn(["sleep", "60"])
        target = cancel.spawn(["sleep", "60"])
        try:
            cancel._kill_survivors([target])
            target.wait(10)
            assert bystander.poll() is None
        finally:
            cancel.kill_group(bystander)
            bystander.wait(10)
            for process in (bystander, target):
                cancel.release(process)
