use anchor_lang::prelude::*;

#[error_code]
pub enum EscrowError {
    #[msg("terms are not the canonical LIFEBOAT_TERMS_V1 encoding")]
    MalformedTerms,
    #[msg("terms name another programme, network or mint")]
    TermsBindingMismatch,
    #[msg("terms violate max_units * rate + seller_comp + fee_cap <= escrow or a bound")]
    TermsOutOfBounds,
    #[msg("terms deadlines are not ordered or already passed")]
    TermsDeadlines,
    #[msg("instruction is not allowed in the agreement's current state")]
    InvalidState,
    #[msg("signer is not the party this instruction requires")]
    Unauthorized,
    #[msg("deadline for this instruction has passed")]
    DeadlinePassed,
    #[msg("too early: the deadline and submission window have not elapsed")]
    TooEarly,
    #[msg("provider bond named in the terms is not funded")]
    BondNotFunded,
    #[msg("terms carry no bond, or the bond is already funded or returned")]
    BondNotApplicable,
    #[msg("no Ed25519 verification instruction directly precedes this instruction")]
    MissingSignatureInstruction,
    #[msg("Ed25519 instruction is not one self-contained signature")]
    MalformedSignatureInstruction,
    #[msg("message was signed by a key the terms do not authorise")]
    UnauthorizedSigner,
    #[msg("message is not a canonical v1 encoding")]
    MalformedMessage,
    #[msg("message is bound to another network, programme, agreement or terms hash")]
    AgreementMismatch,
    #[msg("message names another provider or buyer")]
    PartyMismatch,
    #[msg("message names another slot")]
    SlotMismatch,
    #[msg("message lease epoch is stale or not the one the terms expect")]
    EpochMismatch,
    #[msg("acknowledgement kind or role is not valid for this instruction")]
    WrongAckKind,
    #[msg("message is expired, post-dated or dated after its deadline")]
    MessageTimeInvalid,
    #[msg("receipt sequence does not increase: replayed or stale")]
    ReplayedReceipt,
    #[msg("receipt cumulative count does not exceed the count already accepted")]
    CumulativeNotIncreasing,
    #[msg("receipt cumulative count exceeds max_units")]
    OverCap,
    #[msg("recipient already paid")]
    AlreadyPaid,
    #[msg("token account is not owned by the recipient the agreement names")]
    WrongRecipient,
    #[msg("checked arithmetic failed")]
    Arithmetic,
    #[msg("a declared wallet or key is not yet confirmed by its owner's signed message")]
    PartiesNotBound,
    #[msg("signed message does not confirm the wallet or key declared at open")]
    BindingMismatch,
    #[msg("receipt repeats the job of the last accepted receipt")]
    DuplicateJob,
    #[msg("only the programme's upgrade authority may set the configuration")]
    ConfigAuthority,
    #[msg("resume acknowledgement names a different checkpoint than the stop or revocation")]
    CheckpointMismatch,
    #[msg("sequence is not the last accepted sequence plus one")]
    SequenceGap,
    #[msg("cumulative count is not the last accepted count plus one")]
    CumulativeGap,
    #[msg("the seller has resumed in this slot; the buyer's lease no longer meters")]
    SlotReturned,
    #[msg(
        "acknowledgement does not answer a command signed by the terms' controller for this step"
    )]
    CommandMismatch,
}
