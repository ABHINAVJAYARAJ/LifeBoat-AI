# Escrow programme (`lifeboat_escrow`)

An Anchor programme that holds a buyer's escrow in a programme-owned SPL token vault and pays the provider, the seller, the platform and the buyer according to `docs/settlement-terms.md`, on evidence it verifies itself. Tested on a local `solana-test-validator`, and deployed to Solana Devnet on 2026-12-13 with two settled lifecycle runs there (see "Devnet" below). It is not on mainnet and has not been audited. Assurance reviewed it at `a19d337` (NO-MERGE, findings ASR13-01 to 06), confirmed those fixed at `d3390d0`, raised ASR13-D1 at `82af4c3`, and cleared the fix at `d55a9d6`; the programme source is unchanged since.

- Programme: `programs/lifeboat_escrow` (Rust, Anchor 1.2.2, legacy SPL Token only).
- Python adapter: `packages/chain/python/lifeboat_chain` (instruction builders, account decoding, journalled submission).
- Tests: `tests/chain` (real validator) and `programs/lifeboat_escrow/tests` (host, golden vectors).
- Evidence: `docs/evidence/escrow-programme.md`.

## What it enforces

| Instruction | Who can call | Evidence checked on-chain | Effect |
|---|---|---|---|
| `configure` | programme upgrade authority | signer equals the upgrade authority in the programme-data account | sets the platform fee wallet |
| `open` | anyone pays rent, with the transaction signature of the terms' `controller_id` | canonical 444-byte terms: programme id, mint, economics bounds, `max_units × rate + seller_comp + fee_cap ≤ escrow`, `max_units ≤ 600,000`, bond covers both claim caps, deadline order; stores `SHA-256(terms)` | creates the agreement PDA at an address derived from the terms hash alone, its empty vault and its empty job ledger; state Draft |
| `bind_parties` | anyone | Ed25519-verified `LIFEBOAT_PARTIES_V1` message signed by the terms' `controller_id`, naming this network, programme, agreement and terms hash | sets the buyer, seller and provider wallets and the seller worker key, once |
| `confirm_party` | anyone | Ed25519-verified seller consent, provider consent, or provider enrolment grant | marks one controller-named key as confirmed by its owner |
| `fund_bond` | provider wallet | provider confirmed; before the funding deadline | moves exactly `bond_base_units` into a separate bond vault |
| `fund` | buyer wallet | all three keys confirmed; bond present when the terms require one; before the funding deadline | moves exactly `escrow_base_units` into the vault; Funded |
| `accept_release` | anyone | a stop or revocation command signed by the terms' controller, and the answer to it: stop ack signed by the seller worker key, or lease revocation signed by the provider key, for the current slot and epoch (rule below) | seller compensation becomes owed; Active |
| `accept_meter` | anyone (pays rent for one job id) | receipt rule below | raises the accepted unit count by one |
| `confirm_resume` | anyone | resume ack signed by the seller worker key, naming the same checkpoint hash as the accepted stop or revocation, dated on or after the interruption and on or before the resume deadline | platform fee becomes payable; a resume in the original slot ends metering |
| `settle` | anyone, or buyer and provider together | timing rule below | freezes the four amounts owed; Settling |
| `payout` | anyone | destination token account is owned by the recorded wallet; amount not already paid | pays one recipient once; Closed when all are paid |
| `expire_refund` | anyone, or with the seller's signature | never interrupted and the handover window has passed, or the seller waives | returns the whole escrow to the buyer; Closed |
| `return_bond` | anyone | agreement is Settling or Closed | returns the bond to the provider wallet |
| `close_jobs` | anyone | agreement is Closed; recipient is the wallet named at `open` | deletes the job ledger and returns its rent to that wallet |

"Anyone" means the transaction's fee payer needs no authority: the instruction can only do what the signed evidence and the stored terms allow, and money only moves to the recorded wallets. That lets the controller, or any party, submit evidence and trigger payouts without holding a key that can redirect funds.

State machine: `Draft → Funded → Active → Settling → Closed`, with `Draft → Closed` (never funded) and `Funded → Closed` (full refund). There is no path from Active to a full refund and no path from a refunded agreement to settlement, which is what excludes a settle/refund race.

### Receipt rule (`accept_meter`)

A receipt is accepted only when all of these hold:

1. The instruction immediately before it is a native Ed25519 verification of exactly these bytes, with key, signature and message all inside that instruction, and the key equals the terms' `verifier_id`.
2. Network, programme id, agreement id and `terms_hash` equal the agreement's.
3. Provider id, buyer id and slot id equal the terms'.
4. `lease_epoch` is above the epoch the seller was stopped at, not below the highest epoch already accepted, and not the maximum value. After a failover the new lease has a higher epoch; older epochs are then rejected and the count carries over. Once the seller has resumed in the original slot no receipt is accepted at any epoch.
5. `sequence` is exactly the last accepted sequence plus one.
6. `cumulative_accepted_units` is exactly the accepted count plus one, and at most `max_units`. One receipt accepts one job.
7. `job_id` has never been accepted for this agreement.
8. `issued_at ≤ expires_at`, issued no more than 60 s ahead of the cluster clock, not expired, and the agreement's own expiry plus dispute window has not passed.

The provider is paid `accepted × rate` once, at settlement.

Accepted job ids are kept in a per-agreement ledger account (`["jobs", agreement]`): a sorted array that grows by 16 bytes per receipt, searched before each insert. Whoever submits the receipt pays that rent (about 0.00011 SOL per job; about 0.11 SOL for 1,000). An account cannot exceed 10 MiB, which is why `open` refuses terms with `max_units` above 600,000. Once the agreement is Closed, anyone can call `close_jobs`: it deletes the ledger and sends all of its rent to the wallet named at `open` (`rent_recipient` on the agreement), not to the individual receipt submitters. Because `open` needs the controller's transaction signature, a stranger cannot open the terms first and name itself (ASR13-D1). The programme's own accounts (the ledger, the agreement, its vault) are refused as recipient. The controller should name the wallet that will relay the receipts; if several wallets relay, they settle the rent between themselves off chain. The agreement account itself stays, so the same terms can never be opened again.

Cost of rule 5 and 6: every unit is its own receipt on chain. Two receipts fit in one transaction, so 1,000 units take about 500 transactions. The measured local run is in `docs/evidence/escrow-programme.md`.

### Interruption rule (`accept_release`)

The two instructions immediately before it are native Ed25519 verifications of a `command` and then an `ack`. It is accepted only when:

1. The command is signed by the terms' `controller_id` and its `signer_id` is that key.
2. The ack is a stop (kind 2) signed by the seller worker key or a lease revocation (kind 3) signed by the provider key, for the terms' current slot and epoch.
3. The command names the same network, agreement, terms hash, slot, lease epoch, kind and `command_id` as the ack.
4. `funded_at ≤ command.issued_at < command.respond_by`, `command.issued_at ≤ ack.occurred_at ≤ command.respond_by`, `ack.occurred_at ≤ handover_deadline`, and the ack is not dated more than 60 s ahead of the cluster clock. `funded_at` is the cluster time of the buyer's deposit.

The ack's `subject_sha256` is stored as the checkpoint; `confirm_resume` requires the resume ack to name the same hash and to be dated on or after the stop.

### Wallets and keys the terms do not carry

The terms name the buyer, seller and provider by UUID and carry one key for this purpose, `controller_id`. All four party keys come from a single message signed by that controller (`bind_parties`); no caller can declare them. `fund` is then refused until the owners of three of them have confirmed:

| Key | Confirmed by | Used for |
|---|---|---|
| buyer wallet | signs `fund` | the only wallet that can deposit; receives the refund |
| seller wallet | seller consent (role 2) over this `terms_hash`, signed by that key | owner of the seller compensation account; may waive |
| provider wallet | provider consent (role 3) over this `terms_hash`, signed by that key | owner of the provider payout and bond accounts; signs lease revocations |
| seller worker key | unexpired enrolment grant for that worker key, signed by the confirmed provider key for the terms' provider | signs stop and resume acks |

`LIFEBOAT_PARTIES_V1` is defined in this lane (`lifeboat_chain.instructions.Parties.message`, `wire.rs`), not yet in `packages/schema/layouts.json`: tag, version u16, network u8, programme id, agreement id, terms hash, buyer wallet, seller wallet, provider wallet, seller worker key, controller key (262 bytes with the tag; golden vector in `programs/lifeboat_escrow/tests/parties_v1.json`).

A consent is accepted only if it does not expire before the funding deadline, so funding never rests on a lapsed consent.

The fee wallet is not caller-supplied: it is copied from the config account at `open`.

The agreement address is `["agreement", SHA-256(terms)]`. The same terms cannot be opened twice by anyone, so a signed receipt, ack, consent or command, each of which names the terms hash, has exactly one agreement it can be used in.

### When `settle` is allowed

- after `expires_at + dispute_window_secs`, by anyone; or
- once resumption is final (confirmed, or `resume_deadline + dispute_window_secs` has passed) and either the accepted count has reached `max_units`, or the buyer and the provider both sign.

The split is the one in `docs/settlement-terms.md`, computed with checked integer arithmetic and required to sum to the deposit.

## Submitting transactions without double-paying

`EscrowClient.submit(key, instructions, payer, signers)` writes the signed transaction to a SQLite journal before sending it. After a timeout, a lost response or a restart, `submit` or `reconcile` with the same key looks the signature up on the node and re-sends the same bytes if needed (the cluster deduplicates by signature). A new transaction is signed only when the node has never seen the old signature and the block height is past the old transaction's `lastValidBlockHeight`. Outcomes: `PENDING`, `CONFIRMED`, `FAILED` (with the programme's error name), `EXPIRED`. Reusing a key for different instructions raises `IntentConflict`.

The programme is also safe by itself against repeats: every instruction is either idempotent-by-rejection (a second `payout`, `settle`, `fund` or replayed receipt fails) or changes nothing.

## Integration steps for the controller

`lifeboat_chain.AgreementClient(client, terms, mint, payer)` wraps the steps below for one agreement (`open`, `bind_parties`, `confirm_party`, `fund_bond`, `fund`, `accept_release`, `meter_to`, `confirm_resume`, `settle`, `payout`, `return_bond`, `close_jobs`, `state`). It takes evidence already signed, as `(public key, signature, canonical bytes)`, never signs a wire message, and journals each step under `<agreement address>:<step>` so a repeated call reconciles the first transaction instead of sending another; only a step the programme refused or whose transaction expired unexecuted (`FAILED` or `EXPIRED`, nothing changed on chain) is sent again, under `<agreement address>:<step>#<attempt>`. `settle(buyer=, provider=)` takes both wallets' keypairs for an early settlement below the cap. `meter_to(units, receipt)` takes a callable returning receipt `n` already signed.

1. `make setup-chain build-chain`, then start a validator with the programme loaded as upgradeable (see `lifeboat_chain.localnet.local_validator`) and call `configure` once with the fee wallet.
2. At `CONSENTED`: build the terms with `lifeboat_schema.wire.encode("terms", …)`; `program_id` is `lifeboat_chain.PROGRAM_ID`, `mint` the test mint.
3. Submit `open_agreement(payer, mint, terms, controller=…, rent_recipient=…)` in a transaction that the controller key also signs (it is a transaction signer here, not an Ed25519 message); `rent_recipient` is the wallet that will pay for `accept_meter` and defaults to the payer. The controller signs `Parties(buyer, seller, provider, seller worker).message(...)` with the key in the terms' `controller_id`; submit it with `bind_parties`. Submit `confirm_party` three times with the seller consent, provider consent and enrolment grant the control plane already holds. If the terms carry a bond, the provider signs `fund_bond`. Buyer signs `fund`.
4. Before emitting `escrow.funded`: read the account with `decode_agreement` and require `state == FUNDED`.
5. `LEASE_REVOKED`: submit `accept_release` with the controller's signed stop or revocation command and the signed stop ack or provider revocation that carries the same `command_id`. The command must be issued after the deposit.
6. `DELIVERY_ACCEPTED`: submit `accept_meter` once per accepted job, in order, each with the verifier's receipt for that job (`sequence` and `cumulative_accepted_units` both one above the last). `Deal.meter_to` in `tests/chain/harness.py` shows batching two receipts per transaction and re-reading the count after each batch.
7. `SELLER_RESUMED`: submit `confirm_resume` with the seller worker's resume ack. If the seller resumes in the original slot, submit every receipt first: none is accepted afterwards.
8. `SETTLED`: submit `settle` (with buyer and provider signatures when below the cap), then `payout` for each recipient with a non-zero amount, then `return_bond`.
9. Abort before interruption: `expire_refund` after the handover window, or immediately with the seller's signature.
10. Use one idempotency key per saga step, for example `{run_id}:{step}`. Show a signature as confirmed only from `Intent.outcome`; label the network "local validator" and render no explorer link.

## Limitations

1. **The controller key is trusted for party keys and for interruptions.** Whoever holds the terms' `controller_id` key names the four party keys and can order a stop. The seller and provider must still sign their own consents, and the stop must still be answered by the seller worker or the provider. The programme does not prove the buyer agreed to that controller beyond the buyer choosing to fund terms that name it.
2. **No bond claims or slashing.** The bond is held in its own vault and can only return to the provider. `claim_default`, the proven-silence predicate, late-resumption compensation (`late_rate_base_units`) and a Disputed state are not implemented. Until then no collateral can be confiscated, for any reason.
3. **Single verifier key.** Whoever holds the terms' verifier key can raise the accepted count up to the cap. The chain checks authenticity and bounds, not that the computation was correct.
4. **Lease epoch is relative.** The chain cannot see the controller's active epoch; it enforces only that epochs never go backwards and exceed the seller's stopped epoch.
5. **Clock.** Deadlines use the cluster clock; signed timestamps may be up to 60 s ahead of it. A stop cannot be dated before the deposit or before its command, and a resume cannot be dated before the stop, but within those bounds `occurred_at` is the signer's claim.
12. **Checkpoint.** The checkpoint hash is the one in the accepted stop or revocation; neither the terms nor the command carries one. The chain checks that the resume ack names that hash, not that the controller verified that checkpoint or that the workload really restored from it.
13. **Any legacy SPL mint the terms name is accepted.** The mint is fixed per agreement by `terms_hash`, not programme-wide.
6. **Ed25519 strictness** is the validator's native programme's. The tests show it rejects a non-reduced `S` and a small-order key on Solana CLI 4.4.2; this is not a full cryptographic review.
7. **Legacy SPL Token only.** Token-2022 mints are rejected. The mint used in tests has no freeze authority; the programme does not check that, so a mint with one could freeze a vault.
8. **Rent is not reclaimed.** Agreement, vault and job ledger accounts stay open after Closed.
9. **Programme id and network.** The local id has no deployable keypair in the repository; tests load the binary at that address through the validator's `--upgradeable-program` flag. `make build-chain-devnet` builds the same source with the `devnet` feature: id `DLJakY5aPt25HH2PZorWzYVLACr7cx1VFYFfSQaQte5H` (keypair held outside the repository) and `network_id` 1. Each build refuses terms written for the other network, and the two have different `terms_hash` values. The Devnet build is deployed: see "Devnet" below.
10. **Upgrade authority** can replace the programme and set the fee wallet. On a local validator it is a throwaway test key.
11. **Not wired into the saga.** The control plane does not call this adapter yet.

## Devnet

Deployed on 2026-12-13 after Abhinav funded the deployer and approved it. No mainnet, no paid RPC.

- Programme: [`DLJakY5aPt25HH2PZorWzYVLACr7cx1VFYFfSQaQte5H`](https://explorer.solana.com/address/DLJakY5aPt25HH2PZorWzYVLACr7cx1VFYFfSQaQte5H?cluster=devnet), 418,040 bytes, built by `make build-chain-devnet` from the programme source reviewed at `d55a9d6`.
- Deploy transaction: [`34TY9aZs…h2LD4`](https://explorer.solana.com/tx/34TY9aZsDCrhPBRpBsEWWFpa8eGmeAMeEn9R9LfPQX4dfNLXJFSeFfAXoE3pcFZKuAM4ATjZrbBH89hYGyMh2LD4?cluster=devnet).
- Deployer and upgrade authority: `AEoZm1c3T9SkbejXhgXSHy37Bthc1uDjwqoyitnFDWH7` (keypair held outside the repository).
- Fee wallet: the lifecycle runs below set it to a key generated for those runs. After them it was set to the controller's Devnet payer `8bwhBeSRzi3vXTZKDAQgzcRq2L1ZCW4s3ZZkbNc9oAxw` ([`configure`](https://explorer.solana.com/tx/4FogqrV8Gywu5LRcwbDRDUAwiXbtdTUHURZKau3iKp5r8MEGDKkKUrv9NFGNAtHBH76uFE8HqEZ4zzTB4UcgiPzN?cluster=devnet)), which the deployer also sent 0.5 Devnet SOL for fees and rent. Running `scripts/devnet_lifecycle.py` again would change the fee wallet again.

`scripts/devnet_lifecycle.py` then ran the same unbonded and bonded lifecycle as `tests/chain/test_evidence.py` against that deployment. It refuses any cluster whose genesis hash is not Devnet's. Every lifecycle step's signature, status (all `finalized` and successful), Explorer link and the token balances the cluster reported are in `docs/evidence/escrow-devnet.json`.

| Run | Agreement | Settle transaction | Provider | Seller | Fee | Buyer | Vaults after |
|---|---|---|---|---|---|---|---|
| Without bond | `AwPz7CyuVeN7jMcS5sPYo8uyrw3T1KvWnVRADukPACvB` | [`5j6VYMdT…2fog2`](https://explorer.solana.com/tx/5j6VYMdTk4Y1mai4DsdvznaddEBzBnRcTRm9NEC7vWnZGLc32UCfD6KH4WP8dPa6wZYGyom5sDhAaYu1qKK2fog2?cluster=devnet) | +12.000000 | +15.000000 | +3.000000 | −30.000000 | 0 |
| With 25.000000 bond | `94DyWnY2XWShjnQ2BXnk8qWRd4CzU9tcVDth6QiSrLQ8` | [`5c4vtC9P…e4dgQ`](https://explorer.solana.com/tx/5c4vtC9P6WY5XBMws4rnYr1G5teXBthKwrGd3bN2wFiRKp3GZeSn3MWE2aGpW6PNhdjXhafEYXMVjyjXTR3e4dgQ?cluster=devnet) | +12.000000 (bond returned in full) | +15.000000 | +3.000000 | −30.000000 | 0 |

What these runs are and are not:

- The token is an `LBT test token` mint created for the run (`BY3NtpDbqcBQPQPH9k7iX9fCA1UjrVu94XzxsVfzUZNd`), not USDC, and has no value.
- The script signs with its own test keys for every party. The runs were not driven by the control-plane saga and metered no real workload.
- Each run had 1,000 receipts accepted. 1,154 metering transactions were sent in total (590 and 564); 500 per run succeeded, and 154 (90 and 64) were refused by the programme as out of order (`SequenceGap`, 153) or already accepted (`ReplayedReceipt`, 1), after which `meter_to` sent those receipts again. The refusals had no financial effect, but `meter_batch_transactions` in the JSON lists every transaction sent, so about 13% of those signatures open a failed transaction on Explorer. Counts are from `getSignatureStatuses` after the run (found by Assurance, ASR38-01).
- Each run took about 6.3 minutes by block time (378 s and 377 s from `open` to the last payout) on the free public RPC; both runs together, from the deploy, about 13 minutes.
- Setup sent ten transactions: the three in `setup` and seven for the token (the mint, four token accounts, two `mintTo`). The script did not record those seven; they were read back from the deployer's transaction history and are in `setup_token_transactions`.
- The two runs cost the deployer 0.170796075 SOL in fees and account rent. The script does not call `close_jobs`, so the job-ledger rent of both agreements is still held there.

To repeat on a fresh deployment:

```
make build-chain-devnet
solana program deploy -u devnet -k DEPLOYER.json --program-id PROGRAM.json target/deploy-devnet/lifeboat_escrow.so
python scripts/devnet_lifecycle.py DEPLOYER.json docs/evidence/escrow-devnet.json
```

Configuration for a process that talks to the Devnet deployment (nothing else changes):

- `LIFEBOAT_PROGRAM_ID=DLJakY5aPt25HH2PZorWzYVLACr7cx1VFYFfSQaQte5H`: read by `lifeboat_chain` at import (`LIFEBOAT_ESCROW_PROGRAM_ID`, the earlier name, is still read)
- `LIFEBOAT_NETWORK_ID=1`: required; terms and signed messages must carry network 1, and the Devnet build refuses network 0
- `LIFEBOAT_RPC_URL=https://api.devnet.solana.com`: the free public endpoint
- `LIFEBOAT_PAYER_KEYPAIR`: path to the fee-paying wallet's keypair file, outside the repository. It needs Devnet SOL: about 0.11 SOL of job-ledger rent per 1,000 units, returned at `close_jobs`, plus 5,000 lamports per transaction
- `LIFEBOAT_CHAIN_MODE`: selects Devnet in the controller

`LIFEBOAT_CHAIN_MODE`, `LIFEBOAT_RPC_URL` and `LIFEBOAT_PAYER_KEYPAIR` are read by the controller's chain adapter, not by `lifeboat_chain`, which takes the RPC URL and the payer as arguments.

Devnet USDC: Circle's documentation lists mint `4zMMC9srt5Ri5X14GAgXhaHii3GnPAEERYPJgZJDncDU` for Solana Devnet, and that mint exists on Devnet under the legacy token programme with 6 decimals. Balances of it come only from Circle's web faucet, so the script uses its own `LBT test token` mint and labels it as such.
