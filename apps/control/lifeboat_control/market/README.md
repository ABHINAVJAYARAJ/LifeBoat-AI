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
   `min_response_secs` and dispute window: missing evidence or an open dispute window keeps the unsettled balance in
   `provider_bond_pending`, an expired window with undetermined fault moves it to `provider_bond_held` (DISPUTED),
   and proven default opens one capped claim per step `(terms_hash, slot_id, lease_epoch, kind)` (duplicates
   refused via `open_claim`, with reachability proven only by provider-signed `provider_messages`). A handover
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
`signed_tier` to `Market.reserve_flex` with fresh time to revalidate and commit the hold atomically; it refuses
all other packages even after a restart. If that tier becomes unavailable, negotiate a new agreement ID.
Public `Market.validate_flex` is read-only. Binding runs only after negotiation accepts a tier and checks the
trusted clock after acquiring the write lock.
Distinct eligible packages with the same terms hash are ordered by their serialized package, not input order.
Expected policy denials are reported in `rejections`; clock, agent and unexpected validator errors propagate.
The prototype has no external model, credentials, API calls, or agent-owned keys.
An eventual Featherless adapter should run outside the trusted policy process and treat replies as untrusted data.

## SIMULATED — bounded reservation exchanges

`exchanges.clear_exchanges` selects non-overlapping two- or three-way cycles and optional chains with at most
three participants and a free donor slot. Each participant holds one slot; a compatibility edge means the
receiver can accept its source's slot and has nonnegative incremental welfare relative to keeping its own.
With a donor chain the first participant's old slot is released. Clearing maximizes total welfare, then
the number of matched participants, and breaks ties by sorted IDs. An exact bitmask search is exponential in
the number of participant/donor slots (hard cap 18); it is not a production solver.

Run `.venv/bin/python -m tests.exchange_benchmark` for identical seeded directed graphs across greedy bilateral,
exact bilateral and exact length-2/3 cycling. It excludes donor chains to isolate the effect of allowing
three-way cycles. A matched participant is one reassigned reservation; welfare is in arbitrary synthetic units.

Local result, 24 inventories per row (216 total). Triples are greedy bilateral / exact bilateral / exact cycles.
Positive/negative trades sum the per-trial differences in reassigned reservations versus exact bilateral.

| Slots | Edge probability | Matched | Welfare | Extra trades (+/−) | Median/p95 ms |
|---:|---:|:---|:---|:---|:---|
| 8 | .12 | 12 / 12 / 25 | 706 / 706 / 1424 | +13 / 0 | .018/.028 · .020/.046 · .022/.076 |
| 8 | .40 | 114 / 116 / 137 | 6895 / 6996 / 8622 | +23 / −2 | .060/.118 · .069/.137 · .097/.198 |
| 8 | .75 | 162 / 188 / 191 | 10806 / 11785 / 13579 | +4 / −1 | .251/.365 · .298/.380 · .556/.689 |
| 12 | .12 | 48 / 48 / 66 | 2466 / 2466 / 3595 | +18 / 0 | .033/.052 · .040/.072 · .041/.132 |
| 12 | .40 | 196 / 206 / 256 | 11750 / 12023 / 16058 | +50 / 0 | .197/.306 · .260/.395 · .418/1.181 |
| 12 | .75 | 252 / 288 / 287 | 18362 / 20031 / 22515 | 0 / −1 | 1.023/1.325 · 1.459/1.911 · 4.996/6.607 |
| 16 | .12 | 76 / 76 / 133 | 3943 / 3943 / 6995 | +57 / 0 | .071/.111 · .079/.118 · .087/.177 |
| 16 | .40 | 276 / 318 / 372 | 18083 / 19289 / 25456 | +55 / −1 | .661/.909 · .895/1.333 · 5.022/12.052 |
| 16 | .75 | 350 / 382 / 384 | 26341 / 28233 / 31723 | +2 / 0 | 3.352/4.588 · 7.382/13.014 · 75.033/94.651 |

Cycles increased volume in 91 trials, left it unchanged in 120 and lowered it in 5 because the objective
prioritizes welfare. The dense 12-slot group matched fewer reservations overall, and in the dense 16-slot group
the p95 search cost rose from 13.014 ms to 94.651 ms for two more matches across all 24 trials.
No evidence of actual customer demand, financial gains, or safe cross-provider execution. No changes to slot
locks, signing, collateral or the saga; a production exchange needs per-leg verification, atomic hold acquisition
and a failure/reconciliation protocol for partially executed trades.
