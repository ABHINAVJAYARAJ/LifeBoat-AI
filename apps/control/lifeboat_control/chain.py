"""Controller-to-chain escrow adapter for the `lifeboat_escrow` Solana programme.

Submits `open`, `bind_parties`, `confirm_party`, `fund` (and optional `fund_bond`),
`accept_release`, batched `accept_meter` (`meter_to`), `confirm_resume`, `settle`,
`payout`, `expire_refund`, and `close_jobs` through `lifeboat_chain.EscrowClient`
(SQLite-journalled, idempotent) and verifies every transition by reading back the
confirmed on-chain `Agreement` account and SPL token balances.

Only imports `lifeboat_chain` / `solders` when `EscrowChainAdapter` is instantiated,
so the control plane still runs in simulated mode without the optional `chain` extra.
"""

from __future__ import annotations

import base64
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from lifeboat_schema import wire

BATCH_TRANSACTIONS = 20
PARTY_NAMES = ("buyer", "provider", "seller", "fee")


class ChainError(RuntimeError):
    """An on-chain submission failed, was rejected, or did not confirm."""


@dataclass(frozen=True)
class ChainFundingResult:
    agreement_address: str
    tx_signature: str
    signatures: dict[str, str]
    chain_state: str
    funded_at: int
    deposited: int
    balances_before: dict[str, int]
    balances_after: dict[str, int]
    verified_on_chain: bool = True


@dataclass(frozen=True)
class ChainStepResult:
    agreement_address: str
    tx_signature: str
    chain_state: str
    verified_on_chain: bool = True


@dataclass(frozen=True)
class ChainMeterResult:
    agreement_address: str
    accepted_units: int
    last_sequence: int
    meter_epoch: int
    tx_signatures: list[str]
    chain_state: str
    verified_on_chain: bool = True


@dataclass(frozen=True)
class ChainSettleResult:
    agreement_address: str
    settle_signature: str
    payout_signature: str | None
    owed: tuple[int, int, int, int]
    paid: tuple[int, int, int, int]
    balances_before: dict[str, int]
    balances_after: dict[str, int]
    chain_state: str
    verified_on_chain: bool = True


@dataclass(frozen=True)
class ChainConfig:
    rpc_url: str
    journal_path: Path | str
    payer: Any  # solders.keypair.Keypair
    controller: Any  # cryptography Ed25519PrivateKey
    buyer: Any  # solders.keypair.Keypair
    provider: Any  # solders.keypair.Keypair
    mint: Any  # solders.pubkey.Pubkey
    tokens: dict[str, Any]  # {"buyer": Pubkey, "seller": Pubkey, "provider": Pubkey, "fee": Pubkey}
    settlement_mode: str = "local_validator"
    commitment: str = "confirmed"
    wait_secs: float = 30.0
    seller: Any | None = None  # optional solders.keypair.Keypair for early expire_refund


def _triple(message: str, signed: dict[str, Any]) -> tuple[bytes, bytes, bytes]:
    """(public_key_bytes, signature_bytes, canonical_message_bytes) for a signed wire message."""
    fields = signed["fields"]
    signer = fields["verifier_id" if message == "receipt" else "signer_id"]
    return bytes.fromhex(signer), bytes.fromhex(signed["signature"]), wire.encode(message, fields)


class EscrowChainAdapter:
    """Submits control-plane saga actions to `lifeboat_escrow` and confirms chain state."""

    def __init__(self, config: ChainConfig, *, rpc: Any | None = None, client: Any | None = None):
        from lifeboat_chain import EscrowClient, Rpc
        from solders.keypair import Keypair

        self.config = config
        self.settlement_mode = config.settlement_mode
        self._owns_client = client is None
        self.rpc = rpc or Rpc(config.rpc_url, commitment=config.commitment)
        self.client = client or EscrowClient(self.rpc, config.journal_path)
        self._controller_keypair = Keypair.from_seed(config.controller.private_bytes_raw())

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    def chain_time(self) -> int:
        return int(self.rpc.chain_time())

    def agreement_address(self, terms: dict[str, str]):
        from lifeboat_chain import instructions as ix

        return ix.agreement_address(wire.encode("terms", terms))

    def agreement_state(self, address):
        from lifeboat_chain import decode_agreement

        data = self.rpc.account_data(address)
        if data is None:
            raise ChainError(f"agreement account {address} does not exist on chain")
        return decode_agreement(data)

    def balances(self, agreement=None) -> dict[str, int]:
        from lifeboat_chain import instructions as ix

        out = {name: int(self.rpc.token_balance(account)) for name, account in self.config.tokens.items()}
        if agreement is not None:
            vault = ix.vault_address(agreement)
            if self.rpc.account_data(vault) is not None:
                out["vault"] = int(self.rpc.token_balance(vault))
            bond_vault = ix.bond_vault_address(agreement)
            if self.rpc.account_data(bond_vault) is not None:
                out["bond_vault"] = int(self.rpc.token_balance(bond_vault))
        return out

    def _submit_confirmed(self, key: str, instructions, signers=(), *, payer=None):
        from lifeboat_chain import Outcome

        if not isinstance(instructions, list | tuple):
            instructions = [instructions]
        intent = self.client.submit(
            key,
            list(instructions),
            payer or self.config.payer,
            list(signers),
            wait_secs=self.config.wait_secs,
        )
        if intent.outcome is not Outcome.CONFIRMED:
            raise ChainError(
                f"on-chain step {key!r} did not confirm: outcome={intent.outcome.value} "
                f"sig={intent.signature} error={intent.error}"
            )
        return intent

    def issue_command(
        self,
        terms: dict[str, str],
        *,
        kind: int,
        command_id: str | None = None,
        slot_id: str | None = None,
        lease_epoch: int | None = None,
        respond_secs: int = 60,
        funded_at: int | None = None,
    ) -> dict[str, Any]:
        """Sign a canonical controller `command` bound to the agreement's terms."""
        controller_hex = wire.public_key_hex(self.config.controller)
        if controller_hex != terms["controller_id"]:
            raise ChainError("adapter controller key does not match terms.controller_id")
        now = self.chain_time()
        issued_at = max(now, funded_at) if funded_at is not None else now
        handover_deadline = int(terms["handover_deadline"])
        respond_by = min(issued_at + respond_secs, handover_deadline)
        if respond_by <= issued_at:
            raise ChainError("handover deadline leaves no window to issue a controller command")
        fields = {
            "version": "1",
            "network_id": terms["network_id"],
            "kind": str(kind),
            "agreement_id": terms["agreement_id"],
            "terms_hash": wire.digest("terms", terms),
            "slot_id": slot_id or terms["current_slot_id"],
            "lease_epoch": str(terms["current_slot_epoch"] if lease_epoch is None else lease_epoch),
            "command_id": command_id or str(uuid.uuid4()),
            "issued_at": str(issued_at),
            "respond_by": str(respond_by),
            "signer_id": controller_hex,
        }
        signature = wire.sign("command", fields, self.config.controller)
        return {"fields": fields, "signature": signature}

    def open_and_fund(
        self,
        run_id: str,
        terms: dict[str, str],
        *,
        buyer_wallet: str,
        seller_wallet: str,
        provider_wallet: str,
        seller_ack_key: str,
        seller_consent: dict[str, Any],
        provider_consent: dict[str, Any],
        seller_enrolment: dict[str, Any],
        bond_funded: bool = False,
    ) -> ChainFundingResult:
        """Execute `open`, `bind_parties`, `confirm_party` (x3), optional `fund_bond`, and `fund`."""
        from lifeboat_chain import Parties, State
        from lifeboat_chain import instructions as ix
        from solders.pubkey import Pubkey

        controller_hex = wire.public_key_hex(self.config.controller)
        if controller_hex != terms["controller_id"]:
            raise ChainError("adapter controller key does not match terms.controller_id")

        terms_bytes = wire.encode("terms", terms)
        terms_hash = bytes.fromhex(wire.digest("terms", terms))
        agreement = ix.agreement_address(terms_bytes)
        balances_before = self.balances()
        signatures: dict[str, str] = {}

        open_intent = self._submit_confirmed(
            f"{run_id}:open",
            ix.open_agreement(
                self.config.payer.pubkey(),
                self.config.mint,
                terms_bytes,
                controller=self._controller_keypair.pubkey(),
            ),
            [self._controller_keypair],
        )
        signatures["open"] = open_intent.signature

        parties = Parties(
            buyer_wallet=Pubkey.from_bytes(bytes.fromhex(buyer_wallet)),
            seller_wallet=Pubkey.from_bytes(bytes.fromhex(seller_wallet)),
            provider_wallet=Pubkey.from_bytes(bytes.fromhex(provider_wallet)),
            seller_ack_key=Pubkey.from_bytes(bytes.fromhex(seller_ack_key)),
        )
        parties_msg = parties.message(
            int(terms["network_id"]),
            uuid.UUID(terms["agreement_id"]).bytes,
            terms_hash,
            bytes.fromhex(controller_hex),
        )
        bind_intent = self._submit_confirmed(
            f"{run_id}:bind_parties",
            ix.bind_parties(
                agreement,
                bytes.fromhex(controller_hex),
                self.config.controller.sign(parties_msg),
                parties_msg,
            ),
        )
        signatures["bind_parties"] = bind_intent.signature

        for label, message_type, signed_doc in (
            ("confirm_seller", "consent", seller_consent),
            ("confirm_provider", "consent", provider_consent),
            ("confirm_enrolment", "enrolment", seller_enrolment),
        ):
            intent = self._submit_confirmed(
                f"{run_id}:{label}",
                ix.confirm_party(agreement, *_triple(message_type, signed_doc)),
            )
            signatures[label] = intent.signature

        if bond_funded and int(terms["bond_base_units"]) > 0:
            bond_intent = self._submit_confirmed(
                f"{run_id}:fund_bond",
                ix.fund_bond(
                    self.config.provider.pubkey(),
                    agreement,
                    self.config.tokens["provider"],
                    self.config.mint,
                ),
                payer=self.config.provider,
            )
            signatures["fund_bond"] = bond_intent.signature

        fund_intent = self._submit_confirmed(
            f"{run_id}:fund",
            ix.fund(
                self.config.buyer.pubkey(),
                agreement,
                self.config.tokens["buyer"],
                self.config.mint,
            ),
            [self.config.buyer],
        )
        signatures["fund"] = fund_intent.signature

        state = self.agreement_state(agreement)
        balances_after = self.balances(agreement)
        expected_escrow = int(terms["escrow_base_units"])
        if state.state is not State.FUNDED or not state.parties_bound or state.deposited != expected_escrow:
            raise ChainError(
                f"unexpected on-chain state after fund: state={state.state.name} "
                f"parties_bound={state.parties_bound} deposited={state.deposited}"
            )
        if balances_after.get("vault") != expected_escrow:
            raise ChainError(f"vault balance {balances_after.get('vault')} != escrow {expected_escrow}")

        return ChainFundingResult(
            agreement_address=str(agreement),
            tx_signature=fund_intent.signature,
            signatures=signatures,
            chain_state=state.state.name,
            funded_at=state.funded_at,
            deposited=state.deposited,
            balances_before=balances_before,
            balances_after=balances_after,
        )

    def accept_release(
        self,
        run_id: str,
        terms: dict[str, str],
        *,
        command: dict[str, Any],
        ack: dict[str, Any],
    ) -> ChainStepResult:
        """Submit controller `command` + worker stop / provider revoke `ack` to `accept_release`."""
        from lifeboat_chain import State
        from lifeboat_chain import instructions as ix

        agreement = self.agreement_address(terms)
        current = self.agreement_state(agreement)
        if current.state is State.ACTIVE and current.interrupted:
            existing = self.client.intent(f"{run_id}:accept_release")
            return ChainStepResult(
                agreement_address=str(agreement),
                tx_signature=existing.signature if existing else "",
                chain_state=current.state.name,
            )

        intent = self._submit_confirmed(
            f"{run_id}:accept_release",
            ix.accept_release(agreement, _triple("command", command), _triple("ack", ack)),
        )
        state = self.agreement_state(agreement)
        if state.state is not State.ACTIVE or not state.interrupted:
            raise ChainError(f"unexpected on-chain state after accept_release: state={state.state.name}")
        return ChainStepResult(
            agreement_address=str(agreement),
            tx_signature=intent.signature,
            chain_state=state.state.name,
        )

    def meter_to(self, run_id: str, terms: dict[str, str], receipts: list[dict[str, Any]]) -> ChainMeterResult:
        """Submit already-signed verifier receipts 2-per-transaction until chain matches `len(receipts)`."""
        from lifeboat_chain import instructions as ix
        from solders.hash import Hash
        from solders.message import Message
        from solders.transaction import Transaction

        agreement = self.agreement_address(terms)
        target = len(receipts)
        sent: list[str] = []
        stalls = 0

        while (state := self.agreement_state(agreement)).accepted_units < target:
            done = state.accepted_units
            blockhash = Hash.from_string(self.rpc.latest_blockhash()[0])
            batch_sigs: list[str] = []
            upto = min(target, done + 2 * BATCH_TRANSACTIONS)
            for first in range(done + 1, upto + 1, 2):
                instructions = []
                for n in range(first, min(first + 2, upto + 1)):
                    key_b, sig_b, raw_b = _triple("receipt", receipts[n - 1])
                    instructions += ix.accept_meter(agreement, key_b, sig_b, raw_b, payer=self.config.payer.pubkey())
                message = Message.new_with_blockhash(instructions, self.config.payer.pubkey(), blockhash)
                tx = Transaction([self.config.payer], message, blockhash)
                sig = str(
                    self.rpc.call(
                        "sendTransaction",
                        base64.b64encode(bytes(tx)).decode(),
                        {"encoding": "base64", "skipPreflight": True},
                    )
                )
                batch_sigs.append(sig)
            last = batch_sigs[-1]
            deadline = time.monotonic() + self.config.wait_secs
            while time.monotonic() < deadline and not self.rpc.signature_status(last):
                time.sleep(0.1)

            after = self.agreement_state(agreement)
            if after.accepted_units > done:
                stalls = 0
                for sig in batch_sigs:
                    status = self.rpc.signature_status(sig)
                    if status and status.get("err") is None:
                        sent.append(sig)
            else:
                stalls += 1
                # Diagnose or recover with a single preflighted receipt via EscrowClient.
                next_idx = done + 1
                key_b, sig_b, raw_b = _triple("receipt", receipts[next_idx - 1])
                diag = self._submit_confirmed(
                    f"{run_id}:meter:{next_idx}:attempt-{stalls}",
                    ix.accept_meter(agreement, key_b, sig_b, raw_b, payer=self.config.payer.pubkey()),
                )
                sent.append(diag.signature)
                if stalls >= 5:
                    raise ChainError(f"metering stalled at {after.accepted_units}/{target}")

        final_state = self.agreement_state(agreement)
        if final_state.accepted_units != target or final_state.last_sequence != target:
            raise ChainError(
                f"on-chain meter count mismatch: accepted={final_state.accepted_units} "
                f"seq={final_state.last_sequence} expected={target}"
            )
        if target > 0 and final_state.meter_epoch != int(receipts[-1]["fields"]["lease_epoch"]):
            raise ChainError(
                f"on-chain meter_epoch {final_state.meter_epoch} != "
                f"receipt epoch {receipts[-1]['fields']['lease_epoch']}"
            )
        return ChainMeterResult(
            agreement_address=str(agreement),
            accepted_units=final_state.accepted_units,
            last_sequence=final_state.last_sequence,
            meter_epoch=final_state.meter_epoch,
            tx_signatures=sent,
            chain_state=final_state.state.name,
        )

    def confirm_resume(self, run_id: str, terms: dict[str, str], *, ack: dict[str, Any]) -> ChainStepResult:
        """Submit the seller worker's signed resume acknowledgement to `confirm_resume`."""
        from lifeboat_chain import instructions as ix

        agreement = self.agreement_address(terms)
        intent = self._submit_confirmed(
            f"{run_id}:confirm_resume",
            ix.confirm_resume(agreement, *_triple("ack", ack)),
        )
        state = self.agreement_state(agreement)
        if not state.resumed:
            raise ChainError("on-chain agreement did not mark resumed=True after confirm_resume")
        return ChainStepResult(
            agreement_address=str(agreement),
            tx_signature=intent.signature,
            chain_state=state.state.name,
        )

    def settle_and_pay(
        self,
        run_id: str,
        terms: dict[str, str],
        *,
        interrupted: bool,
        mutual: bool = False,
    ) -> ChainSettleResult:
        """Settle on chain (`settle` + `payout`, or `expire_refund` if not interrupted) and verify balances."""
        from lifeboat_chain import Recipient, State
        from lifeboat_chain import instructions as ix

        agreement = self.agreement_address(terms)
        balances_before = self.balances(agreement)

        if not interrupted:
            signers = [self.config.seller] if self.config.seller is not None else []
            seller_pub = self.config.seller.pubkey() if self.config.seller is not None else None
            refund_intent = self._submit_confirmed(
                f"{run_id}:expire_refund",
                ix.expire_refund(agreement, self.config.tokens["buyer"], self.config.mint, seller=seller_pub),
                signers,
            )
            state = self.agreement_state(agreement)
            balances_after = self.balances(agreement)
            if state.state is not State.CLOSED or balances_after.get("vault") != 0:
                raise ChainError(f"expire_refund did not close agreement: state={state.state.name}")
            return ChainSettleResult(
                agreement_address=str(agreement),
                settle_signature=refund_intent.signature,
                payout_signature=None,
                owed=(0, 0, 0, int(terms["escrow_base_units"])),
                paid=(0, 0, 0, int(terms["escrow_base_units"])),
                balances_before=balances_before,
                balances_after=balances_after,
                chain_state=state.state.name,
            )

        current = self.agreement_state(agreement)
        need_mutual = mutual or (
            current.accepted_units < int(terms["max_units"])
            and self.chain_time() <= int(terms["expires_at"]) + int(terms["dispute_window_secs"])
        )
        if need_mutual:
            settle_ix = ix.settle(
                agreement,
                buyer=self.config.buyer.pubkey(),
                provider=self.config.provider.pubkey(),
            )
            settle_signers = [self.config.buyer, self.config.provider]
        else:
            settle_ix = ix.settle(agreement)
            settle_signers = []

        settle_intent = self._submit_confirmed(f"{run_id}:settle", settle_ix, settle_signers)
        state = self.agreement_state(agreement)

        recipient_names = {
            Recipient.PROVIDER: "provider",
            Recipient.SELLER: "seller",
            Recipient.FEE: "fee",
            Recipient.BUYER: "buyer",
        }
        payout_ixs = [
            ix.payout(agreement, r, self.config.tokens[recipient_names[r]], self.config.mint)
            for r in Recipient
            if state.owed[r] > state.paid[r]
        ]
        payout_sig: str | None = None
        if payout_ixs:
            payout_intent = self._submit_confirmed(f"{run_id}:payout", payout_ixs)
            payout_sig = payout_intent.signature

        final_state = self.agreement_state(agreement)
        balances_after = self.balances(agreement)
        if final_state.state is not State.CLOSED or final_state.owed != final_state.paid:
            raise ChainError(
                f"settlement did not close on chain: state={final_state.state.name} "
                f"owed={final_state.owed} paid={final_state.paid}"
            )
        if final_state.remaining_locked != 0 or balances_after.get("vault") != 0:
            raise ChainError(
                f"vault not empty after settlement: remaining_locked={final_state.remaining_locked} "
                f"vault={balances_after.get('vault')}"
            )
        return ChainSettleResult(
            agreement_address=str(agreement),
            settle_signature=settle_intent.signature,
            payout_signature=payout_sig,
            owed=final_state.owed,
            paid=final_state.paid,
            balances_before=balances_before,
            balances_after=balances_after,
            chain_state=final_state.state.name,
        )
