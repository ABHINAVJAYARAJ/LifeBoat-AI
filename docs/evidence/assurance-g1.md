# Assurance report: G1 contracts, security boundaries and invariants

Author: Assurance Engineer. Base: `main` at `d4f4c8d` (foundation gate, the G1 contract decisions of PR #5 and the Market integration of PR #9). Date: 2026-12-13. First issued against `cf7b9a8`; re-run and revised after PR #5 changed onboarding, credentials and default attribution, and re-run after PR #9.

**Recommendation: G1 is not releasable.** Five P1 findings are open: ASR-01, ASR-05 and ASR-06 are defects in the shared code; ASR-10 waits on verifiers that do not exist yet; ASR-09 blocks any bond claim (G3). ASR-02 and ASR-03 are closed, re-verified against PR #5. ASR-04 is reduced to P2.

At `6fd4318`, 9 tests in `tests/test_market.py` failed on `main` because the Market fixtures lacked the two terms fields PR #5 added. PR #9 fixed them; at `d4f4c8d` the full suite has no failures. The Market code of PR #9 was not reviewed in this report beyond running its tests.

Scope of this report is what exists on `main`: the schema package (Python, TypeScript, Rust), the settlement arithmetic, the saga reducer and the control-plane skeleton. No worker, receipt verifier, market, escrow program or terminal exists yet, so nothing is claimed about them.

## Evidence

Measured on one Linux host: Python 3.10.12, `cryptography` 51.0.1 (OpenSSL 4.1.1), Node 24.22.3 (OpenSSL 3.5.9), cargo 1.100.0.

| Command | Result |
|---|---|
| `pytest -q` | 323 passed, 19 xfailed, 0 failed, 0 skipped |
| `pytest tests/assurance -q` | 94 passed, 19 xfailed |
| `make test` (TypeScript) | 132 passed |
| `make test` (Rust) | 3 passed |
| `make lint`, `make check` | clean |

Each of the 19 expected failures reproduces an open finding below and was confirmed to fail on the stated assertion (`pytest tests/assurance --runxfail`: 19 failed, 94 passed). They are `xfail(strict=True)`: the build fails when the defect is fixed, until the marker is removed and the finding closed.

| Suite (`tests/assurance/`) | Method | Size |
|---|---|---|
| `test_ed25519_strictness.py` | Same edge-case signatures given to the Python, TypeScript and Rust verifiers; end-to-end registration | 5 cases x 3 verifiers |
| `test_wire_differential.py` | Python and TypeScript encoders on malformed field values | 900 mutations, 6 messages |
| `test_settlement_differential.py` | Python against Rust on seeded random and boundary terms; invariants restated independently; every accepted count 0..1000 under the approved terms | 20,000 cases, over 3,000 each settled and rejected |
| `test_saga_model.py` | Exhaustive search of the reducer's state space | 46 reachable configurations, all event sequences |
| `test_receipt_rules.py` | Reference acceptance model against 25 attacks, failover and a 4,000-step adversarial stream | model only, see limitations |
| `test_control_boundaries.py` | Bearer auth on every route, worker onboarding, fencing, event-log isolation | 10 bad-credential forms x 8 routes |

## Verified

- **Financial conservation.** Python and Rust return identical results on all 20,000 cases, including rejections. Every settled case satisfies provider + seller + fee + refund = escrow, no negative payout, provider = accepted x rate, fee <= cap, fee = 0 unless resumed, seller compensation if and only if interrupted, full refund when not interrupted. Approved paths: 1,000 units -> 12 / 15 / 3 / 20; 700 units -> 8.4 / 15 / 2.1 / 24.5; interrupted, never resumed, 700 units -> 8.4 / 15 / 0 / 26.6; abort before interruption -> refund 50.
- **Canonical encoding.** No malformed value is encoded by one of Python and TypeScript and refused by the other. Domain tags are distinct and none is a prefix of another. Receipt is 302 bytes.
- **Signature malleability.** All three verifiers reject a non-canonical `S` (`S + L`).
- **Saga reducer.** For every event sequence: flags never revert; interruption needs a verified checkpoint; abort (full refund) is unreachable after interruption; settlement is confirmed at most once and always precedes close; terminal states accept nothing; no reachable configuration is a dead end.
- **Control plane.** Every route except `/health` and the three grant- or signature-authenticated worker calls requires a bearer token, and each admin route refuses the UI token; ten malformed credential forms and tokens in the query string are refused; heartbeat replay, reordering, cross-worker posting and clock skew are refused; a fenced heartbeat never changes the controller's epoch; events do not leak between runs; the event log refuses illegal and post-terminal events.

## Findings

P0 and P1 block release. Reproduction for every finding with a test: `.venv/bin/python -m pytest tests/assurance -q --runxfail -k <test name>`.

### ASR-01 (P1, open): the Python verifier accepts signatures that need no private key

- Component: `packages/schema/python/lifeboat_schema/wire.py::verify`, and through it `/nodes/register` and `/nodes/{id}/heartbeat`. Owner: Principal.
- Cause: `Ed25519PublicKey.verify` accepts small-order public keys. With the identity point as the key, the fixed signature `R = identity, S = 0` verifies for every message. Rust (`verify_strict`) and Node reject the same input.
- Evidence: `test_keyless_signature_verifies_for_every_message_in_python` (200 of 200 messages accepted). `test_three_verifiers_agree`: Python true, TypeScript false, Rust false.
- Impact: a worker identity that anyone can speak for; signed telemetry and acknowledgements under that identity mean nothing. An off-chain component accepts what the on-chain verifier rejects, which turns into a settlement dispute. Receipts are exposed only if an agreement's terms name such a key as `verifier_id`; nothing rejects that today. The Node behaviour is a property of its OpenSSL build and is not pinned by any test on `main`.
- Remediation: in `wire.verify`, reject the small-order encodings (and any non-canonical point encoding) before verifying; reject them wherever a key is stored (`signer_id`, `verifier_id` in terms). Add these cases to `packages/schema/vectors/wire_v1.json` so all three implementations are held to them in CI.
- Regression: remove the `ASR01` markers; the seven tests must pass.
- After PR #5 the impact is wider: enrolment grants are verified by the same function. A provider registered with a small-order key (`POST /providers` accepts it: 201) lets anyone forge grants for that provider; with no private key at all, a worker with capacity 4096 is challenged, registered and heartbeating (200, 201, 200). `test_a_small_order_provider_key_is_refused`, `test_grants_cannot_be_forged_under_a_small_order_provider_key`, `test_a_provider_cannot_enrol_a_small_order_worker_key`.

### ASR-02 (P2, closed in PR #5, re-verified): declared capacity was unsigned and labelled MEASURED

Capacity is now inside the provider-signed enrolment grant and the worker-signed registration, and is served as `CONFIGURED`. `test_declared_capacity_is_covered_by_both_signatures`: capacity changed from 1 to 4096 is refused (403). Residual, stated in `docs/worker-protocol.md`: nothing measures the capacity; it is the provider's declaration.

### ASR-03 (P1, closed in PR #5, re-verified): no provider approval in worker onboarding (decision 8)

A worker now needs an enrolment grant signed by the key an admin registered for the provider, naming the worker key, pool, class, capacity and validity window. Re-verified with tests written against the protocol text, not the implementation: self-signed grant, unregistered provider, grant issued to another key, grant moved to another provider, expired and not-yet-valid grants, reused challenge: all refused (`test_a_key_cannot_enrol_without_the_providers_grant`, `test_a_grant_cannot_be_moved_to_another_provider_or_reused_after_expiry`, `test_a_challenge_is_single_use_and_bound_to_nothing_weaker_than_the_grant`).

Residual: the guarantee is only as strong as signature verification, see ASR-01. Grant and provider-key revocation do not exist; a leaked grant is usable until it expires. `/nodes/challenge` is now unauthenticated and unbounded for anyone holding a valid grant (challenges accumulate; not measured).

### ASR-04 (P2, partly fixed in PR #5): the browser credential is one static secret for all runs (decision 7)

- Component: `app.py::ui`. Owner: Principal, Frontend.
- Fixed and re-verified: a separate `LIFEBOAT_UI_TOKEN` reads runs and events and starts a run; it is refused on every admin route (`/providers`, `/mandates`, `inject-failure`), must differ from the admin token, and neither token is accepted in a URL (`test_the_ui_credential_cannot_reach_any_admin_route`, `test_token_in_the_url_is_never_accepted`). The admin token no longer needs to be in the browser.
- Still open: the UI token is static, never expires, is shared by every browser and reads every run; it can also start runs. Anything shipped to a browser can be extracted. `test_the_ui_credential_is_scoped_to_one_run` (expected failure).
- Impact: acceptable for a single-operator demo on localhost; not for more than one tenant, where it leaks every run's events and ledger to every viewer.
- Remediation: per-run, expiring stream credentials issued by an authenticated backend call; fetch-based stream with the `Authorization` header.

### ASR-05 (P1, open): the buyer can start without confirmed isolation

- Component: `packages/schema/python/lifeboat_schema/saga.py`. Owner: Principal.
- Cause: `RECOVERING --workload.started--> BUYER_RUNNING` has no guard.
- Evidence: `test_buyer_never_runs_without_isolation_confirmed`. Shortest trace after funding: `checkpoint.verified, lease.revoked, run.recovering, workload.started`. `isolation.confirmed` and `swap.committed` never occur.
- Impact: the reducer permits the buyer's workload on capacity whose sanitisation was never confirmed: cross-tenant exposure.
- Remediation: track `isolated` and `swapped` in `RunState`; allow `workload.started` from `RECOVERING` only when both hold for the current lease epoch, otherwise recovery must pass through `isolation.confirmed`.

### ASR-06 (P1, open): the buyer can be started after the seller has resumed

- Component: same reducer. Owner: Principal.
- Evidence: `test_buyer_never_runs_after_seller_resumed`. Trace: `..., lease.revoked, run.recovering, workload.resumed, run.disputed, run.recovering, workload.started`.
- Impact: two owners of one exclusive slot in the event log; `resumed` stays true, so the fee condition holds while the seller has been displaced again.
- Remediation: once `resumed` is set, forbid `workload.started` (and `run.recovering` from `DISPUTED`), or model a second interruption explicitly with its own checkpoint.

### ASR-07 (P3, open): the Python encoder raises the wrong exception on two inputs

- Evidence: a 64-character hex field containing whitespace raises `AssertionError`, also out of `wire.verify`, which is documented to return `False`; a superscript digit (`²`) in an integer field raises `ValueError`. Three tests in `test_wire_differential.py`.
- Impact: none through the API (Pydantic patterns reject both first). A caller that uses `wire.verify` directly on unvalidated input gets an exception, and `python -O` removes the assertion and would sign 31-byte fields.
- Remediation: validate hex with a regular expression; use `str.isdecimal` with an ASCII check.

### ASR-08 (P3, open, by code reading): a fenced worker is reported healthy

`Store.heartbeat` refreshes `last_seen_at` for a heartbeat it has just classified as fenced, and `_status` derives `healthy` from `last_seen_at` alone. No endpoint lists workers yet, so there is no test. A scheduler must not read `healthy` as assignable.

### ASR-09 (P1 for G3, open): default attribution still charges the provider for the controller's failure (decision 6)

- Component: `packages/schema/python/lifeboat_schema/collateral.py::attribute`. Owner: Principal, Blockchain.
- Fixed in PR #5 and re-verified over 20,000+ evidence combinations (`test_default_attribution.py`): a missing acknowledgement alone never yields `PROVIDER_DEFAULT`; nothing is decided while the dispute window is open; an acknowledgement signed and landed in time always clears the provider.
- Still wrong: the acknowledgement branch runs before the command checks. A provider that answers one second late is `PROVIDER_DEFAULT` even when the command was never issued, was issued too late to act on, or was never anchored. The same provider staying silent would be `CONTROLLER_FAILURE`. Answering is punished; silence is not.
- Reproduction: `test_command_issued_one_second_before_the_deadline` (command at t=99 for t=100, answer at t=101: `PROVIDER_DEFAULT`, buyer claim paid from the bond); `test_a_provider_is_never_in_default_for_a_command_it_could_not_act_on` (31,104 such combinations on the grid).
- Remediation: establish that the command was deliverable (signed and anchored at least `min_response_secs` before `respond_by`) before judging the provider's timing in any branch.
- Design points, by reading, no test: `provider_seen_at` is a message to the controller, which shows the provider could reach the controller, not the chain; a worker heartbeat is signed by the worker key, not the provider's. The terms bind no controller key, so nothing in `terms_hash` says whose signature makes a `command` valid.

### ASR-14 (P2 for G3, closed in the Python reference rule): a late provider can backdate its acknowledgement

Originally `attribute` trusted `ack_occurred_at`, a time the provider writes itself, so a provider acting at the last second of the dispute window and signing `occurred_at = respond_by` was `DELAYED_SUBMISSION` and got its bond back. Now an answer counts as in time only if it was also received in time; signed in time but received late is `UNATTRIBUTED`, and `settle_bond` holds the bond (`held`) instead of returning it. `test_a_backdated_acknowledgement_does_not_clear_a_late_provider` and `test_no_signed_time_gets_the_bond_back_for_an_answer_received_late` (grid). Residual: a backdating provider pays no claim, it only loses access to the bond; the step that releases or slashes a held bond is not implemented; the hold exists in `collateral.py` and the market projection only, not in the control-plane settlement, TypeScript, Rust or an escrow program.

### ASR-15 (P2 for G3, open): the bond is returned while attribution is still pending

`settle_bond(handover=Cause.PENDING)` returns the whole bond to the provider; `tests/test_collateral.py::test_only_provider_default_opens_a_claim` asserts this. If settlement runs before the window closes, the claim the window later establishes has nothing to draw on. `test_the_bond_is_not_released_while_a_step_is_still_pending`. Remediation: refuse to settle a bond while any step is `PENDING`.

### ASR-16 (P1 for G3, open): the signed terms bind no controller key (Option A, approved by Abhinav 2026-12-13)

- Component: `packages/schema/layouts.json` (`terms`), golden vectors, Rust and TypeScript references, `collateral.attribute`. Owner: Principal, Blockchain.
- `terms` carries no controller public key, so `terms_hash` does not say whose signature makes a `command` valid. `wire.verify` only checks a message against the key the message names itself: a `command` signed by the buyer, the provider or any stranger verifies.
- Reproduction: `tests/assurance/test_slashing_adversarial.py::test_repository_terms_layout_binds_the_controller_key` (strict xfail on main).
- Acceptance for the contracts PR, in `tests/assurance/slashing_rules.py` (reference model) and `test_slashing_adversarial.py`: 27 forged commands (`FORGED_COMMANDS`), 15 forged acknowledgements (`FORGED_ACKS`), backdating, duplicate claim and claim/return race, controller and chain outage, and three undeterminable-fault scenarios that stay `DISPUTED` with the bond locked. Slashable exactly when: command signed by the terms' controller key and anchored at least `min_response_secs` of reachable chain time before `respond_by`; no acknowledgement landed on-chain by the end of the dispute window; window expired; no chain outage in the window.
- Choices the model makes that the approved wording leaves open, to be confirmed in the contracts PR: an acknowledgement that lands late but inside the window is `DISPUTED`, not slashable (the rule slashes silence, not lateness); a `DISPUTED` bond stays locked with no timeout, so an arbitration or expiry path is still needed; chain outages are an input, and who attests them is unspecified.

### ASR-10 (P1, open, specified but not implemented): receipt acceptance across a lease-epoch change (decision 5)

- Component: Compute verifier and escrow program (neither exists). Owner: Compute, Blockchain; rule owned by the Principal.
- Rule approved by the Principal for G1 on 2026-12-13: accept only if signed by the terms' verifier key; terms hash, agreement, provider, buyer and slot match; lease epoch equals the active epoch of the slot, so older epochs are rejected after failover; sequence strictly increases; cumulative count is monotonic and within the cap; job id unused; not expired. After failover the new lease takes a higher epoch and the cumulative count carries over.
- This is the rule `tests/assurance/receipt_rules.py` already models; 25 attacks, the failover case and a 4,000-step adversarial stream pass against the model.
- Still open: the rule is not yet written in `CONTRACTS.md`, and no implementation exists to test. Closing requires both verifiers to pass `ATTACKS` and the failover test.

### ASR-11 (P2, open): `resumed` means two different things

`docs/settlement-terms.md` now defines `RESUMED` as verified at or before `resume_deadline` (PR #5). `saga.RunState.resumed` is still set by any `workload.resumed`, at any time. Passing it to `settlement.settle(resumed=...)` charges the platform fee for a late resumption, against decision 1. The saga should record `resumed_in_time`, decided from the signed acknowledgement's time against the terms.

### ASR-12 (P3, open): the telemetry digest is defined by Python's `json.dumps`

Floats, large integers and non-ASCII keys serialise differently in other languages, so a non-Python worker can produce a digest the controller rejects. Restrict telemetry to strings and integers, or specify the canonical form.

## Limitations

- `test_receipt_rules.py` tests a reference model written by Assurance. It shows the rule set is consistent and rejects the listed attacks. It says nothing about the Compute verifier or the escrow program, which do not exist.
- No Solana or Anchor toolchain is installed here and there is no program: release gate 4 (balances before and after, replay, refund, concurrent settle and refund) is untested. Nothing in this repository is enforceable escrow.
- Release gates 1, 3 and 5 (real checkpoint and resume, controller and worker kill, terminal on live SSE, repeated-run timings) are untested because the components do not exist.
- The saga model covers the reducer only: no deadlines, epochs, amounts or concurrency. Crash-recovery of the store was not tested.
- The settlement differential covers u64 inputs. Python and Rust agreeing does not prove the on-chain program will.
- The Ed25519 cases cover the identity, an order-two key, a non-canonical identity encoding and `S + L`; not all eight small-order points and not mixed-order keys.
- Default attribution is tested on a discrete time grid around one deadline, against a Python reference only; there are no commands, anchoring or claims on any chain.
- `test_slashing_adversarial.py` tests a reference model written by Assurance, apart from the two tests named `test_repository_*`. It shows the Option A rule set is consistent and refuses the listed attacks; no controller, schema or escrow program implements it yet.
- In CI the differential tests need `cargo` and Node >= 22.18 in the Python job; without them they are skipped, not passed.

## Integration instructions

1. `make setup`, then `make test`. Assurance only: `.venv/bin/python -m pytest tests/assurance -q -rxs`. Expect 0 skipped; a skip means a toolchain is missing.
2. CI: add `actions/setup-node` (Node 24) to the `python` job in `.github/workflows/ci.yml`, so the differential tests run instead of skipping. Left to the Principal, who owns that file.
3. Fixing a finding: remove its `finding(...)` marker in the same PR. A strict xfail that starts passing fails the build until then.
4. Compute and Blockchain: run your receipt verifier against `ATTACKS` and the failover test in `tests/assurance/test_receipt_rules.py`, with `ReceiptLedger` as the oracle, and say in your PR where your rules differ.
5. `tests/assurance/rust_oracle` and `ts_oracle.ts` only call the reference implementations in `packages/schema`. Extend them rather than re-implementing logic in tests.
6. Any change to `layouts.json`, `saga.py` or `settlement.py` needs these suites re-run.
