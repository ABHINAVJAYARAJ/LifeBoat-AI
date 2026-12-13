SHELL := /bin/bash
VENV ?= .venv
PY := $(VENV)/bin/python

.PHONY: setup test test-python test-ts test-rust lint generate check run demo

setup:
	python3 -m venv $(VENV)
	$(VENV)/bin/pip install -q -U pip
	$(VENV)/bin/pip install -q -e ".[dev]"
	cd packages/schema/ts && npm ci

test: test-python test-ts test-rust

test-python:
	$(PY) -m pytest -q

test-ts:
	cd packages/schema/ts && npm test

test-rust:
	cd packages/schema/rust && cargo test --locked

lint:
	$(VENV)/bin/ruff check .
	$(VENV)/bin/ruff format --check .
	cd packages/schema/ts && npm run typecheck
	cd packages/schema/rust && cargo fmt --check && cargo clippy --locked --all-targets -- -D warnings

generate:
	$(PY) -m lifeboat_schema.export

check:
	$(PY) -m lifeboat_schema.export --check

run:
	$(PY) -m lifeboat_control

# Start the whole platform (local validator when available, control plane, terminal). See DEMO.md.
demo:
	scripts/demo.sh
