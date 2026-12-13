"""Decoding of the on-chain `Agreement` account and programme error codes."""

from __future__ import annotations

import enum
import hashlib
import struct
from dataclasses import dataclass

from solders.pubkey import Pubkey

_DISCRIMINATOR = hashlib.sha256(b"account:Agreement").digest()[:8]
_LAYOUT = struct.Struct("<10B16s32s16s16s16s16sQ16sQ16s32s" + "32s" * 10 + "7Q4qI2q4Q4Q4Q2Q")

# Order of `EscrowError` in programs/lifeboat_escrow/src/error.rs; codes start at 6000.
ERRORS = (
    "MalformedTerms",
    "TermsBindingMismatch",
    "TermsOutOfBounds",
    "TermsDeadlines",
    "InvalidState",
    "Unauthorized",
    "DeadlinePassed",
    "TooEarly",
    "BondNotFunded",
    "BondNotApplicable",
    "MissingSignatureInstruction",
    "MalformedSignatureInstruction",
    "UnauthorizedSigner",
    "MalformedMessage",
    "AgreementMismatch",
    "PartyMismatch",
    "SlotMismatch",
    "EpochMismatch",
    "WrongAckKind",
    "MessageTimeInvalid",
    "ReplayedReceipt",
    "CumulativeNotIncreasing",
    "OverCap",
    "AlreadyPaid",
    "WrongRecipient",
    "Arithmetic",
    "PartiesNotBound",
    "BindingMismatch",
    "DuplicateJob",
    "ConfigAuthority",
    "CheckpointMismatch",
    "SequenceGap",
    "CumulativeGap",
    "SlotReturned",
    "CommandMismatch",
)


# Anchor framework errors the account constraints can raise.
ANCHOR_ERRORS = {
    2001: "ConstraintHasOne",
    2003: "ConstraintRaw",
    2006: "ConstraintSeeds",
    2012: "ConstraintAddress",
    2014: "ConstraintTokenMint",
    2015: "ConstraintTokenOwner",
    3007: "AccountOwnedByWrongProgram",
    3010: "AccountNotSigner",
    3012: "AccountNotInitialized",
}


def error_name(code: int) -> str:
    """Name of a programme or Anchor error code; `Custom(n)` for anything else."""
    index = code - 6000
    if 0 <= index < len(ERRORS):
        return ERRORS[index]
    return ANCHOR_ERRORS.get(code, f"Custom({code})")


class State(enum.IntEnum):
    DRAFT = 0
    FUNDED = 1
    ACTIVE = 2
    SETTLING = 3
    CLOSED = 4


@dataclass(frozen=True)
class Agreement:
    state: State
    network_id: int
    interrupted: bool
    resumed: bool
    parties_bound: bool
    slot_returned: bool
    controller: Pubkey
    rent_recipient: Pubkey
    funded_at: int
    interrupted_at: int
    agreement_id: bytes
    terms_hash: bytes
    buyer_wallet: Pubkey
    seller_wallet: Pubkey
    provider_wallet: Pubkey
    fee_wallet: Pubkey
    seller_ack_key: Pubkey
    verifier: Pubkey
    mint: Pubkey
    escrow: int
    bond: int
    deposited: int
    accepted_units: int
    last_sequence: int
    meter_epoch: int
    owed: tuple[int, int, int, int]
    paid: tuple[int, int, int, int]
    bond_deposited: int
    bond_returned: int

    @property
    def remaining_locked(self) -> int:
        """Buyer tokens the vault still owes to someone."""
        return self.deposited - sum(self.paid)


def decode_agreement(data: bytes) -> Agreement:
    if data[:8] != _DISCRIMINATOR or len(data) < 8 + _LAYOUT.size:
        raise ValueError("not a lifeboat_escrow Agreement account")
    f = _LAYOUT.unpack_from(data, 8)
    keys = [Pubkey.from_bytes(k) for k in f[21:31]]
    # 7 economics, 4 deadlines, window, funded_at, interrupted_at, then the counters.
    numbers = f[31:43] + f[45:]
    return Agreement(
        state=State(f[1]),
        network_id=f[2],
        interrupted=bool(f[3]),
        resumed=bool(f[4]),
        parties_bound=bool(f[5] and f[6] and f[7] and f[8]),
        slot_returned=bool(f[9]),
        controller=keys[7],
        funded_at=f[43],
        interrupted_at=f[44],
        agreement_id=f[10],
        terms_hash=f[11],
        buyer_wallet=keys[0],
        seller_wallet=keys[1],
        provider_wallet=keys[2],
        fee_wallet=keys[3],
        seller_ack_key=keys[4],
        verifier=keys[6],
        mint=keys[9],
        rent_recipient=keys[8],
        escrow=numbers[0],
        bond=numbers[6],
        deposited=numbers[12],
        accepted_units=numbers[13],
        last_sequence=numbers[14],
        meter_epoch=numbers[15],
        owed=tuple(numbers[16:20]),
        paid=tuple(numbers[20:24]),
        bond_deposited=numbers[24],
        bond_returned=numbers[25],
    )
