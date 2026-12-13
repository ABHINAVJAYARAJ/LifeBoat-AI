# Shared interfaces — v0.1 proposed freeze
Principal validates these before feature branches begin. Version `1`; JSON snake_case, opaque UUID identifiers, ISO-8601 UTC, money in decimal-string integer base units (avoid JS unsafe numbers), counts/epochs nonnegative bounded integers. Every write authenticated, run/tenant scoped and idempotent; duplicate key with different payload returns 409. Use 422 for invalid request, 403 for unauthorized, 409 for state conflict, 503 for unavailable dependency. No secrets in response.

## Canonical objects (required fields unless noted)
- Worker: worker_id, provider_id, pool_id, resource_class (cpu/gpu), capacity, last_seen_at, status, lease_epoch, provenance. GPU class includes verified model/VRAM if present.
- Offer: offer_id, provider_id, slot_id, resource_class, quantity, start_at, end_at, owner_id, lease_epoch, transfer_allowed, expires_at, rate_base_units, billing_unit, signature. Explicit authority required.
- Workload: workload_id, tenant_id, resource_class, quantity, max_delay_ms, deadline_at, estimated_remaining_ms, input_sha256, checkpoint_sha256 (nullable), verification_policy, max_spend_base_units.
- Mandate: mandate_id, buyer_id, eligible_provider_ids, max_total_base_units, expiry, terms_hash, signature. Seller consent binds seller_id, agreement_id, terms_hash, min_compensation_base_units, maximum_interruption_ms, expiry, signature. Provider consent binds both slots and epochs.
- Agreement: agreement_id, run_id, buyer_id, seller_id, provider_id, current_slot_id, future_slot_id, both_expected_epochs, mint, verifier_id, escrow_base_units, rate_base_units, max_units, seller_comp_base_units, fee_base_units, expires_at, terms_hash, state. Freeze after funding.
- Receipt: version, network_id, program_id, agreement_id, provider_id, buyer_id, slot_id, lease_epoch, job_id, input_sha256, output_sha256, cumulative_accepted_units, sequence, issued_at, expires_at, verifier_id, signature. Signature is Ed25519 over the canonical binary encoding below; Principal and Blockchain publish cross-language golden vectors before implementation. Never accept unauthenticated hash as proof.
- Ledger: escrow_base_units, provider_payable_base_units, seller_payable_base_units, fee_payable_base_units, refund_base_units, remaining_locked_base_units, chain_status, tx_signature (nullable), network_id (nullable), provenance. Separate collateral ledger.

## Receipt canonical encoding and signature (v1, proposed)
The signed message is a fixed-length 270-byte string: the fields below concatenated in this order, with no padding, length prefixes or separators. Integers are little-endian. JSON is a transport representation only; verifiers re-encode to these bytes and never sign or verify JSON text.

| # | Field | Type | Bytes | Encoding |
|---|---|---|---|---|
| 0 | domain tag | ASCII | 19 | `LIFEBOAT_RECEIPT_V1` |
| 1 | version | u16 | 2 | `1` |
| 2 | network_id | u8 | 1 | `0` local validator, `1` Devnet; other values rejected (no mainnet value assigned) |
| 3 | program_id | pubkey | 32 | raw escrow program address |
| 4 | agreement_id | UUID | 16 | RFC 4122 big-endian bytes |
| 5 | provider_id | UUID | 16 | as above |
| 6 | buyer_id | UUID | 16 | as above |
| 7 | slot_id | UUID | 16 | as above |
| 8 | lease_epoch | u64 | 8 | |
| 9 | job_id | UUID | 16 | as above |
| 10 | input_sha256 | bytes | 32 | raw digest |
| 11 | output_sha256 | bytes | 32 | raw digest |
| 12 | cumulative_accepted_units | u64 | 8 | |
| 13 | sequence | u64 | 8 | |
| 14 | issued_at | i64 | 8 | Unix seconds UTC; JSON timestamps must be whole seconds |
| 15 | expires_at | i64 | 8 | as above |
| 16 | verifier_id | pubkey | 32 | raw Ed25519 public key of the verifier |

`signature` is the 64-byte pure Ed25519 (RFC 8032, no prehash) signature of those 270 bytes under `verifier_id`, so the same bytes can be checked off-chain and by Solana's Ed25519 verification instruction. In JSON, pubkeys are base58, digests lowercase hex and the signature base64. A receipt is rejected if any field is out of range, the re-encoded length is not 270, or the signature does not verify. Any layout change bumps both the domain tag and `version`.

Golden vectors live in `packages/schema/vectors/receipt_v1.json` (field values, message hex, public key, signature, plus negative cases: one flipped bit per field, wrong domain tag, wrong network). They are generated from a published test-only seed and must pass byte-for-byte in Python (control plane), TypeScript (web) and Rust (program) in CI. The vectors do not exist yet; this layout is not frozen until they are published and reviewed.

## HTTP API
GET `/health`: status and service versions. POST `/nodes/register`, POST `/nodes/{id}/heartbeat`: authenticated workers. GET `/market/offers`: eligible offers + freshness. POST `/mandates`: create signed mandate. POST `/runs`: start approved scenario (scenario_id, mandate_id, idempotency_key); 202 returns run_id, state, snapshot_url, events_url. GET `/runs/{id}`: state, latest_seq, workers, offers, agreement, workloads, ledger, metrics, error (nullable). GET `/runs/{id}/events`: SSE, id = seq, event = type, data = JSON event; Last-Event-ID replay; snapshot on gap. GET `/receipts/{id}`: authorized receipt lookup. POST `/runs/{id}/inject-failure`: authenticated demo admin only, allowlisted fault. No public command execution. Worker pull/ack protocol is internal, authenticated; freeze exact schema during foundation.

## Event envelope
```json
{"schema_version":1,"run_id":"demo-run","seq":1,"type":"run.created","occurred_at":"2026-12-13T08:00:00Z","source":"control","provenance":"CONFIGURED","payload":{"scenario_id":"flex-swap-v1"}}
```
Required types: run.created, offer.quoted, consent.accepted, consent.rejected, slot.future_locked, escrow.funded, checkpoint.verified, lease.revoked, isolation.confirmed, swap.committed, workload.started, receipt.accepted, receipt.rejected, delivery.accepted, workload.resumed, settlement.pending, settlement.confirmed, run.closed, run.aborting, run.recovering, run.rejected, run.disputed, telemetry.sample. All types map to validated payloads and persisted sequence. Chain confirmed only from queried chain status and balance verification; local ledger events explicitly marked with settlement_mode `simulated` versus `local_validator` or `devnet`. SSE reducer dedupes seq; fetch snapshot if gap; never invent missing events.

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

receipt.accepted, receipt.rejected, settlement.pending and telemetry.sample do not change saga state. delivery.accepted and run.aborting are added here because DELIVERY_ACCEPTED and ABORTING previously had no event.

## Invariants
One active owner per exclusive slot; monotonic epochs; unique accepted job per agreement; receipt cumulative count cannot decrease/exceed cap; signer and expiry validated; only eligible roles trigger transitions. Provider due = accepted_count × rate, with checked integer arithmetic. Sum payouts + refund + remaining locked = deposits (separate collateral accounting). Compensation/fee payable only under immutable explicit predicates. Full demo predicate: verified handover and seller resumption; abort/dispute rules must be documented and tested before funds lock. Abort principles are in SPECIFICATION.md (full refund before interruption; seller compensation honoured after verified interruption independently of buyer completion; unused escrow refunded); exact numerical abort terms and settlement predicates are not frozen and require Abhinav's approval. No double settlement or race between refund and settle. Define canonical signed-byte vectors, money overflow bounds, and JSON fixtures in foundation PR; this document is not generated OpenAPI yet.
