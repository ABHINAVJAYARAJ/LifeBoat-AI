# Escrow programme (`lifeboat_escrow`)

An Anchor programme that holds a buyer's escrow in a programme-owned SPL token vault and pays the provider, the seller, the platform and the buyer according to `docs/settlement-terms.md`, on evidence it verifies itself. Tested on a local `solana-test-validator` only. It has not been deployed to Devnet or any public network, has not been audited, and has had no independent review yet.

- Programme: `programs/lifeboat_escrow` (Rust, Anchor 1.2.2, legacy SPL Token only).
- Python adapter: `packages/chain/python/lifeboat_chain` (instruction builders, account decoding, journalled submission).
- Tests: `tests/chain` (real validator) and `programs/lifeboat_escrow/tests` (host, golden vectors).
- Evidence: `docs/evidence/escrow-programme.md`.

## What it enforces

| Instruction | Who can call | Evidence checked on-chain | Effect |
|---|---|---|---|
| `configure` | programme upgrade authority | signer equals the upgrade authority in the programme-data account | sets the platform fee wallet |
| `open` | buyer (pays rent) | canonical terms bytes: programme id, mint, economics bounds, `max_units × rate + seller_comp + fee_cap ≤ escrow`, bond covers both claim caps, deadline order; stores `SHA-256(terms)` | creates the agreement PDA and its empty vault; state Draft |
| `confirm_party` | anyone | Ed25519-verified seller consent, provider consent, or provider enrolment grant | marks one declared key as confirmed |
| `fund_bond` | provider wallet | provider confirmed; before the funding deadline | moves exactly `bond_base_units` into a separate bond vault |
| `fund` | buyer wallet | all three keys confirmed; bond present when the terms require one; before the funding deadline | moves exactly `escrow_base_units` into the vault; Funded |
| `accept_release` | anyone | stop ack signed by the seller worker key, or lease revocation signed by the provider key, for the current slot and epoch | seller compensation becomes owed; Active |
| `accept_meter` | anyone | receipt rule below | raises the accepted unit count |
| `confirm_resume` | anyone | resume ack signed by the seller worker key, naming the same checkpoint hash as the accepted stop or revocation, dated on or before the resume deadline | platform fee becomes payable |
| `settle` | anyone, or buyer and provider together | timing rule below | freezes the four amounts owed; Settling |
| `payout` | anyone | destination token account is owned by the recorded wallet; amount not already paid | pays one recipient once; Closed when all are paid |
| `expire_refund` | anyone, or with the seller's signature | never interrupted and the handover window has passed, or the seller waives | returns the whole escrow to the buyer; Closed |
| `return_bond` | anyone | agreement is Settling or Closed | returns the bond to the provider wallet |

"Anyone" means the transaction's fee payer needs no authority: the instruction can only do what the signed evidence and the stored terms allow, and money only moves to the recorded wallets. That lets the controller, or any party, submit evidence and trigger payouts without holding a key that can redirect funds.

State machine: `Draft → Funded → Active → Settling → Closed`, with `Draft → Closed` (never funded) and `Funded → Closed` (full refund). There is no path from Active to a full refund and no path from a refunded agreement to settlement, which is what excludes a settle/refund race.

### Receipt rule (`accept_meter`)

A receipt is accepted only when all of these hold:

1. The instruction immediately before it is a native Ed25519 verification of exactly these bytes, with key, signature and message all inside that instruction, and the key equals the terms' `verifier_id`.
2. Network, programme id, agreement id and `terms_hash` equal the agreement's.
3. Provider id, buyer id and slot id equal the terms'.
4. `lease_epoch` is above the epoch the seller was stopped at and not below the highest epoch already accepted. After a failover the new lease has a higher epoch; older epochs are then rejected and the count carries over.
5. `sequence` is strictly above the last accepted sequence.
6. `cumulative_accepted_units` is strictly above the accepted count and at most `max_units`.
7. `job_id` differs from the last accepted receipt's.
8. `issued_at ≤ expires_at`, issued no more than 60 s ahead of the cluster clock, not expired, and the agreement's own expiry plus dispute window has not passed.

The provider is paid `accepted × rate` on the highest accepted count only, once. Uniqueness of every job id stays in the verifier's ledger; the chain cannot hold that set.

### Wallets and keys the terms do not carry

The terms name the buyer, seller and provider by UUID. The buyer declares three keys at `open`, and `fund` is refused until each is confirmed:

| Declared key | Confirmed by | Used for |
|---|---|---|
| seller wallet | seller consent (role 2) over this `terms_hash`, signed by that key | owner of the seller compensation account; may waive |
| provider wallet | provider consent (role 3) over this `terms_hash`, signed by that key | owner of the provider payout and bond accounts; signs lease revocations |
| seller worker key | unexpired enrolment grant for that worker key, signed by the confirmed provider key for the terms' provider | signs stop and resume acks |

A consent is accepted only if it does not expire before the funding deadline, so funding never rests on a lapsed consent.

The fee wallet is not caller-supplied: it is copied from the config account at `open`. The buyer wallet is the `open` signer and is part of the agreement address.

### When `settle` is allowed

- after `expires_at + dispute_window_secs`, by anyone; or
- once resumption is final (confirmed, or `resume_deadline + dispute_window_secs` has passed) and either the accepted count has reached `max_units`, or the buyer and the provider both sign.

The split is the one in `docs/settlement-terms.md`, computed with checked integer arithmetic and required to sum to the deposit.

## Submitting transactions without double-paying

`EscrowClient.submit(key, instructions, payer, signers)` writes the signed transaction to a SQLite journal before sending it. After a timeout, a lost response or a restart, `submit` or `reconcile` with the same key looks the signature up on the node and re-sends the same bytes if needed (the cluster deduplicates by signature). A new transaction is signed only when the node has never seen the old signature and the block height is past the old transaction's `lastValidBlockHeight`. Outcomes: `PENDING`, `CONFIRMED`, `FAILED` (with the programme's error name), `EXPIRED`. Reusing a key for different instructions raises `IntentConflict`.

The programme is also safe by itself against repeats: every instruction is either idempotent-by-rejection (a second `payout`, `settle`, `fund` or replayed receipt fails) or changes nothing.

## Integration steps for the controller

1. `make setup-chain build-chain`, then start a validator with the programme loaded as upgradeable (see `lifeboat_chain.localnet.local_validator`) and call `configure` once with the fee wallet.
2. At `CONSENTED`: build the terms with `lifeboat_schema.wire.encode("terms", …)`; `program_id` is `lifeboat_chain.PROGRAM_ID`, `mint` the test mint.
3. Buyer signs `open_agreement(buyer, mint, terms, Parties(...))`. Submit `confirm_party` three times with the seller consent, provider consent and enrolment grant the control plane already holds. If the terms carry a bond, the provider signs `fund_bond`. Buyer signs `fund`.
4. Before emitting `escrow.funded`: read the account with `decode_agreement`, require `state == FUNDED`, and compare `seller_wallet`, `provider_wallet`, `seller_ack_key` and `fee_wallet` with the registry (see the first limitation).
5. `LEASE_REVOKED`: submit `accept_release` with the signed stop ack or provider revocation.
6. `DELIVERY_ACCEPTED`: submit `accept_meter` with the verifier's latest cumulative receipt. One transaction per receipt worth anchoring is enough; intermediate receipts need not go on-chain.
7. `SELLER_RESUMED`: submit `confirm_resume` with the seller worker's resume ack.
8. `SETTLED`: submit `settle` (with buyer and provider signatures when below the cap), then `payout` for each recipient with a non-zero amount, then `return_bond`.
9. Abort before interruption: `expire_refund` after the handover window, or immediately with the seller's signature.
10. Use one idempotency key per saga step, for example `{run_id}:{step}`. Show a signature as confirmed only from `Intent.outcome`; label the network "local validator" and render no explorer link.

## Limitations

1. **Party keys are not in the terms.** The programme proves each declared wallet matches a consent over these terms, not that the consent's key belongs to the party the others negotiated with. A buyer colluding with another key holder can open an agreement that names that key as the seller. `test_residual_trust_…` demonstrates it. The controller check in step 4 is the mitigation until party keys are bound into `terms_hash`. For Assurance review.
2. **No bond claims or slashing.** The bond is held in its own vault and can only return to the provider. `claim_default`, controller-signed commands, the proven-silence predicate, late-resumption compensation (`late_rate_base_units`) and a Disputed state are not implemented; they depend on the controller key being bound into the terms. Until then no collateral can be confiscated, for any reason.
3. **Single verifier key.** Whoever holds the terms' verifier key can raise the accepted count up to the cap. The chain checks authenticity and bounds, not that the computation was correct.
4. **Lease epoch is relative.** The chain cannot see the controller's active epoch; it enforces only that epochs never go backwards and exceed the seller's stopped epoch.
5. **Clock.** Deadlines use the cluster clock; signed timestamps may be up to 60 s ahead of it. A signer can backdate `occurred_at`; the dispute window bounds how late backdated evidence can be submitted.
12. **Checkpoint.** The chain checks that the resume ack names the checkpoint hash of the accepted stop or revocation, not that the controller verified that checkpoint or that the workload really restored from it.
13. **Any legacy SPL mint the terms name is accepted.** The mint is fixed per agreement by `terms_hash`, not programme-wide.
6. **Ed25519 strictness** is the validator's native programme's. The tests show it rejects a non-reduced `S` and a small-order key on Solana CLI 4.4.2; this is not a full cryptographic review.
7. **Legacy SPL Token only.** Token-2022 mints are rejected. The mint used in tests has no freeze authority; the programme does not check that, so a mint with one could freeze a vault.
8. **Rent is not reclaimed.** Agreement and vault accounts stay open after Closed.
9. **Programme id and network.** The local id has no deployable keypair in the repository; tests load the binary at that address through the validator's `--upgradeable-program` flag. `make build-chain-devnet` builds the same source with the `devnet` feature: id `DLJakY5aPt25HH2PZorWzYVLACr7cx1VFYFfSQaQte5H` (keypair held outside the repository) and `network_id` 1. Each build refuses terms written for the other network, and the two have different `terms_hash` values. The Devnet build has not been deployed: see "Devnet" below.
10. **Upgrade authority** can replace the programme and set the fee wallet. On a local validator it is a throwaway test key.
11. **Not wired into the saga.** The control plane does not call this adapter yet.

## Devnet

Not deployed. Nothing in this repository has run on Devnet, and there are no Devnet signatures.

Prepared: the `devnet` build above, and `scripts/devnet_lifecycle.py`, which runs the same bonded and unbonded lifecycle as `tests/chain/test_evidence.py` against the Devnet deployment with an `LBT test token` mint and writes the signatures and balances the cluster reports. It refuses any cluster whose genesis hash is not Devnet's.

Blocked on test SOL (about 1.1 SOL: 0.98 rent for the 381,736-byte programme plus fees and account rent). On 2026-12-13 the Devnet RPC faucet answered `410 The RPC faucet is closed on this cluster`, and the only funded `devnet-pow` proof-of-work faucet paid 0.0000001 SOL per solution. The web faucet at faucet.solana.com asks automated agents not to use it. A person can fund the deployer address `AEoZm1c3T9SkbejXhgXSHy37Bthc1uDjwqoyitnFDWH7` there for free; then:

```
make build-chain-devnet
solana program deploy -u devnet -k DEPLOYER.json --program-id PROGRAM.json target/deploy-devnet/lifeboat_escrow.so
python scripts/devnet_lifecycle.py DEPLOYER.json docs/evidence/escrow-devnet.json
```

Devnet USDC: Circle's documentation lists mint `4zMMC9srt5Ri5X14GAgXhaHii3GnPAEERYPJgZJDncDU` for Solana Devnet, and that mint exists on Devnet under the legacy token programme with 6 decimals. Balances of it come only from Circle's web faucet, so the script uses its own `LBT test token` mint and labels it as such.
