# Architecture — v0.1

```mermaid
flowchart LR
  W[Authenticated workers] --> C[FastAPI control plane]
  C --> D[(SQLite WAL + event outbox)]
  C --> M[Deterministic market and mandate checks]
  M -. bounded negotiation and reasoning .-> F[Featherless adapter]
  C --> V[Independent verification and receipt signer]
  V --> S[Settlement adapter]
  S --> A[Anchor escrow / local validator, then Devnet]
  C -->|snapshot + SSE| U[React TypeScript market terminal]
  A -->|confirmed balances and receipts| S
```

Single controller with SQLite WAL is the initial design, not a distributed production control plane; the migration path to PostgreSQL for multiple controllers is recorded in `docs/adr/0001-sqlite-wal-and-postgresql-path.md`. Use a transaction for both reservations, exclusive holds, lease epochs, outbox and deduplicated commands. Network calls occur outside DB transaction; durable intent and reconciliation are mandatory. Worker checks fence before each bounded job; stale heartbeat never constitutes proof of revocation. Provider acknowledgement or trusted local process exit plus isolation confirmation required before reassignment. Local worker identity and verifier keys are test keys generated outside git. Real independent machines require authenticated network access; don't expose worker endpoints publicly without authorisation.

## Repository layout / ownership
- `apps/control/` Principal owns composition, durable state, auth, API, event outbox, integration; `apps/control/market/` Market owns matching and policy; `apps/control/settlement/` Blockchain owns chain adapter.
- `workers/` Compute owns worker lifecycle, checkpointing and telemetry; `apps/control/verification/` Compute owns bounded output verification, Assurance independently tests it.
- `programs/lifeboat_escrow/` Blockchain owns Rust/Anchor, local validator tests.
- `apps/web/` Frontend owns React/TypeScript, SSE reducer, accessibility and Vercel-ready frontend; actual backend runs separately.
- `packages/schema/` Principal owns schemas, fixtures and versioning: `layouts.json` (canonical signed-byte layouts), `vectors/` (golden vectors), `json/` and `openapi.json` (generated), and the Python, TypeScript and Rust encoders. No unilateral interface changes.
- `tests/` Assurance owns independent tests/benchmarks; each owner tests their module too. `docs/` shared evidence and decision records.

## Saga
This section is the canonical source for saga state names; AGENTS.md repeats them and CONTRACTS.md maps each state to its event type.
OBSERVE → QUOTED → CONSENTED → FUTURE_LOCKED → FUNDED → CHECKPOINT_VERIFIED → LEASE_REVOKED → ISOLATION_CONFIRMED → SWAP_COMMITTED → BUYER_RUNNING → DELIVERY_ACCEPTED → SELLER_RESUMED → SETTLED → CLOSED.
Alternate states: REJECTED, ABORTING, RECOVERING, DISPUTED. The abort boundary is the seller's verified interruption, not the handover. Before interruption (`run.aborting`): release holds and refund in full. After interruption (`run.recovering`), including when the handover then fails: seller compensation is owed; reconcile, restore the seller or resume the buyer on fenced capacity, or dispute; never assume original ownership. The full transition table is generated from code in `docs/saga-transitions.md`; `packages/schema/python/lifeboat_schema/saga.py` is the single reducer every component uses. On timeout no unsupported completion claim. Seller compensation/fee predicates independently verified. Chain states distinct from scheduler states, with persistent transaction intents and confirmation reconciliation. See AGENTS.md for details.

## Data provenance and threat boundaries
MEASURED (observed hardware/process data), PUBLIC_QUOTE (external price reference, no confirmed capacity), CONFIGURED (scenario or policy), REPLAY (historical/fixture), UNKNOWN (unavailable). Every metric has timestamp and source. Data plane inputs synthetic; provider and tenant identities authenticated, signed terms and receipts domain-bound. LLM output untrusted; parse schema and reject unauthorized changes. Never transmit secrets into prompts. SSE UI only reports confirmed states. No mainnet or external deployment without approval.
