# Contributing

This page shows you how to set up Gitbit for development, run its checks, and send a change.

**Audience:** Developers · **Back to:** [README](README.md) · [All guides](README.md#documentation)

---

## Set up

You need Python 3.11 or newer, git 2.31 or newer, git-lfs, and `make`.

```bash
git clone https://github.com/siyamsarker/gitbit.git
cd gitbit
python3 -m venv .venv
. .venv/bin/activate
pip install --require-hashes -r requirements/dev.txt
pip install --no-deps --no-build-isolation -e .
```

The first `pip install` installs the runtime and development tools at the exact versions and SHA-256 hashes listed in `requirements/dev.txt`. pip refuses anything that does not match ([hash-checking mode](https://pip.pypa.io/en/stable/topics/secure-installs/)). The second line only adds the `gitbit` command, in editable mode. `--no-deps` installs nothing else. `--no-build-isolation` builds with the locked `setuptools` instead of downloading one. The tests do not need this second step.

## Run the checks

```bash
make check
```

This is the gate every change must pass. It runs, in order:

- **lint:** [Black](https://black.readthedocs.io/) and [isort](https://pycqa.github.io/isort/) in check mode, and [flake8](https://flake8.pycqa.org/),
- **types:** [mypy](https://mypy.readthedocs.io/) in strict mode on `gitbit/`,
- **security:** [bandit](https://bandit.readthedocs.io/) on `gitbit/`, and [pip-audit](https://pypi.org/project/pip-audit/) on both lock files. pip-audit needs network access to pypi.org; without it the gate fails and says so,
- **tests:** the whole test suite, which must reach 100% coverage.

To test on several Python versions, run `make check-all`. It runs lint, types and security once, then the tests on every interpreter in `PYTHONS` (by default `python3.11 python3.12 python3.13 python3.14`). Each interpreter needs the dev dependencies installed. Pick your own list like this:

```bash
make check-all PYTHONS="python3.11 python3.14"
```

Two more variables can help: `PYTHON` chooses the interpreter for `make check` (default `python3`), and `CACHE` chooses where the tool caches go (default `gitbit-check` in `$XDG_CACHE_HOME`, or in `~/.cache`; always outside the project folder).

## Tests

```bash
make test           # the tests, with the 100% coverage rule
python -m pytest    # quicker to type, but does NOT enforce 100% coverage
```

Only `make test` and `make check` fail when coverage drops below 100%. Plain `pytest` shows the coverage report but passes anyway, so run `make check` before you send a change.

Good to know:

- The tests never touch your real `~/.gitbit`. A fixture in `tests/conftest.py` points `HOME` and the log file at a temporary folder; the results file lives in each test's own `mirrors_dir` or `work_dir`. Keep it that way in new tests.
- `tests/test_git_integration.py` runs real `git` against local repositories. Prefer real-git tests over mocked subprocesses for anything that changes what is fetched or pushed.
- GitLab API calls are tested with [responses](https://github.com/getsentry/responses), and migration logic with the in-memory fake server in `tests/fake_gitlab.py`.
- A few tests skip themselves when a tool is missing, for example `openssl`.

## Code style

- **Black** formats the code, with lines up to 100 characters. **isort** sorts imports (Black profile). Fix both with:

  ```bash
  python -m black gitbit tests
  python -m isort gitbit tests
  ```

- **flake8** must pass (settings in `.flake8`).
- **mypy strict** must pass: every function needs full type annotations.
- **bandit** findings must be fixed. If the code is deliberate, justify it on that line with `# nosec <ID> # <reason>`, naming only that check, for example `# nosec B603 # argv list, never a shell`. Never use a bare `# nosec` or skip a whole check. Put the reason after a second `#`: bandit reads the words straight after `nosec` as check names.

## Dependencies

Version ranges live in `pyproject.toml`. The exact, hash-checked versions live in `requirements/runtime.txt` and `requirements/dev.txt`. Never edit those two files by hand. After you change `pyproject.toml`, regenerate them and commit them together with it:

```bash
make lock                                          # keep the existing pins
make lock LOCK_ARGS=--upgrade                      # move everything to the newest allowed versions
make lock LOCK_ARGS="--upgrade-package requests"   # move one package
```

`make lock` needs Python 3.11 with [pip-tools](https://pip-tools.pypa.io/) 7.7.0 (it is in `requirements/dev.txt`). Point `LOCK_PYTHON` at that interpreter if it is not called `python3.11`. `make lock` refuses anything else, so the files stay reproducible.

## Send a change

1. Fork the repository and create a branch from `main`.
2. Make your change, with tests for the new behaviour.
3. If the change affects what users see or do, update the docs in the same change. Every command, option, default and message in the docs must match the code.
4. Run `make check` until it passes.
5. Write commit messages in the [Conventional Commits](https://www.conventionalcommits.org/) style, for example `fix: quote the SSH key path in GIT_SSH_COMMAND` or `docs: explain ca_bundle`.
6. Open a pull request against `main` that says what changed and why.

## Reporting a security problem

Please **do not** report security problems in a public issue. Use the "Report a vulnerability" button on the repository's Security tab if it is available. Otherwise open an issue asking for a private contact, without any details of the problem.

---

[Back to the README](README.md) · [All guides](README.md#documentation) · Found a mistake? [Open an issue](https://github.com/siyamsarker/gitbit/issues)
