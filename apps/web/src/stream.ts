import { parseEvent, parseSnapshot } from './contracts.ts';
import type { RunEvent, Snapshot } from './contracts.ts';
import { parseRunReadToken } from './readToken.ts';

export class HttpError extends Error {
  readonly status: number;
  constructor(status: number) {
    super(status === 403 || status === 401 ? 'Read access denied. Ask the operator for a fresh run read token.' :
      status === 404 ? 'Run not found. Check its identifier.' :
      status === 501 ? 'This endpoint is not implemented by the connected controller.' : `Controller request failed (${status}).`);
    this.status = status;
  }
}

export type Connection = 'connecting' | 'following' | 'reconnecting' | 'stale' | 'closed' | 'error' | 'expired';
export interface RunState {
  snapshot: Snapshot | null; events: RunEvent[]; cursor: number;
}
export const emptyRun = (): RunState => ({ snapshot: null, events: [], cursor: 0 });
export function receiveEvent(state: RunState, event: RunEvent): RunState {
  if (state.snapshot && event.run_id !== state.snapshot.run_id) throw new Error('Event belongs to another run.');
  if (event.seq <= state.cursor) return state;
  if (event.seq !== state.cursor + 1) throw new Error('Event sequence gap; snapshot reconciliation required.');
  return { ...state, cursor: event.seq, events: [...state.events.slice(-199), event] };
}
export function receiveSnapshot(state: RunState, snapshot: Snapshot): RunState {
  if (state.snapshot && state.snapshot.run_id !== snapshot.run_id) throw new Error('Snapshot belongs to another run.');
  if (state.snapshot && snapshot.latest_seq < state.snapshot.latest_seq) throw new Error('Controller snapshot moved backwards.');
  return { ...state, snapshot };
}

/** Incremental SSE parser. Handles split UTF-8, CRLF, comments and multiline data. */
export async function* readSSE(stream: ReadableStream<Uint8Array>): AsyncGenerator<RunEvent> {
  const reader = stream.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  let lines: string[] = [];
  let eventId = '';
  let eventType = '';
  let frameSize = 0;
  try {
    while (true) {
      const { value, done } = await reader.read();
      buffer += decoder.decode(value, { stream: !done });
      let index: number;
      while ((index = buffer.indexOf('\n')) >= 0) {
        const line = buffer.slice(0, index).replace(/\r$/, '');
        buffer = buffer.slice(index + 1);
        frameSize += line.length;
        if (frameSize > 1_048_576) throw new Error('Event frame exceeds the display safety limit.');
        if (line === '') {
          if (lines.length) {
            const event = parseEvent(JSON.parse(lines.join('\n')));
            if (eventId !== String(event.seq) || eventType !== event.type) throw new Error('SSE envelope does not match event id or type.');
            yield event;
          }
          lines = []; eventId = ''; eventType = ''; frameSize = 0;
        } else if (!line.startsWith(':')) {
          const separator = line.indexOf(':');
          const field = separator < 0 ? line : line.slice(0, separator);
          const data = separator < 0 ? '' : line.slice(separator + 1).replace(/^ /, '');
          if (field === 'data') lines.push(data);
          if (field === 'id') eventId = data;
          if (field === 'event') eventType = data;
        }
      }
      if (buffer.length > 1_048_576) throw new Error('Event line exceeds the display safety limit.');
      // An unfinished event at EOF is discarded, never treated as confirmed.
      if (done) break;
    }
  } finally { await reader.cancel().catch(() => {}); reader.releaseLock(); }
}

const wait = (ms: number, signal: AbortSignal) => new Promise<void>((resolve, reject) => {
  if (signal.aborted) { reject(signal.reason); return; }
  const abort = () => { clearTimeout(timer); reject(signal.reason); };
  const timer = setTimeout(() => { signal.removeEventListener('abort', abort); resolve(); }, ms);
  signal.addEventListener('abort', abort, { once: true });
});

export async function followRun(options: {
  runId: string; token: string; signal: AbortSignal;
  onData: (state: RunState) => void;
  onConnection: (connection: Connection, error?: string) => void;
  fetcher?: typeof fetch;
  initialState?: RunState;
}) {
  const { onData, onConnection, fetcher = fetch } = options;
  const externalSignal = options.signal;
  // UUID identity is case-insensitive; controller storage uses canonical lowercase.
  const runId = options.runId.toLowerCase();
  if (!/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(runId)) {
    onConnection('error', 'Enter a valid run UUID.'); return;
  }
  let credential;
  try { credential = parseRunReadToken(options.token, runId); }
  catch (error) { onConnection('error', (error as Error).message); return; }
  const token = credential.token;
  const expirySignal = AbortSignal.timeout(Math.max(0, Math.min(credential.expiresAt - Date.now(), 2_147_483_647)));
  const signal = AbortSignal.any([externalSignal, expirySignal]);
  const expired = () => {
    if (expirySignal.aborted || Date.now() >= credential.expiresAt) {
      onConnection('expired', 'Read token expired. Snapshot retained; replace the token to resume updates.'); return true;
    }
    return false;
  };
  // Token replacement resumes one run's retained history, never another run's data.
  let state = options.initialState?.snapshot?.run_id === runId ? options.initialState : emptyRun();
  let retry = 0;
  const request = async (path: string, headers: Record<string, string> = {}, requestSignal = signal) => {
    if (Date.now() >= credential.expiresAt) throw new Error('Read token expired.');
    const response = await fetcher(`/api/runs/${encodeURIComponent(runId)}${path}`, {
      headers: { Authorization: `Bearer ${token}`, ...headers }, signal: requestSignal,
      cache: 'no-store', redirect: 'error', credentials: 'omit',
    });
    signal.throwIfAborted();
    if (!response.ok) { await response.body?.cancel(); throw new HttpError(response.status); }
    return response;
  };
  const reconcile = async () => {
    const response = await request('', { Accept: 'application/json' }, AbortSignal.any([signal, AbortSignal.timeout(10_000)]));
    const snapshot = parseSnapshot(await response.json());
    signal.throwIfAborted();
    if (snapshot.run_id !== runId) throw new Error('Snapshot belongs to another run.');
    state = receiveSnapshot(state, snapshot);
    onData(state);
  };
  while (!signal.aborted) {
    try {
      onConnection(retry ? 'reconnecting' : 'connecting');
      await reconcile();
      // Reconcile before resuming the stream; never patch untyped payloads into state.
      const streamController = new AbortController();
      const streamSignal = AbortSignal.any([signal, streamController.signal]);
      let lastBytes = Date.now();
      const heartbeat = setInterval(() => {
        if (Date.now() - lastBytes > 30_000) streamController.abort(new Error('Event stream is stale.'));
      }, 5_000);
      try {
        const response = await request('/events', { Accept: 'text/event-stream', 'Last-Event-ID': String(state.cursor) }, streamSignal);
        if (!response.headers.get('content-type')?.includes('text/event-stream') || !response.body) throw new Error('Controller did not return an event stream.');
        const activity = new TransformStream<Uint8Array, Uint8Array>({ transform(chunk, controller) {
          lastBytes = Date.now(); controller.enqueue(chunk);
        } });
        onConnection('following');
        for await (const event of readSSE(response.body.pipeThrough(activity))) {
          if (event.run_id !== runId) throw new Error('Event belongs to another run.');
          if (event.seq <= state.cursor) continue;
          if (event.seq !== state.cursor + 1) {
            onConnection('reconnecting', 'Sequence gap detected. Reconciled from the controller snapshot.');
            await reconcile();
            // Missing events stay missing. Resume from the authoritative watermark.
            if (state.snapshot!.latest_seq < event.seq) throw new Error('Snapshot has not caught up to the event stream.');
            state = { ...state, cursor: state.snapshot!.latest_seq };
            onData(state);
            break;
          }
          state = receiveEvent(state, event);
          // The initial/reconnect snapshot already covers persisted backfill.
          // Only newer events need another canonical read; payloads never patch state.
          if (state.snapshot!.latest_seq < event.seq) await reconcile();
          else onData(state);
          if (state.snapshot!.latest_seq < event.seq) throw new Error('Snapshot has not caught up to the event stream.');
          onConnection('following');
        }
      } finally { clearInterval(heartbeat); streamController.abort(); }
      if (['CLOSED', 'REJECTED'].includes(state.snapshot?.state ?? '')) { onConnection('closed'); return; }
      throw new Error('Event stream ended. Reconnecting without assuming completion.');
    } catch (error) {
      if (externalSignal.aborted) return;
      if (expired()) return;
      const message = error instanceof Error ? error.message : 'Controller unavailable.';
      if (error instanceof HttpError && error.status < 500) { onData(emptyRun()); onConnection('error', message); return; }
      if (!(error instanceof TypeError) && !(error instanceof HttpError) &&
        /contract|another run|does not match|moved backwards|safety limit/.test(message)) { onConnection('error', message); return; }
      onConnection('stale', message);
      try { await wait(Math.min(1_000 * 2 ** retry++, 15_000), signal); } catch { if (!externalSignal.aborted) expired(); return; }
    }
  }
}
