# Assurance report: G1 contracts, security boundaries and invariants

Author: Assurance Engineer. Base: `main` at `cf7b9a8` (foundation gate). Date: 2026-12-13.

**Recommendation: G1 is not releasable.** Seven P1 findings are open. The shared contracts are sound enough to build on once ASR-01, ASR-05 and ASR-06 are fixed in the shared code; the other P1s are requirements on lanes that have not delivered yet.

Scope of this report is what exists on `main`: the schema package (Python, TypeScript, Rust), the settlement arithmetic, the saga reducer and the control-plane skeleton. No worker, receipt verifier, market, escrow program or terminal exists yet, so nothing is claimed about them.

## Evidence

Measured on one Linux host: Python 3.10.12, `cryptography` 51.0.1 (OpenSSL 4.1.1), Node 24.22.3 (OpenSSL 3.5.9), cargo 1.100.0.

| Command | Result |
|---|---|
| `make test` (Python) | 246 passed, 16 xfailed, 0 skipped. Foundation: 162 passed. Assurance: 84 passed, 16 xfailed |
| `make test` (TypeScript) | 101 passed |
| `make test` (Rust) | 3 passed |
| `make lint`, `make check` | clean |

Each of the 16 expected failures reproduces an open finding below and was confirmed to fail on the stated assertion (`pytest tests/assurance --runxfail`: 16 failed, 84 passed). They are `xfail(strict=True)`: the build fails when the defect is fixed, until the marker is removed and the finding closed.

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
- **Control plane.** Every route except `/health` and the two signed worker calls requires the bearer token; ten malformed credential forms and tokens in the query string are refused; heartbeat replay, reordering, cross-worker posting and clock skew are refused; a fenced heartbeat never changes the controller's epoch; events do not leak between runs; the event log refuses illegal and post-terminal events.

## Findings

P0 and P1 block release. Reproduction for every finding with a test: `.venv/bin/python -m pytest tests/assurance -q --runxfail -k <test name>`.

### ASR-01 (P1, open): the Python verifier accepts signatures that need no private key

- Component: `packages/schema/python/lifeboat_schema/wire.py::verify`, and through it `/nodes/register` and `/nodes/{id}/heartbeat`. Owner: Principal.
- Cause: `Ed25519PublicKey.verify` accepts small-order public keys. With the identity point as the key, the fixed signature `R = identity, S = 0` verifies for every message. Rust (`verify_strict`) and Node reject the same input.
- Evidence: `test_keyless_signature_verifies_for_every_message_in_python` (200 of 200 messages accepted). `test_worker_cannot_register_without_a_private_key`: the control plane returns 201 for the registration and 200 for a heartbeat with arbitrary telemetry; no private key is used. `test_three_verifiers_agree`: Python true, TypeScript false, Rust false.
- Impact: a worker identity that anyone can speak for; signed telemetry and acknowledgements under that identity mean nothing. An off-chain component accepts what the on-chain verifier rejects, which turns into a settlement dispute. Receipts are exposed only if an agreement's terms name such a key as `verifier_id`; nothing rejects that today. The Node behaviour is a property of its OpenSSL build and is not pinned by any test on `main`.
- Remediation: in `wire.verify`, reject the small-order encodings (and any non-canonical point encoding) before verifying; reject them wherever a key is stored (`signer_id`, `verifier_id` in terms). Add these cases to `packages/schema/vectors/wire_v1.json` so all three implementations are held to them in CI.
- Regression: remove the `ASR01` markers; the seven tests must pass.

### ASR-02 (P2, open): declared capacity is unsigned and labelled MEASURED

- Component: registration layout and `apps/control/lifeboat_control/app.py::register`. Owner: Principal, Compute.
- Cause: `capacity` is in the request but not in the signed `registration` bytes; the worker view is returned with `provenance: "MEASURED"`.
- Evidence: `test_declared_capacity_is_covered_by_the_signature` (capacity changed from 1 to 4096 under the same signature: 201). `test_declared_capacity_is_not_labelled_measured`.
- Impact: anyone on the path can change the inventory a worker declares; the terminal would show self-declared capacity as measured, against the truth rules in `AGENTS.md`.
- Remediation: registration v2 that signs capacity, or drop capacity from registration and take it from provider-signed offers. Label it `CONFIGURED` until independently measured.

### ASR-03 (P1, open): no provider approval in worker onboarding (decision 8)

- Component: `/nodes/challenge`, `/nodes/register`. Owner: Compute, Principal.
- Cause: a challenge names no provider, pool or key. The signature proves possession of the worker key only.
- Evidence: `test_registration_needs_provider_approval`: an unrelated key enrols under a random `provider_id`: 201.
- Impact: anyone who obtains one challenge can enrol as a worker of any provider. Combined with ASR-01, no key is needed either.
- Remediation: bind the challenge to `(provider_id, pool_id, worker key)` when it is minted, and require a provider-signed enrolment over the worker key, or an allow-list per provider. Add key rotation and revocation, which `docs/worker-protocol.md` lists as not covered.

### ASR-04 (P1, open): one shared admin token is the only credential (decision 7)

- Component: `app.py::authed`. Owner: Principal, Frontend.
- Cause: `LIFEBOAT_API_TOKEN` opens the event stream and also creates runs, mints worker challenges and will gate `inject-failure`. There is no read-only or run-scoped credential.
- Evidence: `test_the_credential_that_reads_the_stream_cannot_issue_commands`.
- Impact: the terminal cannot read `/runs/{id}/events` without holding the admin credential in the browser. Not yet violated, because no terminal exists; it will be the moment one connects.
- Remediation: short-lived, read-only, single-run stream credentials issued by an authenticated backend call and sent in the `Authorization` header of a fetch-based stream; never in the URL (already refused, and tested).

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

### ASR-09 (P1 for G3, open, design review): provider default is inferred from absence (decision 6)

- Component: `docs/completion-guarantee.md`, "Default evidence". Owner: Principal, Blockchain.
- Cause: `PROVIDER_DEFAULT` = deadline passed + acknowledgement absent on-chain + dispute window elapsed. All three hold equally when the provider signed in time and the controller crashed, the network partitioned, or the transaction was submitted late. The provider's only defence is the dispute window, and no path lets the provider submit its own acknowledgement.
- Remediation, before any `claim_default` is written: (1) the provider can submit its acknowledgement on-chain itself; an acknowledgement signed before the deadline defeats the claim whenever it lands inside the dispute window; (2) a claim also needs positive evidence that the command reached the provider before the deadline (provider-signed command receipt, or the command posted on-chain early enough); (3) three outcomes, `PROVIDER_DEFAULT`, `CONTROLLER_FAULT`, `UNATTRIBUTED`; only the first pays from the bond, the other two return it.
- Regression required in G3: controller killed after the provider signed; partition during the acknowledgement; transaction delayed past the deadline. None may pay a claim.

### ASR-10 (P1, open, specification gap): receipt acceptance across a lease-epoch change is undefined (decision 5)

- Component: `CONTRACTS.md`, `docs/worker-protocol.md`, `docs/settlement-terms.md`. Owner: Principal; implemented by Compute and Blockchain.
- Cause: the terms fix `current_slot_epoch` and `future_slot_epoch` inside `terms_hash`. Failover re-routes "at a new lease epoch", and the verifier must reject "any receipt whose `lease_epoch` is not the agreement's current epoch". Nothing says where the current epoch lives after a failover, who may advance it, or whether the cumulative count and sequence continue.
- Impact: either post-failover work can never be billed, or an implementer drops the epoch check and stale workers stay billable.
- Proposed rule, executable in `tests/assurance/receipt_rules.py`: the agreement holds a current epoch that only increases and is advanced by a provider-signed lease transition; a receipt is accepted only at exactly that epoch; cumulative count, sequence and accepted job ids carry over; a receipt signed under the old epoch and delivered after the change is rejected.

### ASR-11 (P2, open): `resumed` means two different things

`saga.RunState.resumed` is set by any `workload.resumed`, at any time. `settlement.settle(resumed=...)` means resumed before `resume_deadline`. Passing the first into the second charges the platform fee for a late resumption, against decision 1. The saga should record `resumed_in_time`, decided from the signed acknowledgement's time against the terms.

### ASR-12 (P3, open): the telemetry digest is defined by Python's `json.dumps`

Floats, large integers and non-ASCII keys serialise differently in other languages, so a non-Python worker can produce a digest the controller rejects. Restrict telemetry to strings and integers, or specify the canonical form.

## Limitations

- `test_receipt_rules.py` tests a reference model written by Assurance. It shows the rule set is consistent and rejects the listed attacks. It says nothing about the Compute verifier or the escrow program, which do not exist.
- No Solana or Anchor toolchain is installed here and there is no program: release gate 4 (balances before and after, replay, refund, concurrent settle and refund) is untested. Nothing in this repository is enforceable escrow.
- Release gates 1, 3 and 5 (real checkpoint and resume, controller and worker kill, terminal on live SSE, repeated-run timings) are untested because the components do not exist.
- The saga model covers the reducer only: no deadlines, epochs, amounts or concurrency. Crash-recovery of the store was not tested.
- The settlement differential covers u64 inputs. Python and Rust agreeing does not prove the on-chain program will.
- The Ed25519 cases cover the identity, an order-two key, a non-canonical identity encoding and `S + L`; not all eight small-order points and not mixed-order keys.
- In CI the differential tests need `cargo` and Node >= 22.18 in the Python job; without them they are skipped, not passed.

## Integration instructions

1. `make setup`, then `make test`. Assurance only: `.venv/bin/python -m pytest tests/assurance -q -rxs`. Expect 0 skipped; a skip means a toolchain is missing.
2. CI: add `actions/setup-node` (Node 24) to the `python` job in `.github/workflows/ci.yml`, so the differential tests run instead of skipping. Left to the Principal, who owns that file.
3. Fixing a finding: remove its `finding(...)` marker in the same PR. A strict xfail that starts passing fails the build until then.
4. Compute and Blockchain: run your receipt verifier against `ATTACKS` and the failover test in `tests/assurance/test_receipt_rules.py`, with `ReceiptLedger` as the oracle, and say in your PR where your rules differ.
5. `tests/assurance/rust_oracle` and `ts_oracle.ts` only call the reference implementations in `packages/schema`. Extend them rather than re-implementing logic in tests.
6. Any change to `layouts.json`, `saga.py` or `settlement.py` needs these suites re-run.
