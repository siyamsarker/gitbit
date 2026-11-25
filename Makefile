# Gitbit release gate. Nothing is released unless `make check-all` passes.
#
#   make check                      lint + types + security + tests on $(PYTHON)
#   make check-all PYTHONS="..."    `check` once, then tests on every listed interpreter
#   make lock                       regenerate the hash-locked requirements/*.txt
#
# Every interpreter needs the dev dependencies:
#   pip install --require-hashes -r requirements/dev.txt
# Caches (bytecode, pytest, coverage, mypy, black, pip-tools, pip-audit) are kept out of
# the project tree, in a per-user directory (never a shared /tmp path another user could
# pre-create). pytest-cov erases old coverage data at the start of every run (no --cov-append).
#
# Security steps:
#   bandit     static security lint of gitbit/ (findings are fixed or justified inline
#              with `# nosec <ID>`; https://bandit.readthedocs.io/en/latest/config.html).
#   pip-audit  known vulnerabilities in the pinned runtime and dev dependencies. Needs network
#              access: it queries the PyPI vulnerability API (https://pypi.org/project/pip-audit/).
#              --disable-pip audits the hashed pins as written, without installing them.
#
# Lock files: pip-compile from pip-tools 7.7.0 (https://pip-tools.pypa.io/), run with
# Python 3.11, the oldest supported version. pip-compile resolves for the interpreter it
# runs on, and with --generate-hashes records the hashes of every wheel (all platforms
# and Python versions) and the sdist of each pinned version (pip-tools hashes with all
# wheel tags allowed: Resolver.resolve_hashes / PyPIRepository.allow_all_wheels), so the
# same file installs on Linux servers. --allow-unsafe pins pip and setuptools too (pip-tools
# depends on them, and pip-tools recommends it); without them, installing dev.txt in
# hash-checking mode fails where setuptools is not already installed (Python 3.12+ venvs). `make lock` keeps existing pins; `make lock LOCK_ARGS=--upgrade`
# moves everything to the newest allowed versions, `LOCK_ARGS="--upgrade-package requests"` one.

PYTHON  ?= python3
PYTHONS ?= python3.11 python3.12 python3.13 python3.14
CACHE   ?= $(or $(XDG_CACHE_HOME),$(HOME)/.cache)/gitbit-check

LOCK_PYTHON       ?= python3.11
PIP_TOOLS_VERSION := 7.7.0
LOCK_ARGS         ?=
LOCK_FILES        := requirements/runtime.txt requirements/dev.txt

export PYTHONDONTWRITEBYTECODE := 1
export BLACK_CACHE_DIR := $(CACHE)/black

PYTEST = -m pytest -p no:cacheprovider -q

PIP_COMPILE = $(LOCK_PYTHON) -m piptools compile --no-config --quiet \
	--generate-hashes --allow-unsafe --strip-extras --no-emit-index-url --newline lf \
	--cache-dir $(CACHE)/pip-tools $(LOCK_ARGS)
# CUSTOM_COMPILE_COMMAND is what pip-compile's header says to run to regenerate a file
# (https://pip-tools.pypa.io/en/latest/how-to/customize-compiled-headers/).
LOCK_ENV = PIP_CACHE_DIR=$(CACHE)/pip \
	CUSTOM_COMPILE_COMMAND="make lock  (pip-tools $(PIP_TOOLS_VERSION))"

.PHONY: check check-all lint typecheck security bandit audit test test-all cache-dir lock

check: lint typecheck security test

check-all: lint typecheck security test-all

# Fail closed unless CACHE is a real directory owned by the invoking user, mode 0700.
cache-dir:
	@mkdir -p -m 700 "$(CACHE)"
	@test ! -L "$(CACHE)" && test -O "$(CACHE)" || \
		{ echo "refusing cache dir $(CACHE): symlink or not owned by $$(id -un)" >&2; exit 1; }
	@chmod 700 "$(CACHE)"

lint: cache-dir
	$(PYTHON) -m black --check gitbit tests
	$(PYTHON) -m isort --check-only gitbit tests
	$(PYTHON) -m flake8 gitbit tests

typecheck: cache-dir
	$(PYTHON) -m mypy --cache-dir $(CACHE)/mypy gitbit

security: bandit audit

bandit:
	$(PYTHON) -m bandit -r gitbit -q

# Both lock files: the dev tools run on the release machine, so they are part of the
# supply chain too.
audit: cache-dir
	@for lock in $(LOCK_FILES); do \
		echo "$(PYTHON) -m pip_audit -r $$lock --require-hashes --disable-pip"; \
		$(PYTHON) -m pip_audit -r $$lock --require-hashes --disable-pip \
			--progress-spinner off --cache-dir $(CACHE)/pip-audit || \
		{ echo "pip-audit failed for $$lock: a pinned dependency has a known vulnerability" \
			"(listed above; update it with make lock LOCK_ARGS=\"--upgrade-package <name>\")," \
			"or the vulnerability service could not be reached (pip-audit needs network" \
			"access to pypi.org)." >&2; exit 1; }; \
	done

test: cache-dir
	COVERAGE_FILE=$(CACHE)/coverage $(PYTHON) $(PYTEST) --cov-fail-under=100

test-all: cache-dir
	@for py in $(PYTHONS); do \
		echo "== $$py"; \
		COVERAGE_FILE=$(CACHE)/coverage-$$py $$py $(PYTEST) --cov-fail-under=100 || exit 1; \
	done

# Regenerate both lock files with the documented interpreter and pip-tools version.
lock: cache-dir
	@$(LOCK_PYTHON) -c 'import sys; sys.exit(sys.version_info[:2] != (3, 11))' || \
		{ echo "make lock: LOCK_PYTHON=$(LOCK_PYTHON) must be Python 3.11" >&2; exit 1; }
	@$(LOCK_PYTHON) -c 'import importlib.metadata as m, sys; \
		sys.exit(m.version("pip-tools") != "$(PIP_TOOLS_VERSION)")' 2>/dev/null || \
		{ echo "make lock: needs pip-tools $(PIP_TOOLS_VERSION) in $(LOCK_PYTHON)" >&2; exit 1; }
	$(LOCK_ENV) $(PIP_COMPILE) -o requirements/runtime.txt pyproject.toml
	$(LOCK_ENV) $(PIP_COMPILE) --extra dev -o requirements/dev.txt pyproject.toml
