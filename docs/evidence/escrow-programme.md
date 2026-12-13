# Evidence: escrow programme on a local validator

Everything here ran on a local `solana-test-validator` (Solana CLI 4.4.2, Anchor 1.2.2) with an ephemeral ledger that is deleted after the run. Nothing was deployed to Devnet or mainnet, so there are no explorer links, and the signatures in the JSON file cannot be looked up anywhere. The token is an SPL test mint created per run (`LBT test token`, 6 decimals), not USDC. Terms layout: 412 bytes, as on main at the time of the run.

## Commands

```
make setup-chain
make lint-chain      # cargo fmt --check, clippy -D warnings
make test-program    # host tests against packages/schema/vectors
make test-chain      # builds the programme, then pytest tests/chain on a real validator
```

## Results

| Suite | Result |
|---|---|
| `cargo test -p lifeboat_escrow` (golden wire and settlement vectors, Ed25519 instruction parsing) | 5 passed |
| `pytest tests/chain` (local validator, real SPL token accounts) | 59 passed, 0 failed, 0 skipped |

## Demo contract, balances read from the validator

Raw record with every transaction signature, slot and balance after each step: `docs/evidence/escrow-local-validator.json` (run on the working tree on top of commit `a19d337`, programme id `HQDeTuJb3udxULmyQ5HRarX8bj69Nn1vbQiF3ChUt2Lp`).

| Run | Token balances in base units, before → after |
|---|---|
| Without bond | buyer 999294500000 → 999264500000 · seller 45000000 → 60000000 · provider 1000020400000 → 1000032400000 · fee 5100000 → 8100000 |
| With 25-token bond | buyer 999264500000 → 999234500000 · seller 60000000 → 75000000 · provider 1000032400000 → 1000044400000 · fee 8100000 → 11100000 |

Buyer pays 30, provider receives 12, seller 15, platform 3; vault and bond vault end at 0; the bond returns to the provider in full.

## Local-validator tests in the passing run

```
tests/chain/test_adversarial.py::test_replayed_receipt_is_rejected PASSED
tests/chain/test_adversarial.py::test_stale_sequence_and_decreasing_count_are_rejected PASSED
tests/chain/test_adversarial.py::test_out_of_order_replay_of_an_earlier_receipt_pays_nothing PASSED
tests/chain/test_adversarial.py::test_repeat_of_the_last_job_is_rejected PASSED
tests/chain/test_adversarial.py::test_receipt_with_a_wrong_binding_is_rejected[cumulative_accepted_units=1001-OverCap] PASSED
tests/chain/test_adversarial.py::test_receipt_with_a_wrong_binding_is_rejected[provider_id=d76cc316-PartyMismatch] PASSED
tests/chain/test_adversarial.py::test_receipt_with_a_wrong_binding_is_rejected[buyer_id=e3f6430f-PartyMismatch] PASSED
tests/chain/test_adversarial.py::test_receipt_with_a_wrong_binding_is_rejected[slot_id=420d79aa-SlotMismatch] PASSED
tests/chain/test_adversarial.py::test_receipt_with_a_wrong_binding_is_rejected[lease_epoch=7-EpochMismatch] PASSED
tests/chain/test_adversarial.py::test_receipt_with_a_wrong_binding_is_rejected[lease_epoch=6-EpochMismatch] PASSED
tests/chain/test_adversarial.py::test_receipt_with_a_wrong_binding_is_rejected[agreement_id=80c2c796-AgreementMismatch] PASSED
tests/chain/test_adversarial.py::test_receipt_with_a_wrong_binding_is_rejected[terms_hash=abababab-AgreementMismatch] PASSED
tests/chain/test_adversarial.py::test_receipt_with_a_wrong_binding_is_rejected[program_id=cdcdcdcd-AgreementMismatch] PASSED
tests/chain/test_adversarial.py::test_receipt_with_a_wrong_binding_is_rejected[network_id=1-AgreementMismatch] PASSED
tests/chain/test_adversarial.py::test_expired_and_post_dated_receipts_are_rejected PASSED
tests/chain/test_adversarial.py::test_receipt_signed_by_another_key_is_rejected PASSED
tests/chain/test_adversarial.py::test_forged_or_altered_signature_fails_in_the_ed25519_programme PASSED
tests/chain/test_adversarial.py::test_receipt_without_a_verified_signature_instruction_is_rejected PASSED
tests/chain/test_adversarial.py::test_signature_instruction_that_points_at_other_bytes_is_rejected PASSED
tests/chain/test_adversarial.py::test_meter_epoch_only_moves_forward_and_count_carries_over PASSED
tests/chain/test_adversarial.py::test_release_needs_the_right_signer_kind_slot_and_epoch PASSED
tests/chain/test_adversarial.py::test_stop_acknowledgement_from_another_agreement_cannot_be_reused PASSED
tests/chain/test_adversarial.py::test_resume_needs_the_seller_worker_and_a_live_lease PASSED
tests/chain/test_adversarial.py::test_funding_is_refused_until_every_declared_key_is_confirmed PASSED
tests/chain/test_adversarial.py::test_swapped_payout_wallet_cannot_be_confirmed_by_the_real_party PASSED
tests/chain/test_adversarial.py::test_swapped_stop_key_cannot_be_confirmed PASSED
tests/chain/test_adversarial.py::test_consent_and_grant_must_be_for_this_agreement_role_and_time PASSED
tests/chain/test_adversarial.py::test_residual_trust_a_self_signed_consent_for_a_substituted_wallet_is_accepted PASSED
tests/chain/test_adversarial.py::test_fee_wallet_comes_from_the_config_only_the_upgrade_authority_sets PASSED
tests/chain/test_adversarial.py::test_open_rejects_terms_for_another_programme_mint_or_with_bad_numbers PASSED
tests/chain/test_adversarial.py::test_an_agreement_cannot_be_opened_twice PASSED
tests/chain/test_adversarial.py::test_wrong_mint_and_token_2022_accounts_are_rejected PASSED
tests/chain/test_adversarial.py::test_only_the_buyer_can_fund_and_only_from_a_signature PASSED
tests/chain/test_adversarial.py::test_payout_goes_only_to_the_recorded_wallets_and_only_once PASSED
tests/chain/test_adversarial.py::test_vault_of_another_agreement_cannot_be_drained PASSED
tests/chain/test_adversarial.py::test_refund_and_settlement_cannot_both_happen PASSED
tests/chain/test_adversarial.py::test_refund_cannot_be_sent_to_someone_else PASSED
tests/chain/test_adversarial.py::test_early_settlement_needs_both_buyer_and_provider PASSED
tests/chain/test_adversarial.py::test_concurrent_duplicate_payouts_pay_once PASSED
tests/chain/test_adversarial.py::test_concurrent_release_and_refund_have_one_winner PASSED
tests/chain/test_adversarial.py::test_validator_rejects_non_canonical_ed25519_signatures PASSED
tests/chain/test_evidence.py::test_demo_contract_with_and_without_collateral PASSED
tests/chain/test_reconciliation.py::test_lost_response_is_reconciled_and_not_sent_as_a_new_transaction PASSED
tests/chain/test_reconciliation.py::test_restart_with_an_unknown_outcome_resends_the_same_signed_bytes PASSED
tests/chain/test_reconciliation.py::test_new_transaction_is_signed_only_after_the_old_one_can_no_longer_land PASSED
tests/chain/test_reconciliation.py::test_node_outage_leaves_the_intent_pending PASSED
tests/chain/test_reconciliation.py::test_rejected_transaction_is_recorded_failed_and_not_resent PASSED
tests/chain/test_reconciliation.py::test_idempotency_key_cannot_be_reused_for_a_different_payment PASSED
tests/chain/test_reconciliation.py::test_identical_payments_under_two_keys_are_two_transactions PASSED
tests/chain/test_reconciliation.py::test_second_client_on_the_same_journal_cannot_replace_a_claimed_intent PASSED
tests/chain/test_settlement.py::test_full_delivery_pays_12_15_3_and_refunds_20 PASSED
tests/chain/test_settlement.py::test_partial_delivery_of_700_pays_only_accepted_work PASSED
tests/chain/test_settlement.py::test_release_by_provider_lease_revocation_then_zero_units PASSED
tests/chain/test_settlement.py::test_no_resumption_by_the_deadline_pays_no_platform_fee PASSED
tests/chain/test_settlement.py::test_refund_in_full_when_the_seller_was_never_interrupted PASSED
tests/chain/test_settlement.py::test_seller_can_waive_and_release_the_refund_early PASSED
tests/chain/test_settlement.py::test_bond_sits_in_its_own_vault_and_returns_to_the_provider PASSED
tests/chain/test_settlement.py::test_bond_is_recoverable_when_the_buyer_never_funds PASSED
tests/chain/test_settlement.py::test_conservation_over_randomised_agreements PASSED
```

## Not shown

- No Devnet or mainnet transaction.
- No bond claim, slashing or disputed state (not implemented).
- No run through the control-plane saga; the tests drive the programme directly.
- No independent Assurance review of the programme yet.
