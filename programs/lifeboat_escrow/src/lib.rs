//! LifeBoat escrow, metering and settlement programme.
//!
//! One agreement PDA holds the immutable terms and one SPL token vault. Money
//! leaves the vault only by `payout` (after `settle` froze the split) or by
//! `expire_refund` (before any interruption). State machine and trust model:
//! `docs/escrow-programme.md`.

pub mod error;
pub mod settlement;
pub mod state;
pub mod wire;

use anchor_lang::prelude::*;
use anchor_spl::token::{self, Mint, Token, TokenAccount, TransferChecked};
use solana_instructions_sysvar::{load_current_index_checked, load_instruction_at_checked};

pub use error::EscrowError;
pub use state::*;

// The id is part of every terms hash, so each network has its own agreements.
#[cfg(not(feature = "devnet"))]
declare_id!("HQDeTuJb3udxULmyQ5HRarX8bj69Nn1vbQiF3ChUt2Lp");
#[cfg(feature = "devnet")]
declare_id!("DLJakY5aPt25HH2PZorWzYVLACr7cx1VFYFfSQaQte5H");

/// `network_id` this build accepts: 0 local validator, 1 Devnet.
#[cfg(not(feature = "devnet"))]
pub const NETWORK_ID: u8 = 0;
#[cfg(feature = "devnet")]
pub const NETWORK_ID: u8 = 1;

pub const INSTRUCTIONS_SYSVAR_ID: Pubkey = pubkey!("Sysvar1nstructions1111111111111111111111111");
pub const ED25519_PROGRAM_ID: Pubkey = pubkey!("Ed25519SigVerify111111111111111111111111111");

#[program]
pub mod lifeboat_escrow {
    use super::*;

    /// Set the platform fee wallet. Only the programme's upgrade authority may call it.
    pub fn configure(ctx: Context<Configure>, fee_wallet: Pubkey) -> Result<()> {
        let config = &mut ctx.accounts.config;
        config.bump = ctx.bumps.config;
        config.fee_wallet = fee_wallet;
        Ok(())
    }

    /// Create the agreement and its empty vault from the canonical terms bytes.
    pub fn open(ctx: Context<Open>, terms: Vec<u8>) -> Result<()> {
        let t = wire::parse_terms(&terms).ok_or(EscrowError::MalformedTerms)?;
        require!(
            t.network_id == NETWORK_ID
                && t.program_id == crate::ID.to_bytes()
                && t.mint == ctx.accounts.mint.key().to_bytes(),
            EscrowError::TermsBindingMismatch
        );
        require!(
            ctx.accounts.controller.key().to_bytes() == t.controller_id,
            EscrowError::UnauthorizedSigner
        );
        // The ledger cannot refund itself, and lamports sent to the agreement
        // or its vault could never be withdrawn.
        let rent_recipient = ctx.accounts.rent_recipient.key();
        require!(
            rent_recipient != ctx.accounts.jobs.key()
                && rent_recipient != ctx.accounts.agreement.key()
                && rent_recipient != ctx.accounts.vault.key(),
            EscrowError::WrongRecipient
        );
        let economics = settlement::Economics {
            escrow: t.escrow,
            rate: t.rate,
            max_units: t.max_units,
            seller_comp: t.seller_comp,
            fee_rate: t.fee_rate,
            fee_cap: t.fee_cap,
        };
        require!(
            economics.validate().is_some()
                && t.max_units <= MAX_LEDGER_JOBS
                && t.bond <= settlement::MAX_AMOUNT
                && (t.bond == 0
                    || t.buyer_claim_cap
                        .checked_add(t.seller_claim_cap)
                        .is_some_and(|caps| caps <= t.bond)),
            EscrowError::TermsOutOfBounds
        );
        let now = Clock::get()?.unix_timestamp;
        require!(
            now <= t.funding_deadline
                && t.funding_deadline <= t.handover_deadline
                && t.handover_deadline <= t.resume_deadline
                && t.resume_deadline <= t.expires_at
                && t.expires_at
                    .checked_add(i64::from(t.dispute_window_secs))
                    .is_some(),
            EscrowError::TermsDeadlines
        );

        let a = &mut ctx.accounts.agreement;
        a.bump = ctx.bumps.agreement;
        a.state = State::Draft;
        a.network_id = t.network_id;
        a.agreement_id = t.agreement_id;
        a.terms_hash = solana_sha256_hasher::hash(&terms).to_bytes();
        a.buyer_id = t.buyer_id;
        a.seller_id = t.seller_id;
        a.provider_id = t.provider_id;
        a.current_slot_id = t.current_slot_id;
        a.current_slot_epoch = t.current_slot_epoch;
        a.future_slot_id = t.future_slot_id;
        a.future_slot_epoch = t.future_slot_epoch;
        a.fee_wallet = ctx.accounts.config.fee_wallet;
        a.verifier = Pubkey::new_from_array(t.verifier_id);
        a.controller = Pubkey::new_from_array(t.controller_id);
        a.rent_recipient = ctx.accounts.rent_recipient.key();
        a.mint = ctx.accounts.mint.key();
        a.escrow = t.escrow;
        a.rate = t.rate;
        a.max_units = t.max_units;
        a.seller_comp = t.seller_comp;
        a.fee_rate = t.fee_rate;
        a.fee_cap = t.fee_cap;
        a.bond = t.bond;
        a.funding_deadline = t.funding_deadline;
        a.handover_deadline = t.handover_deadline;
        a.resume_deadline = t.resume_deadline;
        a.expires_at = t.expires_at;
        a.dispute_window_secs = t.dispute_window_secs;
        a.meter_epoch = t.current_slot_epoch;
        emit!(AgreementOpened {
            agreement: a.key(),
            terms_hash: a.terms_hash
        });
        Ok(())
    }

    /// Set the buyer, seller and provider wallets and the seller worker's
    /// stop key from one message signed by the controller the terms name, in
    /// the preceding Ed25519 instruction. The terms carry no party keys, so
    /// this is the only source of them; it can be done once.
    pub fn bind_parties(ctx: Context<Evidence>) -> Result<()> {
        let (signer, message) = signed_message(&ctx.accounts.instructions, 1)?;
        let p = wire::parse_parties(&message).ok_or(EscrowError::MalformedMessage)?;
        let a = &mut ctx.accounts.agreement;
        require!(
            a.state == State::Draft && !a.parties_set,
            EscrowError::InvalidState
        );
        require!(
            signer == a.controller && p.signer_id == a.controller.to_bytes(),
            EscrowError::UnauthorizedSigner
        );
        require!(
            p.network_id == a.network_id
                && p.program_id == crate::ID.to_bytes()
                && p.agreement_id == a.agreement_id
                && p.terms_hash == a.terms_hash,
            EscrowError::AgreementMismatch
        );
        a.buyer_wallet = Pubkey::new_from_array(p.buyer_wallet);
        a.seller_wallet = Pubkey::new_from_array(p.seller_wallet);
        a.provider_wallet = Pubkey::new_from_array(p.provider_wallet);
        a.provider_ack_key = a.provider_wallet;
        a.seller_ack_key = Pubkey::new_from_array(p.seller_worker_id);
        a.parties_set = true;
        Ok(())
    }

    /// Confirm one key set by `bind_parties` from a message its owner signed, in
    /// the preceding Ed25519 instruction: the seller's consent (seller
    /// wallet), the provider's consent (provider wallet and revocation key),
    /// or the provider's enrolment grant for the seller worker (stop key).
    pub fn confirm_party(ctx: Context<Evidence>) -> Result<()> {
        let (signer, message) = signed_message(&ctx.accounts.instructions, 1)?;
        let a = &mut ctx.accounts.agreement;
        require!(a.state == State::Draft, EscrowError::InvalidState);
        require!(a.parties_set, EscrowError::PartiesNotBound);
        let now = Clock::get()?.unix_timestamp;
        if let Some(consent) = wire::parse_consent(&message) {
            require!(
                consent.signer_id == signer.to_bytes(),
                EscrowError::UnauthorizedSigner
            );
            require!(
                consent.network_id == a.network_id
                    && consent.agreement_id == a.agreement_id
                    && consent.terms_hash == a.terms_hash,
                EscrowError::AgreementMismatch
            );
            // A consent must stay valid for the whole funding window, so `fund`
            // can never rely on one that has since expired.
            require!(
                now <= consent.expires_at && consent.expires_at >= a.funding_deadline,
                EscrowError::MessageTimeInvalid
            );
            match consent.role {
                wire::CONSENT_SELLER => {
                    require!(consent.party_id == a.seller_id, EscrowError::PartyMismatch);
                    require!(signer == a.seller_wallet, EscrowError::BindingMismatch);
                    a.seller_bound = true;
                }
                wire::CONSENT_PROVIDER => {
                    require!(
                        consent.party_id == a.provider_id,
                        EscrowError::PartyMismatch
                    );
                    require!(signer == a.provider_wallet, EscrowError::BindingMismatch);
                    a.provider_bound = true;
                }
                _ => return err!(EscrowError::WrongAckKind),
            }
        } else if let Some(grant) = wire::parse_enrolment(&message) {
            require!(
                grant.signer_id == signer.to_bytes(),
                EscrowError::UnauthorizedSigner
            );
            // Only the provider key already confirmed by its own consent may vouch for a worker.
            require!(a.provider_bound, EscrowError::PartiesNotBound);
            require!(signer == a.provider_wallet, EscrowError::UnauthorizedSigner);
            require!(
                grant.provider_id == a.provider_id,
                EscrowError::PartyMismatch
            );
            require!(
                grant.not_before <= now && now <= grant.expires_at,
                EscrowError::MessageTimeInvalid
            );
            require!(
                grant.worker_id == a.seller_ack_key.to_bytes(),
                EscrowError::BindingMismatch
            );
            a.stop_key_bound = true;
        } else {
            return err!(EscrowError::MalformedMessage);
        }
        Ok(())
    }

    /// Provider deposits exactly the bond named in the terms into its own vault.
    pub fn fund_bond(ctx: Context<FundBond>) -> Result<()> {
        let a = &ctx.accounts.agreement;
        require!(a.state == State::Draft, EscrowError::InvalidState);
        require!(a.provider_bound, EscrowError::PartiesNotBound);
        require!(
            a.bond > 0 && a.bond_deposited == 0,
            EscrowError::BondNotApplicable
        );
        require!(
            Clock::get()?.unix_timestamp <= a.funding_deadline,
            EscrowError::DeadlinePassed
        );
        let amount = a.bond;
        token::transfer_checked(
            CpiContext::new(
                ctx.accounts.token_program.key(),
                TransferChecked {
                    from: ctx.accounts.provider_token.to_account_info(),
                    mint: ctx.accounts.mint.to_account_info(),
                    to: ctx.accounts.bond_vault.to_account_info(),
                    authority: ctx.accounts.provider.to_account_info(),
                },
            ),
            amount,
            ctx.accounts.mint.decimals,
        )?;
        ctx.accounts.agreement.bond_deposited = amount;
        Ok(())
    }

    /// Buyer deposits exactly the escrow named in the terms.
    pub fn fund(ctx: Context<Fund>) -> Result<()> {
        let a = &ctx.accounts.agreement;
        require!(a.state == State::Draft, EscrowError::InvalidState);
        require!(
            Clock::get()?.unix_timestamp <= a.funding_deadline,
            EscrowError::DeadlinePassed
        );
        require!(a.parties_bound(), EscrowError::PartiesNotBound);
        require!(a.bond_deposited == a.bond, EscrowError::BondNotFunded);
        let amount = a.escrow;
        token::transfer_checked(
            CpiContext::new(
                ctx.accounts.token_program.key(),
                TransferChecked {
                    from: ctx.accounts.buyer_token.to_account_info(),
                    mint: ctx.accounts.mint.to_account_info(),
                    to: ctx.accounts.vault.to_account_info(),
                    authority: ctx.accounts.buyer.to_account_info(),
                },
            ),
            amount,
            ctx.accounts.mint.decimals,
        )?;
        let a = &mut ctx.accounts.agreement;
        a.deposited = amount;
        a.funded_at = Clock::get()?.unix_timestamp;
        a.state = State::Funded;
        emit!(EscrowFunded {
            agreement: a.key(),
            amount
        });
        Ok(())
    }

    /// Record the seller's interruption. The two preceding Ed25519
    /// instructions carry the controller's signed command for this step and
    /// then the answer to it: the seller worker's stop acknowledgement or the
    /// provider's lease revocation. Seller compensation is owed from here on.
    pub fn accept_release(ctx: Context<Evidence>) -> Result<()> {
        let (commander, command) = signed_message(&ctx.accounts.instructions, 2)?;
        let (signer, message) = signed_message(&ctx.accounts.instructions, 1)?;
        let cmd = wire::parse_command(&command).ok_or(EscrowError::MalformedMessage)?;
        let ack = wire::parse_ack(&message).ok_or(EscrowError::MalformedMessage)?;
        let a = &mut ctx.accounts.agreement;
        require!(a.state == State::Funded, EscrowError::InvalidState);
        let expected_key = match (ack.kind, ack.role) {
            (wire::ACK_STOP, wire::ROLE_WORKER) => a.seller_ack_key,
            (wire::ACK_LEASE_REVOCATION, wire::ROLE_PROVIDER) => a.provider_ack_key,
            _ => return err!(EscrowError::WrongAckKind),
        };
        check_ack(a, &ack, &signer, &expected_key)?;
        require!(ack.slot_id == a.current_slot_id, EscrowError::SlotMismatch);
        require!(
            ack.lease_epoch == a.current_slot_epoch,
            EscrowError::EpochMismatch
        );
        let now = Clock::get()?.unix_timestamp;
        // Only an interruption the terms' controller ordered counts, and only
        // one dated after the deposit and after that order.
        require!(
            commander == a.controller && cmd.signer_id == a.controller.to_bytes(),
            EscrowError::UnauthorizedSigner
        );
        require!(
            cmd.network_id == a.network_id
                && cmd.agreement_id == a.agreement_id
                && cmd.terms_hash == a.terms_hash
                && cmd.slot_id == ack.slot_id
                && cmd.lease_epoch == ack.lease_epoch
                && cmd.kind == ack.kind
                && cmd.command_id == ack.command_id,
            EscrowError::CommandMismatch
        );
        require!(
            cmd.issued_at >= a.funded_at
                && cmd.issued_at < cmd.respond_by
                && cmd.issued_at <= ack.occurred_at
                && ack.occurred_at <= cmd.respond_by
                && ack.occurred_at <= a.handover_deadline
                && ack.occurred_at <= now + MAX_CLOCK_SKEW_SECS,
            EscrowError::MessageTimeInvalid
        );
        require!(
            now <= a.handover_deadline + a.window(),
            EscrowError::DeadlinePassed
        );
        a.interrupted = true;
        a.interrupted_at = ack.occurred_at;
        a.command_id = ack.command_id;
        a.checkpoint_sha256 = ack.subject_sha256;
        a.state = State::Active;
        emit!(ReleaseAccepted {
            agreement: a.key(),
            kind: ack.kind,
            occurred_at: ack.occurred_at
        });
        Ok(())
    }

    /// Raise the accepted cumulative count from a verifier-signed receipt in
    /// the preceding Ed25519 instruction. One receipt accepts one job; anyone
    /// may relay it and pays the rent for the stored job id.
    pub fn accept_meter(ctx: Context<Meter>) -> Result<()> {
        let (signer, message) = signed_message(&ctx.accounts.instructions, 1)?;
        let r = wire::parse_receipt(&message).ok_or(EscrowError::MalformedMessage)?;
        let a = &mut ctx.accounts.agreement;
        require!(a.state == State::Active, EscrowError::InvalidState);
        require!(
            signer == a.verifier && r.verifier_id == a.verifier.to_bytes(),
            EscrowError::UnauthorizedSigner
        );
        require!(
            r.network_id == a.network_id
                && r.program_id == crate::ID.to_bytes()
                && r.agreement_id == a.agreement_id
                && r.terms_hash == a.terms_hash,
            EscrowError::AgreementMismatch
        );
        require!(
            r.provider_id == a.provider_id && r.buyer_id == a.buyer_id,
            EscrowError::PartyMismatch
        );
        require!(r.slot_id == a.current_slot_id, EscrowError::SlotMismatch);
        require!(!a.slot_returned, EscrowError::SlotReturned);
        // The buyer runs under an epoch granted after the seller's was revoked.
        // A failover moves to a higher epoch; older ones stay fenced. The top
        // epoch is refused so the seller can always resume above the buyer's.
        require!(
            r.lease_epoch > a.current_slot_epoch
                && r.lease_epoch >= a.meter_epoch
                && r.lease_epoch < u64::MAX,
            EscrowError::EpochMismatch
        );
        let now = Clock::get()?.unix_timestamp;
        require!(
            r.issued_at <= r.expires_at
                && r.issued_at <= a.expires_at
                && r.issued_at <= now + MAX_CLOCK_SKEW_SECS
                && now <= r.expires_at,
            EscrowError::MessageTimeInvalid
        );
        require!(
            now <= a.expires_at + a.window(),
            EscrowError::DeadlinePassed
        );
        require!(r.sequence > a.last_sequence, EscrowError::ReplayedReceipt);
        require!(
            a.last_sequence.checked_add(1) == Some(r.sequence),
            EscrowError::SequenceGap
        );
        require!(
            r.cumulative_accepted_units > a.accepted_units,
            EscrowError::CumulativeNotIncreasing
        );
        require!(
            r.cumulative_accepted_units <= a.max_units,
            EscrowError::OverCap
        );
        require!(
            a.accepted_units.checked_add(1) == Some(r.cumulative_accepted_units),
            EscrowError::CumulativeGap
        );
        record_job(
            &ctx.accounts.jobs,
            &ctx.accounts.payer,
            &ctx.accounts.system_program,
            &r.job_id,
        )?;
        a.accepted_units = r.cumulative_accepted_units;
        a.last_sequence = r.sequence;
        a.meter_epoch = r.lease_epoch;
        emit!(MeterAccepted {
            agreement: a.key(),
            cumulative_accepted_units: a.accepted_units,
            sequence: a.last_sequence,
            lease_epoch: a.meter_epoch,
        });
        Ok(())
    }

    /// Record the seller's resumption from its worker's signed resume
    /// acknowledgement. The platform fee is payable only after this.
    pub fn confirm_resume(ctx: Context<Evidence>) -> Result<()> {
        let (signer, message) = signed_message(&ctx.accounts.instructions, 1)?;
        let ack = wire::parse_ack(&message).ok_or(EscrowError::MalformedMessage)?;
        let a = &mut ctx.accounts.agreement;
        require!(
            a.state == State::Active && !a.resumed,
            EscrowError::InvalidState
        );
        require!(
            ack.kind == wire::ACK_RESUME && ack.role == wire::ROLE_WORKER,
            EscrowError::WrongAckKind
        );
        let expected_key = a.seller_ack_key;
        check_ack(a, &ack, &signer, &expected_key)?;
        // Resumption counts only from the checkpoint the seller was stopped at.
        require!(
            ack.subject_sha256 == a.checkpoint_sha256,
            EscrowError::CheckpointMismatch
        );
        // The seller resumes in the later slot, or in the original one under a
        // newer epoch than the one it was stopped at.
        if ack.slot_id == a.future_slot_id {
            require!(
                ack.lease_epoch >= a.future_slot_epoch,
                EscrowError::EpochMismatch
            );
        } else if ack.slot_id == a.current_slot_id {
            require!(ack.lease_epoch > a.meter_epoch, EscrowError::EpochMismatch);
            // The slot is the seller's again: the buyer's lease is fenced.
            a.slot_returned = true;
            a.meter_epoch = ack.lease_epoch;
        } else {
            return err!(EscrowError::SlotMismatch);
        }
        let now = Clock::get()?.unix_timestamp;
        require!(
            ack.occurred_at >= a.interrupted_at
                && ack.occurred_at <= a.resume_deadline
                && ack.occurred_at <= now + MAX_CLOCK_SKEW_SECS,
            EscrowError::MessageTimeInvalid
        );
        require!(
            now <= a.resume_deadline + a.window(),
            EscrowError::DeadlinePassed
        );
        a.resumed = true;
        emit!(ResumeConfirmed {
            agreement: a.key(),
            occurred_at: ack.occurred_at
        });
        Ok(())
    }

    /// Freeze the split. Allowed once nothing can still change it: after
    /// expiry plus the submission window, or when the cap is reached and the
    /// resumption question is closed, or early when buyer and provider both
    /// sign and the resumption question is closed.
    pub fn settle(ctx: Context<Settle>) -> Result<()> {
        let a = &mut ctx.accounts.agreement;
        require!(a.state == State::Active, EscrowError::InvalidState);
        let now = Clock::get()?.unix_timestamp;
        let resume_final = a.resumed || now > a.resume_deadline + a.window();
        let expired = now > a.expires_at + a.window();
        let capped = a.accepted_units == a.max_units;
        let signed_by = |signer: &Option<Signer>, wallet: &Pubkey| {
            signer.as_ref().map(|s| s.key() == *wallet).unwrap_or(false)
        };
        let mutual = signed_by(&ctx.accounts.buyer, &a.buyer_wallet)
            && signed_by(&ctx.accounts.provider, &a.provider_wallet);
        require!(
            expired || (resume_final && (capped || mutual)),
            EscrowError::TooEarly
        );

        let split = settlement::split(
            &settlement::Economics {
                escrow: a.escrow,
                rate: a.rate,
                max_units: a.max_units,
                seller_comp: a.seller_comp,
                fee_rate: a.fee_rate,
                fee_cap: a.fee_cap,
            },
            a.accepted_units,
            a.interrupted,
            a.resumed,
        )
        .ok_or(EscrowError::Arithmetic)?;
        a.owed = [split.provider, split.seller, split.fee, split.refund];
        let total = a.owed.iter().try_fold(0u64, |sum, v| sum.checked_add(*v));
        require!(total == Some(a.deposited), EscrowError::Arithmetic);
        a.state = if a.owed == a.paid {
            State::Closed
        } else {
            State::Settling
        };
        emit!(Settled {
            agreement: a.key(),
            provider: split.provider,
            seller: split.seller,
            fee: split.fee,
            refund: split.refund,
        });
        Ok(())
    }

    /// Pay one recipient what `settle` fixed, once. Anyone may crank it; the
    /// tokens can only go to an account the recipient's wallet owns.
    pub fn payout(ctx: Context<Payout>, recipient: Recipient) -> Result<()> {
        let a = &ctx.accounts.agreement;
        require!(a.state == State::Settling, EscrowError::InvalidState);
        let wallet = match recipient {
            Recipient::Provider => a.provider_wallet,
            Recipient::Seller => a.seller_wallet,
            Recipient::Fee => a.fee_wallet,
            Recipient::Buyer => a.buyer_wallet,
        };
        require!(
            ctx.accounts.destination.owner == wallet,
            EscrowError::WrongRecipient
        );
        let i = recipient as usize;
        let amount = a.owed[i]
            .checked_sub(a.paid[i])
            .ok_or(EscrowError::Arithmetic)?;
        require!(amount > 0, EscrowError::AlreadyPaid);
        pay_from_vault(
            a,
            &ctx.accounts.vault,
            &ctx.accounts.destination,
            &ctx.accounts.mint,
            &ctx.accounts.token_program,
            amount,
        )?;
        let a = &mut ctx.accounts.agreement;
        a.paid[i] = a.owed[i];
        if a.paid == a.owed {
            a.state = State::Closed;
        }
        emit!(Paid {
            agreement: a.key(),
            recipient: i as u8,
            amount
        });
        Ok(())
    }

    /// Close an agreement whose seller was never interrupted. A draft closes
    /// after the funding deadline; a funded one refunds the buyer in full
    /// after the handover deadline plus the submission window, or earlier
    /// when the seller co-signs that it was not interrupted.
    pub fn expire_refund(ctx: Context<ExpireRefund>) -> Result<()> {
        let a = &ctx.accounts.agreement;
        let now = Clock::get()?.unix_timestamp;
        match a.state {
            State::Draft => {
                require!(now > a.funding_deadline, EscrowError::TooEarly);
                ctx.accounts.agreement.state = State::Closed;
            }
            State::Funded => {
                let seller_waives = ctx
                    .accounts
                    .seller
                    .as_ref()
                    .map(|s| s.key() == a.seller_wallet)
                    .unwrap_or(false);
                require!(
                    seller_waives || now > a.handover_deadline + a.window(),
                    EscrowError::TooEarly
                );
                require!(
                    ctx.accounts.buyer_token.owner == a.buyer_wallet,
                    EscrowError::WrongRecipient
                );
                let amount = a.deposited;
                pay_from_vault(
                    a,
                    &ctx.accounts.vault,
                    &ctx.accounts.buyer_token,
                    &ctx.accounts.mint,
                    &ctx.accounts.token_program,
                    amount,
                )?;
                let a = &mut ctx.accounts.agreement;
                a.owed = [0, 0, 0, amount];
                a.paid = a.owed;
                a.state = State::Closed;
                emit!(Refunded {
                    agreement: a.key(),
                    amount
                });
            }
            _ => return err!(EscrowError::InvalidState),
        }
        Ok(())
    }

    /// Return the whole bond to the provider once the buyer escrow is settled
    /// or closed. This gate carries no claim against the bond (G3).
    pub fn return_bond(ctx: Context<ReturnBond>) -> Result<()> {
        let a = &ctx.accounts.agreement;
        require!(
            matches!(a.state, State::Settling | State::Closed),
            EscrowError::InvalidState
        );
        let amount = a
            .bond_deposited
            .checked_sub(a.bond_returned)
            .ok_or(EscrowError::Arithmetic)?;
        require!(amount > 0, EscrowError::BondNotApplicable);
        require!(
            ctx.accounts.provider_token.owner == a.provider_wallet,
            EscrowError::WrongRecipient
        );
        pay_from_vault(
            a,
            &ctx.accounts.bond_vault,
            &ctx.accounts.provider_token,
            &ctx.accounts.mint,
            &ctx.accounts.token_program,
            amount,
        )?;
        ctx.accounts.agreement.bond_returned = ctx.accounts.agreement.bond_deposited;
        Ok(())
    }

    /// Delete the job ledger of a Closed agreement and send its rent to the
    /// wallet the controller named at `open`. The agreement account stays, so the
    /// same terms can never be opened again and no receipt can meter.
    pub fn close_jobs(ctx: Context<CloseJobs>) -> Result<()> {
        require!(
            ctx.accounts.agreement.state == State::Closed,
            EscrowError::InvalidState
        );
        let jobs = ctx.accounts.jobs.to_account_info();
        require_keys_eq!(*jobs.owner, crate::ID, EscrowError::InvalidState);
        let recipient = ctx.accounts.rent_recipient.to_account_info();
        let lamports = jobs.lamports();
        **recipient.try_borrow_mut_lamports()? = recipient
            .lamports()
            .checked_add(lamports)
            .ok_or(EscrowError::Arithmetic)?;
        **jobs.try_borrow_mut_lamports()? = 0;
        jobs.assign(&anchor_lang::system_program::ID);
        jobs.resize(0)?;
        Ok(())
    }
}

/// Key and message of the Ed25519 instruction `back` places before this one.
/// The runtime has already verified that signature or failed the transaction.
fn signed_message(instructions: &AccountInfo, back: u16) -> Result<(Pubkey, Vec<u8>)> {
    let current = load_current_index_checked(instructions)?;
    require!(current >= back, EscrowError::MissingSignatureInstruction);
    let ix = load_instruction_at_checked(usize::from(current - back), instructions)?;
    require!(
        ix.program_id == ED25519_PROGRAM_ID,
        EscrowError::MissingSignatureInstruction
    );
    let (key, message) = wire::parse_ed25519_instruction(&ix.data)
        .ok_or(EscrowError::MalformedSignatureInstruction)?;
    Ok((Pubkey::new_from_array(key), message.to_vec()))
}

/// Insert `job_id` into the sorted ledger, growing it by one entry at the
/// payer's expense; a job already present is refused.
fn record_job<'info>(
    jobs: &UncheckedAccount<'info>,
    payer: &Signer<'info>,
    system_program: &Program<'info, System>,
    job_id: &[u8; JOB_ID_LEN],
) -> Result<()> {
    let info = jobs.to_account_info();
    require_keys_eq!(*info.owner, crate::ID, EscrowError::InvalidState);
    let old_len = info.data_len();
    let count = {
        let data = info.try_borrow_data()?;
        let raw: [u8; 8] = data[8..JOB_LEDGER_HEADER]
            .try_into()
            .map_err(|_| error!(EscrowError::Arithmetic))?;
        u64::from_le_bytes(raw) as usize
    };
    require!(
        old_len == JOB_LEDGER_HEADER + count * JOB_ID_LEN,
        EscrowError::Arithmetic
    );
    let at = {
        let data = info.try_borrow_data()?;
        let entry = |i: usize| {
            let start = JOB_LEDGER_HEADER + i * JOB_ID_LEN;
            &data[start..start + JOB_ID_LEN]
        };
        let (mut low, mut high) = (0usize, count);
        while low < high {
            let mid = low + (high - low) / 2;
            match entry(mid).cmp(&job_id[..]) {
                core::cmp::Ordering::Less => low = mid + 1,
                core::cmp::Ordering::Greater => high = mid,
                core::cmp::Ordering::Equal => return err!(EscrowError::DuplicateJob),
            }
        }
        low
    };
    let new_len = old_len + JOB_ID_LEN;
    let shortfall = Rent::get()?
        .minimum_balance(new_len)
        .saturating_sub(info.lamports());
    if shortfall > 0 {
        anchor_lang::system_program::transfer(
            CpiContext::new(
                system_program.key(),
                anchor_lang::system_program::Transfer {
                    from: payer.to_account_info(),
                    to: info.clone(),
                },
            ),
            shortfall,
        )?;
    }
    info.resize(new_len)?;
    let mut data = info.try_borrow_mut_data()?;
    let start = JOB_LEDGER_HEADER + at * JOB_ID_LEN;
    data.copy_within(start..old_len, start + JOB_ID_LEN);
    data[start..start + JOB_ID_LEN].copy_from_slice(job_id);
    data[8..JOB_LEDGER_HEADER].copy_from_slice(&((count + 1) as u64).to_le_bytes());
    Ok(())
}

fn check_ack(a: &Agreement, ack: &wire::Ack, signer: &Pubkey, expected: &Pubkey) -> Result<()> {
    require!(
        signer == expected && ack.signer_id == expected.to_bytes(),
        EscrowError::UnauthorizedSigner
    );
    require!(
        ack.network_id == a.network_id
            && ack.agreement_id == a.agreement_id
            && ack.terms_hash == a.terms_hash,
        EscrowError::AgreementMismatch
    );
    Ok(())
}

fn pay_from_vault<'info>(
    agreement: &Account<'info, Agreement>,
    vault: &Account<'info, TokenAccount>,
    destination: &Account<'info, TokenAccount>,
    mint: &Account<'info, Mint>,
    token_program: &Program<'info, Token>,
    amount: u64,
) -> Result<()> {
    let seeds: &[&[u8]] = &[AGREEMENT_SEED, &agreement.terms_hash, &[agreement.bump]];
    token::transfer_checked(
        CpiContext::new_with_signer(
            token_program.key(),
            TransferChecked {
                from: vault.to_account_info(),
                mint: mint.to_account_info(),
                to: destination.to_account_info(),
                authority: agreement.to_account_info(),
            },
            &[seeds],
        ),
        amount,
        mint.decimals,
    )
}

#[derive(Accounts)]
pub struct Configure<'info> {
    #[account(mut)]
    pub authority: Signer<'info>,
    #[account(
        init_if_needed,
        payer = authority,
        space = 8 + Config::INIT_SPACE,
        seeds = [CONFIG_SEED],
        bump
    )]
    pub config: Account<'info, Config>,
    #[account(
        constraint = program.programdata_address()? == Some(program_data.key()) @ EscrowError::ConfigAuthority
    )]
    pub program: Program<'info, crate::program::LifeboatEscrow>,
    #[account(
        constraint = program_data.upgrade_authority_address == Some(authority.key()) @ EscrowError::ConfigAuthority
    )]
    pub program_data: Account<'info, ProgramData>,
    pub system_program: Program<'info, System>,
}

#[derive(Accounts)]
#[instruction(terms: Vec<u8>)]
pub struct Open<'info> {
    /// Pays the rent. The address depends only on the terms hash, so the
    /// same terms cannot have two agreements.
    #[account(mut)]
    pub payer: Signer<'info>,
    /// Must be the terms' `controller_id` (checked in the handler): only a
    /// transaction the controller signed can open its terms.
    pub controller: Signer<'info>,
    /// CHECK: any wallet; recorded as the receiver of the job ledger's rent.
    pub rent_recipient: UncheckedAccount<'info>,
    #[account(
        init,
        payer = payer,
        space = 8 + Agreement::INIT_SPACE,
        seeds = [AGREEMENT_SEED, solana_sha256_hasher::hash(&terms).as_ref()],
        bump
    )]
    pub agreement: Box<Account<'info, Agreement>>,
    #[account(
        init,
        payer = payer,
        space = 8 + JobLedger::INIT_SPACE,
        seeds = [JOBS_SEED, agreement.key().as_ref()],
        bump
    )]
    pub jobs: Account<'info, JobLedger>,
    #[account(seeds = [CONFIG_SEED], bump = config.bump)]
    pub config: Account<'info, Config>,
    #[account(
        init,
        payer = payer,
        seeds = [VAULT_SEED, agreement.key().as_ref()],
        bump,
        token::mint = mint,
        token::authority = agreement,
    )]
    pub vault: Box<Account<'info, TokenAccount>>,
    pub mint: Box<Account<'info, Mint>>,
    pub token_program: Program<'info, Token>,
    pub system_program: Program<'info, System>,
}

#[derive(Accounts)]
pub struct Fund<'info> {
    #[account(address = agreement.buyer_wallet @ EscrowError::Unauthorized)]
    pub buyer: Signer<'info>,
    #[account(mut)]
    pub agreement: Box<Account<'info, Agreement>>,
    #[account(mut, seeds = [VAULT_SEED, agreement.key().as_ref()], bump)]
    pub vault: Box<Account<'info, TokenAccount>>,
    #[account(mut, token::mint = mint, token::authority = buyer)]
    pub buyer_token: Box<Account<'info, TokenAccount>>,
    #[account(address = agreement.mint)]
    pub mint: Box<Account<'info, Mint>>,
    pub token_program: Program<'info, Token>,
}

#[derive(Accounts)]
pub struct FundBond<'info> {
    #[account(mut, address = agreement.provider_wallet @ EscrowError::Unauthorized)]
    pub provider: Signer<'info>,
    #[account(mut)]
    pub agreement: Box<Account<'info, Agreement>>,
    #[account(
        init,
        payer = provider,
        seeds = [BOND_VAULT_SEED, agreement.key().as_ref()],
        bump,
        token::mint = mint,
        token::authority = agreement,
    )]
    pub bond_vault: Box<Account<'info, TokenAccount>>,
    #[account(mut, token::mint = mint, token::authority = provider)]
    pub provider_token: Box<Account<'info, TokenAccount>>,
    #[account(address = agreement.mint)]
    pub mint: Box<Account<'info, Mint>>,
    pub token_program: Program<'info, Token>,
    pub system_program: Program<'info, System>,
}

#[derive(Accounts)]
pub struct Evidence<'info> {
    #[account(mut)]
    pub agreement: Box<Account<'info, Agreement>>,
    /// CHECK: the instructions sysvar, fixed by address.
    #[account(address = INSTRUCTIONS_SYSVAR_ID)]
    pub instructions: UncheckedAccount<'info>,
}

#[derive(Accounts)]
pub struct Meter<'info> {
    #[account(mut)]
    pub agreement: Box<Account<'info, Agreement>>,
    /// CHECK: the instructions sysvar, fixed by address.
    #[account(address = INSTRUCTIONS_SYSVAR_ID)]
    pub instructions: UncheckedAccount<'info>,
    /// CHECK: this agreement's job ledger, fixed by seeds; `record_job` checks its owner and length.
    #[account(mut, seeds = [JOBS_SEED, agreement.key().as_ref()], bump)]
    pub jobs: UncheckedAccount<'info>,
    #[account(mut)]
    pub payer: Signer<'info>,
    pub system_program: Program<'info, System>,
}

#[derive(Accounts)]
pub struct Settle<'info> {
    #[account(mut)]
    pub agreement: Box<Account<'info, Agreement>>,
    pub buyer: Option<Signer<'info>>,
    pub provider: Option<Signer<'info>>,
}

#[derive(Accounts)]
pub struct Payout<'info> {
    #[account(mut)]
    pub agreement: Box<Account<'info, Agreement>>,
    #[account(mut, seeds = [VAULT_SEED, agreement.key().as_ref()], bump)]
    pub vault: Box<Account<'info, TokenAccount>>,
    #[account(mut, token::mint = mint)]
    pub destination: Box<Account<'info, TokenAccount>>,
    #[account(address = agreement.mint)]
    pub mint: Box<Account<'info, Mint>>,
    pub token_program: Program<'info, Token>,
}

#[derive(Accounts)]
pub struct ExpireRefund<'info> {
    #[account(mut)]
    pub agreement: Box<Account<'info, Agreement>>,
    #[account(mut, seeds = [VAULT_SEED, agreement.key().as_ref()], bump)]
    pub vault: Box<Account<'info, TokenAccount>>,
    #[account(mut, token::mint = mint)]
    pub buyer_token: Box<Account<'info, TokenAccount>>,
    #[account(address = agreement.mint)]
    pub mint: Box<Account<'info, Mint>>,
    pub seller: Option<Signer<'info>>,
    pub token_program: Program<'info, Token>,
}

#[derive(Accounts)]
pub struct ReturnBond<'info> {
    #[account(mut)]
    pub agreement: Box<Account<'info, Agreement>>,
    #[account(mut, seeds = [BOND_VAULT_SEED, agreement.key().as_ref()], bump)]
    pub bond_vault: Box<Account<'info, TokenAccount>>,
    #[account(mut, token::mint = mint)]
    pub provider_token: Box<Account<'info, TokenAccount>>,
    #[account(address = agreement.mint)]
    pub mint: Box<Account<'info, Mint>>,
    pub token_program: Program<'info, Token>,
}

#[derive(Accounts)]
pub struct CloseJobs<'info> {
    pub agreement: Box<Account<'info, Agreement>>,
    /// CHECK: this agreement's job ledger, fixed by seeds; the handler checks its owner.
    #[account(mut, seeds = [JOBS_SEED, agreement.key().as_ref()], bump)]
    pub jobs: UncheckedAccount<'info>,
    /// CHECK: only receives lamports; fixed to the wallet recorded at `open`.
    #[account(mut, address = agreement.rent_recipient @ EscrowError::WrongRecipient)]
    pub rent_recipient: UncheckedAccount<'info>,
}

#[event]
pub struct AgreementOpened {
    pub agreement: Pubkey,
    pub terms_hash: [u8; 32],
}

#[event]
pub struct EscrowFunded {
    pub agreement: Pubkey,
    pub amount: u64,
}

#[event]
pub struct ReleaseAccepted {
    pub agreement: Pubkey,
    pub kind: u8,
    pub occurred_at: i64,
}

#[event]
pub struct MeterAccepted {
    pub agreement: Pubkey,
    pub cumulative_accepted_units: u64,
    pub sequence: u64,
    pub lease_epoch: u64,
}

#[event]
pub struct ResumeConfirmed {
    pub agreement: Pubkey,
    pub occurred_at: i64,
}

#[event]
pub struct Settled {
    pub agreement: Pubkey,
    pub provider: u64,
    pub seller: u64,
    pub fee: u64,
    pub refund: u64,
}

#[event]
pub struct Paid {
    pub agreement: Pubkey,
    pub recipient: u8,
    pub amount: u64,
}

#[event]
pub struct Refunded {
    pub agreement: Pubkey,
    pub amount: u64,
}
