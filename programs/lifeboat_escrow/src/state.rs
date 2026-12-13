use anchor_lang::prelude::*;

pub const AGREEMENT_SEED: &[u8] = b"agreement";
pub const VAULT_SEED: &[u8] = b"vault";
pub const BOND_VAULT_SEED: &[u8] = b"bond";
pub const CONFIG_SEED: &[u8] = b"config";
pub const JOBS_SEED: &[u8] = b"jobs";

/// A signed message may name a time at most this far ahead of the cluster clock.
pub const MAX_CLOCK_SKEW_SECS: i64 = 60;

#[derive(AnchorSerialize, AnchorDeserialize, Clone, Copy, PartialEq, Eq, Debug, InitSpace)]
pub enum State {
    /// Opened; nothing deposited.
    Draft,
    /// Buyer escrow deposited; seller not interrupted.
    Funded,
    /// Seller interruption verified; receipts and resumption accepted.
    Active,
    /// Split frozen; recipients are being paid.
    Settling,
    /// Every obligation paid or refunded.
    Closed,
}

#[derive(AnchorSerialize, AnchorDeserialize, Clone, Copy, PartialEq, Eq, Debug)]
pub enum Recipient {
    Provider,
    Seller,
    Fee,
    Buyer,
}

/// Accepted job ids of one agreement: after the Anchor discriminator, a
/// little-endian u64 count, then that many 16-byte ids in ascending order.
/// It grows by one id per accepted receipt.
#[account]
#[derive(InitSpace)]
pub struct JobLedger {
    pub count: u64,
}

pub const JOB_ID_LEN: usize = 16;
pub const JOB_LEDGER_HEADER: usize = 8 + 8;
/// Solana caps an account at 10 MiB; terms with more units than fit are refused.
pub const MAX_LEDGER_JOBS: u64 = 600_000;

/// Programme-wide settings, writable only by the programme's upgrade authority.
#[account]
#[derive(InitSpace)]
pub struct Config {
    pub bump: u8,
    /// Owner of the token accounts that receive the platform fee.
    pub fee_wallet: Pubkey,
}

#[account]
#[derive(InitSpace)]
pub struct Agreement {
    pub bump: u8,
    pub state: State,
    pub network_id: u8,
    pub interrupted: bool,
    pub resumed: bool,
    pub seller_bound: bool,
    pub provider_bound: bool,
    pub stop_key_bound: bool,
    /// The controller named in the terms has signed the four party keys.
    pub parties_set: bool,
    /// The seller resumed in the original slot; the buyer's lease is fenced.
    pub slot_returned: bool,

    pub agreement_id: [u8; 16],
    pub terms_hash: [u8; 32],
    pub buyer_id: [u8; 16],
    pub seller_id: [u8; 16],
    pub provider_id: [u8; 16],
    pub current_slot_id: [u8; 16],
    pub current_slot_epoch: u64,
    pub future_slot_id: [u8; 16],
    pub future_slot_epoch: u64,
    /// Controller command the accepted stop or revocation answered.
    pub command_id: [u8; 16],
    /// Checkpoint hash named by the accepted stop or revocation.
    pub checkpoint_sha256: [u8; 32],

    pub buyer_wallet: Pubkey,
    pub seller_wallet: Pubkey,
    pub provider_wallet: Pubkey,
    pub fee_wallet: Pubkey,
    pub seller_ack_key: Pubkey,
    pub provider_ack_key: Pubkey,
    pub verifier: Pubkey,
    pub controller: Pubkey,
    /// Named at `open` in a transaction the controller signed; receives the
    /// job ledger's rent at `close_jobs`.
    pub rent_recipient: Pubkey,
    pub mint: Pubkey,

    pub escrow: u64,
    pub rate: u64,
    pub max_units: u64,
    pub seller_comp: u64,
    pub fee_rate: u64,
    pub fee_cap: u64,
    pub bond: u64,

    pub funding_deadline: i64,
    pub handover_deadline: i64,
    pub resume_deadline: i64,
    pub expires_at: i64,
    pub dispute_window_secs: u32,
    /// Cluster time of the buyer's deposit.
    pub funded_at: i64,
    /// `occurred_at` of the accepted stop or revocation.
    pub interrupted_at: i64,

    /// Buyer tokens received by the vault.
    pub deposited: u64,
    /// Highest verifier-signed cumulative count accepted.
    pub accepted_units: u64,
    pub last_sequence: u64,
    /// Highest lease epoch a receipt was accepted for; lower epochs are fenced.
    pub meter_epoch: u64,
    /// Amount owed and amount paid per `Recipient`, fixed by `settle`.
    pub owed: [u64; 4],
    pub paid: [u64; 4],

    pub bond_deposited: u64,
    pub bond_returned: u64,
}

impl Agreement {
    pub fn window(&self) -> i64 {
        i64::from(self.dispute_window_secs)
    }
    pub fn parties_bound(&self) -> bool {
        self.parties_set && self.seller_bound && self.provider_bound && self.stop_key_bound
    }
}
