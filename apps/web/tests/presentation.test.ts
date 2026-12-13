import test from 'node:test';
import assert from 'node:assert/strict';
import { settlementDescription } from '../src/finance.ts';
import { fixtureLedger } from '../src/fixtures.ts';

test('settlement explanations distinguish allocation from transaction confirmation', () => {
  const simulated = fixtureLedger(7)!;
  assert.match(settlementDescription(null, false), /unknown/);
  assert.match(settlementDescription(simulated, false), /Simulated allocations only/);
  const confirmed = { ...simulated, settlement_mode: 'devnet' as const, chain_status: 'confirmed' as const, tx_signature: '2'.repeat(88) };
  assert.match(settlementDescription(confirmed, true), /Replay allocations only/);
  assert.match(settlementDescription({ ...confirmed, settlement_mode: 'simulated' }, false), /No on-chain payment evidenced/);
  assert.match(settlementDescription({ ...confirmed, chain_status: 'pending' }, false), /not confirmed payments/);
  assert.match(settlementDescription({ ...confirmed, chain_status: 'failed' }, false), /not confirmed payments/);
  assert.match(settlementDescription({ ...confirmed, tx_signature: null }, false), /No confirmed transaction reported/);
  assert.match(settlementDescription(confirmed, false), /Controller reports confirmed/);
});
