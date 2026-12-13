# G1 Compute evidence

Single host, CPU only (4 vCPU Intel Xeon VM, no GPU), TEST-ONLY keys from the
golden vectors, local lease files instead of controller-issued leases. Nothing
here ran on a GPU, on a second host or on a chain.

## What `python -m lifeboat_worker.g1` does (real subprocesses)

1. Reference run 0 → 100 in its own process.
2. Seller worker (slot epoch 7) gets a stop command at step 40: commits a checkpoint, signs `checkpoint` and `stop` acks (verified), exits.
3. Lease moves to the buyer worker at epoch 8. Relaunching the seller worker at epoch 7 exits 3 (`fenced`) before any work; its checkpoint is unchanged.
4. Buyer worker computes 1,000 risk rows with row 137 corrupted (labelled fault injection). The verifier recomputes every row: 999 accepted, row 137 rejected `wrong_output`; a fresh worker process recomputes row 137, accepted. Resubmitting 10 accepted jobs → 10 × `duplicate`; 10 jobs at epoch 7 → 10 × `stale_epoch`.
5. An independent `ReceiptValidator` checks all 1,000 receipts (302-byte `receipt` + 64-byte Ed25519) in order: cumulative 1,000.
6. Seller resumes from the step-40 checkpoint on the future slot in a new process, signs a `resume` ack (verified), reaches step 100. Weights are bitwise equal to the reference and the final checkpoint SHA-256 equals the reference's.
7. Settlement preview (integer arithmetic only, `lifeboat_schema.settlement`): provider 12, seller 15, fee 3, refund 20 (× 10^6 base units).

## Measured (5 runs, same VM, 2026-12-13)

| Metric | median | min | max |
|---|---|---|---|
| Whole G1 Compute run, wall | 1.44 s | 1.30 s | 1.64 s |
| Step-40 checkpoint size | 120,245 B | — | — |
| Checkpoint write (atomic, fsync) | 3.4 ms | 2.6 ms | 8.3 ms |
| Checkpoint read + verify on restore | 1.1 ms | 1.1 ms | 1.2 ms |
| Verify 1,000 rows (full recompute, sign 999 receipts, SQLite FULL sync) | 180 ms | 152 ms | 243 ms |
| Buyer worker process, 1,000 rows | 187 ms | 171 ms | 201 ms |
| Seller resume process 40 → 100 | 183 ms | 172 ms | 254 ms |

n = 5 is too small for a p95. Process times include Python start-up and imports.

## Tests

`tests/test_worker_checkpoint.py`, `tests/test_worker_protocol.py`, `tests/test_verification.py`,
`tests/test_receipt_attacks.py` (82 tests), including: Assurance's 25 receipt attacks, failover case and
4,000-step adversarial stream from PR #7 run against the real `ReceiptValidator` (ASR-10); SIGKILL of a training process mid-run then exact resume;
SIGKILL of a risk worker mid-run, failover to a second worker key at epoch 9
re-computing only unaccepted rows, stale-epoch rejection, 1,000 unique accepted;
four concurrent verifier connections accepting each job exactly once; a Hypothesis
property that any single-entry tamper is rejected by both full recomputation and
Freivalds; enrolment-gated registration and heartbeat fencing against the real
control-plane app.

## Limitations

- Single host; the lease is a local file (`FileFence`) or the heartbeat ack (`HeartbeatFence`). Controller-issued leases and signed commands (`command` layout) are the saga's to issue; the worker does not yet consume `command` messages.
- Freivalds mode is implemented and tested but the evidence run uses full recomputation.
- Receipts cover the integer risk workload only; they do not prove arbitrary model quality, location or execution time.
- Telemetry is psutil CPU/RSS; no GPU, no DCGM on this VM.
- Verifier and validator are library code; `/receipts/{id}` in the control plane is not wired (control-plane composition belongs to the Principal).
