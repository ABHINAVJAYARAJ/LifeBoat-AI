import assert from 'node:assert/strict';
import test from 'node:test';
import { cashCost, cashSaving, economicSaving, example, recordedEvidence } from '../src/story.ts';

test('illustrative savings distinguish cash from opportunity cost and conserve escrow', () => {
  assert.equal(cashCost + example.refund, example.budget);
  assert.equal(cashCost, 30_000_000n);
  assert.equal(cashSaving, 30_000_000n);
  assert.equal(economicSaving, 22_000_000n);
  assert.equal(example.alternative - cashCost - example.futureSlotValue, economicSaving);
});

test('recorded evidence stays restricted to the supplied Solana Devnet Explorer destinations', () => {
  for (const evidence of recordedEvidence) {
    const url = new URL(evidence.url);
    assert.equal(url.origin, 'https://explorer.solana.com');
    assert.equal(url.searchParams.get('cluster'), 'devnet');
    assert.match(url.pathname, /^\/(tx|address)\/[1-9A-HJ-NP-Za-km-z]+$/);
  }
  assert.equal(recordedEvidence.filter(item => new URL(item.url).pathname.startsWith('/tx/')).length, 2);
});
