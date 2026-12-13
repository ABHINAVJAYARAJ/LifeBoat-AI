SHELL := /bin/bash
VENV ?= .venv
PY := $(VENV)/bin/python

.PHONY: setup setup-chain build-chain build-chain-devnet test-chain test-program lint-chain test test-python test-ts test-rust lint generate check run demo

setup:
	python3 -m venv $(VENV)
	$(VENV)/bin/pip install -q -U pip
	$(VENV)/bin/pip install -q -e ".[dev]"
	cd packages/schema/ts && npm ci

# --- Escrow programme (needs the Solana CLI; see docs/escrow-programme.md) ---
SOLANA_BIN ?= $(HOME)/.local/share/solana/install/active_release/bin

setup-chain:
	$(VENV)/bin/pip install -q -e ".[dev,chain]"

build-chain:
	PATH="$(SOLANA_BIN):$$PATH" cargo build-sbf --manifest-path programs/lifeboat_escrow/Cargo.toml -- --locked

# Devnet build: its own programme id and network id, written beside the local build.
build-chain-devnet:
	PATH="$(SOLANA_BIN):$$PATH" cargo build-sbf --manifest-path programs/lifeboat_escrow/Cargo.toml --features devnet --sbf-out-dir target/deploy-devnet -- --locked

test-program:
	cargo test -p lifeboat_escrow --locked

# Real solana-test-validator on loopback; fails instead of skipping when the toolchain is missing.
test-chain: build-chain
	PATH="$(SOLANA_BIN):$$PATH" LIFEBOAT_REQUIRE_CHAIN=1 $(PY) -m pytest -q tests/chain

lint-chain:
	cargo fmt -p lifeboat_escrow --check
	cargo clippy -p lifeboat_escrow --locked --all-targets -- -D warnings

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
