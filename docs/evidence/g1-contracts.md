# Evidence: G1 shared-contract decisions

Run on one Linux VM (Python 3.10.12, Node 24.22.3, cargo 1.100.0) on 2026-12-13. Nothing here ran on a chain, a second host or real hardware telemetry. Keys in the vectors are published test-only seeds.

| Command | Result |
|---|---|
| `make lint` | clean (ruff, tsc, cargo fmt, clippy) |
| `pytest -q` | 207 passed |
| `npm test` in `packages/schema/ts` | 130 passed |
| `cargo test --locked` in `packages/schema/rust` | 3 passed |
| `make check` | generated artefacts match |

Golden vectors: 128 wire cases (36 valid, 77 invalid signature, 15 encode error) over eight messages, byte-identical in Python, TypeScript and Rust.

The foundation gate was merged with 162 Python tests. Its evidence file, `docs/evidence/foundation-gate.md`, was referenced by the README but never committed; this file replaces that reference.

## Not covered

- Default attribution and bond claims are a Python reference only. No TypeScript or Rust port, no vectors, nothing on-chain.
- The `command` message has a layout and vectors, but no endpoint issues or anchors commands yet.
- The saga still cannot be driven past OBSERVE over HTTP.
- Non-canonical Ed25519 signatures (small-order points, non-reduced S) are not in the vectors; that is part of the independent cryptographic review.
