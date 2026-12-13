# G1 Market integration

The module proposes procurement and accounts for verified outcomes. It does not run the saga, execute trades,
transfer funds, attest hardware, infer provider fault, or claim that configured/synthetic data are live.

1. Construct `inventory.Market` with a durable local SQLite file, authenticated party signing keys, an
   authoritative dedicated-slot-to-provider catalog, and the local program, mint, verifier and controller IDs. The caller
   owns authentication and tenant filtering; never expose the unfiltered inventory or the methods directly.
2. A provider signs `policy.quote_bytes(Quote)`; place its base64 signature in the shared `Offer.signature`.
   Publish only quotes for provisioned slots; no external quote adapter is wired. Feed `Market.inventory(now)`
   to `routing.candidates` and `best_route`. The exact search ranks total incremental economic cost, then cash,
   earliest start and stable offer IDs. Expected accepted units are conservatively the authorised cap for a
   hold. The buyer's spending cap constrains cash only; a feasible direct alternative, when present, bounds
   the flex route's economic score. Prepaid capacity has a zero incremental rate, not zero opportunity cost.
3. Draft shared `Terms` with the selected slot IDs and epochs and `policy.workload_hash` for each workload.
   Derive the shared `terms_hash` and collect buyer, seller and provider shared `Consent` signatures; additionally
   collect the buyer and seller market-only `Policy` signatures over their limits and that same hash. Use
   `reserve_flex` with both expected quote IDs and a trusted clock. A successful hold transaction changes neither
   ownership nor epochs. Reconcile and fence through the saga; only then call `release_reconciled` to atomically
   close the hold, invalidate the consumed quotes and require newer provider epochs. A timed-out hold is not
   safe to recycle without reconciliation.
4. After verified interruption, delivery and optional resumption, use `finance.project_settlement` to project
   the separated escrow and collateral waterfalls. Pass funding only when the chain adapter verifies the full
   bond for the signed 444-byte terms (including `controller_id`). Build `handover_evidence` and `resume_evidence`
   with `finance.verified_step_evidence` so commands are bound to `Terms.controller_id` and acknowledgements to the
   provider key, and pass chain time (`now`, Unix seconds). The market attributes each step using the signed
   `min_response_secs` and dispute window. A missing acknowledgement alone does not establish default. A step with
   no evidence yet, or whose evidence window is still open, is pending: while any step is pending the grid sets
   `bond_pending`, holds the full bond and projects no claim and no return. Once both steps are closed, a step
   whose window closed without establishing fault keeps the bond held (DISPUTED); claims + returned + held equals
   the funded bond. Proven default opens one capped claim per step `(terms_hash, slot_id, lease_epoch, kind)`
   (duplicates refused via `open_claim`, with reachability proven only by provider-signed `provider_messages`). A handover
   default can reimburse the buyer, including a replacement rate from the verified replacement actually used; a
   resumption default can also compensate the seller. Late compensation uses verified resumption time and signed
   `late_rate_base_units`. The demo terms are 25/20/5/1 tokens at six decimals with no premium. No transfer is
   submitted by this program.

## Evidence and scope

- `make test`, `make check`, `make lint`: repo contracts plus market tests for deterministic ranking,
  stale and forged offers, denied consent and mandates, durable competing holds, replay and separate conservation
  with and without collateral. Local run: 174 Python, 101 TypeScript and 3 Rust tests passed; schema check and
  lint exited zero. `.venv/bin/python -m tests.market_benchmark`: seeded comparison of lowest-cash
  greedy to exact economic rank on the **same synthetic feasible set**; counts, median and p95 are local search
  timings, not end-to-end latency, demand or production savings. At 8/32/128 quotes (20 trials per size),
  exact ranking lowered economic cost in 10/12/17 trials versus greedy, with exact search median/p95
  0.105/0.122 ms, 0.387/0.674 ms and 4.131/7.394 ms respectively in this run.
- Complexity: at most `O(n + c*f)` candidate checks and memory for the enumerated admissible plans
  (`c` current flex quotes, `f` future quotes); the exact result is only optimal for a single request among the
  offered plans. No live auction, multilateral allocation, hardware topology/VRAM matching or correlated-risk model.
  G1 permits CPU/GPU class and quantity matches, same-provider bilateral pairs with a zero-incremental-rate
  future entitlement, whole dedicated slots (one catalog ID per physically exclusive resource), and one local
  control database. Existing, spot and reserve are ranked as alternatives; only bilateral flex has a shared
  agreement/hold shape. There is no global multi-run budget; every agreement has its own signed cap.
- Integration proposals, not shared contract changes: standardise the quote and policy codecs (or assign
  shared wire layouts to express their additional signed fields) and agree on workload commitment semantics.
  The projections do not enforce or submit claims. No funded-validator evidence, worker, SSE, on-chain default
  adjudication, lease transition, or calibrated end-to-end deadline evidence in this lane.

## NOT LIVE — deterministic bilateral negotiation

Use `negotiation.negotiate` with the market, a trusted UTC clock and up to 32 independently pre-signed price
tiers for one pair of live offer IDs. The frozen shared consent format binds the concrete price, so the fallback
selects among discrete signed alternatives rather than inventing prices or signing in a party's name. Every tier
must have identical non-price terms, and the same deterministic predicate guards negotiation and reservation.
The buyer fallback opens at the lowest feasible tier and accepts only counters at or below the signed tier nearest
the midpoint (ties favor the lower price). To override that ceiling, configure the buyer fallback with
`DeterministicFallback(reservation_price_base_units=...)`; it will not open above that price either.
The seller fallback counters at the same midpoint tier. No feasible tier means no deal.

The `Negotiator` interface receives only a read-only list of proposal IDs, prices and offer IDs; any reply must
exactly match a signed tier revalidated using the current clock. An accepted result is **NOT LIVE** and binds the
exact validated package and quote IDs durably to the agreement, without holding either slot. Pass the result's
`signed_tier` to `Market.reserve_flex` with a trusted `clock` callable to revalidate and commit the hold
atomically. Reservation samples that clock after acquiring the write lock. The
binding survives restarts and refuses other packages until its signed funding deadline, the earliest
cutoff for reserving the tier. At that deadline, an unreserved agreement ID can be renegotiated or reserved
with a fresh, valid package. A committed reservation keeps its binding even after reconciliation releases
the holds. `Market.prune_expired_negotiations(now)` removes only expired, unreserved bindings.
Legacy rows that contain only a package hash have no recoverable deadline: they stay binding unless the
exact package is renegotiated before its deadline to record the cutoff. If it has already expired, use a
new agreement ID.
Public `Market.validate_flex` is read-only. Binding runs only after negotiation accepts a tier and checks the
trusted clock after acquiring the write lock.
Distinct eligible packages with the same terms hash are ordered by their serialized package, not input order.
Expected policy denials are reported in `rejections`; clock, agent and unexpected validator errors propagate.
The prototype has no agent-owned keys and never lets an LLM sign, reserve capacity, or invent prices.

## Config-only Featherless negotiation and saga wiring

- **Configuration (`market/featherless.py`)**: `FeatherlessConfig.from_env()` reads `FEATHERLESS_API_KEY` from the
  process environment only (never hardcoded, logged, or included in `repr` or event payloads). Optional overrides:
  `FEATHERLESS_BASE_URL` (default `https://api.featherless.ai/v1`; `https://` or localhost `http://` only),
  `FEATHERLESS_MODEL` (default `google/gemma-4-E4B-it`), and `FEATHERLESS_TIMEOUT_SECS` (default `10.0`).
- **Deterministic policy gating & NOT LIVE fallback**: `FeatherlessNegotiator` sends only the read-only `Round` of
  pre-validated `SignedTier` hashes/prices and treats every model reply as untrusted data. Any unapproved hash,
  malformed JSON, reservation-price breach, or network/timeout error falls back to `DeterministicFallback` and sets
  `NegotiationResult.mode` to an explicit `NOT LIVE / deterministic fallback (...)` label. `negotiate(...)` then
  re-validates the winning tier through `Market.validate_flex` before binding.
- **Saga wiring (`market/saga.py`, `orchestrator._quote`)**: `quote_and_negotiate(...)` runs bounded negotiation,
  verifies the winning flex pair against live `Market.inventory(now)` via `routing.candidates`/`best_route`, and
  returns `MarketQuoteResult` containing a `models.Evidence(type="offer.quoted", terms=..., detail=...)` plus the
  signed consents. Pass `quote_result.evidence` to `POST /runs/{run_id}/evidence` (or call `submit_quoted_offer`)
  to advance the saga from `OBSERVE` to `QUOTED`; `orchestrator._quote` validates and records the allowlisted
  `market` summary (including `negotiation_mode` and `negotiation_live`) in the `offer.quoted` event payload without
  changing any frozen schema or breaking existing saga callers.

## SIMULATED — bounded reservation exchanges

`exchanges.clear_exchanges` selects non-overlapping two- or three-way cycles and optional chains with at most
three participants and a free donor slot. Each participant holds one slot; a compatibility edge means the
receiver can accept its source's slot and has nonnegative incremental welfare relative to keeping its own.
With a donor chain the first participant's old slot is released. Clearing maximizes total welfare, then
the number of matched participants, and breaks ties by sorted IDs. An exact bitmask search is exponential in
the number of participant/donor slots (hard cap 18); it is not a production solver.

The [seeded benchmark and reproduction command](../../../../docs/evidence/exchange-benchmark.md) compare
exact bilateral, greedy length-2/3 cycles and exact length-2/3 cycles on identical inputs. There are 24
inventories per model/size/flexibility group, 648 total (inventory seed 5713; paired bootstrap seed 8721).
The benchmark excludes donor chains to isolate the effect of three-way cycles. A match is one reassigned
reservation; welfare is in arbitrary synthetic units. Full per-group means, 95% confidence intervals,
win/tie/loss counts and p50/p95 are in the [measured tables](../../../../docs/evidence/exchange-benchmark-results.md).

| Compatibility model (216 inventories each) | Exact cycles vs. exact bilateral: objective W/T/L | Volume W/T/L | Net extra matches | Objective W/T/L vs. greedy cycles |
|---|---:|---:|---:|---:|
| Independent directed edges | 169/47/0 | 97/115/4 | +250 | 128/88/0 |
| Fully mutual compatibility | 108/108/0 | 6/194/16 | −10 | 156/60/0 |
| Mixed resource class, region and start deadline | 83/133/0 | 70/137/9 | +99 | 28/188/0 |

Greedy cycles is a weak comparator: taking the best cycle available at each step can block a better
combination. Beating it says little about performance against stronger cycle matchers.

The one-way model makes bilateral compatibility rare: at the tight setting, only 1.6% of possible
directed edges were present with a reverse edge, versus 11.6% in the mutual control. In the mutual case,
higher-welfare three-way cycles can displace two bilateral swaps, contributing to the net loss of 10 matches.
Whether to trade a match for more welfare is a product decision, not a conclusion of the benchmark.
In the loose 16-slot mutual group, both exact matchers reassigned all 16 reservations in every inventory.
Exact cycles gained 91.50 synthetic welfare units per inventory (paired 95% CI [80.29, 103.29]),
but p95 rose from 8.137 ms to 97.195 ms.

The loose 16-slot mixed group gained 1.29 matches per inventory versus exact bilateral (paired 95% CI
[0.92, 1.67]); p95 rose from 0.255 ms to 1.693 ms (greedy cycles: 0.678 ms). In the tight 16-slot mixed group,
greedy and exact cycles tied on the objective in all 24 inventories. Treat the mixed model's +99 as near the
optimistic end of plausible outcomes: it depends on the assumed compatibility density, regional portability
and start-time flexibility. These mixes are not calibrated to actual providers, prices or customer demand.
The matcher still cannot safely execute a
cross-provider exchange: production use needs per-leg verification, atomic hold acquisition and a
reconciliation protocol for partially executed trades.
