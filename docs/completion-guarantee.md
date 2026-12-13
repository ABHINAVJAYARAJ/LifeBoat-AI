# Completion Guarantee and provider collateral

Status: architecture for the foundation gate. Nothing here is implemented, and no number here is approved; the amounts are proposals marked OPEN. The Completion Guarantee is a conditional protocol backed by collateral that a provider has actually funded. It is not insurance and not an unconditional SLA.

## What is guaranteed

For an agreement whose provider signed bond terms and funded the bond before the agreement opened:

1. **Progress is preserved.** Accepted unit ids and the seller's verified checkpoint are durable. A failure never causes accepted work to be redone or billed twice.
2. **Only unfinished work is repurchased.** After a failure the broker buys capacity for the units not yet accepted, from an approved alternate route, at a signed quote.
3. **The buyer is reimbursed, up to a cap, when the provider defaulted.** The reimbursement comes from the provider's bond, never from another customer's escrow.
4. **The seller is compensated, up to a cap, for a late resumption caused by the provider.**

For an agreement without a funded bond, 1 and 2 still hold where recovery is implemented, 3 and 4 do not, and the terminal labels the agreement "no collateral".

## What is not covered

Buyer or seller fault; a verifier rejecting incorrect output (that is non-delivery, already unbilled); failures of capacity the provider did not commit; consequential losses; anything above the caps; any agreement whose bond was not funded on-chain.

## Vaults

Two program-derived accounts per agreement with separate conservation:

| Vault | Funded by | Pays | Invariant |
|---|---|---|---|
| Buyer escrow | Buyer | Provider, seller, platform fee, buyer refund | payouts + refund + still locked = escrow |
| Provider bond | Provider | Buyer claim, seller claim, return to provider | claims + return + still locked = bond |

No instruction moves value between the vaults. The bond terms are fields of the agreement terms (`bond_base_units`, `buyer_claim_cap_base_units`, `seller_claim_cap_base_units`), so they are covered by `terms_hash` and by every party's consent signature. `bond_base_units = 0` means no collateral.

## Default evidence

`PROVIDER_DEFAULT` requires all of:
- a deadline in the terms that the provider owns has passed (`handover_deadline` for isolation and swap, `resume_deadline` for returning the slot to the seller);
- the provider's signed acknowledgement for that step (`ack` kind 3, 4, or the slot grant needed for kind 5) is absent on-chain at the deadline;
- the dispute window has elapsed without the provider submitting that acknowledgement.

The absence of a signature is checked by the program from its own state and the clock. A controller attestation alone never triggers a claim. This limits fault attribution to steps that have a signed acknowledgement; it cannot attribute degraded performance.

## Claims (amounts OPEN)

| Claim | Condition | Amount | Cap (proposed) |
|---|---|---|---|
| Buyer: seller compensation reimbursement | `INTERRUPTED` and `PROVIDER_DEFAULT` on handover | Seller compensation actually paid from the buyer's escrow | Included in the buyer cap |
| Buyer: replacement cost | `PROVIDER_DEFAULT` and units undelivered | `(replacement_rate − rate) × (max_units − accepted)`, where `replacement_rate` comes from the signed alternate-capacity quote actually used | Buyer cap 20.000000 in total (15 + 5) |
| Seller: late resumption | `PROVIDER_DEFAULT` on resume | 1.000000 per started 60 s past `resume_deadline` | Seller cap 5.000000 |

Proposed bond for the demo agreement: 25.000000 (buyer cap 20 + seller cap 5), so both caps can be paid in full and no ranking between claimants is needed. Unclaimed bond returns to the provider when the agreement closes.

## Failover and failback

- Failover: on a worker or host failure during BUYER_RUNNING the run enters RECOVERING. The broker re-routes only units without an accepted receipt, at a new lease epoch, so the failed worker is fenced. The run returns to BUYER_RUNNING, or settles what was accepted and reports the shortfall. It never reports completion that the verifier did not accept.
- Failback: work returns to the original capacity only after a healthy dwell period, with no in-flight jobs, under a compatible policy, and when the broker computes a positive economic benefit. Each condition is evaluated from measured data and recorded in an event.

## Instructions the escrow program needs

`fund_bond`, `claim_default` (buyer or seller, checks the conditions above), `return_bond`. They are specified here for the Blockchain Engineer and are not part of G1; G3 implements them.

## Open items for Abhinav

1. Bond size and both caps.
2. Whether a premium is charged for the guarantee, who receives it and under which eligibility condition. None is proposed here.
3. The seller late-resumption rate.
4. Whether the demo should show an agreement with collateral, without, or both.
