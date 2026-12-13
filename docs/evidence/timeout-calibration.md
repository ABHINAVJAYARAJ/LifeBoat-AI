# Timeout calibration from measured Compute timings

Single host, CPU only (4 vCPU Intel Xeon VM, no GPU), measured 2026-12-13 with
`python -m lifeboat_worker.bench --reps 30 --out docs/evidence/timeout-calibration.json`.
n = 30 per metric; p95 is the nearest-rank 29th of 30 values, so it is a rough
estimate. Process times include Python start-up and imports. Nothing here measures
the network, the controller, provider revocation or chain confirmation.

## Measured

| Metric (per operation) | median | p95 | max |
|---|---|---|---|
| Checkpoint at step 40: atomic write with fsync (120,245 B) | 4.7 ms | 7.2 ms | 8.6 ms |
| Checkpoint read, SHA-256 verify and state load | 0.74 ms | 0.84 ms | 0.87 ms |
| One training chunk (10 steps; fencing is checked between chunks) | 3.4 ms | 9.8 ms | 15.8 ms |
| Python start-up and worker import | 95 ms | 107 ms | 184 ms |
| New process: start, train 0 → 40, checkpoint, exit | 142 ms | 186 ms | 311 ms |
| New process: restore at 40 and run one chunk (cold restore to running) | 123 ms | 135 ms | 234 ms |
| New process: resume 40 → 100 | 158 ms | 202 ms | 324 ms |
| Verify 1,000 rows, **full** recompute: arithmetic only | 2.0 ms | 2.5 ms | 2.6 ms |
| Verify 1,000 rows, **Freivalds** (2 rounds): arithmetic only | 0.60 ms | 0.94 ms | 1.07 ms |
| All checks for 1,000 rows (commitments, ranges, arithmetic), full | 25 ms | 26 ms | 38 ms |
| All checks for 1,000 rows, Freivalds | 24 ms | 44 ms | 53 ms |
| `submit_batch` 1,000 rows: checks, sign 1,000 receipts, SQLite FULL sync, full | 89 ms | 92 ms | 95 ms |
| `submit_batch` 1,000 rows, Freivalds | 89 ms | 165 ms | 194 ms |
| `ReceiptValidator` over 1,000 receipts | 113 ms | 231 ms | 248 ms |

Verification throughput, end to end: about 11,200 rows/s with either policy (median).

**Full vs Freivalds.** Freivalds' arithmetic is about 3.3× faster at this size
(1,000 × 64 exposure, 64 × 64 shocks), but arithmetic is only about 2% of the
verifier's time. SHA-256 commitments, Ed25519 signing and the durable SQLite commit
take the rest, so end-to-end throughput is the same. Full recomputation also
proves exact equality, not just a false-accept bound of about 2.2 × 10^-19 per row, so it stays the default.
Freivalds only starts to pay off when the inner dimension grows enough for the
matrix product to dominate. That was not measured here.

## Proposed timeouts

The compute part of each step is now measured. Every current timeout is at
least about 100× the measured compute p95, so in every case the bound is set by
the parts nobody has measured yet: network, controller, provider and chain.

| Parameter | Approved initial | Compute p95 it must cover | Proposal |
|---|---|---|---|
| `min_response_secs` (command → signed ack) | 30 s | Finish chunk + checkpoint + sign: about 17 ms in process; about 0.2 s with a cold process restart | **Keep 30 s.** Delivery through the heartbeat path (2 s interval, stale after 6 s) dominates. 30 s covers 5 stale periods, so a slow but live worker is not faulted. Lower it only after controller → worker RTT is measured. |
| Handover (after funding) | 120 s | Stop + checkpoint + buyer process start: under 0.5 s | **Keep 120 s** until provider revocation, isolation and chain confirmation are measured. |
| Seller maximum interruption (`resume_deadline` − handover) | 600 s → `resume_deadline` = funding + 660 s | Buyer 1,000 rows: compute 53 ms, verify and sign 92 ms, validate 231 ms; seller cold restore 135 ms | **Lower to 300 s** for the demo workload: still more than 100× the measured compute. For other workloads use `handover + buyer runtime upper bound + restore p95 + margin`, all as terms fields. |
| Worker lease TTL / heartbeat / stale | 10 s / 2 s / 6 s | A fence check happens at most one chunk apart: chunk p95 9.8 ms | **Keep.** A stale worker stops within one chunk (p95 under 10 ms here) after the fence turns. |
| Quote 30 s, consent 60 s, funding 60 s, expiry 900 s, dispute window 300 s | — | No compute component | **No change from Compute.** These depend on the market, people and the chain. |

These numbers change only fields of the terms (`resume_deadline` in the demo
vectors), not code. Applying the 300 s value is a contracts change for the Principal.

## Limitations

- One 4-vCPU VM, shared with other processes; the timings vary. Running on a second host or a GPU will change every number.
- The toy workloads (100-step MLP, 1,000-row integer risk matrix) were chosen for exact verification. Their absolute times are small; the method carries over, the numbers do not.
- No network, controller, provider or chain latency was measured, and those dominate every deadline above.
