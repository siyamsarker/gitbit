# Gitbit release gate. Nothing is released unless `make check-all` passes.
#
#   make check                      lint + types + tests on $(PYTHON)
#   make check-all PYTHONS="..."    `check` once, then tests on every listed interpreter
#
# Every interpreter needs the dev dependencies: pip install -e ".[dev]"
# Caches (bytecode, pytest, coverage, mypy, black) are kept out of the project tree.

PYTHON  ?= python3
PYTHONS ?= python3.11 python3.12 python3.13 python3.14
CACHE   ?= $(or $(TMPDIR),/tmp)/gitbit-check-cache

export PYTHONDONTWRITEBYTECODE := 1
export BLACK_CACHE_DIR := $(CACHE)/black

PYTEST = -m pytest -p no:cacheprovider -q

.PHONY: check check-all lint typecheck test test-all

check: lint typecheck test

check-all: lint typecheck test-all

lint:
	$(PYTHON) -m black --check gitbit tests
	$(PYTHON) -m isort --check-only gitbit tests
	$(PYTHON) -m flake8 gitbit tests

typecheck:
	$(PYTHON) -m mypy --cache-dir $(CACHE)/mypy gitbit

test:
	COVERAGE_FILE=$(CACHE)/coverage $(PYTHON) $(PYTEST) --cov-fail-under=100

test-all:
	@for py in $(PYTHONS); do \
		echo "== $$py"; \
		COVERAGE_FILE=$(CACHE)/coverage-$$py $$py $(PYTEST) --cov-fail-under=100 || exit 1; \
	done
