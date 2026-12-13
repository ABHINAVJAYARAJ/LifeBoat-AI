# LifeBoat engineering roadmap

Status: G0 (foundation) was authorised by Abhinav on 2026-12-13 and is delivered by the foundation pull request. G1 and the specialist assignments in section 4 were approved by Abhinav on 2026-12-13; G2 to G4 are proposed. Nothing in this roadmap is evidence of a completed feature; evidence lives in `docs/evidence/`.

## G0 foundation: what exists after this gate

| # | Foundation item | Where |
|---|---|---|
| 1 | Shared schemas, API and event contracts | `packages/schema/` (layouts, JSON Schemas, OpenAPI), `CONTRACTS.md` |
| 2 | Canonical saga transitions and recovery paths | `lifeboat_schema/saga.py`, `docs/saga-transitions.md` |
| 3 | Cross-language Ed25519 golden vectors | `packages/schema/vectors/`, tests in Python, TypeScript and Rust |
| 4 | Receipts bound to immutable workload and settlement terms | `terms` layout and `terms_hash` in receipt, consent and ack |
| 5 | Worker authentication, lease fencing, acknowledgements | `docs/worker-protocol.md`; registration and heartbeat implemented |
| 6 | Repository structure, development environment, CI | `Makefile`, `pyproject.toml`, `.github/workflows/ci.yml` |
| 7 | Completion Guarantee and provider collateral architecture | `docs/completion-guarantee.md` |
| 8 | Runnable control-plane skeleton | `apps/control/` |
| 9 | Roadmap and specialist assignments | this file |

Not in G0: market matching, worker execution and checkpointing, the verifier, the escrow program, any chain interaction, the web terminal. The skeleton answers 501 for endpoints whose owner has not built them and reports `settlement_mode: simulated`.

## 1. Architecture

Unchanged stack: React/TypeScript terminal, FastAPI control plane, SQLite WAL with outbox, Python workers, Anchor escrow program, Solana local validator then Devnet. Soba excluded.

```mermaid
flowchart LR
  subgraph Hosts[Independent compute hosts]
    W1[Worker A] 
    W2[Worker B]
  end
  W1 & W2 -->|register, heartbeat, pull, ack| C[Control plane: saga, leases, outbox]
  C --> D[(SQLite WAL)]
  C --> G[Financial Grid: inventory, telemetry, provenance]
  G --> B[Broker: hard constraints, route ranking, policy]
  B -. bounded proposals .-> F[Featherless negotiation]
  F -. schema-checked, policy-validated .-> B
  C --> V[Verifier: recompute, sign receipts]
  V --> S[Settlement adapter and reconciler]
  S --> A[Escrow program: agreement PDA, buyer vault, provider bond vault]
  C --> R[Recovery: failover, failback, Completion Guarantee]
  R --> B
  C -->|snapshot + SSE| U[Market terminal]
```

What changes relative to the v0.1 blueprint:

1. **Worker protocol (`docs/worker-protocol.md`).**
   - Registration: worker holds an Ed25519 key generated on the host; it signs a controller challenge; controller records `worker_id`, host fingerprint and provenance.
   - Lease: controller grants `{slot_id, lease_epoch, expires_at}`; the epoch is a fencing token. The worker checks it before every bounded chunk, and the verifier rejects receipts at a stale epoch.
   - Heartbeat: signed, sequence-numbered, carries telemetry sample and current epoch. A stale heartbeat never proves revocation.
   - Acknowledgement: checkpoint, stop, isolation and resume are each a signed worker or provider attestation that the saga waits for.
2. **Recovery subsystem.** Failover re-routes only unfinished work, keeping accepted job ids. Failback requires healthy dwell, no in-flight jobs, compatible policy and positive economic benefit.
3. **Completion Guarantee as a defined contract.** Coverage, limits and default evidence are in `docs/completion-guarantee.md`. It is conditional, not insurance.
4. **Featherless in the loop, never in control.** The model proposes price and terms inside buyer and seller bounds. Deterministic policy validates every proposal, and a deterministic fallback negotiator runs when the model is unavailable.
5. **Two vaults.** Buyer escrow and provider bond are separate PDAs with separate conservation invariants.
6. **Persistence.** SQLite WAL now; the PostgreSQL migration path is `docs/adr/0001-sqlite-wal-and-postgresql-path.md`.

### Multilateral and circular exchanges (investigation, not committed scope)

A bilateral swap needs a double coincidence: the buyer must hold a later slot the seller accepts. A cycle of three or more tenants removes that requirement. The closest established work is top trading cycles (Shapley and Scarf, 1974) and kidney-exchange clearing (Roth, Sönmez and Ünver, 2004), where cycle length is capped because every leg must execute.

Proposed spike, owned by Market with Assurance review:
- Enumerate cycles of length 2 and 3 over a synthetic registry and compare matched demand and total surplus against bilateral-only and greedy baselines on identical inputs.
- Report results as SIMULATED, with sample sizes.
- Decide at G4 whether a 3-cycle joins the product. The saga cost grows with cycle length, because every leg adds a revocation and a resumption that can fail.

## 2. Phases and acceptance gates

Each gate is a merged PR set approved by Abhinav, with an evidence manifest (commit, commands, output, limitations). Test ids refer to TESTING.md.

| Gate | Scope | Passes when |
|---|---|---|
| **G0 Foundation** | Schemas, receipt golden vectors, worker protocol spec, saga skeleton with all states, health/snapshot/SSE skeleton, CI, migration record, approved settlement terms | Vectors pass byte-for-byte in Python, TypeScript and Rust in CI; fresh-clone README commands run; settlement terms approved by you |
| **G1 Local vertical slice** | One host, local validator, deterministic match, real checkpoint and resume, signed receipts, escrow program, terminal on live SSE | T01 to T06, T08 on local validator, T09; happy path 50 = 12 + 15 + 3 + 20 with real token balances |
| **G2 Resilience** | Second independent host, controller and worker crash recovery, failover and failback, every abort path in `docs/settlement-terms.md`, property tests | T07; conservation property test over all paths; concurrent settle/refund rejected; two-host evidence or an honest single-host label |
| **G3 Network and guarantees** | Devnet settlement, provider bond and Completion Guarantee, Featherless negotiation | Devnet transactions with explorer links; bond claim paths tested; negotiation never breaches policy under adversarial model output |
| **G4 Product and evidence** | Terminal polish at 1440/1280/390, benchmarking, multilateral spike result, demo rehearsal | T10; benchmark report with baselines, sample sizes, median and p95; five consecutive clean demo runs |

Fallback: if G1 is not passed when the event starts, the 135-minute plan in TASKS.md applies.

## 3. Workstream dependencies

```mermaid
flowchart TD
  G0[G0 Foundation: Principal] --> C1[Compute: worker, checkpoint, verifier]
  G0 --> M1[Market: grid, matching, policy]
  G0 --> B1[Blockchain: escrow program, adapter]
  G0 --> F1[Frontend: terminal on snapshot and SSE]
  G0 --> A1[Assurance: harness, vector and invariant tests]
  C1 & M1 & B1 & F1 --> I1[G1 integration: Principal]
  A1 --> I1
  I1 --> C2[Compute: second host, failover, failback]
  I1 --> B2[Blockchain: abort paths, bond vault]
  I1 --> M2[Market: Featherless negotiation, multilateral spike]
  C2 & B2 --> G2[G2: Assurance sign-off]
  G2 --> G3[G3: Devnet, Completion Guarantee]
  M2 --> G3
  G3 --> G4[G4: benchmarks, polish, rehearsal]
```

Critical path: G0 → Compute worker and Blockchain escrow → G1 integration → abort paths → Devnet. Frontend and the multilateral spike are off the critical path. The receipt vectors and the approved settlement terms block both Compute and Blockchain, so they come first.

## 4. Specialist assignments (G1 approved)

**Access to the five specialist Bots exists and all five are working on G1 in parallel.** Each opens its own pull request with test evidence, known limitations and integration instructions; nothing is merged without Abhinav. Shared-contract changes go through the Principal. If concurrency is restricted, Compute and Blockchain have priority. One active session per Bot at a time. Each Bot branches from the merged foundation commit. Every handoff reports branch, commit, commands run, test output and known limitations.

| Bot | Branch | G1 deliverable | G2 to G4 deliverables | Depends on | Accepted when |
|---|---|---|---|---|---|
| **Compute Engineer** | `devin/compute` | Authenticated worker (register, heartbeat, fenced lease, ack); real checkpoint at step 40 and exact resume to 100; row-level verifier; signed receipts | Second host; worker-kill recovery keeping accepted ids; failover and controlled failback; measured telemetry | G0 vectors and worker protocol | T02, T03, T05 receipt cases; later T07 |
| **Market Engineer** | `devin/market` | Financial Grid inventory with provenance tags; hard-constraint filter then route ranking over four routes; signed mandate and consent checks; rejection scenarios | Featherless negotiation with deterministic fallback; multilateral 2- and 3-cycle spike with baselines | G0 schemas | T01 eligibility, T06; negotiation never exceeds mandate in adversarial tests |
| **Blockchain Engineer** | `devin/blockchain` | Anchor escrow on local validator: agreement PDA, fixed mint, Ed25519 receipt check, cumulative metering, payout and refund per `docs/settlement-terms.md`, replay rejection | Bond vault and claims; Devnet deployment; mint verification (official Devnet USDC only if verified, otherwise LBT test token) | G0 vectors; settlement terms | T04, T05 chain cases, T08; later Devnet explorer evidence |
| **Frontend Engineer** | `devin/frontend` | One-screen terminal on live snapshot and SSE: depth and inventory, ownership timeline, settlement waterfall, event tape, inspect drawer; fixtures labelled until wired | Abort and recovery states; bond and guarantee views; motion and accessibility polish | G0 event schema | T09, T10; no metric without a source |
| **Assurance Engineer** | `devin/assurance` | Independent harness against the contracts; golden-vector cross-checks; conservation property tests; adversarial receipt and auth cases | Crash-at-every-state tests; benchmark suite against no-exchange, configured procurement, uninterrupted reference and greedy matching; severity reports per gate | G0 schemas; reviews every other branch | Signs each gate; P0/P1 findings block |

Principal owns the shared interfaces, the control-plane saga, integration at each gate, and the evidence manifests.

## 5. Open items and risks

- **Resource use.** Plan consumption has not been measured, so no budget is quoted. G0 ran in one Principal session; G1 runs five Bot sessions in parallel on included plan usage; nothing extra is purchased.
- **Second independent host.** None is confirmed. Without one, G2 is labelled single-host.
- **Featherless API access** and its usage limits are unverified.
- **Official Devnet USDC mint** is unverified. LBT test token is the default until it is.
- **Solana and Anchor toolchain** are not installed on the foundation build machine and no version has been chosen. Rust 1.100, Node 24 and Python 3.10 were used for G0.
- **Ed25519 strictness.** The Rust verifier uses strict verification; the Python and Node verifiers use OpenSSL. They agree on all golden vectors, which contain no non-canonical signatures. Blockchain must confirm the behaviour of Solana's Ed25519 instruction against the same vectors in G1.
- **Fault attribution.** A missing acknowledgement alone never establishes provider default; provider default, controller failure, network partition, delayed submission and an unattributable silent provider are distinguished from signed evidence (`docs/completion-guarantee.md`). Degraded performance cannot be attributed.
- **Cryptographic review.** The 302-byte receipt is approved for G1 interoperability subject to independent review (Assurance): strict signature validation, replay resistance, and safe lease-epoch transitions during failover.
- **Open approvals.** The dispute rule (`docs/settlement-terms.md`); an independent liveness witness for silent providers (`docs/completion-guarantee.md`); freezing the remaining wire layouts.
- **Event-stream authentication.** The terminal reads the stream with `fetch` and an `Authorization` header, using a read-scoped UI token entered at runtime and never built into the bundle. The UI token cannot register providers, inject failures or create mandates. It is still one shared token, not per-user sessions.
- **Worker onboarding.** Key possession and provider authorisation are verified; declared capacity, hardware ownership and tenant isolation are not (`docs/worker-protocol.md`).
