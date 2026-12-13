"""Instruction builders for `lifeboat_escrow`. Account order mirrors the
`#[derive(Accounts)]` structs in `programs/lifeboat_escrow/src/lib.rs`."""

from __future__ import annotations

import enum
import hashlib
import os
import struct
from dataclasses import dataclass

from solders.instruction import AccountMeta, Instruction
from solders.pubkey import Pubkey

LOCAL_PROGRAM_ID = "HQDeTuJb3udxULmyQ5HRarX8bj69Nn1vbQiF3ChUt2Lp"
DEVNET_PROGRAM_ID = "DLJakY5aPt25HH2PZorWzYVLACr7cx1VFYFfSQaQte5H"
# The programme build and this id must agree; a Devnet build is addressed by setting the variable.
# `LIFEBOAT_ESCROW_PROGRAM_ID` is the earlier name, still read.
PROGRAM_ID = Pubkey.from_string(
    os.environ.get("LIFEBOAT_PROGRAM_ID") or os.environ.get("LIFEBOAT_ESCROW_PROGRAM_ID") or LOCAL_PROGRAM_ID
)
TOKEN_PROGRAM_ID = Pubkey.from_string("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA")
TOKEN_2022_PROGRAM_ID = Pubkey.from_string("TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb")
SYSTEM_PROGRAM_ID = Pubkey.from_string("11111111111111111111111111111111")
ED25519_PROGRAM_ID = Pubkey.from_string("Ed25519SigVerify111111111111111111111111111")
UPGRADEABLE_LOADER_ID = Pubkey.from_string("BPFLoaderUpgradeab1e11111111111111111111111")
INSTRUCTIONS_SYSVAR_ID = Pubkey.from_string("Sysvar1nstructions1111111111111111111111111")


class Recipient(enum.IntEnum):
    PROVIDER = 0
    SELLER = 1
    FEE = 2
    BUYER = 3


PARTIES_TAG = b"LIFEBOAT_PARTIES_V1"


@dataclass(frozen=True)
class Parties:
    """The keys the terms bytes do not carry. The controller named in the terms
    signs them once per agreement (`bind_parties`); nothing else can set them.

    buyer_wallet funds the escrow and receives the refund. seller_wallet is
    the seller's consent key and owns its compensation. provider_wallet is the
    provider's consent key, signs lease revocations and owns the provider
    payout and the bond. seller_ack_key is the seller worker key that signs
    stop and resume acknowledgements.
    """

    buyer_wallet: Pubkey
    seller_wallet: Pubkey
    provider_wallet: Pubkey
    seller_ack_key: Pubkey

    def message(self, network_id: int, agreement_id: bytes, terms_hash: bytes, controller: bytes) -> bytes:
        """Canonical bytes the controller signs. Layout (not yet in layouts.json):
        tag, version u16, network u8, programme id, agreement id, terms hash,
        the four keys in field order, controller key."""
        if len(agreement_id) != 16 or len(terms_hash) != 32 or len(controller) != 32:
            raise ValueError("agreement id is 16 bytes; terms hash and controller key are 32")
        return (
            PARTIES_TAG
            + struct.pack("<HB", 1, network_id)
            + bytes(PROGRAM_ID)
            + agreement_id
            + terms_hash
            + bytes(self.buyer_wallet)
            + bytes(self.seller_wallet)
            + bytes(self.provider_wallet)
            + bytes(self.seller_ack_key)
            + controller
        )


def _disc(name: str) -> bytes:
    return hashlib.sha256(f"global:{name}".encode()).digest()[:8]


def _ro(key: Pubkey, signer: bool = False) -> AccountMeta:
    return AccountMeta(key, signer, False)


def _rw(key: Pubkey, signer: bool = False) -> AccountMeta:
    return AccountMeta(key, signer, True)


def _optional_signer(key: Pubkey | None) -> AccountMeta:
    # Anchor reads an optional account as absent when the programme id is passed.
    return _ro(PROGRAM_ID) if key is None else _ro(key, True)


def agreement_address(terms: bytes) -> Pubkey:
    """One agreement per terms hash: the same terms cannot be opened twice."""
    return Pubkey.find_program_address([b"agreement", hashlib.sha256(terms).digest()], PROGRAM_ID)[0]


def jobs_address(agreement: Pubkey) -> Pubkey:
    return Pubkey.find_program_address([b"jobs", bytes(agreement)], PROGRAM_ID)[0]


def vault_address(agreement: Pubkey) -> Pubkey:
    return Pubkey.find_program_address([b"vault", bytes(agreement)], PROGRAM_ID)[0]


def bond_vault_address(agreement: Pubkey) -> Pubkey:
    return Pubkey.find_program_address([b"bond", bytes(agreement)], PROGRAM_ID)[0]


def config_address() -> Pubkey:
    return Pubkey.find_program_address([b"config"], PROGRAM_ID)[0]


def program_data_address() -> Pubkey:
    return Pubkey.find_program_address([bytes(PROGRAM_ID)], UPGRADEABLE_LOADER_ID)[0]


def configure(upgrade_authority: Pubkey, fee_wallet: Pubkey) -> Instruction:
    """Set the platform fee wallet; must be signed by the programme's upgrade authority."""
    return Instruction(
        PROGRAM_ID,
        _disc("configure") + bytes(fee_wallet),
        [
            _rw(upgrade_authority, True),
            _rw(config_address()),
            _ro(PROGRAM_ID),
            _ro(program_data_address()),
            _ro(SYSTEM_PROGRAM_ID),
        ],
    )


def ed25519_verify(public_key: bytes, signature: bytes, message: bytes) -> Instruction:
    """One signature with key, signature and message inside this instruction."""
    if len(public_key) != 32 or len(signature) != 64:
        raise ValueError("public key must be 32 bytes and signature 64")
    key_at = 16
    sig_at = key_at + 32
    msg_at = sig_at + 64
    same = 0xFFFF
    header = struct.pack("<BB7H", 1, 0, sig_at, same, key_at, same, msg_at, len(message), same)
    return Instruction(ED25519_PROGRAM_ID, header + public_key + signature + message, [])


def open_agreement(
    payer: Pubkey, mint: Pubkey, terms: bytes, *, controller: Pubkey, rent_recipient: Pubkey | None = None
) -> Instruction:
    """Open terms. `controller` (the terms' `controller_id`) must sign the
    transaction; `rent_recipient` (default: the payer) later receives the job
    ledger's rent from `close_jobs`. The wallets come from `bind_parties`."""
    agreement = agreement_address(terms)
    data = _disc("open") + struct.pack("<I", len(terms)) + terms
    return Instruction(
        PROGRAM_ID,
        data,
        [
            _rw(payer, True),
            _ro(controller, True),
            _ro(rent_recipient or payer),
            _rw(agreement),
            _rw(jobs_address(agreement)),
            _ro(config_address()),
            _rw(vault_address(agreement)),
            _ro(mint),
            _ro(TOKEN_PROGRAM_ID),
            _ro(SYSTEM_PROGRAM_ID),
        ],
    )


def bind_parties(agreement: Pubkey, controller: bytes, signature: bytes, message: bytes) -> list[Instruction]:
    """The controller's signature over `Parties.message`."""
    return _signed("bind_parties", agreement, controller, signature, message)


def confirm_party(agreement: Pubkey, signer: bytes, signature: bytes, message: bytes) -> list[Instruction]:
    """Seller consent (role 2), provider consent (role 3) or the provider's enrolment grant for the stop key."""
    return _signed("confirm_party", agreement, signer, signature, message)


def fund(buyer: Pubkey, agreement: Pubkey, buyer_token: Pubkey, mint: Pubkey) -> Instruction:
    return Instruction(
        PROGRAM_ID,
        _disc("fund"),
        [
            _ro(buyer, True),
            _rw(agreement),
            _rw(vault_address(agreement)),
            _rw(buyer_token),
            _ro(mint),
            _ro(TOKEN_PROGRAM_ID),
        ],
    )


def fund_bond(provider: Pubkey, agreement: Pubkey, provider_token: Pubkey, mint: Pubkey) -> Instruction:
    return Instruction(
        PROGRAM_ID,
        _disc("fund_bond"),
        [
            _rw(provider, True),
            _rw(agreement),
            _rw(bond_vault_address(agreement)),
            _rw(provider_token),
            _ro(mint),
            _ro(TOKEN_PROGRAM_ID),
            _ro(SYSTEM_PROGRAM_ID),
        ],
    )


def _evidence(name: str, agreement: Pubkey) -> Instruction:
    return Instruction(PROGRAM_ID, _disc(name), [_rw(agreement), _ro(INSTRUCTIONS_SYSVAR_ID)])


def _signed(name: str, agreement: Pubkey, public_key: bytes, signature: bytes, message: bytes) -> list[Instruction]:
    return [ed25519_verify(public_key, signature, message), _evidence(name, agreement)]


def accept_release(
    agreement: Pubkey,
    command: tuple[bytes, bytes, bytes],
    ack: tuple[bytes, bytes, bytes],
) -> list[Instruction]:
    """`command`: (controller key, signature, command bytes) for the stop or
    revocation. `ack`: (signer, signature, ack bytes) answering it: stop
    acknowledgement (kind 2, seller worker) or lease revocation (kind 3, provider)."""
    return [ed25519_verify(*command), ed25519_verify(*ack), _evidence("accept_release", agreement)]


def accept_meter(
    agreement: Pubkey, verifier: bytes, signature: bytes, receipt: bytes, *, payer: Pubkey
) -> list[Instruction]:
    """One receipt accepts one job. `payer` signs and pays the rent for the stored job id."""
    return [
        ed25519_verify(verifier, signature, receipt),
        Instruction(
            PROGRAM_ID,
            _disc("accept_meter"),
            [
                _rw(agreement),
                _ro(INSTRUCTIONS_SYSVAR_ID),
                _rw(jobs_address(agreement)),
                _rw(payer, True),
                _ro(SYSTEM_PROGRAM_ID),
            ],
        ),
    ]


def confirm_resume(agreement: Pubkey, signer: bytes, signature: bytes, ack: bytes) -> list[Instruction]:
    return _signed("confirm_resume", agreement, signer, signature, ack)


def settle(agreement: Pubkey, *, buyer: Pubkey | None = None, provider: Pubkey | None = None) -> Instruction:
    return Instruction(
        PROGRAM_ID,
        _disc("settle"),
        [_rw(agreement), _optional_signer(buyer), _optional_signer(provider)],
    )


def payout(agreement: Pubkey, recipient: Recipient, destination: Pubkey, mint: Pubkey) -> Instruction:
    return Instruction(
        PROGRAM_ID,
        _disc("payout") + bytes([int(recipient)]),
        [
            _rw(agreement),
            _rw(vault_address(agreement)),
            _rw(destination),
            _ro(mint),
            _ro(TOKEN_PROGRAM_ID),
        ],
    )


def expire_refund(agreement: Pubkey, buyer_token: Pubkey, mint: Pubkey, *, seller: Pubkey | None = None) -> Instruction:
    return Instruction(
        PROGRAM_ID,
        _disc("expire_refund"),
        [
            _rw(agreement),
            _rw(vault_address(agreement)),
            _rw(buyer_token),
            _ro(mint),
            _optional_signer(seller),
            _ro(TOKEN_PROGRAM_ID),
        ],
    )


def return_bond(agreement: Pubkey, provider_token: Pubkey, mint: Pubkey) -> Instruction:
    return Instruction(
        PROGRAM_ID,
        _disc("return_bond"),
        [
            _rw(agreement),
            _rw(bond_vault_address(agreement)),
            _rw(provider_token),
            _ro(mint),
            _ro(TOKEN_PROGRAM_ID),
        ],
    )


def close_jobs(agreement: Pubkey, rent_recipient: Pubkey) -> Instruction:
    """Delete a Closed agreement's job ledger; its rent goes to the wallet named at `open`."""
    return Instruction(
        PROGRAM_ID,
        _disc("close_jobs"),
        [_ro(agreement), _rw(jobs_address(agreement)), _rw(rent_recipient)],
    )
