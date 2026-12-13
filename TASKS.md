# Engineering assignments and dependency gates

Pre-event development is permitted. Do not launch specialist implementation sessions until Abhinav approves the assignments. No further paid usage, auto-reload, mainnet, external deployment or child sessions without explicit scope/budget. Current Max quota is 0% used at setup, $10 additional balance, auto-reload off; actual included units/concurrency unknown. Not $200 credits. Start foundation only; use CPU by default. Principal is authorised to coordinate the five named specialist Bots (Compute, Market, Blockchain, Frontend, Assurance) via written briefs/PRs; use them instead of duplicating their roles with independent sessions.

| Role | Branch | Owns | First deliverable |
|---|---|---|---|
| Principal | devin/foundation | schemas, API, durable saga, auth, integration | schema fixtures, skeleton, dependency map, commands, small PR |
| Compute | devin/compute | workers + verification | real checkpoint at 40, terminate, resume 100; independently verify unique 1,000 risk rows; signed receipts |
| Market | devin/market | market + policy | deterministic feasible match, consent/expiry/cost checks, rejected scenarios, bounded Featherless negotiation adapter |
| Blockchain | devin/blockchain | program + settlement adapter | local SPL vault, authorised receipt accounting, multi-party payout, refund and replay tests |
| Frontend | devin/frontend | apps/web | one-screen terminal consuming shared snapshot/SSE; clearly labelled fixtures until live wiring |
| Assurance | devin/assurance | independent tests/evidence | adversarial lifecycle, ledger conservation, actual browser and chain evidence, severity report |

## Foundation gate
Principal reads all docs, checks actual repository/toolchain, proposes concrete schema files and the Ed25519 receipt golden vectors (CONTRACTS.md encoding; Python, TypeScript and Rust), defines authenticated worker registration, lease fencing, heartbeat and acknowledgement protocols, implements the approved illustrative settlement terms and predicates (docs/settlement-terms.md; open items there still need Abhinav's approval), documents the SQLite WAL migration path, publishes runnable minimal health/snapshot/SSE skeleton, local setup, CI smoke test and ownership table. Do not silently change economics, spawn other sessions, install paid services or merge main. Open PR for human approval. Once merged, each specialist branches from same foundation SHA.

## Specialist briefs
Compute: use previous worker as reference, not finished implementation. Durable accepted-job set, bounded deterministic chunks, signed receipts, actual measured process/host labels, checkpoint bytes and timestamps. Test stale epochs, corrupted checkpoint and wrong output. Market: enumerate feasible plans for small registry; hard eligibility before ranking; signed terms, seller consent, future slot and opportunity cost; compare configured alternative 60 vs exchange cash cost 30 and economic cost 38 (30 + 8 opportunity cost), i.e. cash saving 30 and economic saving 22; no manufactured price. Blockchain: integer amounts, fixed mint, PDA, explicit verifier, monotonic receipts, expiry/dispute, idempotent settlement, verify token balances; if no real validator use transparent simulated ledger and report blocker. Frontend: reference/market-terminal.html visual direction, one primary action, market depth and ownership timeline, escrow waterfall, evidence drawer, SSE reconnect, no fictitious metrics. Assurance: independent tests against agreed contract, not mocks alone; failed cases and residual risks; review before release, P0/P1 block.

## Minimum fallback timebox (135 minutes)
This is the minimum viable fallback schedule, not the development ceiling; pre-event work proceeds incrementally through the gates above toward the complete platform. 0–15 foundation/contracts; 15–65 parallel module work; 65–90 integrate happy path; 90–110 fault tests; 110–125 real second node/Devnet only if ready; 125–135 freeze and rehearse. If concurrency limited, prioritise Principal, Compute and Blockchain vertical slice, Market matching and Frontend minimum view; Assurance reviews continuously as resources allow. No speculative features during final 25 minutes. Stop and report blockers, not fabricated success.

Every handoff: branch/commit, changed files, commands actually run, test outcomes, remaining failures, required next action. Human approves every merge. No force push or unrelated repo changes.
