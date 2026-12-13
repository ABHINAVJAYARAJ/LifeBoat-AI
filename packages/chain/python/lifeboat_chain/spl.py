"""SPL Token instructions needed to set up a test mint and token accounts."""

from __future__ import annotations

import struct

from solders.instruction import AccountMeta, Instruction
from solders.pubkey import Pubkey
from solders.system_program import CreateAccountParams, create_account

from .instructions import TOKEN_PROGRAM_ID

MINT_SIZE = 82
ACCOUNT_SIZE = 165


def create_mint(
    payer: Pubkey,
    mint: Pubkey,
    authority: Pubkey,
    decimals: int,
    rent_lamports: int,
    token_program: Pubkey = TOKEN_PROGRAM_ID,
) -> list[Instruction]:
    """Mint with no freeze authority, so no token account can be frozen."""
    return [
        create_account(
            CreateAccountParams(
                from_pubkey=payer, to_pubkey=mint, lamports=rent_lamports, space=MINT_SIZE, owner=token_program
            )
        ),
        Instruction(
            token_program,
            bytes([20, decimals]) + bytes(authority) + b"\x00",  # InitializeMint2
            [AccountMeta(mint, False, True)],
        ),
    ]


def create_token_account(
    payer: Pubkey,
    account: Pubkey,
    mint: Pubkey,
    owner: Pubkey,
    rent_lamports: int,
    token_program: Pubkey = TOKEN_PROGRAM_ID,
) -> list[Instruction]:
    return [
        create_account(
            CreateAccountParams(
                from_pubkey=payer, to_pubkey=account, lamports=rent_lamports, space=ACCOUNT_SIZE, owner=token_program
            )
        ),
        Instruction(
            token_program,
            bytes([18]) + bytes(owner),  # InitializeAccount3
            [AccountMeta(account, False, True), AccountMeta(mint, False, False)],
        ),
    ]


def mint_to(
    mint: Pubkey, destination: Pubkey, authority: Pubkey, amount: int, token_program: Pubkey = TOKEN_PROGRAM_ID
) -> Instruction:
    return Instruction(
        token_program,
        bytes([7]) + struct.pack("<Q", amount),
        [AccountMeta(mint, False, True), AccountMeta(destination, False, True), AccountMeta(authority, True, False)],
    )


def transfer(source: Pubkey, destination: Pubkey, owner: Pubkey, amount: int) -> Instruction:
    return Instruction(
        TOKEN_PROGRAM_ID,
        bytes([3]) + struct.pack("<Q", amount),
        [AccountMeta(source, False, True), AccountMeta(destination, False, True), AccountMeta(owner, True, False)],
    )
