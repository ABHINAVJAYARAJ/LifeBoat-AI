# LifeBoat AI
Autonomous compute liquidity, workload continuity and programmable settlement.

**Status:** engineering blueprint and reference prototypes, not an implemented production system. Challenge 3 — On-chain Compute Markets. Pre-event development is permitted; the hackathon MVP schedule is the minimum viable fallback, not the development ceiling. The demo customer names and economic inputs are fictional. No live provider or production funds are connected.

## Start here
- `AGENTS.md` — shared engineering operating contract and detailed design.
- `SPECIFICATION.md` — customer problem, scope and economic contract.
- `ARCHITECTURE.md` — component ownership, state transitions and trust boundaries.
- `CONTRACTS.md` — proposed frozen interfaces, event schema and monetary invariants.
- `TASKS.md` — six role briefs, dependencies and fallback schedule.
- `TESTING.md` — independent acceptance and release gates.
- `DEMO.md` — five-minute presentation and fallback.
- `reference/` — previous CPU worker, local results, integer accounting model and labelled UI replay. These are not a production implementation.

## Reference checks
Python 3 with NumPy: `python reference/reference_worker.py` (writes new `reference/results.json`, CPU-only, legacy simulated accounting; the committed earlier runs are `reference/reference_results.json`). `python reference/meter_model.py` (stdlib only, integer settlement model). Open `reference/market-terminal.html` in a browser to inspect the replay. The new production-path implementation must integrate computation, verification, authorisation and actual test-network/local-validator settlement separately.

## Rules
Pre-event development is permitted; specialist implementation starts only after Abhinav approves the assignments. No secrets in Git. No mainnet, paid infrastructure or automatic merges. Human owns all budget, signing and release decisions. Read AGENTS.md before starting any session.
