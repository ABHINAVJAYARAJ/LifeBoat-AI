# Settlement terms

Status: the numbers and the proportional fee were approved by Abhinav on 2026-12-13 as **illustrative** terms. Items marked OPEN below are proposals that still need his approval. Every number is a CONFIGURED parameter of the demo agreement, not a market price.

Reference implementations: `packages/schema/python/lifeboat_schema/settlement.py` and `packages/schema/rust/src/settlement.rs`. Vectors: `packages/schema/vectors/settlement_v1.json`.

## Terms of the demo agreement (6-decimal integer base units)

| Term | Value | Field in the `terms` layout |
|---|---|---|
| Escrow | 50.000000 | `escrow_base_units` |
| Provider rate | 0.012000 per accepted unit | `rate_base_units` |
| Unit cap | 1,000 | `max_units` |
| Seller compensation | 15.000000 | `seller_comp_base_units` |
| Platform fee | 0.003000 per accepted unit, capped at 3.000000 | `fee_rate_base_units`, `fee_cap_base_units` |

An agreement can open only if `max_units × rate + seller_comp + fee_cap ≤ escrow` (30 ≤ 50).

## Interruption is not handover

The earlier docs paid the seller "after verified handover". That is wrong: the seller's workload is stopped before the handover completes, and the handover can still fail (the provider never confirms isolation, the swap does not commit, the buyer never starts). The seller has then borne the interruption and is owed compensation.

Three separate facts, each with its own evidence:

| Fact | True when | Evidence |
|---|---|---|
| `INTERRUPTED` | After `checkpoint.verified`, the seller's workload was stopped at the expected lease epoch | Either the seller worker's signed stop acknowledgement (`ack` kind 2, persisted as `workload.interrupted`) or the provider's signed lease revocation (`ack` kind 3, persisted as `lease.revoked`). One is enough, because a worker can crash after stopping and a provider can fail after the worker stopped |
| `HANDED_OVER` | The buyer holds the slot | `swap.committed` with the provider's signed isolation confirmation (`ack` kind 4) |
| `RESUMED` | The seller's workload is running again from the verified checkpoint before `resume_deadline` | Seller worker's signed resume acknowledgement (`ack` kind 5) whose `subject_sha256` is the verified checkpoint hash, persisted as `workload.resumed` |

`accepted` is the highest verifier-signed cumulative count in a valid receipt for this `terms_hash` and lease epoch, `0 ≤ accepted ≤ max_units`.

Seller compensation depends on `INTERRUPTED` only. It does not depend on `HANDED_OVER`, on `accepted`, or on the buyer finishing. Both acknowledgements carry `terms_hash`, the slot and the epoch, so they cannot be replayed for another agreement.

A stop command that was issued but never acknowledged by the worker or the provider is not a verified interruption. The seller can still submit its signed stop acknowledgement inside the dispute window.

## Formula

```
if not INTERRUPTED:                      # abort before interruption
    refund = escrow                      # provider 0, seller 0, fee 0
else:
    provider = accepted × rate
    seller   = seller_comp
    fee      = min(accepted × fee_rate, fee_cap) if RESUMED else 0     # see OPEN 1
    refund   = escrow − provider − seller − fee
```

Integer arithmetic only. Amounts are paid at most once, and the escrow program tracks amounts already paid.

## Worked paths (demo terms)

| Path | Provider | Seller | Fee | Refund | Sum |
|---|---|---|---|---|---|
| Abort before interruption | 0 | 0 | 0 | 50 | 50 |
| Interrupted, handover failed, seller resumed | 0 | 15 | 0 | 35 | 50 |
| Interrupted, handover failed, seller not resumed by deadline | 0 | 15 | 0 | 35 | 50 |
| 1 accepted, resumed | 0.012 | 15 | 0.003 | 34.985 | 50 |
| 700 accepted, resumed | 8.4 | 15 | 2.1 | 24.5 | 50 |
| 700 accepted, not resumed | 8.4 | 15 | 0 | 26.6 | 50 |
| 1,000 accepted, resumed | 12 | 15 | 3 | 20 | 50 |
| 1,000 accepted, not resumed | 12 | 15 | 0 | 23 | 50 |

## Invariants (tested)

1. provider + seller + fee + refund = escrow on every valid path (property test over random terms).
2. No path pays the seller when `INTERRUPTED` is false; no path withholds it when true.
3. Provider payment and fee are monotone in `accepted`; provider never exceeds `max_units × rate`; fee never exceeds the cap.
4. Zero accepted units means zero provider payment and zero fee.
5. The saga cannot enter ABORTING (full refund) once the seller is interrupted, and cannot enter RECOVERING from a funded state before it (`tests/test_saga.py`).

Not yet tested, because they need the escrow program (Blockchain, G1): settle and expire-refund cannot both succeed; amounts already paid are never paid again.

## Open items for Abhinav

1. **OPEN 1 — fee eligibility.** The code charges the platform fee only when the seller has resumed (`RESUMED`). The approved terms give the rate and the cap but do not say whether resumption is a condition. Without the condition, the "not resumed" rows above carry the same fee as the "resumed" rows.
2. **OPEN 2 — who bears seller compensation when the buyer receives nothing.** Buyer escrow pays it. With no funded provider collateral, the buyer's maximum loss on a failed handover is the seller compensation (15), which the mandate must disclose before signing. With collateral, see `docs/completion-guarantee.md`.
3. **OPEN 3 — timeouts.** Proposed demo-scale deadlines: quote 30 s, consent 60 s, funding 60 s, handover 120 s after funding, seller maximum interruption 600 s, agreement expiry 900 s after funding, dispute window 300 s. They are fields of the terms, not constants in code. Re-tune from measured timings at G2.
4. **OPEN 4 — disputes.** Proposed: only the contested amount is frozen; it is resolved by a valid receipt or acknowledgement submitted inside the window, and returns to the buyer if none arrives.
