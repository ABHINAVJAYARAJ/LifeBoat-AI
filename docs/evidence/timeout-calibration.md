# Timeout calibration from measured Compute timings

Single host, CPU only (4 vCPU Intel Xeon VM, no GPU), measured 2026-12-13 with
`python -m lifeboat_worker.bench --reps 30 --out docs/evidence/timeout-calibration.json`.
n = 30 per metric; p95 is the nearest-rank 29th of 30 values, so it is a rough
estimate. Process times include Python start-up and imports. Nothing here measures
the network, the controller, provider revocation or chain confirmation.

## Measured

| Metric (per operation) | median | p95 | max |
|---|---|---|---|
| Checkpoint at step 40: atomic write with fsync (120,245 B) | 3.8 ms | 6.5 ms | 8.9 ms |
| Checkpoint read, SHA-256 verify and state load | 0.77 ms | 0.97 ms | 1.0 ms |
| One training chunk (10 steps; fencing is checked between chunks) | 3.5 ms | 3.8 ms | 13.8 ms |
| Python start-up and worker import | 102 ms | 188 ms | 203 ms |
| New process: start, train 0 → 40, checkpoint, exit | 160 ms | 290 ms | 516 ms |
| New process: restore at 40 and run one chunk (cold restore to running) | 140 ms | 220 ms | 232 ms |
| New process: resume 40 → 100 | 199 ms | 291 ms | 334 ms |
| Buyer worker: compute 1,000 risk rows and append results (in process) | 48 ms | 68 ms | 71 ms |
| Verify 1,000 rows, **full** recompute: arithmetic only | 2.3 ms | 3.2 ms | 5.0 ms |
| Verify 1,000 rows, **Freivalds** (2 rounds): arithmetic only | 0.78 ms | 0.94 ms | 0.95 ms |
| All checks for 1,000 rows (commitments, ranges, arithmetic), full | 27 ms | 79 ms | 83 ms |
| All checks for 1,000 rows, Freivalds | 26 ms | 49 ms | 53 ms |
| `submit_batch` 1,000 rows: checks, sign 1,000 receipts, SQLite FULL sync, full | 101 ms | 147 ms | 176 ms |
| `submit_batch` 1,000 rows, Freivalds | 95 ms | 180 ms | 185 ms |
| `ReceiptValidator` over 1,000 receipts | 118 ms | 135 ms | 135 ms |

Verification throughput, end to end (median): about 9,900 rows/s full and 10,500 rows/s Freivalds.
The 6% gap is within this VM's run-to-run noise (the p95 order is reversed).

**Full vs Freivalds.** Freivalds' arithmetic is about 3× faster at this size
(1,000 × 64 exposure, 64 × 64 shocks), but arithmetic is only about 2% of the
verifier's time. SHA-256 commitments, Ed25519 signing and the durable SQLite commit
take the rest, so end-to-end throughput is about the same. Full recomputation also
proves exact equality, not just a false-accept bound of about 2.2 × 10^-19 per row, so it stays the default.
Freivalds only starts to pay off when the inner dimension grows enough for the
matrix product to dominate. That was not measured here.

## Proposed timeouts

The compute part of each step is now measured. Every current timeout is at
least about 100× the measured compute p95, so in every case the bound is set by
the parts nobody has measured yet: network, controller, provider and chain.

| Parameter | Approved initial | Compute p95 it must cover | Proposal |
|---|---|---|---|
| `min_response_secs` (command → signed ack) | 30 s | Finish chunk + checkpoint + sign: about 10 ms in process; about 0.3 s with a cold process restart | **Keep 30 s.** Delivery through the heartbeat path (2 s interval, stale after 6 s) dominates. 30 s covers 5 stale periods, so a slow but live worker is not faulted. Lower it only after controller → worker RTT is measured. |
| Handover (after funding) | 120 s | Stop + checkpoint + buyer process start: under 0.5 s | **Keep 120 s** until provider revocation, isolation and chain confirmation are measured. |
| Seller maximum interruption (`resume_deadline` − handover) | 600 s → `resume_deadline` = funding + 660 s | Buyer 1,000 rows: compute 68 ms, verify and sign 147 ms, validate 135 ms; seller cold restore 220 ms | **Lower to 300 s** for the demo workload: still more than 100× the measured compute. For other workloads use `handover + buyer runtime upper bound + restore p95 + margin`, all as terms fields. |
| Worker lease TTL / heartbeat / stale | 10 s / 2 s / 6 s | A fence check happens at most one chunk apart: chunk p95 3.8 ms | **Keep.** A stale worker stops within one chunk after the fence turns; chunk times on this shared VM vary (an Assurance rerun saw a 10.7 ms p95), so treat them as an order of magnitude, not a bound. |
| Quote 30 s, consent 60 s, funding 60 s, expiry 900 s, dispute window 300 s | — | No compute component | **No change from Compute.** These depend on the market, people and the chain. |

These numbers change only fields of the terms (`resume_deadline` in the demo
vectors), not code. Applying the 300 s value is a contracts change for the Principal.

## Limitations

- One 4-vCPU VM, shared with other processes; the timings vary. Running on a second host or a GPU will change every number.
- The toy workloads (100-step MLP, 1,000-row integer risk matrix) were chosen for exact verification. Their absolute times are small; the method carries over, the numbers do not.
- No network, controller, provider or chain latency was measured, and those dominate every deadline above.
