# G1 Market integration

The module proposes procurement and accounts for verified outcomes. It does not run the saga, execute trades,
transfer funds, attest hardware, infer provider fault, or claim that configured/synthetic data are live.

1. Construct `inventory.Market` with a durable local SQLite file, authenticated party signing keys, an
   authoritative dedicated-slot-to-provider catalog, and the local program, mint and verifier IDs. The caller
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
   bond for the signed terms. Pass separately verified `handover_evidence` and `resume_evidence` with chain
   time (`now`, Unix seconds). The caller authenticates and binds evidence to the agreement and step;
   the market attributes each step using the signed `min_response_secs` and dispute window. A missing
   acknowledgement alone does not establish default. A step with no evidence yet, or whose evidence window is
   still open, is pending: the grid shows the unclaimed bond as `provider_bond_pending`, never held, so the happy
   path never shows a hold. Only a step whose window closed without establishing fault moves it to
   `provider_bond_held`; claims + returned + held + pending equals the funded bond. A handover default can reimburse the buyer, including
   a replacement rate from the verified replacement actually used; a resumption default can also compensate
   the seller. Late compensation uses verified resumption time and signed `late_rate_base_units`. The demo
   terms are 25/20/5/1 tokens at six decimals with no premium. No transfer is submitted by this program.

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
  offered plans. No auction, multilateral allocation, hardware topology/VRAM matching or correlated-risk model.
  G1 permits CPU/GPU class and quantity matches, same-provider bilateral pairs with a zero-incremental-rate
  future entitlement, whole dedicated slots (one catalog ID per physically exclusive resource), and one local
  control database. Existing, spot and reserve are ranked as alternatives; only bilateral flex has a shared
  agreement/hold shape. There is no global multi-run budget; every agreement has its own signed cap.
- Integration proposals, not shared contract changes: standardise the quote and policy codecs (or assign
  shared wire layouts to express their additional signed fields) and agree on workload commitment semantics.
  The projections do not enforce or submit claims. No funded-validator evidence, worker, SSE, on-chain default
  adjudication, lease transition, or calibrated end-to-end deadline evidence in this lane.
