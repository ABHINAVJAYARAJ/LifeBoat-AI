# LifeBoat AI | Autonomous Compute Liquidity & Continuity

**LifeBoat turns scheduling flexibility into a financial asset, enabling businesses to access scarce compute, monetise existing reservations and preserve workload continuity.**

[Interactive demo](https://life-boat-ai.vercel.app) | [Technical architecture](ARCHITECTURE.md) | [Local demo runbook](DEMO.md)

Built for Algo Soup, Challenge 3: On-chain Compute Markets.

## Problem

Compute is expensive, scarce and inefficiently allocated. A 2026 study of a university GPU cluster found that **50% of jobs averaged less than 5% GPU streaming multiprocessor utilisation**, whilst 80% exhibited significant mismatches between requested and actual execution times (Sheinberg et al., 2026).

Meanwhile, businesses with urgent workloads face delays, expensive alternative providers and financial losses when infrastructure fails.

The problem is not just insufficient compute, but how existing compute is allocated.

## Why does it matter?

- Unlocks additional compute availability without purchasing more hardware.
- Creates new revenue opportunities for existing compute users.
- Reduces procurement costs and workload disruption.
- Gives blockchain a genuine economic purpose beyond cryptocurrency payments.

## Our Solution

- **Financial Grid:** Intelligence on compute availability, pricing, reservation ownership and infrastructure health.
- **On-chain Broker:** Autonomous AI agents that negotiate and procure compute within financial and operational constraints.
- **Flex & Swap:** Compensates existing compute users for voluntarily releasing or exchanging reservations whilst preserving their workload progress.
- **Completion Guarantee:** Workload recovery and provider-funded collateral accounting, designed to cover eligible replacement costs through future automated claims.
- **Programmable Settlement:** Solana-based escrow that pays providers for independently verified computational delivery.

## What we achieved

- Live buyer and seller negotiation using Featherless AI.
- Actual workload checkpointing and bitwise-identical model restoration.
- Independent computational verification, corrupted-result rejection and tested failover.
- Deployed programmable escrow on Solana Devnet.
- Controller-driven execution of 100 computational units with live AI negotiation and blockchain settlement in **69 seconds**.
- **50% illustrative cash savings** in our configured 1,000-unit procurement scenario.

**Blockchain evidence:**

[Deployed Solana programme](https://explorer.solana.com/address/DLJakY5aPt25HH2PZorWzYVLACr7cx1VFYFfSQaQte5H?cluster=devnet) | [Finalised settlement transaction](https://explorer.solana.com/tx/2EdhpWL3bpJF1naTadFK1LKMSmUBe6DRm1K5LVPs7DE61rmyAsYJPDrop63cewZdzkq5fJpiL7jQqBScxAqZfFwk?cluster=devnet)

See [DEMO.md](DEMO.md#5-devnet-and-featherless) for the observed Devnet runs, configured settlement amounts and execution caveats. The 69-second run used 100 units; the 50% cash saving is a separate illustrative 1,000-unit scenario, not a measured market saving.

## Who is our customer?

AI companies, financial institutions, research organisations, GPU cloud providers and enterprises with expensive or time-critical computational workloads.

## USP

Traditional compute marketplaces sell available capacity. **LifeBoat makes already-occupied capacity tradeable**, allowing users to monetise their scheduling flexibility whilst protecting workload continuity through programmable financial contracts.

## Business Model

- Transaction fees on successfully delivered compute.
- Enterprise subscriptions for autonomous procurement and orchestration.
- API licensing and infrastructure integrations for compute providers.

## How we built it

Six specialised Devin engineering agents worked across architecture, compute, market economics, blockchain, frontend and independent assurance.

**Technology:** Devin AI, Featherless AI, Solana, Rust, Anchor, Python, PyTorch, NumPy, FastAPI, React, TypeScript and Vercel.

## Challenges & Lessons

Our biggest challenge was coordinating workload ownership, computational verification and blockchain settlement without compromising security or financial correctness.

We learned that AI agents can negotiate economic agreements, but deterministic policies and cryptographic verification must enforce them.

## What's next?

Distributed GPU execution, automated on-chain collateral claims, enterprise marketplace integrations and commercial validation.

Our current prototype uses real CPU computation on a single host and Solana Devnet test tokens. The public website provides an interactive illustrative demonstration alongside genuine blockchain evidence.

The controller drives the demo and acts for buyer, seller and provider; these are not independent compute hosts or counterparties. No mainnet or production funds are involved.

## Run locally

See [DEMO.md](DEMO.md) for complete prerequisites, Windows setup, Devnet wallet funding, live Featherless negotiation, recovery and offline contingency instructions.

With Python 3.10+, Node 22.18+ and the required local dependencies:

```sh
LIFEBOAT_DEMO_OPERATOR=1 make demo
```

Open http://127.0.0.1:5173 and select **Start demonstration**. Check the startup banner for the actual settlement mode. Offline mode uses simulated settlement; a live Devnet run requires the chain configuration and funded test wallet described in the runbook.

### Development

Requires Python 3.10+, Node 22.18+ and stable Rust.

```sh
make setup       # virtualenv, Python and Node dependencies
make test        # Python, TypeScript and Rust tests, including golden vectors
make lint        # ruff, tsc, cargo fmt and clippy
make generate    # regenerate vectors, schemas, OpenAPI and saga transitions
make check       # fail if generated files are stale
```

For control-plane development, set `LIFEBOAT_API_TOKEN` securely in your environment (at least 16 characters), then run `make run`. The API listens on http://127.0.0.1:8000. See [CONTRACTS.md](CONTRACTS.md) and [DEMO.md](DEMO.md) for authentication and run-scoped read tokens.

### Engineering documentation

| Document | Purpose |
| --- | --- |
| [AGENTS.md](AGENTS.md) | Shared engineering operating contract and detailed design |
| [SPECIFICATION.md](SPECIFICATION.md) | Customer problem, scope and economic contract |
| [ARCHITECTURE.md](ARCHITECTURE.md) | Component ownership, state transitions and trust boundaries |
| [CONTRACTS.md](CONTRACTS.md) | Interfaces, event schemas and monetary invariants |
| [TASKS.md](TASKS.md) | Six engineering roles, dependencies and fallback schedule |
| [TESTING.md](TESTING.md) | Independent acceptance and release gates |
| [DEMO.md](DEMO.md) | Local execution, Devnet evidence and demo script |
| [Roadmap](docs/ROADMAP.md) | Gates, dependencies and specialist assignments |

Additional technical material: [settlement terms](docs/settlement-terms.md), [worker protocol](docs/worker-protocol.md), [completion guarantee](docs/completion-guarantee.md), [saga transitions](docs/saga-transitions.md), [architecture decisions](docs/adr/), [evidence](docs/evidence/), [shared schemas](packages/schema/), [control plane](apps/control/) and [reference prototypes](reference/).

Never commit secrets. No mainnet, paid infrastructure or automatic merges. Human operators retain control of budgets, signing and release decisions. Read [AGENTS.md](AGENTS.md) before starting an engineering session.

## References

Sheinberg, A., Gupta, S. and Li, K. (2026) *Plenty of Room in the Middle: Revealing Opportunities on a GPU Cluster via Fine-Grained Monitoring*. arXiv preprint, arXiv:2610.36329. Available at: [https://arxiv.org/abs/2610.36329](https://arxiv.org/abs/2610.36329) (Accessed: 13 December 2026).

---

**LifeBoat AI | We don't create more hardware. We create more ways to access the hardware we already have.**
