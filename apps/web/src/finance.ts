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
export function settlementDescription(ledger: Ledger | null, replay: boolean): string {
  if (replay) return 'Replay allocations only. No funds moved.';
  if (!ledger) return 'No ledger reported. Funding and payments are unknown.';
  if (ledger.settlement_mode === 'simulated') return 'Simulated allocations only. No on-chain payment evidenced.';
  if (ledger.chain_status === 'pending') return 'Transaction pending. Allocations are not confirmed payments.';
  if (ledger.chain_status === 'failed') return 'Transaction failed. Allocations are not confirmed payments.';
  if (['confirmed', 'finalized'].includes(ledger.chain_status) && ledger.tx_signature)
    return `Controller reports ${ledger.chain_status} settlement. Inspect transaction evidence.`;
  return 'Ledger allocations only. No confirmed transaction reported.';
}
export function explorer(ledger: Ledger | null, replay: boolean, configuredMode: string | null): string | null {
  if (replay || configuredMode !== 'devnet' || !ledger || ledger.settlement_mode !== 'devnet' || ledger.network_id !== 1 ||
      !['confirmed', 'finalized'].includes(ledger.chain_status) ||
      !ledger.tx_signature || !/^[1-9A-HJ-NP-Za-km-z]{64,88}$/.test(ledger.tx_signature)) return null;
  return `https://explorer.solana.com/tx/${encodeURIComponent(ledger.tx_signature)}?cluster=devnet`;
}
