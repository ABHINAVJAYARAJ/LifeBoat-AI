"""One agreement's lifecycle on chain, for the controller-to-chain adapter.

Every method takes evidence that is already signed, as
`(public key, signature, canonical bytes)`: this module never signs a wire
message. Keypairs passed in sign Solana transactions only.

Each step is journalled under the key `<agreement address>:<step>`, so calling
a method again after a crash or an unknown outcome reconciles the first
attempt instead of sending a second transaction. Only a step the programme
refused or whose transaction expired (FAILED or EXPIRED, nothing changed on chain) is sent again when called
again, under `<agreement address>:<step>#<attempt>`.
"""

from __future__ import annotations

import base64
import time
from collections.abc import Callable

from solders.hash import Hash
from solders.keypair import Keypair
from solders.message import Message
from solders.pubkey import Pubkey
from solders.transaction import Transaction

from . import instructions as ix
from .client import EscrowClient, Intent, Outcome
from .instructions import Recipient
from .state import Agreement, decode_agreement

Signed = tuple[bytes, bytes, bytes]

# Receipts per transaction and transactions sent before the count is read back.
RECEIPTS_PER_TRANSACTION = 2
BATCH_TRANSACTIONS = 16


class MeteringStalled(RuntimeError):
    """The chain's accepted count stopped rising; the next receipt is being refused."""


class AgreementClient:
    def __init__(self, client: EscrowClient, terms: bytes, mint: Pubkey, payer: Keypair):
        """`payer` pays fees and rent for every transaction sent here."""
        self.client = client
        self.rpc = client.rpc
        self.terms = terms
        self.mint = mint
        self.payer = payer
        self.address = ix.agreement_address(terms)

    # -- reads --------------------------------------------------------------
    def state(self) -> Agreement | None:
        """The agreement as the chain holds it now, or None before `open`."""
        data = self.rpc.account_data(self.address)
        return None if data is None else decode_agreement(data)

    # -- steps --------------------------------------------------------------
    def _submit(self, step: str, instructions, signers=(), *, wait_secs: float = 30.0) -> Intent:
        if not isinstance(instructions, list | tuple):
            instructions = [instructions]
        # A transaction the programme refused, or one that expired unexecuted,
        # changed nothing on chain, so the step may be tried again, also with
        # different signers; it gets a fresh journal key (`...#2`, `...#3`) and
        # the earlier attempts stay on record.
        key = f"{self.address}:{step}"
        attempt = 1
        while self.client.intent(key) is not None:
            if self.client.reconcile(key).outcome not in (Outcome.FAILED, Outcome.EXPIRED):
                break
            attempt += 1
            key = f"{self.address}:{step}#{attempt}"
        return self.client.submit(key, list(instructions), self.payer, list(signers), wait_secs=wait_secs)

    def open(self, controller: Keypair, *, rent_recipient: Pubkey | None = None) -> Intent:
        """`controller` is the keypair of the terms' `controller_id`; it signs
        the transaction. `rent_recipient` (default: the payer) receives the job
        ledger's rent at `close_jobs`; name the wallet that pays for metering."""
        instruction = ix.open_agreement(
            self.payer.pubkey(), self.mint, self.terms, controller=controller.pubkey(), rent_recipient=rent_recipient
        )
        return self._submit("open", instruction, [controller])

    def bind_parties(self, signed: Signed) -> Intent:
        """`signed`: the controller's signature over `Parties.message(...)`."""
        return self._submit("bind_parties", ix.bind_parties(self.address, *signed))

    def confirm_party(self, name: str, signed: Signed) -> Intent:
        """Seller consent, provider consent or the provider's enrolment grant.
        `name` only tells the three journal entries apart, e.g. "seller"."""
        return self._submit(f"confirm_party:{name}", ix.confirm_party(self.address, *signed))

    def fund_bond(self, provider: Keypair, provider_token: Pubkey) -> Intent:
        return self._submit(
            "fund_bond", ix.fund_bond(provider.pubkey(), self.address, provider_token, self.mint), [provider]
        )

    def fund(self, buyer: Keypair, buyer_token: Pubkey) -> Intent:
        return self._submit("fund", ix.fund(buyer.pubkey(), self.address, buyer_token, self.mint), [buyer])

    def accept_release(self, command: Signed, ack: Signed) -> Intent:
        """`command`: the controller's stop or revocation command. `ack`: the
        seller worker's stop acknowledgement or the provider's lease revocation
        carrying the same `command_id`."""
        return self._submit("accept_release", ix.accept_release(self.address, command, ack))

    def meter_to(self, units: int, receipt: Callable[[int], Signed], *, wait_secs: float = 30.0) -> list[str]:
        """Submit verifier-signed receipts until the chain's accepted count is `units`.

        `receipt(n)` returns the signed receipt for job number `n` (sequence
        and cumulative count both `n`). The programme accepts only the receipt
        for count + 1, so a receipt sent twice or out of order is refused and
        cannot add units; the count is read back after every batch and the
        missing receipts are sent again. Returns the transaction signatures
        sent. Raises `MeteringStalled` if the count stops rising.
        """
        sent: list[str] = []
        stalls = 0
        while True:
            state = self.state()
            if state is None:
                raise MeteringStalled("agreement is not open")
            done = state.accepted_units
            if done >= units:
                return sent
            blockhash = Hash.from_string(self.rpc.latest_blockhash()[0])
            upto = min(units, done + RECEIPTS_PER_TRANSACTION * BATCH_TRANSACTIONS)
            last = None
            for first in range(done + 1, upto + 1, RECEIPTS_PER_TRANSACTION):
                instructions = []
                for n in range(first, min(first + RECEIPTS_PER_TRANSACTION, upto + 1)):
                    instructions += ix.accept_meter(self.address, *receipt(n), payer=self.payer.pubkey())
                message = Message.new_with_blockhash(instructions, self.payer.pubkey(), blockhash)
                raw = bytes(Transaction([self.payer], message, blockhash))
                last = str(
                    self.rpc.call(
                        "sendTransaction",
                        base64.b64encode(raw).decode(),
                        {"encoding": "base64", "skipPreflight": True},
                    )
                )
                sent.append(last)
            deadline = time.monotonic() + wait_secs
            while time.monotonic() < deadline and not self.rpc.signature_status(last):
                time.sleep(0.1)
            after = self.state()
            stalls = stalls + 1 if after is not None and after.accepted_units == done else 0
            if stalls >= 5:
                raise MeteringStalled(f"accepted count stayed at {done}; receipt {done + 1} is being refused")

    def confirm_resume(self, ack: Signed) -> Intent:
        """The seller worker's resume acknowledgement naming the stop's checkpoint."""
        return self._submit("confirm_resume", ix.confirm_resume(self.address, *ack))

    def settle(self, *, buyer: Keypair | None = None, provider: Keypair | None = None) -> Intent:
        """Without signers: allowed at the cap or after expiry. Below the cap
        and before expiry the buyer's and the provider's wallets must both sign."""
        signers = [k for k in (buyer, provider) if k is not None]
        instruction = ix.settle(
            self.address,
            buyer=buyer.pubkey() if buyer else None,
            provider=provider.pubkey() if provider else None,
        )
        return self._submit("settle", instruction, signers)

    def payout(self, recipient: Recipient, destination: Pubkey) -> Intent:
        """Pay one recipient what `settle` recorded as owed. `destination` must
        be the token account of the wallet bound for that recipient."""
        return self._submit(
            f"payout:{recipient.name.lower()}", ix.payout(self.address, recipient, destination, self.mint)
        )

    def return_bond(self, provider_token: Pubkey) -> Intent:
        return self._submit("return_bond", ix.return_bond(self.address, provider_token, self.mint))

    def close_jobs(self) -> Intent:
        """After the agreement is Closed: delete the job ledger and send its
        rent to the wallet named at `open`."""
        state = self.state()
        if state is None:
            raise RuntimeError("agreement is not open")
        return self._submit("close_jobs", ix.close_jobs(self.address, state.rent_recipient))
