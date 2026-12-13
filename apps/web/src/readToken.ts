export interface RunReadToken { runId: string; token: string; expiresAt: number }

/** Read public scope/expiry only. The controller, not the browser, verifies the HMAC. */
export function parseRunReadToken(input: string, requestedRun: string, now = Date.now()): RunReadToken {
  const runId = requestedRun.trim().toLowerCase();
  if (!/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/.test(runId))
    throw new Error('Enter a valid run UUID.');
  const token = input.trim();
  const parts = /^lbr1\.([0-9a-f-]{36})\.([0-9]{1,12})\.([0-9a-f]{64})$/.exec(token);
  if (!parts) throw new Error('Paste an operator-issued lbr1 run read token. Admin and legacy UI credentials are not accepted.');
  if (parts[1] !== runId) throw new Error('This read token belongs to another run. Ask the operator for the selected run.');
  const expiresAt = Number(parts[2]) * 1_000;
  if (expiresAt <= now) throw new Error('Read token expired. Ask the operator for a fresh token.');
  return { runId, token, expiresAt };
}
