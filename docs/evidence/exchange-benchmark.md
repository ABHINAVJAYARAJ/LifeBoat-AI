# SIMULATED: reservation exchange benchmark (ASR-15-2)

The original independent directed-edge model makes a bilateral exchange require two
independent draws, so reciprocal pairs can be rare even when three-way cycles are
available. This rerun adds a fully reciprocal control and a mixed model with correlated
feasibility and heterogeneous preferences. None of the generators is calibrated to market data.

## Reproduce

From the repository root with development dependencies installed:

```sh
.venv/bin/python -m tests.exchange_benchmark \
  --raw-csv docs/evidence/exchange-benchmark.csv \
  > docs/evidence/exchange-benchmark-results.md
```

- [Measured tables](exchange-benchmark-results.md) · [Raw per-inventory CSV](exchange-benchmark.csv).
  Timings were measured on an x86-64 Linux VM reporting Intel Xeon, using Python 3.10.12.
  The CSV stores elapsed nanoseconds, realized directed edge counts, and the number
  of directed edges with a reverse edge (a mutual pair contributes two).
- Each of the three models has 24 independently seeded inventories per combination of
  8, 12 or 16 slots and tight, medium or loose settings (648 inventories total). Seed 5713
  generates the 32-bit inventory seeds stored in the CSV. Seed 8721 fixes 2,000 percentile
  bootstrap resamples within each group; intervals on differences resample paired
  inventory-level differences. These are individual 95% intervals, not simultaneous tests
  or predictions about real markets; small or degenerate samples may give coarse intervals.
- Every matcher saw the **same** slots and weights per inventory. Exact bilateral maximizes
  disjoint pair welfare; greedy selects the highest-welfare remaining disjoint cycle
  of length two or three, breaking equal-welfare candidate ties by greater matched count
  then stable IDs; exact cycles optimize over all such cycles. Both exact methods
  maximize welfare first, matched reservations second. Stable ID tie-breaks are not counted
  as wins. Greedy is a weak comparator: locally attractive cycles can block a better
  combination, so outperforming it says little about stronger cycle matchers.
  No free slots or chains were included; adding them would confound the
  comparison against bilateral swaps.
- p50 is the median and p95 is the nearest-rank percentile within each group.
  Wall time includes graph validation, exchange enumeration and selection, not inventory
  generation, stats, signatures, storage, network calls or settlement. Matcher order rotates
  across inventories; these are single VM observations, not latency guarantees.

## Generators

- **One-way:** Independently admit each ordered distinct slot pair with probability
  0.12, 0.40 or 0.75; draw its surplus uniformly as an integer from 1–100.
- **Mutual:** Admit each unordered pair with those same probabilities. Admit both
  directions when the pair is drawn and draw their surpluses independently from 1–100.
  This matches expected *directed* density, not expected reciprocal-pair density.
- **Mixed:** Each slot independently has an accelerator with probability 0.40, one of
  three equally likely regions, and a uniform start bucket 0–3; durations are treated as equal.
  Each incumbent on an accelerated slot requires an accelerator with probability 0.65;
  other workloads can use either class. The latest acceptable start bucket is the incumbent's
  start plus a tolerance of 0, 1 or 3 buckets. Region portability is sampled per tenant with
  probability 0.10, 0.45 or 0.80, respectively; tenants without portability stay in their
  incumbent region. Each tenant has a uniformly sampled preferred start bucket and an
  independent integer fit of 0–40 for each slot. Utility is fit + 12 for acceleration,
  minus 8 per bucket away from preferred start and minus 12 for leaving the incumbent region.
  An alternative must pass the class, region and latest-start predicates and have utility at
  least as high as the incumbent; the edge's weight is their utility difference. This model
  intentionally permits both mutual and directional compatibility. Its realized density
  and weight scale are not controlled to match the random models; compare matchers within
  inventories, not welfare levels across models.

## Realized graph density

Means across 72 inventories per model/regime (24 at each slot count). Denominator per inventory:
all possible directed edges between distinct slots. A reciprocal edge must have its reverse present.

| Model | Tight: directed / reciprocal | Medium: directed / reciprocal | Loose: directed / reciprocal |
|---|---:|---:|---:|
| One-way | 12.40% / 1.63% | 39.24% / 15.30% | 74.89% / 56.00% |
| Mutual | 11.59% / 11.59% | 39.71% / 39.71% | 75.99% / 75.99% |
| Mixed | 10.78% / 1.33% | 18.39% / 3.44% | 27.62% / 5.80% |

Treat the mixed model's +99 net matches versus exact bilateral as near the optimistic end
of plausible outcomes, not a forecast or an upper bound: the result depends on the assumed
density and how readily workloads can change region or start time.

The fully mutual model lost 10 net matches under the welfare-first objective. Whether
that trade-off is acceptable, or whether matching more reservations should take priority,
is a product decision the benchmark does not settle.
