import test from 'node:test';
import assert from 'node:assert/strict';
import { parseEvent, parseSnapshot } from '../src/contracts.ts';
import type { RunEvent, Snapshot } from '../src/contracts.ts';
import { balance, explorer, money } from '../src/finance.ts';
import { fixtureLedger } from '../src/fixtures.ts';
import { metricSamples, stale } from '../src/model.ts';
import { emptyRun, followRun, readSSE, receiveEvent, receiveSnapshot } from '../src/stream.ts';

const id = 'abcdef01-1111-4111-8111-111111111111';
const readToken = `lbr1.${id}.${Math.floor(Date.now() / 1_000) + 300}.${'a'.repeat(64)}`;
const stamp = '2026-12-13T08:00:00Z';
const snapshot = (seq = 0): Snapshot => ({ run_id: id, scenario_id: 'flex-swap-v1', state: 'OBSERVE',
  interrupted: false, resumed: false, latest_seq: seq, workers: [], offers: [], agreement: null,
  workloads: [], ledger: null, collateral: null, metrics: [], error: null });
const event = (seq = 1): RunEvent => ({ schema_version: 1, run_id: id, seq, type: 'run.created',
  occurred_at: stamp, source: 'control', provenance: 'CONFIGURED', payload: {} });
const bytes = (text: string) => new TextEncoder().encode(text);
const frame = (value = event()) => `id: ${value.seq}\r\nevent: ${value.type}\r\ndata: ${JSON.stringify(value)}\r\n\r\n`;

test('shared schemas reject unknown fields, malformed money, noncanonical version and wrong provenance', () => {
  assert.deepEqual(parseSnapshot(snapshot()), snapshot());
  assert.throws(() => parseSnapshot({ ...snapshot(), unknown: true }));
  assert.throws(() => parseSnapshot({ ...snapshot(), ledger: { ...fixtureLedger(7), escrow_base_units: '0.5' } }));
  assert.throws(() => parseEvent({ ...event(), schema_version: 2 }));
  assert.throws(() => parseEvent({ ...event(), provenance: 'LIVE' }));
  assert.throws(() => parseEvent({ ...event(), seq: Number.MAX_SAFE_INTEGER + 1 }));
  assert.throws(() => parseEvent({ ...event(), occurred_at: 'yesterday' }));
});
test('integer accounting remains exact beyond JavaScript safe integers', () => {
  assert.equal(money('1844674407370955161'), '1,844,674,407,370.955161');
  assert.equal(money('12000'), '0.012'); assert.equal(money('1'), '0.000001');
  assert.equal(money(null), '—');
  for (let index = 2; index <= 7; index++) assert.equal(balance(fixtureLedger(index)!), true);
  assert.equal(balance({ ...fixtureLedger(7)!, refund_base_units: '19999999' }), false);
});
test('no explorer links for replay, simulated accounting, unconfirmed, invalid or local signatures', () => {
  const ledger = { ...fixtureLedger(7)!, settlement_mode: 'devnet' as const, network_id: 1 as const,
    chain_status: 'confirmed' as const, tx_signature: '2'.repeat(88) };
  assert.match(explorer(ledger, false, 'devnet')!, /cluster=devnet$/);
  assert.equal(explorer(ledger, true, 'devnet'), null);
  assert.equal(explorer({ ...ledger, settlement_mode: 'simulated' }, false, 'devnet'), null);
  assert.equal(explorer({ ...ledger, chain_status: 'pending' }, false, 'devnet'), null);
  assert.equal(explorer({ ...ledger, network_id: 0 }, false, 'devnet'), null);
  assert.equal(explorer({ ...ledger, tx_signature: 'https://invalid/' }, false, 'devnet'), null);
  for (const mode of [null, 'simulated', 'local_validator', 'mainnet']) assert.equal(explorer(ledger, false, mode), null);
});
test('duplicates and out-of-order events are ignored; gaps and wrong-run data cannot mutate state', () => {
  let state = receiveSnapshot(emptyRun(), snapshot(1));
  state = receiveEvent(state, event());
  assert.equal(receiveEvent(state, event()), state);
  assert.throws(() => receiveEvent(state, event(3)), /gap/);
  assert.throws(() => receiveEvent(state, { ...event(2), run_id: 'another-run' }), /another run/);
  assert.throws(() => receiveSnapshot(state, snapshot(0)), /backwards/);
  assert.throws(() => receiveSnapshot(state, { ...snapshot(2), run_id: 'another-run' }), /another run/);
  assert.equal(state.snapshot!.state, 'OBSERVE');
});
test('SSE parser handles comments, CRLF, split UTF8 and multiline data without dispatching incomplete frames', async () => {
  const value = { ...event(), payload: { text: 'λ' } };
  const source = bytes(': keepalive\r\n\r\n' + frame(value) + 'data: {"unfinished":true}');
  const stream = new ReadableStream<Uint8Array>({ start(controller) {
    for (let i = 0; i < source.length; i += 3) controller.enqueue(source.slice(i, i + 3));
    controller.close();
  } });
  const received = []; for await (const item of readSSE(stream)) received.push(item);
  assert.deepEqual(received, [value]);
  const multiline = JSON.stringify(event(), null, 2).split('\n').map(line => `data: ${line}`).join('\n');
  const second = new ReadableStream<Uint8Array>({ start(controller) {
    controller.enqueue(bytes(`id: 1\nevent: run.created\n${multiline}\n\n`)); controller.close();
  } });
  const rows = []; for await (const item of readSSE(second)) rows.push(item);
  assert.deepEqual(rows, [event()]);
});
test('SSE rejects id/type envelope mismatches and malformed JSON', async () => {
  for (const text of [frame().replace('id: 1', 'id: 2'), frame().replace('event: run.created', 'event: run.closed'), 'id: 1\nevent: run.created\ndata: bad\n\n']) {
    const stream = new ReadableStream<Uint8Array>({ start(controller) { controller.enqueue(bytes(text)); controller.close(); } });
    await assert.rejects(async () => { for await (const item of readSSE(stream)) void item; });
  }
});
test('transport canonicalizes uppercase UUIDs, authenticates fetch and completes only on a terminal snapshot', async () => {
  const calls: { url: string; init?: RequestInit }[] = [];
  const states: string[] = [];
  const snapshots: Snapshot[] = [];
  let reads = 0;
  await followRun({ runId: id.toUpperCase(), token: readToken, signal: new AbortController().signal,
    onData: state => { if (state.snapshot) snapshots.push(state.snapshot); },
    onConnection: state => states.push(state),
    fetcher: (async (url: string | URL | Request, init?: RequestInit) => {
      calls.push({ url: String(url), init });
      if (String(url).endsWith('/events')) return new Response(frame(), { headers: { 'Content-Type': 'text/event-stream' } });
      return Response.json(reads++ ? { ...snapshot(1), state: 'CLOSED' } : snapshot());
    }) as typeof fetch,
  });
  assert.equal(states.at(-1), 'closed');
  assert.equal(snapshots.at(-1)?.state, 'CLOSED');
  assert.equal(calls.length, 3);
  for (const call of calls) {
    assert.ok(call.url.startsWith(`/api/runs/${id}`)); assert.ok(!call.url.includes(readToken));
    assert.equal((call.init!.headers as Record<string, string>).Authorization, `Bearer ${readToken}`);
    assert.equal(call.init!.redirect, 'error'); assert.equal(call.init!.credentials, 'omit');
  }
  assert.equal((calls[1].init!.headers as Record<string, string>)['Last-Event-ID'], '0');
});
test('403 fails closed without retrying or leaking server content / token', async () => {
  let calls = 0; let message = '';
  await followRun({ runId: id, token: readToken, signal: new AbortController().signal,
    onData: state => assert.equal(state.snapshot, null),
    onConnection: (_, error) => { message = error ?? ''; },
    fetcher: (async () => { calls++; return new Response('secret server diagnostics', { status: 403 }); }) as typeof fetch,
  });
  assert.equal(calls, 1); assert.match(message, /denied/); assert.ok(!message.includes('secret')); assert.ok(!message.includes(readToken));
});
test('wrong-run snapshot fails closed and never opens a stream', async () => {
  let calls = 0; let errorMessage = '';
  await followRun({ runId: id, token: readToken, signal: new AbortController().signal,
    onData: () => assert.fail('Wrong run must not display'), onConnection: (_, error) => { errorMessage = error ?? ''; },
    fetcher: (async () => { calls++; return Response.json({ ...snapshot(), run_id: '22222222-2222-4222-8222-222222222222' }); }) as typeof fetch,
  });
  assert.equal(calls, 1); assert.match(errorMessage, /another run/);
});
test('metric display requires units, timestamp, source and provenance; heartbeat staleness is explicit', () => {
  const valid = { name: 'p95', value: 42, unit: 'ms', occurred_at: stamp, source: 'worker', provenance: 'MEASURED' };
  assert.equal(metricSamples({ ...snapshot(), metrics: [valid, { value: 100 }, { ...valid, value: Infinity }] }).length, 1);
  assert.equal(stale(stamp, Date.parse(stamp) + 6_001), true);
  assert.equal(stale(stamp, Date.parse(stamp) + 5_000), false);
  assert.equal(stale(null, Date.now()), true);
});
