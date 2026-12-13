# Completion Guarantee and provider collateral

Status: the parameters below were approved by Abhinav on 2026-12-13 as **illustrative, configurable development parameters**. The attribution rule and claim arithmetic have a tested Python reference (`lifeboat_schema.collateral`); no vault or claim exists on-chain yet (G3). The Completion Guarantee is a conditional protocol backed by collateral that a provider has actually funded. It is not insurance and not an unconditional SLA. No premium is charged for it at present.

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

No instruction moves value between the vaults. The bond terms are fields of the agreement terms (`bond_base_units`, `buyer_claim_cap_base_units`, `seller_claim_cap_base_units`, `late_rate_base_units`, `min_response_secs`), so they are covered by `terms_hash` and by every party's consent signature. `bond_base_units = 0` means no collateral.

## Default attribution

A missing acknowledgement is an observation, not a verdict. For each provider-owned step (lease revocation and isolation before `handover_deadline`, slot grant for resumption before `resume_deadline`) the controller issues a signed `command` message carrying `respond_by`. The step is then attributed from signed, timestamped evidence only (`collateral.attribute`):

| Evidence | Cause | Bond claim | Rest of the bond |
|---|---|---|---|
| Acknowledgement signed and on-chain by `respond_by` | NONE | no | returned |
| Command readable on-chain in time, acknowledgement signed by `respond_by` but received later, inside the dispute window | UNATTRIBUTED (a slow submission and a backdated answer look the same; `DELAYED_SUBMISSION` is no longer returned) | no | held (DISPUTED) |
| No signed command, or one issued less than `min_response_secs` before `respond_by` | CONTROLLER_FAILURE | no | returned |
| Signed command exists but was not readable on-chain at least `min_response_secs` before `respond_by` | NETWORK_PARTITION | no | held (DISPUTED) |
| Command readable on-chain in time, no acknowledgement, dispute window still open | PENDING | no | not settled yet |
| Command readable on-chain in time, no acknowledgement when the window closes, and no provider-signed message of any kind dated inside the window | UNATTRIBUTED | no | held (DISPUTED) |
| Command readable on-chain in time, no acknowledgement when the window closes, but a message signed by the provider's registered key (an acknowledgement of another step; a worker heartbeat does not count) dated between the command becoming readable and the window closing | PROVIDER_DEFAULT | yes | returned after the claim |
| Command readable on-chain in time, and an acknowledgement whose own signed time is after `respond_by` or that lands after the window | PENDING until the window closes, then PROVIDER_DEFAULT | yes, only after the window | returned after the claim |

Anchoring the command on-chain is what separates a provider that did not act from one that could not be reached: the provider can read the chain and submit its acknowledgement there without the controller. A controller attestation alone never triggers a claim.

Where fault cannot be established the bond is held, never returned or paid automatically: `settle_bond` reports it as `held`. Releasing or slashing a held bond needs an explicit resolution step, which is not implemented and waits on the arbitration design. A backdated answer (acted at 120, signed 100 against a deadline of 100) is therefore held, not released.

Limits, stated plainly: a provider that goes completely silent for the whole window is UNATTRIBUTED: it pays no claim but its bond stays held, because silence cannot be told apart from being cut off from both the controller and the chain. A provider can therefore avoid a claim by going dark, though it does not get its bond back; closing that gap needs an independent liveness witness, which does not exist yet. Chain time is the clock. Degraded performance cannot be attributed.

## Claims

| Claim | Condition | Amount | Cap |
|---|---|---|---|
| Buyer: seller compensation reimbursement | `INTERRUPTED` and PROVIDER_DEFAULT on handover | Seller compensation actually paid from the buyer's escrow | Included in the buyer cap |
| Buyer: replacement cost | PROVIDER_DEFAULT on handover and units undelivered | `max(replacement_rate − rate, 0) × undelivered units`, where `replacement_rate` comes from the signed alternate-capacity quote actually used | Buyer cap 20.000000 in total |
| Seller: late resumption | PROVIDER_DEFAULT on resume | 1.000000 per started 60 s past `resume_deadline` | Seller cap 5.000000 |

Bond for the demo agreement: 25.000000 (buyer cap 20 + seller cap 5). Terms are rejected unless the bond covers both caps, so no ranking between claimants is needed. Unclaimed bond returns to the provider when the agreement closes.

Two agreements are demonstrated: one with `bond_base_units = 25000000` funded, and one with `bond_base_units = 0`, labelled "no collateral", where a provider default pays no claim. A bond that is in the terms but was never funded pays nothing either.

## Failover and failback

- Failover: on a worker or host failure during BUYER_RUNNING the run enters RECOVERING. The broker re-routes only units without an accepted receipt, at a new lease epoch, so the failed worker is fenced. The run returns to BUYER_RUNNING, or settles what was accepted and reports the shortfall. It never reports completion that the verifier did not accept.
- Failback: work returns to the original capacity only after a healthy dwell period, with no in-flight jobs, under a compatible policy, and when the broker computes a positive economic benefit. Each condition is evaluated from measured data and recorded in an event.

## Instructions the escrow program needs

`fund_bond`, `claim_default` (buyer or seller, checks the conditions above), `return_bond`. They are specified here for the Blockchain Engineer and are not part of G1; G3 implements them.

## Open items

1. An independent liveness witness, so that a provider cannot avoid a claim by going silent.
2. A premium, if one is introduced later, needs a payer, a recipient and an eligibility condition.
