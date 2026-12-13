import test from 'node:test';
import assert from 'node:assert/strict';
import { parseRunReadToken } from '../src/readToken.ts';
import { emptyRun, followRun } from '../src/stream.ts';
import type { RunState } from '../src/stream.ts';
import type { Snapshot, RunEvent } from '../src/contracts.ts';

const id = 'abcdef01-1111-4111-8111-111111111111';
const other = '22222222-2222-4222-8222-222222222222';
const token = (run = id, expiry = Math.floor(Date.now() / 1_000) + 300) => `lbr1.${run}.${expiry}.${'a'.repeat(64)}`;
const snapshot = (seq = 0, run = id): Snapshot => ({ run_id: run, scenario_id: 'flex-swap-v1', state: 'OBSERVE',
  interrupted: false, resumed: false, latest_seq: seq, workers: [], offers: [], agreement: null,
  workloads: [], ledger: null, collateral: null, metrics: [], error: null });
const event = (seq: number): RunEvent => ({ schema_version: 1, run_id: id, seq, type: 'run.created',
  occurred_at: new Date().toISOString(), source: 'control', provenance: 'CONFIGURED', payload: {} });
const frame = (seq: number) => `id: ${seq}\nevent: run.created\ndata: ${JSON.stringify(event(seq))}\n\n`;

test('scope and expiry parsing rejects static, cross-run, malformed and expired inputs without echoing secrets', () => {
  const valid = token();
  assert.equal(parseRunReadToken(` ${valid} `, id.toUpperCase()).runId, id);
  assert.throws(() => parseRunReadToken(valid, other), /another run/);
  assert.throws(() => parseRunReadToken(token(id, 100), id, 100_000), /expired/);
  assert.throws(() => parseRunReadToken(valid, 'not-a-run'), /UUID/);
  for (const input of ['privileged-admin-value', 'static-ui-value', valid.replace('lbr1', 'lbr2'), valid + '\nsecret', valid.slice(0, -1)]) {
    assert.throws(() => parseRunReadToken(input, id), error => error instanceof Error && !error.message.includes(input));
  }
});

test('rejected credentials make no request, and denied replacements clear retained run data', async () => {
  for (const input of ['legacy-admin', token(other), token(id, 100)]) {
    let requests = 0;
    await followRun({ runId: id, token: input, signal: new AbortController().signal,
      onData: () => assert.fail('No data from a locally rejected credential'), onConnection: () => {},
      fetcher: (async () => { requests++; throw new Error('Must not send'); }) as typeof fetch });
    assert.equal(requests, 0);
  }
  let data: RunState | undefined; const connections: string[] = [];
  await followRun({ runId: id, token: token(), signal: new AbortController().signal,
    initialState: { snapshot: snapshot(3), events: [event(3)], cursor: 3 },
    onData: state => { data = state; }, onConnection: state => connections.push(state),
    fetcher: (async () => new Response('private diagnostics', { status: 403 })) as typeof fetch });
  assert.deepEqual(data, emptyRun()); assert.equal(connections.at(-1), 'error');
});

test('expiry stops an active stream without retry; fresh token resumes retained cursor without duplicate history', async () => {
  let retained = emptyRun(); let reads = 0; let requests = 0; let cancelled = false;
  const connections: string[] = [];
  // A referenced timer keeps Node alive while AbortSignal.timeout closes the pending stream.
  const keepAlive = setTimeout(() => {}, 3_000);
  try {
    await followRun({ runId: id, token: token(id, Math.floor(Date.now() / 1_000) + 2), signal: new AbortController().signal,
      onData: state => { retained = state; }, onConnection: state => connections.push(state),
      fetcher: (async (url: string | URL | Request, init?: RequestInit) => {
        requests++;
        if (!String(url).endsWith('/events')) return Response.json(snapshot(reads++ ? 1 : 0));
        return new Response(new ReadableStream<Uint8Array>({ start(controller) {
          controller.enqueue(new TextEncoder().encode(frame(1)));
          init!.signal!.addEventListener('abort', () => { cancelled = true; controller.error(new DOMException('aborted', 'AbortError')); }, { once: true });
        } }), { headers: { 'Content-Type': 'text/event-stream' } });
      }) as typeof fetch });
  } finally { clearTimeout(keepAlive); }
  assert.equal(connections.at(-1), 'expired'); assert.equal(cancelled, true); assert.equal(requests, 3);
  assert.equal(retained.cursor, 1); assert.equal(retained.events.length, 1);

  const fresh = token(); let cursor = ''; const urls: string[] = [];
  await followRun({ runId: id, token: fresh, signal: new AbortController().signal, initialState: retained,
    onData: state => { retained = state; }, onConnection: state => connections.push(state),
    fetcher: (async (url: string | URL | Request, init?: RequestInit) => {
      urls.push(String(url)); assert.equal((init!.headers as Record<string, string>).Authorization, `Bearer ${fresh}`);
      if (String(url).endsWith('/events')) {
        cursor = (init!.headers as Record<string, string>)['Last-Event-ID'];
        return new Response(frame(1) + frame(2), { headers: { 'Content-Type': 'text/event-stream' } });
      }
      return Response.json({ ...snapshot(2), state: 'CLOSED' });
    }) as typeof fetch });
  assert.equal(cursor, '1'); assert.deepEqual(retained.events.map(item => item.seq), [1, 2]);
  assert.equal(connections.at(-1), 'closed');
  assert.ok(urls.every(url => !url.includes(fresh) && !url.includes('read-token')));
});

test('switching runs cannot carry prior-run snapshots or cursors', async () => {
  let cursor = ''; let displayed: RunState | undefined;
  await followRun({ runId: other, token: token(other), signal: new AbortController().signal,
    initialState: { snapshot: snapshot(10), cursor: 10, events: [event(10)] },
    onData: state => { displayed = state; }, onConnection: () => {},
    fetcher: (async (url: string | URL | Request, init?: RequestInit) => {
      if (String(url).endsWith('/events')) {
        cursor = (init!.headers as Record<string, string>)['Last-Event-ID'];
        return new Response('', { headers: { 'Content-Type': 'text/event-stream' } });
      }
      return Response.json({ ...snapshot(0, other), state: 'CLOSED' });
    }) as typeof fetch });
  assert.equal(cursor, '0'); assert.equal(displayed?.snapshot?.run_id, other); assert.deepEqual(displayed?.events, []);
});

test('snapshot-covered backfill avoids request amplification; a newer event still reconciles canonically', async () => {
  let reads = 0; let streamReads = 0; let observed = emptyRun();
  await followRun({ runId: id, token: token(), signal: new AbortController().signal,
    onData: state => { observed = state; assert.ok(state.snapshot!.latest_seq >= state.cursor); }, onConnection: () => {},
    fetcher: (async (url: string | URL | Request) => {
      if (String(url).endsWith('/events')) {
        streamReads++;
        return new Response(Array.from({ length: 266 }, (_, index) => frame(index + 1)).join(''), { headers: { 'Content-Type': 'text/event-stream' } });
      }
      const latest = reads++ ? { ...snapshot(266), state: 'CLOSED' as const } : { ...snapshot(265), state: 'BUYER_RUNNING' as const };
      return Response.json(latest);
    }) as typeof fetch });
  assert.equal(reads, 2); assert.equal(streamReads, 1);
  assert.equal(observed.cursor, 266); assert.equal(observed.snapshot?.state, 'CLOSED');
  assert.equal(observed.events.length, 200); assert.equal(observed.events[0].seq, 67);
});
