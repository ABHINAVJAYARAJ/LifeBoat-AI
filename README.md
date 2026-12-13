# LifeBoat AI
Autonomous compute liquidity, workload continuity and programmable settlement.

**Status:** foundation gate (shared contracts, golden vectors and a control-plane skeleton) plus reference prototypes. Not an implemented production system: there is no market, worker, verifier or terminal yet, and the escrow programme (`docs/escrow-programme.md`) runs on a local validator only and is not wired into the control plane. Challenge 3 — On-chain Compute Markets. Pre-event development is permitted; the hackathon MVP schedule is the minimum viable fallback, not the development ceiling. The demo customer names and economic inputs are fictional. No live provider or production funds are connected.

## Start here
- `AGENTS.md` — shared engineering operating contract and detailed design.
- `SPECIFICATION.md` — customer problem, scope and economic contract.
- `ARCHITECTURE.md` — component ownership, state transitions and trust boundaries.
- `CONTRACTS.md` — proposed frozen interfaces, event schema and monetary invariants.
- `TASKS.md` — six role briefs, dependencies and fallback schedule.
- `TESTING.md` — independent acceptance and release gates.
- `DEMO.md` — one-command start (`make demo`), run, recovery, offline contingency mode and the five-minute script.
- `docs/ROADMAP.md` — gates, dependencies and specialist assignments. `docs/settlement-terms.md`, `docs/worker-protocol.md`, `docs/completion-guarantee.md`, `docs/saga-transitions.md`, `docs/adr/`.
- `packages/schema/` — canonical byte layouts, golden vectors, JSON Schemas, OpenAPI and the Python, TypeScript and Rust encoders.
- `apps/control/` — FastAPI control-plane skeleton on SQLite WAL.
- `reference/` — previous CPU worker, local results, integer accounting model and labelled UI replay. These are not a production implementation.

## Development
Needs Python 3.10+, Node 22.18+ and stable Rust.

```
make setup       # virtualenv, Python and Node dependencies
make test        # Python, TypeScript and Rust tests, including the golden vectors
make lint        # ruff, tsc, cargo fmt and clippy
make generate    # rewrite vectors, JSON Schemas, OpenAPI and docs/saga-transitions.md
make check       # fail if generated files are stale
LIFEBOAT_API_TOKEN=<16+ characters> make run   # control plane on 127.0.0.1:8000
```

`GET /health` is public. Worker registration is authorised by a provider-signed grant. Every other endpoint needs `Authorization: Bearer $LIFEBOAT_API_TOKEN`; set `LIFEBOAT_UI_TOKEN` to give the terminal a second token that can only start and read runs. To let a browser follow one run without either static token, the operator issues a read token for that run: `curl -X POST -H "Authorization: Bearer $LIFEBOAT_API_TOKEN" http://127.0.0.1:8000/runs/<run_id>/read-token` returns `{run_id, token, expires_at}`. That token reads `GET /runs/<run_id>` and its event stream only, for 5 minutes by default (`{"ttl_secs": 60..300}`), and an open stream ends when it expires; reconnect with a new token and `Last-Event-ID`. This is a development step: nothing issues read tokens to end users yet, and `LIFEBOAT_UI_TOKEN` still reads every run until the terminal stops using it. The skeleton creates runs, serves snapshots and replays events over SSE, and registers workers and verifies their heartbeats. It runs no market, worker or chain; endpoints that are not built answer 501. Evidence: `docs/evidence/`.

## Reference checks
Python 3 with NumPy: `python reference/reference_worker.py` (writes new `reference/results.json`, CPU-only, legacy simulated accounting; the committed earlier runs are `reference/reference_results.json`). `python reference/meter_model.py` (stdlib only, integer settlement model). Open `reference/market-terminal.html` in a browser to inspect the replay. The new production-path implementation must integrate computation, verification, authorisation and actual test-network/local-validator settlement separately.

## Rules
Pre-event development is permitted; specialist implementation starts only after Abhinav approves the assignments. No secrets in Git. No mainnet, paid infrastructure or automatic merges. Human owns all budget, signing and release decisions. Read AGENTS.md before starting any session.
