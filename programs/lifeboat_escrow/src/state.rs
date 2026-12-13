use anchor_lang::prelude::*;

pub const AGREEMENT_SEED: &[u8] = b"agreement";
pub const VAULT_SEED: &[u8] = b"vault";
pub const BOND_VAULT_SEED: &[u8] = b"bond";
pub const CONFIG_SEED: &[u8] = b"config";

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

/// Keys the terms bytes do not carry. They are only declared here: `fund` is
/// refused until `confirm_party` has matched each one against a message its
/// owner signed (see `docs/escrow-programme.md`).
#[derive(AnchorSerialize, AnchorDeserialize, Clone, Copy, Debug)]
pub struct Parties {
    /// Seller's consent key; seller compensation is paid to token accounts it owns.
    pub seller_wallet: Pubkey,
    /// Provider's consent key; signs lease revocations and owns the provider payout.
    pub provider_wallet: Pubkey,
    /// Seller worker key that signs the stop and resume acknowledgements.
    pub seller_ack_key: Pubkey,
}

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

    pub agreement_id: [u8; 16],
    pub terms_hash: [u8; 32],
    pub buyer_id: [u8; 16],
    pub seller_id: [u8; 16],
    pub provider_id: [u8; 16],
    pub current_slot_id: [u8; 16],
    pub current_slot_epoch: u64,
    pub future_slot_id: [u8; 16],
    pub future_slot_epoch: u64,
    /// Job of the last accepted receipt.
    pub last_job_id: [u8; 16],
    /// Checkpoint hash named by the accepted stop or revocation.
    pub checkpoint_sha256: [u8; 32],

    pub buyer_wallet: Pubkey,
    pub seller_wallet: Pubkey,
    pub provider_wallet: Pubkey,
    pub fee_wallet: Pubkey,
    pub seller_ack_key: Pubkey,
    pub provider_ack_key: Pubkey,
    pub verifier: Pubkey,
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
        self.seller_bound && self.provider_bound && self.stop_key_bound
    }
}
