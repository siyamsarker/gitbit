"""Shared pytest fixtures for gitbit tests."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Iterator

import pytest
from tenacity import wait_none


@pytest.fixture(autouse=True)
def _isolated_home(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Never let a test touch the real ~/.gitbit (state file, logs, mirrors)."""
    from gitbit import cli

    home = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(home))
    # git children inherit XDG_CONFIG_HOME (auth.child_env); never read the
    # developer's real $XDG_CONFIG_HOME/git/config from a test.
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setattr(cli, "STATE_FILE", home / ".gitbit" / "state.json")
    monkeypatch.setattr(cli, "_LOG_DIR", home / ".gitbit" / "logs")
    monkeypatch.setattr(cli, "_LOG_FILE", home / ".gitbit" / "logs" / "gitbit.log")


@pytest.fixture(autouse=True, scope="session")
def _umask_022() -> Iterator[None]:
    """Run the suite under umask 022 whatever the runner's.

    Debian's and Ubuntu's default umask is 002: directories the tests create
    came out group-writable, and gitbit (rightly) refused them, failing tests
    that are not about the umask. Tests of the umask-002 cases create that
    situation explicitly with chmod (e.g. work.chmod(0o775)); tests of
    gitbit's own umask call os.umask() themselves.
    """
    original = os.umask(0o022)
    yield
    os.umask(original)


@pytest.fixture(autouse=True)
def _restore_umask() -> Iterator[None]:
    """The CLI sets a process-wide umask of 077; never let it leak into other tests."""
    original = os.umask(0o022)
    os.umask(original)
    yield
    os.umask(original)


@pytest.fixture(autouse=True)
def _restore_excepthooks() -> Iterator[None]:
    """The CLI installs process-wide exception hooks; restore them after every test."""
    import sys
    import threading

    hooks = sys.excepthook, threading.excepthook, sys.unraisablehook
    yield
    sys.excepthook, threading.excepthook, sys.unraisablehook = hooks


@pytest.fixture(autouse=True)
def _no_interruption() -> Iterator[None]:
    """An interruption requested by one test (cancel.request()) never leaks into
    another, nor do the signal handlers of an interrupted command (it ignores
    the signals until it exits: cancel.finish)."""
    import signal

    from gitbit import cancel

    handlers = {sig: signal.getsignal(sig) for sig in cancel.SIGNALS}
    cancel.reset()
    yield
    cancel.reset()
    for sig, handler in handlers.items():
        signal.signal(sig, handler)


@pytest.fixture(autouse=True)
def _no_retry_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the retry count but skip the backoff sleeps so tests stay fast."""
    from gitbit import git_ops

    monkeypatch.setitem(git_ops._RETRY_POLICY, "wait", wait_none())


@pytest.fixture()
def tmp_mirrors_dir(tmp_path: Path) -> str:
    """Return a temporary directory path to use as mirrors_dir."""
    d = tmp_path / "mirrors"
    d.mkdir()
    return str(d)


@pytest.fixture()
def sample_config_dict(tmp_path: Path) -> dict:
    """Return a minimal valid config dict."""
    return {
        "global": {
            "parallel": 2,
            "timeout": 60,
            "verbose": False,
            "mirrors_dir": str(tmp_path / "mirrors"),
        },
        "repos": [
            {
                "name": "RepoA",
                "source": "git@github.com:org/RepoA.git",
                "dest": "git@backup.example.com:mirrors/RepoA.git",
                "auth": {"type": "ssh", "private_key": "~/.ssh/id_rsa"},
                "lfs": False,
            },
            {
                "name": "RepoB",
                "source": "https://gitlab.com/team/RepoB.git",
                "dest": "https://git.example.com/team/RepoB.git",
                "auth": {"type": "https", "token_env": "GITLAB_TOKEN"},
                "lfs": False,
            },
        ],
    }


@pytest.fixture()
def config_file(tmp_path: Path, sample_config_dict: dict) -> str:
    """Write sample_config_dict to a temp JSON file and return its path."""
    p = tmp_path / "repos.json"
    p.write_text(json.dumps(sample_config_dict))
    return str(p)


@pytest.fixture()
def ssh_repo_config():
    """Return a RepoConfig-compatible dict for SSH auth."""
    from gitbit.config import AuthConfig, RepoConfig

    return RepoConfig(
        name="TestSSH",
        source="git@github.com:org/test.git",
        dest="git@backup.example.com:mirrors/test.git",
        auth=AuthConfig(type="ssh", private_key="/tmp/id_rsa"),
        lfs=False,
    )


@pytest.fixture()
def https_repo_config():
    """Return a RepoConfig-compatible object for HTTPS auth."""
    from gitbit.config import AuthConfig, RepoConfig

    return RepoConfig(
        name="TestHTTPS",
        source="https://gitlab.com/team/test.git",
        dest="https://git.example.com/team/test.git",
        auth=AuthConfig(type="https", token_env="TEST_TOKEN"),
        lfs=False,
    )
