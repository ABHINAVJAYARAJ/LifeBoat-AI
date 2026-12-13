import type { Collateral, RunEvent, Snapshot } from './contracts.ts';

/** A closed run does not release a separate bond. Only reported ledger movements do. */
export function collateralView(collateral: Collateral | null, disputed: boolean) {
  if (!collateral) return { status: 'Unknown', conserved: null, held: null };
  const held = BigInt(collateral.remaining_locked_base_units);
  const conserved = BigInt(collateral.bond_base_units) === held + BigInt(collateral.buyer_claim_base_units) +
    BigInt(collateral.seller_claim_base_units) + BigInt(collateral.returned_base_units);
  const status = !conserved ? 'Ledger mismatch' : disputed ? 'Disputed' : held > 0n ? 'Held' :
    BigInt(collateral.bond_base_units) === 0n ? 'Unfunded' : 'Allocated';
  return { status, conserved, held: held.toString() };
}

const epoch = (value: unknown): number | null =>
  typeof value === 'number' && Number.isSafeInteger(value) && value >= 0 ? value : null;
const object = (value: unknown): Record<string, unknown> | null =>
  value !== null && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : null;

/** Display observed controller evidence, not an independent signature or scheduler verification. */
export function receiptEpochs(snapshot: Snapshot | null, events: RunEvent[]) {
  const agreement = snapshot?.agreement;
  const terms = agreement?.terms;
  const relevant = events.filter(event => event.run_id === snapshot?.run_id && event.seq <= snapshot.latest_seq);
  // A snapshot can arrive before its events, and the retained tape is bounded.
  // Only a contiguous sequence from creation through its watermark can support absence.
  const historyComplete = relevant[0]?.seq === 1 && relevant.length === snapshot?.latest_seq &&
    relevant.every((event, index) => event.seq === index + 1);
  const leases = relevant.filter(event => ['swap.committed', 'workload.started'].includes(event.type) &&
    epoch(event.payload.lease_epoch) !== null);
  const lease = leases.at(-1) ?? null;
  const accepted = relevant.filter(event => {
    if (event.type !== 'receipt.accepted' || !agreement) return false;
    const receipt = object(event.payload.receipt);
    return receipt && receipt.agreement_id === agreement.agreement_id && receipt.terms_hash === agreement.terms_hash &&
      receipt.slot_id === terms?.current_slot_id && epoch(receipt.lease_epoch) !== null;
  }).at(-1) ?? null;
  const acceptedEpoch = accepted ? epoch(object(accepted.payload.receipt)?.lease_epoch) : null;
  // Compare to the lease observed at acceptance, not a later failover lease.
  const leaseAtReceipt = accepted ? leases.filter(event => event.seq < accepted.seq).at(-1) : null;
  const receiptLease = leaseAtReceipt ? epoch(leaseAtReceipt.payload.lease_epoch) : null;
  const rejection = relevant.filter(event => event.type === 'receipt.rejected').at(-1) ?? null;
  return { seller: epoch(terms?.current_slot_epoch), buyer: lease ? epoch(lease.payload.lease_epoch) : null,
    historyComplete, buyerObservation: lease ? 'Buyer lease observed' : historyComplete ? 'No buyer lease observed' : 'Buyer lease unknown',
    accepted: acceptedEpoch, matches: acceptedEpoch === null || receiptLease === null ? null : acceptedEpoch === receiptLease,
    lease, receipt: accepted, rejection,
    rejectionIsLatest: rejection !== null && (accepted === null || rejection.seq > accepted.seq) };
}

/** Historical, controller-accepted evidence; never infer progress from saga position. */
export function executionEvidence(snapshot: Snapshot | null, events: RunEvent[]) {
  const agreement = snapshot?.agreement;
  const relevant = events.filter(event => event.run_id === snapshot?.run_id && event.seq <= snapshot.latest_seq && event.provenance === 'MEASURED');
  const accepted = receiptEpochs(snapshot, relevant).receipt;
  const receipt = accepted?.source === 'verifier' ? object(accepted.payload.receipt) : null;
  const count = epoch(receipt?.cumulative_accepted_units);
  const limit = epoch(agreement?.terms.max_units);
  const acceptedUnits = count !== null && accepted?.payload.cumulative_accepted_units === count &&
    (limit === null || count <= limit) ? count : null;
  const checkpointEvent = relevant.filter(event => {
    if (event.source !== 'worker' || !['checkpoint.verified', 'workload.resumed'].includes(event.type) || !agreement) return false;
    const ack = object(event.payload.ack);
    return ack?.agreement_id === agreement.agreement_id && ack.terms_hash === agreement.terms_hash &&
      typeof ack.subject_sha256 === 'string' && /^[0-9a-f]{64}$/.test(ack.subject_sha256);
  }).at(-1);
  return { acceptedUnits, limit, receipt: acceptedUnits === null ? null : accepted,
    checkpoint: checkpointEvent ? { digest: String(object(checkpointEvent.payload.ack)!.subject_sha256), event: checkpointEvent } : null };
}

const baseUnits = (value: unknown): string | null => typeof value === 'string' && /^(0|[1-9][0-9]{0,19})$/.test(value) &&
  BigInt(value) <= 18_446_744_073_709_551_615n ? value : null;
const offerId = (value: unknown): string | null => typeof value === 'string' && /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(value) ? value : null;

/** Market lane's allowlisted offer.quoted.payload.market summary; no model calls in the browser. */
export function negotiationEvidence(snapshot: Snapshot | null, events: RunEvent[]) {
  const agreement = snapshot?.agreement;
  const event = events.filter(event => agreement && event.run_id === snapshot?.run_id && event.seq <= snapshot.latest_seq &&
    event.type === 'offer.quoted' && event.source === 'control' && event.provenance === 'CONFIGURED' &&
    event.payload.agreement_id === agreement.agreement_id && event.payload.terms_hash === agreement.terms_hash && object(event.payload.market)).at(-1);
  if (!event || !agreement) return null;
  const market = object(event.payload.market)!;
  const mode = typeof market.negotiation_mode === 'string' && market.negotiation_mode.length <= 128 ? market.negotiation_mode : null;
  const live = market.negotiation_live === true && mode?.startsWith('LIVE /') === true;
  const fallback = market.negotiation_live === false && mode?.startsWith('NOT LIVE') === true;
  const compensation = baseUnits(market.seller_comp_base_units);
  return { event, mode: live || fallback ? mode : null, live, fallback,
    currentOfferId: offerId(market.current_offer_id), futureOfferId: offerId(market.future_offer_id),
    cash: baseUnits(market.cash_base_units), economic: baseUnits(market.economic_base_units),
    sellerNet: baseUnits(market.seller_net_base_units),
    sellerCompensation: compensation === agreement.terms.seller_comp_base_units ? compensation : null,
    tiers: epoch(market.tiers_considered), rejected: epoch(market.tiers_rejected) };
}
