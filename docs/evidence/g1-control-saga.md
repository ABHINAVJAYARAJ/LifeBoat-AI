# G1 control-plane saga: evidence

Run on one Linux VM (Python 3.10.12, Node 24, Rust 1.100), 2026-12-13, on the saga branch cut from main `6fd4318` and merged with main `d4f4c8d`.

| Command | Result |
|---|---|
| `pytest -q` | 291 passed |
| `npm test` (packages/schema/ts) | 132 passed |
| `cargo test --locked` (packages/schema/rust) | 3 passed |
| `make lint` | clean |
| `make check` | generated files match |

Baseline for comparison, main `6fd4318`, fresh checkout: `pytest -q` 213 passed, 9 failed (all in `tests/test_market.py`: the terms fixture lacked `late_rate_base_units` and `min_response_secs`); TypeScript 132 passed; Rust 3 passed.

What the tests exercise: the whole lifecycle over HTTP with signed consents, acknowledgements and receipts (1,000 and 700 accepted units), abort before interruption, compensation after interruption with a failed handover, late resumption, failover to a higher lease epoch, cross-run evidence, and rejection of forged, replayed, stale and mismatched evidence.

Not exercised: any chain, any real worker or workload, a second host, controller crash between steps. Funding and settlement events are recorded as declared with `verified_on_chain: false`.

Settlement timing (Principal decision, 2026-12-13): after a verified interruption, `settlement.confirmed` is refused with 409 until the seller has resumed or `resume_deadline` has passed, because the platform fee and any late-resumption compensation are only known then. Tested in `test_settlement_waits_for_the_resume_deadline_while_the_seller_has_not_resumed`.
