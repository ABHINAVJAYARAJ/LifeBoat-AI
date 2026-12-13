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
    pub fn open(ctx: Context<Open>, terms: Vec<u8>, parties: Parties) -> Result<()> {
        let t = wire::parse_terms(&terms).ok_or(EscrowError::MalformedTerms)?;
        require!(
            t.network_id == NETWORK_ID
                && t.program_id == crate::ID.to_bytes()
                && t.mint == ctx.accounts.mint.key().to_bytes(),
            EscrowError::TermsBindingMismatch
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
        a.buyer_wallet = ctx.accounts.buyer.key();
        a.seller_wallet = parties.seller_wallet;
        a.provider_wallet = parties.provider_wallet;
        a.fee_wallet = ctx.accounts.config.fee_wallet;
        a.seller_ack_key = parties.seller_ack_key;
        a.provider_ack_key = parties.provider_wallet;
        a.verifier = Pubkey::new_from_array(t.verifier_id);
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

    /// Confirm one key declared at `open` from a message its owner signed, in
    /// the preceding Ed25519 instruction: the seller's consent (seller
    /// wallet), the provider's consent (provider wallet and revocation key),
    /// or the provider's enrolment grant for the seller worker (stop key).
    pub fn confirm_party(ctx: Context<Evidence>) -> Result<()> {
        let (signer, message) = signed_message(&ctx.accounts.instructions)?;
        let a = &mut ctx.accounts.agreement;
        require!(a.state == State::Draft, EscrowError::InvalidState);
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
        a.state = State::Funded;
        emit!(EscrowFunded {
            agreement: a.key(),
            amount
        });
        Ok(())
    }

    /// Record the seller's interruption from a signed stop acknowledgement
    /// (seller worker) or lease revocation (provider) in the preceding
    /// Ed25519 instruction. Seller compensation is owed from here on.
    pub fn accept_release(ctx: Context<Evidence>) -> Result<()> {
        let (signer, message) = signed_message(&ctx.accounts.instructions)?;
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
        require!(
            ack.occurred_at <= a.handover_deadline && ack.occurred_at <= now + MAX_CLOCK_SKEW_SECS,
            EscrowError::MessageTimeInvalid
        );
        require!(
            now <= a.handover_deadline + a.window(),
            EscrowError::DeadlinePassed
        );
        a.interrupted = true;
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
    /// the preceding Ed25519 instruction. Anyone may relay it.
    pub fn accept_meter(ctx: Context<Evidence>) -> Result<()> {
        let (signer, message) = signed_message(&ctx.accounts.instructions)?;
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
        // The buyer runs under an epoch granted after the seller's was revoked.
        // A failover moves to a higher epoch; older ones stay fenced.
        require!(
            r.lease_epoch > a.current_slot_epoch && r.lease_epoch >= a.meter_epoch,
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
            r.cumulative_accepted_units > a.accepted_units,
            EscrowError::CumulativeNotIncreasing
        );
        require!(
            r.cumulative_accepted_units <= a.max_units,
            EscrowError::OverCap
        );
        require!(r.job_id != a.last_job_id, EscrowError::DuplicateJob);
        a.last_job_id = r.job_id;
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
        let (signer, message) = signed_message(&ctx.accounts.instructions)?;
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
        } else {
            return err!(EscrowError::SlotMismatch);
        }
        let now = Clock::get()?.unix_timestamp;
        require!(
            ack.occurred_at <= a.resume_deadline && ack.occurred_at <= now + MAX_CLOCK_SKEW_SECS,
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
}

/// Key and message of the Ed25519 instruction directly before this one.
/// The runtime has already verified that signature or failed the transaction.
fn signed_message(instructions: &AccountInfo) -> Result<(Pubkey, Vec<u8>)> {
    let current = load_current_index_checked(instructions)?;
    require!(current > 0, EscrowError::MissingSignatureInstruction);
    let ix = load_instruction_at_checked(usize::from(current - 1), instructions)?;
    require!(
        ix.program_id == ED25519_PROGRAM_ID,
        EscrowError::MissingSignatureInstruction
    );
    let (key, message) = wire::parse_ed25519_instruction(&ix.data)
        .ok_or(EscrowError::MalformedSignatureInstruction)?;
    Ok((Pubkey::new_from_array(key), message.to_vec()))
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
    let seeds: &[&[u8]] = &[
        AGREEMENT_SEED,
        agreement.buyer_wallet.as_ref(),
        &agreement.agreement_id,
        &[agreement.bump],
    ];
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
    #[account(mut)]
    pub buyer: Signer<'info>,
    #[account(
        init,
        payer = buyer,
        space = 8 + Agreement::INIT_SPACE,
        seeds = [
            AGREEMENT_SEED,
            buyer.key().as_ref(),
            terms.get(52..68).ok_or(EscrowError::MalformedTerms)?,
        ],
        bump
    )]
    pub agreement: Box<Account<'info, Agreement>>,
    #[account(seeds = [CONFIG_SEED], bump = config.bump)]
    pub config: Account<'info, Config>,
    #[account(
        init,
        payer = buyer,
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
