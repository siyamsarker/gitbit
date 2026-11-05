# Gitbit release gate. Nothing is released unless `make check-all` passes.
#
#   make check                      lint + types + tests on $(PYTHON)
#   make check-all PYTHONS="..."    `check` once, then tests on every listed interpreter
#
# Every interpreter needs the dev dependencies: pip install -e ".[dev]"
# Caches (bytecode, pytest, coverage, mypy, black) are kept out of the project tree,
# in a per-user directory (never a shared /tmp path another user could pre-create).
# pytest-cov erases old coverage data at the start of every run (no --cov-append).

PYTHON  ?= python3
PYTHONS ?= python3.11 python3.12 python3.13 python3.14
CACHE   ?= $(or $(XDG_CACHE_HOME),$(HOME)/.cache)/gitbit-check

export PYTHONDONTWRITEBYTECODE := 1
export BLACK_CACHE_DIR := $(CACHE)/black

PYTEST = -m pytest -p no:cacheprovider -q

.PHONY: check check-all lint typecheck test test-all cache-dir

check: lint typecheck test

check-all: lint typecheck test-all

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

test: cache-dir
	COVERAGE_FILE=$(CACHE)/coverage $(PYTHON) $(PYTEST) --cov-fail-under=100

test-all: cache-dir
	@for py in $(PYTHONS); do \
		echo "== $$py"; \
		COVERAGE_FILE=$(CACHE)/coverage-$$py $$py $(PYTEST) --cov-fail-under=100 || exit 1; \
	done
