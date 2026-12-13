# Shared interfaces — v0.1 proposed freeze
Principal validates these before feature branches begin. Version `1`; JSON snake_case, opaque UUID identifiers, ISO-8601 UTC, money in decimal-string integer base units (avoid JS unsafe numbers), counts/epochs nonnegative bounded integers. Every write authenticated, run/tenant scoped and idempotent; duplicate key with different payload returns 409. Use 422 for invalid request, 403 for unauthorized, 409 for state conflict, 503 for unavailable dependency. No secrets in response.

## Contract freeze (2026-12-13, by Abhinav)
Shared contracts are temporarily frozen at main commit `d4f4c8d`, the shared integration baseline: byte layouts in `packages/schema/layouts.json`, golden vectors, JSON schemas, existing OpenAPI paths, event types and saga transitions. Any change needs approval through the Principal Engineer and a coordinated migration across the affected workstreams before it merges. Proposed and waiting: a `controller_id` key in the terms (terms hash changes), and per-run short-lived read tokens replacing the static UI token. Behavioural fixes that leave bytes and existing paths unchanged are not contract changes.

Additive under the freeze (approved 2026-12-13, no bytes or existing paths changed): `POST /parties` and `POST /runs/{run_id}/evidence`, with the JSON schemas `party_register`, `evidence` and `evidence_result`.

## Canonical objects (required fields unless noted)
- Worker: worker_id, provider_id, pool_id, resource_class (cpu/gpu), capacity, last_seen_at, status, lease_epoch, provenance. GPU class includes verified model/VRAM if present.
- Offer: offer_id, provider_id, slot_id, resource_class, quantity, start_at, end_at, owner_id, lease_epoch, transfer_allowed, expires_at, rate_base_units, billing_unit, signature. Explicit authority required.
- Workload: workload_id, tenant_id, resource_class, quantity, max_delay_ms, deadline_at, estimated_remaining_ms, input_sha256, checkpoint_sha256 (nullable), verification_policy, max_spend_base_units.
- Mandate: mandate_id, buyer_id, eligible_provider_ids, max_total_base_units, expiry, terms_hash, signature. Seller consent binds seller_id, agreement_id, terms_hash, min_compensation_base_units, maximum_interruption_ms, expiry, signature. Provider consent binds both slots and epochs.
- Agreement: agreement_id, run_id, buyer_id, seller_id, provider_id, current_slot_id, future_slot_id, both_expected_epochs, mint, verifier_id, escrow_base_units, rate_base_units, max_units, seller_comp_base_units, fee_rate_base_units, fee_cap_base_units, bond and claim caps, workload commitments, deadlines, terms_hash, state. The exact field list is the `terms` layout; terms are immutable once any party has signed their hash.
- Receipt: version, network_id, program_id, agreement_id, terms_hash, provider_id, buyer_id, slot_id, lease_epoch, job_id, input_sha256, output_sha256, cumulative_accepted_units, sequence, issued_at, expires_at, verifier_id, signature. Signature is Ed25519 over the canonical binary encoding below. Never accept unauthenticated hash as proof.
- Ledger: escrow_base_units, provider_payable_base_units, seller_payable_base_units, fee_payable_base_units, refund_base_units, remaining_locked_base_units, chain_status, tx_signature (nullable), network_id (nullable), provenance. Separate collateral ledger.

## Canonical signed-byte encodings (v1, proposed)
`packages/schema/layouts.json` is the single definition of every signed or hashed message. A message is its ASCII domain tag followed by the fields in the listed order, with no padding, length prefixes or separators. Integers are little-endian; UUIDs are 16 RFC 4122 bytes; digests and public keys are 32 raw bytes. JSON is a transport representation only; verifiers re-encode to these bytes and never sign or verify JSON text.

| Message | Domain tag | Bytes | Signed by | Purpose |
|---|---|---|---|---|
| terms | `LIFEBOAT_TERMS_V1` | 412 | not signed; hashed | Immutable agreement terms. `terms_hash` = SHA-256 of these bytes |
| receipt | `LIFEBOAT_RECEIPT_V1` | 302 | verifier | Cumulative accepted units for one agreement |
| consent | `LIFEBOAT_CONSENT_V1` | 127 | buyer (role 1), seller (2) or provider (3) | Mandate, seller consent or provider authorisation over one `terms_hash` |
| ack | `LIFEBOAT_ACK_V1` | 180 | worker (role 1) or provider (2) | Checkpoint (kind 1), stop (2), lease revocation (3), isolation (4), resume (5) |
| registration | `LIFEBOAT_WORKER_REG_V1` | 165 | worker | Answer to a controller challenge; covers capacity and the enrolment grant digest |
| enrolment | `LIFEBOAT_ENROLMENT_V1` | 140 | provider | Authorises one worker key for one pool, class and capacity, for a bounded time |
| command | `LIFEBOAT_COMMAND_V1` | 159 | controller | Asks for one acknowledgement (same `kind` and `command_id`) by `respond_by`; evidence for default attribution |
| heartbeat | `LIFEBOAT_HEARTBEAT_V1` | 127 | worker | Liveness, lease epoch and telemetry digest |

Binding. The terms carry the network, program, parties, both slots and their epochs, the mint, the verifier key, SHA-256 commitments to the buyer and seller workload manifests, every amount, rate and cap, the collateral terms and all deadlines. Receipts, consents and acknowledgements each carry `terms_hash`, so a signature made for one set of terms never verifies for another. The receipt layout from the previous revision (270 bytes) gained `terms_hash` after `agreement_id` and is now 302 bytes.

Signatures are 64-byte pure Ed25519 (RFC 8032, no prehash) over the message bytes under the key in the message's signer field, so the same bytes can be checked off-chain and by Solana's Ed25519 verification instruction. `network_id` is `0` for a local validator and `1` for Devnet; no mainnet value is assigned and any other value is rejected. A message is rejected if a field is missing, unknown, non-canonical or out of range, or if the signature does not verify. Any layout change bumps the domain tag and `version`.

In API JSON, public keys are base58, digests lowercase hex, signatures base64 and timestamps whole-second ISO-8601 UTC. In the vector files every byte field is lowercase hex and every integer a decimal string.

Golden vectors: `packages/schema/vectors/wire_v1.json` (130 cases: one valid instance of each message, one flipped bit per field, wrong domain tag, flipped signature, unassigned network) and `packages/schema/vectors/settlement_v1.json`. They are generated from published test-only seeds by `python -m lifeboat_schema.vectors` and pass byte-for-byte in Python (`tests/test_wire_vectors.py`), TypeScript (`packages/schema/ts`) and Rust (`packages/schema/rust`) in CI. The 302-byte receipt is approved for G1 interoperability subject to independent cryptographic review; the other layouts stay proposed until Abhinav freezes them.

## HTTP API
GET `/health`: status and service versions. POST `/nodes/register`, POST `/nodes/{id}/heartbeat`: authenticated workers. GET `/market/offers`: eligible offers + freshness. POST `/mandates`: create signed mandate. POST `/runs`: start approved scenario (scenario_id, mandate_id, idempotency_key); 202 returns run_id, state, snapshot_url, events_url. GET `/runs/{id}`: state, latest_seq, workers, offers, agreement, workloads, ledger, metrics, error (nullable). GET `/runs/{id}/events`: SSE, id = seq, event = type, data = JSON event; Last-Event-ID replay; snapshot on gap. GET `/receipts/{id}`: authorized receipt lookup. POST `/runs/{id}/inject-failure`: authenticated demo admin only, allowlisted fault. No public command execution. POST `/providers` (admin) records a provider's signing key. POST `/nodes/challenge` issues the one-time registration challenge to the holder of a provider-signed enrolment grant. Two bearer tokens exist: the admin token (`LIFEBOAT_API_TOKEN`) for everything, and an optional read-scoped UI token (`LIFEBOAT_UI_TOKEN`) that can only start a run and read runs, events, offers and receipts. Browsers read the event stream with `fetch` and an `Authorization` header, not `EventSource`; no token is ever built into the frontend bundle or put in a URL. Worker registration, lease fencing, heartbeat and acknowledgements are specified in `docs/worker-protocol.md`. The generated OpenAPI is `packages/schema/openapi.json` and the JSON Schemas are in `packages/schema/json/`. Endpoints whose owner has not built them answer 501; they never return placeholder data.

## Event envelope
```json
{"schema_version":1,"run_id":"demo-run","seq":1,"type":"run.created","occurred_at":"2026-12-13T08:00:00Z","source":"control","provenance":"CONFIGURED","payload":{"scenario_id":"flex-swap-v1"}}
```
Required types: run.created, offer.quoted, consent.accepted, consent.rejected, slot.future_locked, escrow.funded, checkpoint.verified, workload.interrupted, lease.revoked, isolation.confirmed, swap.committed, workload.started, receipt.accepted, receipt.rejected, delivery.accepted, workload.resumed, settlement.pending, settlement.confirmed, run.closed, run.aborting, run.recovering, run.rejected, run.disputed, telemetry.sample. All types map to validated payloads and persisted sequence. Chain confirmed only from queried chain status and balance verification; local ledger events explicitly marked with settlement_mode `simulated` versus `local_validator` or `devnet`. SSE reducer dedupes seq; fetch snapshot if gap; never invent missing events.

## Saga state ↔ event mapping
State names are those of ARCHITECTURE.md (canonical). Event types name what happened; a state is entered only when its event is persisted.

| Saga state | Entered on event |
|---|---|
| OBSERVE | run.created |
| QUOTED | offer.quoted |
| CONSENTED | consent.accepted |
| FUTURE_LOCKED | slot.future_locked |
| FUNDED | escrow.funded |
| CHECKPOINT_VERIFIED | checkpoint.verified |
| LEASE_REVOKED | lease.revoked |
| ISOLATION_CONFIRMED | isolation.confirmed |
| SWAP_COMMITTED | swap.committed |
| BUYER_RUNNING | workload.started |
| DELIVERY_ACCEPTED | delivery.accepted |
| SELLER_RESUMED | workload.resumed |
| SETTLED | settlement.confirmed |
| CLOSED | run.closed |
| REJECTED | run.rejected (including after consent.rejected) |
| ABORTING | run.aborting |
| RECOVERING | run.recovering |
| DISPUTED | run.disputed |

consent.rejected, workload.interrupted, receipt.accepted, receipt.rejected, settlement.pending and telemetry.sample do not change saga state. workload.interrupted records the seller worker's signed stop acknowledgement and is valid in CHECKPOINT_VERIFIED, or in DISPUTED after a verified checkpoint; it and lease.revoked set the run's `interrupted` flag, which decides between run.aborting (full refund) and run.recovering (seller compensation owed). Allowed transitions and guards: `docs/saga-transitions.md`. delivery.accepted and run.aborting are added here because DELIVERY_ACCEPTED and ABORTING previously had no event.

## Invariants
One active owner per exclusive slot; monotonic epochs; unique accepted job per agreement; receipts are contiguous (one receipt accepts one job: `sequence` and `cumulative_accepted_units` each equal the last accepted value plus one, within `max_units`; gaps, batches and replays are rejected, see `docs/receipt-acceptance.md`); signer and expiry validated; a buyer workload starts only on a slot whose isolation was confirmed and never after the seller has resumed on it; deadlines are judged on the time the controller received an acknowledgement, never on the signer's `occurred_at` alone, and a resume acknowledgement dated before the interruption is refused; only eligible roles trigger transitions. Provider due = accepted_count × rate, with checked integer arithmetic. Sum payouts + refund + remaining locked = deposits (separate collateral accounting). Compensation/fee payable only under immutable explicit predicates. Settlement (reference implementations in `lifeboat_schema/settlement.py` and `packages/schema/rust/src/settlement.rs`, terms in `docs/settlement-terms.md`): if the seller is not interrupted, refund = escrow; otherwise provider = accepted × rate, seller = seller_comp, fee = min(accepted × fee_rate, fee_cap) when the seller resumed and 0 when not, refund = the remainder. Seller compensation never depends on handover or buyer execution. Opening requires max_units × rate + seller_comp + fee_cap ≤ escrow, with amounts ≤ 10^15 base units and units and rates ≤ 10^9 so no product overflows u64. No double settlement or race between refund and settle. This document is prose; the generated OpenAPI, JSON Schemas, layouts and vectors under `packages/schema/` are authoritative where they are more specific.
