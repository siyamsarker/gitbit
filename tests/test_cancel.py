"""Tests for gitbit.cancel and the interruptible git runner (real child processes)."""

from __future__ import annotations

import os
import select
import signal
import subprocess
import sys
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
    @pytest.mark.parametrize(
        "signum, code",
        [(signal.SIGINT, 130), (signal.SIGTERM, 143), (signal.SIGHUP, 129), (signal.SIGQUIT, 131)],
    )
    def test_signal_requests_and_restore(self, signum: int, code: int, caplog) -> None:
        before = {sig: signal.getsignal(sig) for sig in cancel.SIGNALS}
        restore = cancel.install_handlers()
        try:
            os.kill(os.getpid(), signum)
            deadline = time.monotonic() + 5
            while not cancel.requested() and time.monotonic() < deadline:
                time.sleep(0.01)
            os.kill(os.getpid(), signum)  # a second signal: no second message
            while "received: stopping" not in caplog.text and time.monotonic() < deadline:
                time.sleep(0.01)
        finally:
            restore()
        assert cancel.requested() and cancel.exit_code() == code
        assert {sig: signal.getsignal(sig) for sig in cancel.SIGNALS} == before
        assert caplog.text.count("received: stopping") == 1
        # Logged by the watcher thread, never inside the signal handler.
        record = next(r for r in caplog.records if "received: stopping" in r.getMessage())
        assert record.threadName == "gitbit-cancel"

    def test_finish_without_an_interruption_restores_the_handlers(self) -> None:
        before = {sig: signal.getsignal(sig) for sig in cancel.SIGNALS}
        restore = cancel.install_handlers()
        assert cancel.finish(restore) is False
        assert {sig: signal.getsignal(sig) for sig in cancel.SIGNALS} == before

    def test_finish_after_an_interruption_ignores_the_signals_until_exit(self) -> None:
        restore = cancel.install_handlers()
        cancel.request(signal.SIGTERM)
        assert cancel.finish(restore) is True
        assert all(signal.getsignal(sig) is signal.SIG_IGN for sig in cancel.SIGNALS)
        os.kill(os.getpid(), signal.SIGINT)  # ignored: no KeyboardInterrupt
        time.sleep(0.05)
        assert cancel.exit_code() == 143  # the first signal decides

    @pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGHUP])
    def test_signal_pending_at_the_decision_counts_as_an_interruption(self, signum: int) -> None:
        """A signal that arrives while finish() decides (blocked, pending) is
        this command's interruption, and is then ignored, never delivered."""
        restore = cancel.install_handlers()
        signal.pthread_sigmask(signal.SIG_BLOCK, {signum})
        try:
            # To this thread: a process-directed signal may go to another thread.
            signal.pthread_kill(threading.main_thread().ident or 0, signum)
            assert signum in signal.sigpending()
            assert not cancel.requested()  # not handled yet
            assert cancel.finish(restore) is True
            assert cancel.signal_name() == signal.Signals(signum).name
        finally:
            signal.pthread_sigmask(signal.SIG_UNBLOCK, {signum})  # discarded: SIG_IGN
        time.sleep(0.05)
        assert signum not in signal.sigpending()

    def test_handler_only_sets_flags_and_signals(self, mocker: Any) -> None:
        log = mocker.patch.object(cancel.logger, "warning")
        timer = mocker.patch("gitbit.cancel.threading.Timer")
        cancel._handler(signal.SIGTERM, None)
        assert cancel.requested()
        log.assert_not_called()
        timer.assert_not_called()

    def test_watcher_stops_with_nothing_to_do(self) -> None:
        restore = cancel.install_handlers()
        restore()
        time.sleep(0.2)
        assert not any(t.name == "gitbit-cancel" for t in threading.enumerate())

    def test_watcher_escalates_after_the_grace_period(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(cancel, "GRACE_SECONDS", 0.3)
        pidfile = tmp_path / "pids"
        process = cancel.spawn(["sh", "-c", f"trap '' TERM; echo $$ > {pidfile}; sleep 60"])
        _wait_for_lines(pidfile, 1)
        restore = cancel.install_handlers()
        try:
            os.kill(os.getpid(), signal.SIGTERM)
            assert process.wait(10) == -signal.SIGKILL
        finally:
            restore()
            cancel.release(process)

    def test_default_sigint_for_a_prompt(self) -> None:
        restore = cancel.install_handlers()
        try:
            with cancel.default_sigint():
                with pytest.raises(KeyboardInterrupt):
                    os.kill(os.getpid(), signal.SIGINT)
                    time.sleep(1)
            assert signal.getsignal(signal.SIGINT) is cancel._handler
        finally:
            restore()
        assert not cancel.requested()


class TestGrandchildren:
    def test_group_is_killed_when_the_leader_exited_but_a_grandchild_ignores_sigterm(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review (c): the leader exits on SIGTERM, its grandchild ignores it."""
        monkeypatch.setattr(cancel, "GRACE_SECONDS", 0.3)
        pidfile = tmp_path / "pids"
        process = cancel.spawn(
            [
                "sh",
                "-c",
                f"sh -c \"trap '' TERM; echo \\$\\$ > {pidfile}; exec sleep 60\" "
                ">/dev/null 2>&1 & wait",
            ]
        )
        grandchild = _wait_for_lines(pidfile, 1)
        cancel.request(signal.SIGTERM)
        assert cancel.wait_exit(process, 10)  # the leader exits on SIGTERM (not reaped)
        assert _wait_dead(grandchild) == []  # the escalation killed the group
        cancel.reap(process)
        cancel.release(process)

    def test_run_command_leaves_no_grandchild(self, tmp_path: Path) -> None:
        pidfile = tmp_path / "pids"
        outcome: dict[str, Any] = {}

        def run() -> None:
            try:
                _run_command(
                    [
                        "sh",
                        "-c",
                        f"sh -c \"trap '' TERM; echo \\$\\$ > {pidfile}; exec sleep 60\" "
                        ">/dev/null 2>&1 & wait",
                    ]
                )
            except BaseException as e:  # noqa: B036 - recorded for the assertion
                outcome["error"] = e

        thread = threading.Thread(target=run)
        thread.start()
        grandchild = _wait_for_lines(pidfile, 1)
        cancel.request(signal.SIGINT)
        thread.join(15)
        assert isinstance(outcome.get("error"), OperationCancelled)
        assert _wait_dead(grandchild) == []

    def test_atexit_kills_tracked_children(self) -> None:
        process = cancel.spawn(["sleep", "60"])
        cancel._kill_all_children()
        assert process.wait(10) == -signal.SIGKILL
        cancel.release(process)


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


class TestNoSignalAfterReap:
    """Security review: a process group ID may be reused once its leader was
    reaped and the group is empty; gitbit never signals it after reap()."""

    def test_stale_escalation_after_reap_signals_nothing(self, mocker: Any) -> None:
        process = cancel.spawn(["true"])
        assert cancel.wait_exit(process, 10)
        cancel.reap(process)
        killpg = mocker.patch("gitbit.cancel.os.killpg")
        cancel._kill_survivors([process])
        cancel.kill_group(process)
        cancel.release(process)
        cancel._kill_survivors([process])  # also once it is no longer tracked
        killpg.assert_not_called()

    def test_child_being_reaped_is_skipped(self, mocker: Any) -> None:
        process = cancel.spawn(["sleep", "60"])
        killpg = mocker.patch("gitbit.cancel.os.killpg")
        with cancel._lock:
            cancel._reaping.add(process)  # as reap() marks it before wait()
        cancel.kill_group(process)
        killpg.assert_not_called()
        mocker.stopall()
        with cancel._lock:
            cancel._reaping.discard(process)
        cancel.kill_group(process)
        cancel.reap(process)
        cancel.release(process)

    def test_restore_drops_a_pending_escalation(
        self, mocker: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(cancel, "GRACE_SECONDS", 0.3)
        process = cancel.spawn(["sleep", "60"])
        restore = cancel.install_handlers()
        cancel._trigger(signal.SIGTERM)  # what the handler does
        assert cancel.wait_exit(process, 10)
        restore()  # the command is done
        killpg = mocker.patch("gitbit.cancel.os.killpg")
        time.sleep(0.6)
        killpg.assert_not_called()
        cancel.reap(process)
        cancel.release(process)

    def test_reset_stops_watchers_and_timers(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(cancel, "GRACE_SECONDS", 60)
        process = cancel.spawn(["sh", "-c", "trap '' TERM; sleep 60"])
        time.sleep(0.2)
        restore = cancel.install_handlers()
        cancel.request(signal.SIGTERM)
        assert cancel._timers and cancel._watchers
        cancel.reset()
        assert not cancel._timers and not cancel._watchers
        restore()
        cancel.kill_group(process)
        cancel.reap(process)
        cancel.release(process)


_NO_KQUEUE = pytest.mark.skipif(
    not hasattr(select, "kqueue"),
    reason="select.kqueue exists only on macOS / BSD (Linux uses waitid)",
)


class TestWaitExit:
    @_NO_KQUEUE
    def test_kqueue_wait_does_not_reap(self) -> None:
        process = cancel.spawn(["sleep", "60"])
        assert cancel._wait_exit_kqueue(process, 0.1) is False  # still running
        cancel.kill_group(process)
        assert cancel._wait_exit_kqueue(process, 10) is True
        assert process.returncode is None  # a zombie, not reaped
        assert cancel.reap(process) == -signal.SIGKILL
        cancel.release(process)

    @_NO_KQUEUE
    def test_kqueue_wait_for_a_vanished_pid(self, monkeypatch: pytest.MonkeyPatch) -> None:
        class Queue:
            def control(self, *a: Any) -> list:
                raise ProcessLookupError

            def close(self) -> None:
                pass

        monkeypatch.setattr(select, "kqueue", lambda: Queue())
        monkeypatch.setattr(select, "kevent", lambda *a, **k: None)
        assert cancel._wait_exit_kqueue(type("P", (), {"pid": 1})(), 1) is True

    def test_waitid_wait(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The Linux path (waitid with WNOWAIT), with a fake waitid where the
        platform has none."""
        answers = [None, None, object()]
        calls: list[tuple] = []

        def waitid(idtype: int, pid: int, options: int) -> Any:
            calls.append((idtype, pid, options))
            return answers.pop(0)

        monkeypatch.setattr(os, "waitid", waitid, raising=False)
        proc = type("P", (), {"pid": 4242})()
        assert cancel._wait_exit_waitid(proc, 10) is True
        assert len(calls) == 3 and all(c[1] == 4242 for c in calls)
        assert all(c[2] & os.WNOHANG for c in calls)
        answers[:] = [None] * 1000
        assert cancel._wait_exit_waitid(proc, 0.05) is False

    @pytest.mark.skipif(sys.platform != "linux", reason="waitid(WNOWAIT) is gitbit's Linux path")
    def test_real_waitid_wait_does_not_reap(self) -> None:
        process = cancel.spawn(["sleep", "60"])
        assert cancel._wait_exit_waitid(process, 0.1) is False  # still running
        cancel.kill_group(process)
        assert cancel._wait_exit_waitid(process, 10) is True
        assert process.returncode is None  # a zombie, not reaped
        assert cancel.reap(process) == -signal.SIGKILL
        cancel.release(process)

    def test_wait_exit_works_on_this_platform(self) -> None:
        """The path wait_exit() chooses here (kqueue or waitid) sees a real exit."""
        process = cancel.spawn(["true"])
        assert cancel.wait_exit(process, 10) is True
        assert process.returncode is None and cancel.reap(process) == 0
        cancel.release(process)


class TestSignalGroup:
    @pytest.mark.parametrize("error", [ProcessLookupError, PermissionError])
    def test_a_group_that_is_gone_is_ignored(self, mocker: Any, error: type) -> None:
        """killpg on a group whose processes are all gone: ESRCH, or EPERM where
        only a zombie leader is left (macOS)."""
        process = cancel.spawn(["true"])
        try:
            assert cancel.wait_exit(process, 10)
            killpg = mocker.patch("gitbit.cancel.os.killpg", side_effect=error)
            cancel.kill_group(process)  # no error
            killpg.assert_called_once_with(process.pid, signal.SIGKILL)
        finally:
            cancel.reap(process)
            cancel.release(process)


class TestExecute:
    def test_keyboard_interrupt_kills_and_reaps_the_child(self, mocker: Any) -> None:
        from gitbit import git_ops

        started: list[Any] = []
        real_spawn = cancel.spawn

        def spawn(cmd: list[str], **kwargs: Any) -> Any:
            started.append(real_spawn(cmd, **kwargs))
            return started[-1]

        mocker.patch("gitbit.git_ops.cancel.spawn", side_effect=spawn)
        mocker.patch("gitbit.git_ops.cancel.wait_exit", side_effect=KeyboardInterrupt)
        with pytest.raises(KeyboardInterrupt):
            git_ops._run_command(["sleep", "60"])
        assert started[0].returncode == -signal.SIGKILL

    def test_output_decoding(self, tmp_path: Path) -> None:
        import tempfile

        from gitbit.git_ops import _decoded

        with tempfile.TemporaryFile() as fh:
            fh.write(b"a\r\nb\rc\xff")
            assert _decoded(fh, False, "replace") == b"a\r\nb\rc\xff"
            assert _decoded(fh, True, "replace") == "a\nb\nc\ufffd"

    def test_large_output_cannot_block(self) -> None:
        result = _run_command(["sh", "-c", "head -c 5000000 /dev/zero | tr '\\0' x"])
        assert len(result.stdout) == 5_000_000
