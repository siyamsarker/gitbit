# Contributing to Gitbit

Thank you for your interest in contributing. Please read this guide before opening a PR.

## Development setup

```bash
git clone https://github.com/siyamsarker/gitbit.git
cd gitbit
python3 -m venv .venv && . .venv/bin/activate
pip install --require-hashes -r requirements/dev.txt
pip install --no-deps --no-build-isolation -e .
```

The first `pip install` installs the runtime and development dependencies (pytest, responses, mypy, flake8, black, isort, bandit, pip-audit, pip-tools) at the exact versions and SHA-256 hashes in `requirements/dev.txt`; pip refuses anything that does not match ([hash-checking mode](https://pip.pypa.io/en/stable/topics/secure-installs/)). The second installs gitbit itself in editable mode (`--no-deps`: nothing else is installed; `--no-build-isolation`: it is built with the locked `setuptools` rather than one downloaded unchecked). The tests do not need it; it only provides the `gitbit` command.

## Release gate

```bash
make check                                     # lint, types, security, tests on python3
make check-all PYTHONS="python3.11 python3.14" # the same, tests on every listed interpreter
```

`make check` runs Black, isort, flake8, strict mypy, `bandit -r gitbit -q`, `pip-audit -r <lock> --require-hashes --disable-pip` for both `requirements/runtime.txt` and `requirements/dev.txt` (the dev tools run on the release machine, so they are part of the supply chain) and the test suite with 100% coverage. Every interpreter in `PYTHONS` needs the dev dependencies.

- **bandit** findings must be fixed, or, if the code is deliberate, justified on that line with `# nosec <ID> # <reason>` naming only that check (e.g. `# nosec B603 # argv list, never a shell`). Never use a bare `# nosec` or skip a whole check. Put the reason after a second `#`: bandit reads the words directly after `nosec` as check names.
- **pip-audit** needs network access to pypi.org. If it reports a vulnerability, update that package (see below); if it cannot reach the service, the gate fails with a message saying so.

## Dependencies and lock files

Ranges live in `pyproject.toml` (`[project] dependencies` and the `dev` extra), each bounded below the next major version. The exact versions installed come from the hash-locked `requirements/runtime.txt` and `requirements/dev.txt`, generated with [pip-tools](https://pip-tools.pypa.io/) 7.7.0 on Python 3.11 (the oldest supported version). Never edit them by hand; after changing `pyproject.toml`, run:

```bash
make lock LOCK_PYTHON=python3.11                                    # keep existing pins
make lock LOCK_PYTHON=python3.11 LOCK_ARGS=--upgrade                # newest allowed versions
make lock LOCK_PYTHON=python3.11 LOCK_ARGS="--upgrade-package requests"
```

`LOCK_PYTHON` must be Python 3.11 with pip-tools 7.7.0 installed (it is in `requirements/dev.txt`); `make lock` refuses anything else so the files stay reproducible. Commit both files together with the `pyproject.toml` change.

## Running the tests

```bash
python -m pytest
```

The test suite runs with coverage enabled by default (configured in `pyproject.toml`). All tests must pass and coverage must remain at 100% before a PR is merged.

- `tests/test_git_integration.py` runs real `git` against local repositories to prove mirror semantics (forced updates, pruning, hidden-ref exclusion, credential hygiene). Prefer real-git tests over subprocess mocks for anything that changes what is pushed or fetched.
- GitLab API calls are tested with [`responses`](https://github.com/getsentry/responses); migration logic uses the in-memory fake in `tests/fake_gitlab.py`.
- An autouse fixture in `tests/conftest.py` points `HOME`, the state file and the log file at a temporary directory, so tests never touch your real `~/.gitbit`.

## Code style

The project uses [Black](https://black.readthedocs.io/) for formatting and [isort](https://pycog.readthedocs.io/en/stable/isort.html) for import ordering. Run both before committing:

```bash
black gitbit/ tests/
isort gitbit/ tests/
```

## Type checking

Strict [mypy](https://mypy.readthedocs.io/) is required:

```bash
mypy gitbit/
```

All public functions must have full type annotations.

## Linting

```bash
flake8 gitbit/ tests/
```

Line length is 100 characters (see `.flake8`).

## Commit messages

Use [Conventional Commits](https://www.conventionalcommits.org/):

```
feat: add support for per-repo auth overrides
fix: quote SSH key path in GIT_SSH_COMMAND
chore: update dependencies
docs: expand authentication section in README
test: add edge cases for safe_url with custom ports
```

## Submitting a pull request

1. Fork the repository and create a branch from `main`.
2. Make your changes with tests covering the new behaviour.
3. Ensure `make check` passes (pytest, mypy, flake8, `black --check`, `isort --check`, bandit and pip-audit).
4. Open a PR against `main` with a clear description of what changed and why.

## Security issues

Please do **not** open a public issue for security vulnerabilities. Email the maintainer directly (see the repository contact) so the issue can be assessed and patched before public disclosure.
