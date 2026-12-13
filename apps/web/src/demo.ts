import { parseRunReadToken } from './readToken.ts';
import type { RunReadToken } from './readToken.ts';

export class DemoStartError extends Error {
  readonly recovery: 'retry' | 'observe';
  constructor(message: string, recovery: 'retry' | 'observe') { super(message); this.recovery = recovery; }
}

export interface OperatorHealth {
  available: boolean;
  settlementMode: 'simulated' | 'local_validator' | 'devnet' | null;
}

/** Configuration is reported by /health, never guessed from the selected scenario. */
export async function readOperatorHealth(signal: AbortSignal, fetcher: typeof fetch = fetch): Promise<OperatorHealth> {
  try {
    const response = await fetcher('/api/health', { credentials: 'omit', cache: 'no-store', redirect: 'error',
      headers: { Accept: 'application/json' }, signal: AbortSignal.any([signal, AbortSignal.timeout(5_000)]) });
    if (!response.ok) return { available: false, settlementMode: null };
    const body: unknown = await response.json();
    const mode = body && typeof body === 'object' && !Array.isArray(body) ? (body as Record<string, unknown>).settlement_mode : null;
    return { available: true, settlementMode: mode === 'simulated' || mode === 'local_validator' || mode === 'devnet' ? mode : null };
  } catch { return { available: false, settlementMode: null }; }
}

const uncertain = () => new DemoStartError(
  'The start result is unknown; a run may already be active. Follow the existing run with an operator-issued read token. No automatic retry was made.',
  'observe',
);

/** Local operator gateway only. No body, admin credential, signing key or automatic retry. */
export async function startDemo(signal: AbortSignal, fetcher: typeof fetch = fetch): Promise<RunReadToken> {
  let response: Response;
  try {
    response = await fetcher('/api/demo/runs', { method: 'POST', credentials: 'omit', cache: 'no-store',
      redirect: 'error', headers: { Accept: 'application/json' },
      signal: AbortSignal.any([signal, AbortSignal.timeout(15_000)]) });
  } catch { throw uncertain(); }
  if (response.status === 409) throw new DemoStartError(
    'A demonstration is already active. Follow that run with an operator-issued read token; no second run was started.', 'observe');
  if ([404, 501].includes(response.status)) throw new DemoStartError(
    'The local demo runner is unavailable. Start the platform with make demo, or follow an existing run.', 'retry');
  if ([401, 403].includes(response.status)) throw new DemoStartError(
    'Operator start was refused. Use the local loopback demo platform or follow an existing run. Do not enter admin credentials.', 'retry');
  if (response.status !== 201) throw uncertain();
  try {
    const body: unknown = await response.json();
    if (!body || typeof body !== 'object' || Array.isArray(body)) throw uncertain();
    const { run_id, token, expires_at } = body as Record<string, unknown>;
    if (typeof run_id !== 'string' || typeof token !== 'string' || typeof expires_at !== 'string') throw uncertain();
    const credential = parseRunReadToken(token, run_id);
    if (Date.parse(expires_at) !== credential.expiresAt) throw uncertain();
    return credential;
  } catch { throw uncertain(); }
}
