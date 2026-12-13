import test from 'node:test';
import assert from 'node:assert/strict';
import { collateralView, executionEvidence, negotiationEvidence, receiptEpochs } from '../src/evidence.ts';
import { fixtureCollateral, fixtureLedger } from '../src/fixtures.ts';
import type { RunEvent, Snapshot } from '../src/contracts.ts';

test('separate collateral stays held after completion; dispute never implies a payout', () => {
  const bond = fixtureCollateral(true);
  assert.deepEqual(collateralView(bond, false), { status: 'Held', conserved: true, held: '25000000' });
  assert.deepEqual(collateralView(bond, true), { status: 'Disputed', conserved: true, held: '25000000' });
  assert.equal(collateralView(null, true).status, 'Unknown');
  assert.equal(collateralView(fixtureCollateral(false), false).status, 'Unfunded');
  assert.equal(collateralView({ ...bond, returned_base_units: '1' }, true).status, 'Ledger mismatch');
  const split = { ...bond, buyer_claim_base_units: '20000000', returned_base_units: '5000000', remaining_locked_base_units: '0' };
  assert.equal(collateralView(split, false).status, 'Allocated');
  assert.equal(collateralView(split, false).conserved, true);
});

test('disputed replay matches controller escrow: no payables or refund, all 50 locked', () => {
  const disputed = fixtureLedger(7, true)!;
  assert.equal(disputed.escrow_base_units, '50000000');
  assert.equal(disputed.provider_payable_base_units, '0');
  assert.equal(disputed.seller_payable_base_units, '0');
  assert.equal(disputed.fee_payable_base_units, '0');
  assert.equal(disputed.refund_base_units, '0');
  assert.equal(disputed.remaining_locked_base_units, '50000000');
  assert.equal(fixtureLedger(7)!.remaining_locked_base_units, '0');
  assert.equal(fixtureLedger(7)!.refund_base_units, '20000000');
  assert.equal(fixtureLedger(0, true), null);
});

const snapshot = { run_id: 'run', latest_seq: 12, agreement: { agreement_id: 'agreement', terms_hash: 'hash',
  terms: { current_slot_epoch: 7, current_slot_id: 'slot' } } } as unknown as Snapshot;
const event = (seq: number, type: string, payload: Record<string, unknown>, run_id = 'run'): RunEvent =>
  ({ seq, type, payload, run_id, schema_version: 1, occurred_at: '2026-12-13T08:00:00Z', source: 'control', provenance: 'CONFIGURED' });
const receipt = (lease_epoch: unknown) => ({ receipt: { agreement_id: 'agreement', terms_hash: 'hash', slot_id: 'slot', lease_epoch } });

test('execution progress comes only from bounded, agreement-bound verifier evidence, never saga state', () => {
  const run = { ...snapshot, state: 'CLOSED', agreement: { ...snapshot.agreement!, terms: { ...snapshot.agreement!.terms, max_units: 1000 } } } as Snapshot;
  const accepted = { ...event(9, 'receipt.accepted', { cumulative_accepted_units: 700,
    receipt: { ...receipt(8).receipt, cumulative_accepted_units: 700 } }), source: 'verifier' as const, provenance: 'MEASURED' as const };
  assert.equal(executionEvidence(run, []).acceptedUnits, null);
  assert.equal(executionEvidence(run, [accepted]).acceptedUnits, 700);
  assert.equal(executionEvidence(run, [accepted]).limit, 1000);
  for (const unsafe of [
    { ...accepted, run_id: 'another-run' }, { ...accepted, seq: 13 },
    { ...accepted, provenance: 'REPLAY' as const }, { ...accepted, source: 'control' as const },
    { ...accepted, payload: { ...accepted.payload, receipt: { ...receipt(8).receipt, cumulative_accepted_units: 1001 }, cumulative_accepted_units: 1001 } },
    { ...accepted, payload: { ...accepted.payload, cumulative_accepted_units: 999 } },
    { ...accepted, payload: { ...accepted.payload, receipt: { ...receipt(8).receipt, agreement_id: 'foreign', cumulative_accepted_units: 700 } } },
    { ...accepted, payload: { cumulative_accepted_units: Number.MAX_SAFE_INTEGER + 1, receipt: { ...receipt(8).receipt, cumulative_accepted_units: Number.MAX_SAFE_INTEGER + 1 } } },
  ]) assert.equal(executionEvidence(run, [unsafe]).acceptedUnits, null);
});

test('checkpoint and restore inspection requires a measured worker acknowledgement for this agreement', () => {
  const checkpoint = { ...event(6, 'checkpoint.verified', { ack: { agreement_id: 'agreement', terms_hash: 'hash', subject_sha256: 'a'.repeat(64) } }), source: 'worker' as const, provenance: 'MEASURED' as const };
  const restored = { ...checkpoint, seq: 10, type: 'workload.resumed' };
  assert.equal(executionEvidence(snapshot, [checkpoint]).checkpoint?.digest, 'a'.repeat(64));
  assert.equal(executionEvidence(snapshot, [checkpoint, restored]).checkpoint?.event.type, 'workload.resumed');
  for (const unsafe of [
    { ...checkpoint, run_id: 'foreign' }, { ...checkpoint, provenance: 'CONFIGURED' as const },
    { ...checkpoint, source: 'control' as const }, { ...checkpoint, seq: 13 },
    { ...checkpoint, payload: { ack: { agreement_id: 'foreign', terms_hash: 'hash', subject_sha256: 'a'.repeat(64) } } },
    { ...checkpoint, payload: { ack: { agreement_id: 'agreement', terms_hash: 'hash', subject_sha256: 'invalid' } } },
  ]) assert.equal(executionEvidence(snapshot, [unsafe]).checkpoint, null);
});

test('negotiation output stays bound to this run and terms, labels fallback, and rejects unsafe economics', () => {
  const run = { ...snapshot, agreement: { ...snapshot.agreement!, terms: { ...snapshot.agreement!.terms, seller_comp_base_units: '15000000' } } } as Snapshot;
  const market = { negotiation_mode: 'LIVE / featherless (configured model)', negotiation_live: true,
    cash_base_units: '30000000', economic_base_units: '38000000', seller_net_base_units: '13000000', seller_comp_base_units: '15000000',
    current_offer_id: '12345678-1234-1234-1234-123456789abc', future_offer_id: '87654321-1234-1234-1234-123456789abc' };
  const quote = event(2, 'offer.quoted', { agreement_id: 'agreement', terms_hash: 'hash', market });
  assert.equal(negotiationEvidence(run, [quote])?.live, true);
  assert.equal(negotiationEvidence(run, [quote])?.cash, '30000000');
  assert.equal(negotiationEvidence(run, [quote])?.sellerCompensation, '15000000');
  assert.equal(negotiationEvidence(run, [quote])?.currentOfferId, market.current_offer_id);
  assert.equal(negotiationEvidence(run, [quote])?.futureOfferId, market.future_offer_id);
  const changed = (patch: Record<string, unknown>) => ({ ...quote, payload: { ...quote.payload, market: { ...market, ...patch } } });
  const fallback = negotiationEvidence(run, [changed({ negotiation_mode: 'NOT LIVE / deterministic fallback (timeout)', negotiation_live: false })]);
  assert.equal(fallback?.live, false);
  assert.equal(fallback?.fallback, true);
  assert.equal(negotiationEvidence(run, [changed({ negotiation_live: false })])?.mode, null);
  assert.equal(negotiationEvidence(run, [changed({ current_offer_id: '<invalid>' })])?.currentOfferId, null);
  assert.equal(negotiationEvidence(run, [changed({ cash_base_units: '0.03', economic_base_units: '18446744073709551616', seller_comp_base_units: '1' })])?.cash, null);
  assert.equal(negotiationEvidence(run, [changed({ seller_comp_base_units: '1' })])?.sellerCompensation, null);
  for (const unsafe of [{ ...quote, run_id: 'foreign' }, { ...quote, seq: 13 }, { ...quote, provenance: 'REPLAY' as const },
    { ...quote, payload: { ...quote.payload, terms_hash: 'foreign' } }]) assert.equal(negotiationEvidence(run, [unsafe]), null);
});

test('epoch display never invents a buyer lease or accepts unsafe and cross-agreement fields', () => {
  assert.equal(receiptEpochs(snapshot, []).seller, 7);
  assert.equal(receiptEpochs(snapshot, []).buyer, null);
  const events = [event(1, 'swap.committed', { lease_epoch: 8 }),
    event(2, 'workload.started', { lease_epoch: Number.MAX_SAFE_INTEGER + 1 }),
    event(3, 'receipt.accepted', receipt('8')),
    event(4, 'receipt.accepted', { receipt: { ...receipt(8).receipt, terms_hash: 'wrong' } }),
    event(5, 'workload.started', { lease_epoch: 99 }, 'another-run'),
    event(13, 'workload.started', { lease_epoch: 100 })];
  const result = receiptEpochs(snapshot, events);
  assert.equal(result.buyer, 8);
  assert.equal(result.accepted, null);
  assert.equal(result.matches, null);
});

test('buyer lease absence is unknown while history loads or after a 261-event run truncates', () => {
  const running = { ...snapshot, state: 'BUYER_RUNNING' as const, latest_seq: 261 };
  const history = Array.from({ length: 261 }, (_, index) => event(index + 1,
    index === 3 ? 'workload.started' : 'run.observed', index === 3 ? { lease_epoch: 8 } : {}));
  const full = receiptEpochs(running, history);
  assert.equal(full.historyComplete, true);
  assert.equal(full.buyerObservation, 'Buyer lease observed');
  const truncated = receiptEpochs(running, history.slice(-200));
  assert.equal(truncated.buyer, null);
  assert.equal(truncated.historyComplete, false);
  assert.equal(truncated.buyerObservation, 'Buyer lease unknown');
  for (const state of ['BUYER_RUNNING', 'CLOSED'] as const) {
    const current = { ...running, state };
    for (const pending of [[], history.slice(0, 3)]) {
      const loading = receiptEpochs(current, pending);
      assert.equal(loading.historyComplete, false);
      assert.equal(loading.buyerObservation, 'Buyer lease unknown');
    }
  }
  const noLease = [event(1, 'run.created', {}), event(2, 'run.observed', {})];
  assert.equal(receiptEpochs({ ...snapshot, latest_seq: 2 }, noLease).buyerObservation, 'No buyer lease observed');
  // Starting at 1 alone is not enough: gaps, duplicates and other-run events cannot fill history.
  for (const incomplete of [[noLease[0]], [noLease[0], noLease[0]], [noLease[0], { ...noLease[1], run_id: 'another-run' }]])
    assert.equal(receiptEpochs({ ...snapshot, latest_seq: 2 }, incomplete).buyerObservation, 'Buyer lease unknown');
});

test('a later failover does not retroactively invalidate an earlier accepted epoch', () => {
  const events = [event(1, 'swap.committed', { lease_epoch: 8 }), event(2, 'receipt.accepted', receipt(8)),
    event(3, 'workload.started', { lease_epoch: 9 }), event(4, 'receipt.rejected', { reason: 'wrong lease epoch' })];
  const result = receiptEpochs(snapshot, events);
  assert.equal(result.buyer, 9);
  assert.equal(result.accepted, 8);
  assert.equal(result.matches, true);
  assert.equal(result.rejection?.payload.reason, 'wrong lease epoch');
  assert.equal(result.rejectionIsLatest, true);
  assert.equal(receiptEpochs(snapshot, [...events, event(5, 'receipt.accepted', receipt(8))]).matches, false);
  assert.equal(receiptEpochs(snapshot, [events[1]]).matches, null);
});

test('a later accepted receipt clears the rejection summary but keeps rejected history inspectable', () => {
  const events = [event(1, 'swap.committed', { lease_epoch: 8 }),
    event(2, 'receipt.rejected', { reason: 'wrong lease epoch' }), event(3, 'receipt.accepted', receipt(8))];
  const accepted = receiptEpochs(snapshot, events);
  assert.equal(accepted.rejectionIsLatest, false);
  assert.equal(accepted.accepted, 8);
  assert.equal(accepted.matches, true);
  assert.equal(accepted.rejection?.seq, 2);
  assert.equal(receiptEpochs(snapshot, events.slice(0, 2)).rejectionIsLatest, true);
  assert.equal(receiptEpochs(snapshot, []).rejectionIsLatest, false);
  assert.equal(receiptEpochs(snapshot, [...events, event(4, 'receipt.rejected', {})]).rejectionIsLatest, true);
});
