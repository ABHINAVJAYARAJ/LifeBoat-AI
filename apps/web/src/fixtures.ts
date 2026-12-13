import type { Collateral, Ledger, State } from './contracts.ts';

/** Presentation-only fixtures, deliberately NOT signed API objects or execution evidence. */
export const fixtureTime = '2026-12-13T08:00:00Z';
export const fixtureBondTerms = { provenance: 'REPLAY', signed: false, buyer_claim_cap_base_units: '20000000',
  seller_claim_cap_base_units: '5000000', late_rate_base_units: '1000000', late_rate_unit: 'per started minute',
  guarantee_premium_base_units: '0', note: 'Illustrative configurable development terms, not a provider guarantee.' };
export const disputedFixture = { state: 'DISPUTED' as const, title: 'Dispute open. Settlement paused.',
  detail: 'REPLAY · buyer escrow and provider collateral remain separate. An open dispute is not a fault verdict or payment.', event: 'run.disputed' };
export const fixtureCollateral = (funded: boolean): Collateral => ({ bond_base_units: funded ? '25000000' : '0',
  buyer_claim_base_units: '0', seller_claim_base_units: '0', returned_base_units: '0',
  remaining_locked_base_units: funded ? '25000000' : '0', settlement_mode: 'simulated', provenance: 'REPLAY' });
export const fixtureStages: { state: State; title: string; detail: string; event: string }[] = [
  { state: 'OBSERVE', title: 'Urgent compute. No idle capacity.', detail: 'A buyer needs immediate CPU capacity. A flexible renter holds the current slot.', event: 'run.created' },
  { state: 'CONSENTED', title: 'Flexibility becomes liquidity.', detail: 'Illustrative consent and a compatible later entitlement make a voluntary exchange possible.', event: 'consent.accepted' },
  { state: 'FUNDED', title: 'Bound the spend. Protect the seller.', detail: 'Illustrative 50-token spending cap. No funds are locked by this replay.', event: 'escrow.funded' },
  { state: 'CHECKPOINT_VERIFIED', title: 'Preserve progress before release.', detail: 'Fixture checkpoint at step 40. No worker or verifier is running in replay mode.', event: 'checkpoint.verified' },
  { state: 'BUYER_RUNNING', title: 'The buyer takes the current slot.', detail: 'Illustrative fenced handover; the seller retains a compatible future entitlement.', event: 'workload.started' },
  { state: 'DELIVERY_ACCEPTED', title: 'Only accepted computation counts.', detail: 'Fixture: 1,000 accepted risk calculations. Rejected work is not billable.', event: 'delivery.accepted' },
  { state: 'SELLER_RESUMED', title: 'Both workloads keep their value.', detail: 'Fixture: seller resumes within deadline. Only then is the proportional platform fee eligible.', event: 'workload.resumed' },
  { state: 'CLOSED', title: '30.00 spent. Both workloads delivered.', detail: 'Illustrative local ledger: 12 provider + 15 seller + 3 fee + 20 refund. No chain transaction.', event: 'run.closed' },
];
export function fixtureLedger(requestedStage: number, disputed = false): Ledger | null {
  // The controller's disputed ledger leaves all funded escrow unallocated.
  const stage = disputed && requestedStage >= 2 ? 2 : requestedStage;
  if (stage < 2) return null;
  const closed = stage === 7;
  return {
    escrow_base_units: '50000000',
    provider_payable_base_units: stage >= 5 ? '12000000' : '0',
    seller_payable_base_units: stage >= 4 ? '15000000' : '0',
    fee_payable_base_units: stage >= 6 ? '3000000' : '0',
    refund_base_units: closed ? '20000000' : '0',
    remaining_locked_base_units: closed ? '0' : stage >= 6 ? '20000000' : stage >= 5 ? '23000000' : stage >= 4 ? '35000000' : '50000000',
    settlement_mode: 'simulated', chain_status: 'none', tx_signature: null, network_id: null, provenance: 'REPLAY',
  };
}
