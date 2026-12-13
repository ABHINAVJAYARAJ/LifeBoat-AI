# Receipt acceptance rule

Reference: `lifeboat_schema.receipts.reject_reason` (Python). The verifier ledger, the control plane and the escrow program must apply the same checks; only the Python reference and the control plane do so today.

A receipt raises the payable amount only if all of these hold:

1. It is signed by the `verifier_id` named in the terms, under strict Ed25519 verification (canonical, not small-order key and R; S below the group order).
2. `network_id`, `program_id`, `agreement_id`, `provider_id`, `buyer_id` equal the terms; `terms_hash` is the hash of the terms; `slot_id` is `current_slot_id`.
3. `lease_epoch` equals the **currently active** buyer lease epoch on that slot. `current_slot_epoch` in the terms is the seller's lease; the first buyer lease is that plus one (golden vectors: terms 7, receipt 8). Older epochs are fenced workers and are rejected; an epoch that has not been granted is rejected.
4. `sequence` is exactly the last accepted receipt's plus one.
5. `cumulative_accepted_units` is exactly the last accepted count plus one (one receipt accepts one job) and at most `max_units`. Gaps and batches are rejected, as in Compute's `ReceiptValidator`.
6. `job_id` has not been accepted before for this agreement.
7. `issued_at` is not more than 30 s in the future, `expires_at` is after `issued_at`, in the future and not after the terms' `expires_at`.

## Failover

A replacement lease gets a strictly higher epoch. The accepted count, the sequence and the used job IDs carry over and never reset, so work accepted before the failure is paid once and only unfinished work is metered on the new lease. Receipts signed for the old epoch are rejected from the moment the new lease is granted.

## Limits

The active epoch is held by the control plane. Nothing on-chain enforces this rule yet, and the Rust and TypeScript packages do not implement it.
