# LifeBoat AI
Autonomous compute liquidity, workload continuity and programmable settlement.

**Status:** engineering blueprint and reference prototypes, not an implemented production system. Challenge 3 — On-chain Compute Markets (confirm current event rules before implementation). The demo customer names and economic inputs are fictional. No live provider or production funds are connected.

## Start here
- `AGENTS.md` — shared engineering operating contract and detailed design.
- `SPECIFICATION.md` — customer problem, scope and economic contract.
- `ARCHITECTURE.md` — component ownership, state transitions and trust boundaries.
- `CONTRACTS.md` — proposed frozen interfaces, event schema and monetary invariants.
- `TASKS.md` — six role briefs, dependencies and schedule.
- `TESTING.md` — independent acceptance and release gates.
- `DEMO.md` — five-minute presentation and fallback.
- `reference/` — previous CPU worker, local results, integer accounting model and labelled UI replay. These are not a production implementation.

## Reference checks
Python 3 with NumPy: `python reference/reference_worker.py` (writes new `reference/results.json`, CPU-only, legacy simulated accounting). `python reference/meter_model.py` (stdlib only, integer settlement model). Open `reference/market-terminal.html` in a browser to inspect the replay. The new production-path implementation must integrate computation, verification, authorisation and actual test-network/local-validator settlement separately.

## Rules
No implementation before organiser permission. No secrets in Git. No mainnet, paid infrastructure or automatic merges. Human owns all budget, signing and release decisions. Read AGENTS.md before starting any session.
