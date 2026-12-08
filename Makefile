# Shortcuts. Run `make install` once, then the others.
# Every target uses the project's virtualenv (.venv), so you don't need to activate it first.

PY := .venv/bin/python
# Make `src/` importable for every command, without relying on the editable
# install (macOS can ignore its .pth file if the file gets the "hidden" flag).
export PYTHONPATH := src

.PHONY: install db db-reset test chaos coverage typecheck run bench receiver

install:            ## create .venv and install everything
	python3 -m venv .venv
	$(PY) -m pip install --upgrade pip
	$(PY) -m pip install -e ".[dev]"

db:                 ## create the database and load the schema
	$(PY) scripts/setup_db.py

db-reset:           ## drop and recreate the database
	$(PY) scripts/setup_db.py --reset

test:               ## run all tests
	$(PY) -m pytest

chaos:              ## the chaos test with 1,000 payments, printing what fired
	CHAOS_PAYMENTS=1000 $(PY) -m pytest tests/test_chaos.py -s

coverage:           ## all tests with a coverage report
	$(PY) -m pytest --cov --cov-report=term-missing

typecheck:          ## mypy in strict mode
	$(PY) -m mypy

run:                ## start the API on port 3000 (+ webhook worker)
	$(PY) -m payments_core.main

bench:              ## load test (BENCH_PAYMENTS, BENCH_CONCURRENCY, BENCH_PROCESSOR_LATENCY_MS)
	$(PY) scripts/bench.py

receiver:           ## example webhook receiver (needs WEBHOOK_SECRET)
	$(PY) scripts/webhook_receiver.py
