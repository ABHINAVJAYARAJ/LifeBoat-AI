import test from 'node:test';
import assert from 'node:assert/strict';
import { DemoStartError, readOperatorHealth, startDemo } from '../src/demo.ts';

const runId = '12345678-1234-1234-1234-123456789abc';
const expires = Math.floor(Date.now() / 1000) + 300;
const credential = { run_id: runId, token: `lbr1.${runId}.${expires}.${'a'.repeat(64)}`, expires_at: new Date(expires * 1000).toISOString() };

test('operator start sends exactly one bodyless credential-free POST and returns only scoped observer data', async () => {
  let calls = 0;
  const result = await startDemo(new AbortController().signal, (async (url, options) => {
    calls++;
    assert.equal(url, '/api/demo/runs');
    assert.equal(options?.method, 'POST');
    assert.equal(options?.body, undefined);
    assert.equal(options?.credentials, 'omit');
    assert.equal(options?.redirect, 'error');
    assert.equal(options?.cache, 'no-store');
    assert.equal(new Headers(options?.headers).get('Authorization'), null);
    assert.ok(options?.signal instanceof AbortSignal);
    return Response.json(credential, { status: 201 });
  }) as typeof fetch);
  assert.equal(calls, 1);
  assert.deepEqual(result, { runId, token: credential.token, expiresAt: expires * 1000 });
});

test('active-run conflicts, disabled runners and refusals have explicit recovery without server-body disclosure', async () => {
  for (const [status, recovery] of [[409, 'observe'], [404, 'retry'], [501, 'retry'], [401, 'retry'], [403, 'retry'], [500, 'observe'], [503, 'observe'], [200, 'observe']] as const) {
    let calls = 0;
    await assert.rejects(startDemo(new AbortController().signal, (async () => {
      calls++;
      return new Response('privileged-secret-from-server', { status });
    }) as typeof fetch), (error: unknown) => {
      assert.ok(error instanceof DemoStartError);
      assert.equal(error.recovery, recovery);
      assert.doesNotMatch(error.message, /privileged-secret/);
      return true;
    });
    assert.equal(calls, 1);
  }
});

test('ambiguous network results and invalid credentials never auto-retry or disclose credentials', async () => {
  const responses = [
    () => { throw new Error('privileged-secret-in-network-error'); },
    () => new Response('privileged-secret-invalid-json', { status: 201 }),
    () => Response.json({ ...credential, run_id: '87654321-1234-1234-1234-123456789abc' }, { status: 201 }),
    () => Response.json({ ...credential, token: 'privileged-secret-not-a-read-token' }, { status: 201 }),
    () => Response.json({ ...credential, expires_at: new Date((expires + 1) * 1000).toISOString() }, { status: 201 }),
    () => Response.json({ ...credential, token: `lbr1.${runId}.1.${'a'.repeat(64)}` }, { status: 201 }),
    () => Response.json({ run_id: runId }, { status: 201 }),
  ];
  for (const response of responses) {
    let calls = 0;
    await assert.rejects(startDemo(new AbortController().signal, (async () => { calls++; return response(); }) as typeof fetch), (error: unknown) => {
      assert.ok(error instanceof DemoStartError);
      assert.equal(error.recovery, 'observe');
      assert.doesNotMatch(error.message, /privileged-secret|lbr1\./);
      return true;
    });
    assert.equal(calls, 1);
  }
});

test('chain mode is read without credentials from health; missing, invalid and unreachable configuration stays unknown', async () => {
  for (const mode of ['simulated', 'local_validator', 'devnet', 'mainnet', 'offline', undefined]) {
    const health = await readOperatorHealth(new AbortController().signal, (async (url, options) => {
      assert.equal(url, '/api/health');
      assert.equal(options?.credentials, 'omit');
      assert.equal(new Headers(options?.headers).get('Authorization'), null);
      return Response.json({ status: 'ok', settlement_mode: mode });
    }) as typeof fetch);
    assert.equal(health.available, true);
    assert.equal(health.settlementMode, mode === 'simulated' || mode === 'local_validator' || mode === 'devnet' ? mode : null);
  }
  for (const response of [() => new Response('', { status: 503 }), () => { throw new Error('offline'); }]) {
    assert.deepEqual(await readOperatorHealth(new AbortController().signal, (async () => response()) as typeof fetch), { available: false, settlementMode: null });
  }
});
