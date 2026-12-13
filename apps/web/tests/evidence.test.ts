import test from 'node:test';
import assert from 'node:assert/strict';
import { collateralView, receiptEpochs } from '../src/evidence.ts';
import { fixtureCollateral } from '../src/fixtures.ts';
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

const snapshot = { run_id: 'run', latest_seq: 12, agreement: { agreement_id: 'agreement', terms_hash: 'hash',
  terms: { current_slot_epoch: 7, current_slot_id: 'slot' } } } as unknown as Snapshot;
const event = (seq: number, type: string, payload: Record<string, unknown>, run_id = 'run'): RunEvent =>
  ({ seq, type, payload, run_id, schema_version: 1, occurred_at: '2026-12-13T08:00:00Z', source: 'control', provenance: 'CONFIGURED' });
const receipt = (lease_epoch: unknown) => ({ receipt: { agreement_id: 'agreement', terms_hash: 'hash', slot_id: 'slot', lease_epoch } });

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

test('a later failover does not retroactively invalidate an earlier accepted epoch', () => {
  const events = [event(1, 'swap.committed', { lease_epoch: 8 }), event(2, 'receipt.accepted', receipt(8)),
    event(3, 'workload.started', { lease_epoch: 9 }), event(4, 'receipt.rejected', { reason: 'wrong lease epoch' })];
  const result = receiptEpochs(snapshot, events);
  assert.equal(result.buyer, 9);
  assert.equal(result.accepted, 8);
  assert.equal(result.matches, true);
  assert.equal(result.rejection?.payload.reason, 'wrong lease epoch');
  assert.equal(receiptEpochs(snapshot, [...events, event(5, 'receipt.accepted', receipt(8))]).matches, false);
  assert.equal(receiptEpochs(snapshot, [events[1]]).matches, null);
});
