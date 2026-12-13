import type { Ledger } from './contracts.ts';

// Six decimals are a display convention for the G1 illustrative mint only.
// Every calculation stays in integer base units; the exact amount is inspectable.
export function money(value: string | bigint | null | undefined): string {
  if (value === null || value === undefined) return '—';
  const amount = BigInt(value);
  const fraction = (amount % 1_000_000n).toString().padStart(6, '0');
  return `${(amount / 1_000_000n).toLocaleString('en-US')}.${fraction.slice(0, 2)}${fraction.slice(2).replace(/0+$/, '')}`;
}
export function balance(ledger: Ledger) {
  const allocations = [ledger.provider_payable_base_units, ledger.seller_payable_base_units,
    ledger.fee_payable_base_units, ledger.refund_base_units, ledger.remaining_locked_base_units].map(BigInt);
  return allocations.reduce((a, b) => a + b, 0n) === BigInt(ledger.escrow_base_units);
}
export function explorer(ledger: Ledger | null, replay: boolean): string | null {
  if (replay || !ledger || ledger.settlement_mode !== 'devnet' || ledger.network_id !== 1 ||
      !['confirmed', 'finalized'].includes(ledger.chain_status) ||
      !ledger.tx_signature || !/^[1-9A-HJ-NP-Za-km-z]{64,88}$/.test(ledger.tx_signature)) return null;
  return `https://explorer.solana.com/tx/${encodeURIComponent(ledger.tx_signature)}?cluster=devnet`;
}
