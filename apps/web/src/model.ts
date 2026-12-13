import type { Snapshot } from './contracts.ts';

export const short = (value: string | null | undefined) => value ? `${value.slice(0, 6)}…${value.slice(-4)}` : 'Unknown';
export const time = (value: string | null | undefined) => value && Number.isFinite(Date.parse(value)) ?
  new Date(value).toLocaleTimeString('en-GB', { timeZone: 'UTC', hour12: false }) : '—';
export const stale = (value: string | null | undefined, now: number, ttl = 6_000) =>
  !value || !Number.isFinite(Date.parse(value)) || now - Date.parse(value) > ttl;

/** G1 does not freeze metric payloads. Show only self-described samples, not guessed units. */
export function metricSamples(snapshot: Snapshot | null) {
  return (snapshot?.metrics ?? []).flatMap(metric => {
    if (typeof metric.name !== 'string' || typeof metric.value !== 'number' || !Number.isFinite(metric.value) ||
      typeof metric.unit !== 'string' || typeof metric.occurred_at !== 'string' ||
      !Number.isFinite(Date.parse(metric.occurred_at)) || typeof metric.source !== 'string' ||
      !['MEASURED', 'PUBLIC_QUOTE', 'CONFIGURED', 'REPLAY', 'UNKNOWN'].includes(String(metric.provenance))) return [];
    return [{ name: metric.name, value: metric.value, unit: metric.unit, occurred_at: metric.occurred_at,
      source: metric.source, provenance: String(metric.provenance) }];
  });
}
