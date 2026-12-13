# Product specification — v0.1 (proposed)

## Customer and problem
A buyer has deadline-critical compute demand, but compatible infrastructure is already reserved. A flexible renter may accept a paid interruption if its own completion constraints remain satisfied. The provider can permit a temporary transfer of an entitlement without creating new physical capacity. LifeBoat discovers that economic flexibility, protects both workloads, and settles only authorised obligations. Value: avoided costly external procurement or delay; new renter income; increased useful resource allocation. These are hypotheses, not validated commercial demand.

## Four capabilities
- Financial Grid: authenticated inventory, lease occupancy, actual hardware telemetry, workload constraints, quote provenance, dependencies and costs. Never infer available capacity from utilisation alone.
- On-chain Broker: rank existing, spot, reserved and voluntary exchange paths. Reject incompatible or stale quotes and mandate violations; allow Featherless reasoning over sanitised offer fields only. Deterministic validation and human-approved policies govern all commitments.
- Flex & Swap (P0): secure consent, compatible future slot, exclusive locks, checkpoint, stop and fence previous worker, transfer entitlement, execute buyer workload, verify accepted units, resume seller, settle and refund.
- Completion Guarantee (P1): checkpoint preservation and repurchase only unfinished work via approved alternate capacity. Optional capped collateral reimbursement if funded and objective default evidence exists. This is a conditional protocol, not insurance or an unconditional SLA. Never claim recovery or collateral if not implemented.

## Scope
The target is the complete LifeBoat platform: Financial Grid with genuine telemetry, autonomous On-chain Broker, Flex & Swap, Completion Guarantee with explicitly defined coverage and limits, actual checkpointing/migration/restoration on independent hosts, automated failover and controlled failback, Featherless agent negotiation under deterministic policy enforcement, Solana Devnet settlement with metered escrow and multi-party compensation, provider collateral and conditional replacement-cost coverage, independent computational verification, real-time visualisation and experimental/competitive benchmarking. Multilateral and circular reservation exchanges are under investigation. The P0/P1/P2 tiers below are the delivery order and the minimum viable fallback, not a ceiling; the revised roadmap is published separately for approval.
P0: one provider registry, two tenants, two compatible reservations, deterministic CPU reference workloads, real process checkpoint and restart, durable control-plane transitions, row-level independent recomputation, exact integer metering, local-validator SPL escrow with real balance changes if implemented, live SSE terminal, one successful and one denied exchange. CPU demonstration and logical slots labelled honestly. Separate hardware evidence for any real GPU or two-host claim.
P1: real second host, worker failure recovery preserving accepted progress, Devnet, signed collateral path, bounded Featherless negotiation, actual GPU metrics if hardware exists.
P2: production cloud adapters, auctions/multilateral swaps, demand forecast, formal proofs, GPU attestation, audited custody, distributed high availability. Do not jeopardise P0.

## Canonical fictional scenario
Meridian Bank requires 1,000 synthetic integer risk calculations. Research Lab trains a small deterministic model and checkpoints at step 40 of 100. Current reservation held by lab, later compatible slot by bank. An illustrative cluster of 8 GPU slots is full in replay; local execution is CPU, not those GPUs. Bank exchanges future access right for current access; provider permission and lab consent mandatory. Lab resumes and completes to step 100; weights equal uninterrupted reference. Recompute every risk output independently; corrupted output rejected. Unique accepted row IDs are billable, not calls or GPU-hours.

## Contract economics
All amounts use integer base units (6 decimals): escrow 50,000,000; rate 12,000 per accepted row; max 1,000 rows; seller compensation 15,000,000; platform fee 3,000 per accepted row, capped at 3,000,000. Full delivery: 12 + 15 + 3 + 20 = 50 illustrative test units. 700 accepted: 8.4 + 15 + 2.1 + 24.5 = 50. Zero accepted: no provider payment and no fee. External alternative 60 is CONFIGURED, not current vendor pricing. Surrendered future slot opportunity cost 8: exchange cash cost 30, economic cost 38 (30 + 8); cash saving 30 (60 − 30), economic saving 22 (60 − 38) under these inputs. Seller net estimate 13 if interruption cost 2. Separate pay-as-used entitlement from prepaid credits; never double bill. Provider collateral is separate funded vault, not part of base 50. Refunds/abort follow agreed predicates, not blanket release.

## Contractual principles (approved)
- Abort before interruption: full refund to the buyer.
- Abort after verified interruption: eligible seller compensation is honoured independently of buyer completion.
- Partial delivery: provider payment is strictly proportional to independently accepted computational units.
- Platform fees have explicit eligibility conditions.
- All unused escrow is refunded.
- Provider collateral is applied only under explicitly agreed and verified conditions.
- Financial conservation holds across every valid transaction path.

Abhinav approved the illustrative numbers above and the proportional fee on 2026-12-13. Seller compensation depends on the seller's verified interruption only, never on a successful handover or buyer execution. The predicates, the worked paths and the items still awaiting approval (fee eligibility on resumption, collateral amounts, timeouts) are in docs/settlement-terms.md.

## Boundaries
The buyer and seller consent to exact terms, provider authorises transfer and verifier is trusted for supported computation. On-chain settlement does not prove arbitrary computation, physical hardware ownership or off-chain isolation. No LLM holds keys. No production customers, private inputs or real token spend. Use official test mint only if verified; otherwise clearly named LBT test token.
