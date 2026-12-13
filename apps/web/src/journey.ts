import type { State } from './contracts.ts';

export const journeyPhases = ['Agree terms', 'Preserve seller', 'Run buyer', 'Resume seller', 'Settle balances'];

/** Explain the reported state. A phase is not evidence that earlier steps happened. */
export const journey: Record<State, { phase: number | null; title: string; detail: string }> = {
  OBSERVE: { phase: 0, title: 'Find capacity without losing another workload.', detail: 'The controller is observing supply. No exchange has been agreed.' },
  QUOTED: { phase: 0, title: 'An exchange is proposed, not yet agreed.', detail: 'Review price, spending limits and the seller’s later capacity before consent.' },
  CONSENTED: { phase: 0, title: 'Consent recorded. Protect the seller next.', detail: 'The controller has recorded consent; funding and safe handover still need evidence.' },
  FUTURE_LOCKED: { phase: 1, title: 'Later capacity is held for the seller.', detail: 'The current workload must be checkpointed before its capacity can change hands.' },
  FUNDED: { phase: 1, title: 'Funding recorded. Preserve progress next.', detail: 'Funding is not payment for delivery. The controller still needs checkpoint and handover evidence.' },
  CHECKPOINT_VERIFIED: { phase: 1, title: 'Seller progress is preserved.', detail: 'The controller reports a verified checkpoint; lease revocation and isolation must precede the exchange.' },
  LEASE_REVOKED: { phase: 1, title: 'The original lease is revoked.', detail: 'The controller must confirm isolation before assigning this capacity to the buyer.' },
  ISOLATION_CONFIRMED: { phase: 1, title: 'Isolation recorded. Handover can proceed.', detail: 'This is controller-reported isolation evidence, not independent proof of physical hardware state.' },
  SWAP_COMMITTED: { phase: 2, title: 'The capacity exchange is committed.', detail: 'The buyer’s execution still needs start and accepted-delivery evidence.' },
  BUYER_RUNNING: { phase: 2, title: 'The buyer is running on exchanged capacity.', detail: 'Only verifier-accepted work can accrue compute charges. The seller still needs to resume.' },
  DELIVERY_ACCEPTED: { phase: 2, title: 'Buyer delivery is accepted.', detail: 'The controller reports accepted delivery. Seller resumption and settlement remain separate steps.' },
  SELLER_RESUMED: { phase: 3, title: 'Seller resumption is recorded.', detail: 'Inspect the resumption deadline and allocated balances; resumption alone does not confirm payment.' },
  SETTLED: { phase: 4, title: 'Settlement is recorded. Check its evidence.', detail: 'A simulated ledger is not a chain payment. Confirmation and separate collateral balances remain inspectable.' },
  CLOSED: { phase: 4, title: 'Run closed. Reconcile both ledgers.', detail: 'Closure does not prove payment or return the provider bond. Check allocations, confirmation and funds still held.' },
  REJECTED: { phase: null, title: 'The exchange was rejected.', detail: 'No successful handover is inferred. Inspect the rejection and any reported locked balances.' },
  ABORTING: { phase: null, title: 'The controller is stopping the exchange.', detail: 'Recovery and refunds are not assumed complete. Inspect the reported evidence and balances.' },
  RECOVERING: { phase: null, title: 'Recovery is in progress.', detail: 'The controller is reconciling workload continuity. Missing execution or settlement evidence stays unknown.' },
  DISPUTED: { phase: null, title: 'Dispute open. Balances need resolution.', detail: 'A dispute is not a fault verdict or payout. Buyer escrow and provider collateral remain separate.' },
};
