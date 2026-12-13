/** Public teaching scenario. Never use these values as live controller evidence. */
export const storySteps = [
  { label: 'Scarcity', title: 'The capacity exists. Access doesn’t.', caption: 'An urgent analysis needs CPU capacity now. The suitable slot is already running a research job. Buying more capacity at short notice can be expensive.' },
  { label: 'Negotiate', title: 'Make flexibility worth something.', caption: 'An AI negotiator proposes compensation and a later slot for the researcher. Budget, deadline and consent rules must all pass before an exchange can happen.' },
  { label: 'Exchange', title: 'Save the work. Share the slot.', caption: 'The research job saves its progress before giving up capacity. The urgent buyer gets the current slot; the researcher keeps a compatible later slot.' },
  { label: 'Verify', title: 'Only checked work counts.', caption: 'An independent verifier checks the calculation results. Accepted work earns payment. Invalid results and duplicate receipts cannot inflate the bill.' },
  { label: 'Restore', title: 'Continue, instead of starting over.', caption: 'The research job returns to its saved checkpoint. Matching state fingerprints check that progress survived, so the job can finish rather than restart.' },
  { label: 'Settle', title: 'Everyone paid. Nothing wasted.', caption: 'Solana escrow allocates the provider payment, researcher compensation and platform fee. The buyer gets the unspent balance back. Inspect genuine recorded transactions below.' },
] as const;

export const example = {
  budget: 50_000_000n, provider: 12_000_000n, researcher: 15_000_000n,
  fee: 3_000_000n, refund: 20_000_000n, alternative: 60_000_000n, futureSlotValue: 8_000_000n,
} as const;
export const cashCost = example.provider + example.researcher + example.fee;
export const cashSaving = example.alternative - cashCost;
export const economicSaving = cashSaving - example.futureSlotValue;
export const testTokens = (amount: bigint) => (amount / 1_000_000n).toString();

/** Historical links supplied by Principal Engineer. Separate from the current tour and live ledger. */
export const recordedEvidence = [
  { label: '100-calculation settlement', detail: 'Recorded controller-driven run', url: 'https://explorer.solana.com/tx/2EdhpWL3bpJF1naTadFK1LKMSmUBe6DRm1K5LVPs7DE61rmyAsYJPDrop63cewZdzkq5fJpiL7jQqBScxAqZfFwk?cluster=devnet' },
  { label: '1,000-receipt escrow benchmark', detail: 'Test receipts · not workload execution', url: 'https://explorer.solana.com/tx/5j6VYMdTk4Y1mai4DsdvznaddEBzBnRcTRm9NEC7vWnZGLc32UCfD6KH4WP8dPa6wZYGyom5sDhAaYu1qKK2fog2?cluster=devnet' },
  { label: 'Solana programme', detail: 'Deployed on Devnet', url: 'https://explorer.solana.com/address/DLJakY5aPt25HH2PZorWzYVLACr7cx1VFYFfSQaQte5H?cluster=devnet' },
] as const;
