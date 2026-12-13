"""Shared set-up for the local-validator tests: a real SPL mint, funded wallets
and helpers that sign the canonical messages with throwaway keys."""

from __future__ import annotations

import base64
import itertools
import os
import time
import uuid
from dataclasses import dataclass, field

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from lifeboat_chain import EscrowClient, Intent, Outcome, Parties, Recipient, Rpc, decode_agreement, spl
from lifeboat_chain import instructions as ix
from lifeboat_schema import wire
from solders.hash import Hash
from solders.keypair import Keypair
from solders.message import Message
from solders.pubkey import Pubkey
from solders.transaction import Transaction

DECIMALS = 6
# 0 local validator, 1 Devnet; must match the programme build.
NETWORK_ID = os.environ.get("LIFEBOAT_NETWORK_ID", "0")
TOKEN = 10**DECIMALS
BATCH_TRANSACTIONS = 40
_counter = itertools.count()


def wire_key() -> Ed25519PrivateKey:
    return Ed25519PrivateKey.generate()


@dataclass
class World:
    """One mint and one set of parties on the running validator."""

    rpc: Rpc
    client: EscrowClient
    payer: Keypair
    mint: Pubkey
    mint_authority: Keypair
    upgrade_authority: Keypair
    buyer: Keypair = field(default_factory=Keypair)
    seller: Keypair = field(default_factory=Keypair)
    provider: Keypair = field(default_factory=Keypair)
    fee: Keypair = field(default_factory=Keypair)
    verifier: Ed25519PrivateKey = field(default_factory=wire_key)
    controller: Ed25519PrivateKey = field(default_factory=wire_key)
    seller_worker: Ed25519PrivateKey = field(default_factory=wire_key)
    tokens: dict[str, Pubkey] = field(default_factory=dict)

    @property
    def controller_keypair(self) -> Keypair:
        return Keypair.from_seed(self.controller.private_bytes_raw())

    # -- transactions -----------------------------------------------------
    def send(self, instructions, signers=(), *, payer: Keypair | None = None) -> Intent:
        """Submit through the journalled client and require confirmation."""
        intent = self.try_send(instructions, signers, payer=payer)
        assert intent.outcome is Outcome.CONFIRMED, intent
        return intent

    def try_send(self, instructions, signers=(), *, payer: Keypair | None = None) -> Intent:
        if not isinstance(instructions, list | tuple):
            instructions = [instructions]
        # `open` needs the controller's transaction signature; add it when asked for.
        signers = list(signers)
        controller = self.controller_keypair
        wanted = {m.pubkey for i in instructions for m in i.accounts if m.is_signer}
        if controller.pubkey() in wanted and controller not in signers:
            signers.append(controller)
        return self.client.submit(f"test-{next(_counter)}", list(instructions), payer or self.payer, list(signers))

    def rejected(self, instructions, signers=(), *, payer: Keypair | None = None) -> str:
        """Submit, require that the validator rejected it, and return the error text."""
        intent = self.try_send(instructions, signers, payer=payer)
        assert intent.outcome is Outcome.FAILED, intent
        return intent.error

    def airdrop(self, wallet: Pubkey, lamports: int = 2_000_000_000) -> None:
        signature = self.rpc.call("requestAirdrop", str(wallet), lamports)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            status = self.rpc.signature_status(signature)
            if status and status.get("confirmationStatus") in ("confirmed", "finalized"):
                return
            time.sleep(0.2)
        raise AssertionError("airdrop not confirmed")

    # -- tokens -----------------------------------------------------------
    def token_account(self, owner: Pubkey, mint: Pubkey | None = None, token_program: Pubkey | None = None) -> Pubkey:
        account = Keypair()
        program = token_program or ix.TOKEN_PROGRAM_ID
        self.send(
            spl.create_token_account(
                self.payer.pubkey(),
                account.pubkey(),
                mint or self.mint,
                owner,
                self.rpc.rent_exempt_minimum(spl.ACCOUNT_SIZE),
                program,
            ),
            [account],
        )
        return account.pubkey()

    def new_mint(self, token_program: Pubkey | None = None) -> Pubkey:
        mint = Keypair()
        self.send(
            spl.create_mint(
                self.payer.pubkey(),
                mint.pubkey(),
                self.mint_authority.pubkey(),
                DECIMALS,
                self.rpc.rent_exempt_minimum(spl.MINT_SIZE),
                token_program or ix.TOKEN_PROGRAM_ID,
            ),
            [mint],
        )
        return mint.pubkey()

    def mint_to(self, account: Pubkey, amount: int, mint: Pubkey | None = None) -> None:
        self.send(spl.mint_to(mint or self.mint, account, self.mint_authority.pubkey(), amount), [self.mint_authority])

    def balances(self, deal: Deal | None = None) -> dict[str, int]:
        out = {name: self.rpc.token_balance(account) for name, account in self.tokens.items()}
        if deal is not None:
            out["vault"] = self.rpc.token_balance(deal.vault)
            if self.rpc.account_data(deal.bond_vault) is not None:
                out["bond_vault"] = self.rpc.token_balance(deal.bond_vault)
        return out

    def parties(self) -> Parties:
        return Parties(
            buyer_wallet=self.buyer.pubkey(),
            seller_wallet=self.seller.pubkey(),
            provider_wallet=self.provider.pubkey(),
            seller_ack_key=Pubkey.from_bytes(raw_public(self.seller_worker)),
        )

    @property
    def seller_key(self) -> Ed25519PrivateKey:
        """The seller's consent key; the same key is its Solana wallet."""
        return as_wire_key(self.seller)

    @property
    def provider_key(self) -> Ed25519PrivateKey:
        return as_wire_key(self.provider)

    def wait_chain_time(self, target: int, *, timeout: float = 120.0) -> None:
        """Block until the cluster clock is strictly past `target`."""
        deadline = time.monotonic() + timeout
        while self.rpc.chain_time() <= target:
            assert time.monotonic() < deadline, "cluster clock did not reach the deadline"
            time.sleep(0.3)


COMMITMENTS = ("processed", "confirmed", "finalized")


def landed(status: dict | None, commitment: str) -> bool:
    """True once a transaction failed or reached `commitment`, the level account reads are made at."""
    if status is None:
        return False
    if status.get("err") is not None:
        return True
    return COMMITMENTS.index(status["confirmationStatus"]) >= COMMITMENTS.index(commitment)


def as_wire_key(wallet: Keypair) -> Ed25519PrivateKey:
    return Ed25519PrivateKey.from_private_bytes(wallet.secret()[:32])


def signed(message: str, fields: dict[str, str], key: Ed25519PrivateKey) -> tuple[bytes, bytes, bytes]:
    """(public key, signature, canonical bytes). Signs the bytes directly so a
    test can produce messages an honest signer would refuse to issue."""
    data = wire.encode(message, fields)
    return raw_public(key), key.sign(data), data


def raw_public(key: Ed25519PrivateKey) -> bytes:
    return bytes.fromhex(wire.public_key_hex(key))


def make_world(rpc: Rpc, client: EscrowClient, upgrade_authority: Keypair) -> World:
    payer, authority = Keypair(), Keypair()
    world = World(
        rpc=rpc,
        client=client,
        payer=payer,
        mint=Pubkey.default(),
        mint_authority=authority,
        upgrade_authority=upgrade_authority,
    )
    for wallet in (payer, world.buyer, world.provider, upgrade_authority):
        world.airdrop(wallet.pubkey())
    world.send(ix.configure(upgrade_authority.pubkey(), world.fee.pubkey()), payer=upgrade_authority)
    world.mint = world.new_mint()
    for name, wallet in (
        ("buyer", world.buyer),
        ("seller", world.seller),
        ("provider", world.provider),
        ("fee", world.fee),
    ):
        world.tokens[name] = world.token_account(wallet.pubkey())
    world.mint_to(world.tokens["buyer"], 1_000_000 * TOKEN)
    world.mint_to(world.tokens["provider"], 1_000_000 * TOKEN)
    return world


DEMO = {
    "escrow_base_units": 50 * TOKEN,
    "rate_base_units": 12_000,
    "max_units": 1_000,
    "seller_comp_base_units": 15 * TOKEN,
    "fee_rate_base_units": 3_000,
    "fee_cap_base_units": 3 * TOKEN,
    "bond_base_units": 0,
    "buyer_claim_cap_base_units": 0,
    "seller_claim_cap_base_units": 0,
    "late_rate_base_units": 0,
}
BONDED = {
    "bond_base_units": 25 * TOKEN,
    "buyer_claim_cap_base_units": 20 * TOKEN,
    "seller_claim_cap_base_units": 5 * TOKEN,
    "late_rate_base_units": 1 * TOKEN,
}


@dataclass
class Deal:
    """One agreement: its terms, addresses and message signers."""

    world: World
    terms: dict[str, str]

    @classmethod
    def build(
        cls,
        world: World,
        *,
        funding: int = 600,
        handover: int = 1200,
        resume: int = 1800,
        expires: int = 2400,
        window: int = 300,
        **overrides,
    ) -> Deal:
        """Deadlines are seconds after the current cluster time."""
        now = world.rpc.chain_time()
        numbers = {**DEMO, **{k: v for k, v in overrides.items() if k in DEMO}}
        terms = {
            "version": "1",
            "network_id": NETWORK_ID,
            "program_id": bytes(ix.PROGRAM_ID).hex(),
            "agreement_id": str(uuid.uuid4()),
            "buyer_id": str(uuid.uuid4()),
            "seller_id": str(uuid.uuid4()),
            "provider_id": str(uuid.uuid4()),
            "current_slot_id": str(uuid.uuid4()),
            "current_slot_epoch": "7",
            "future_slot_id": str(uuid.uuid4()),
            "future_slot_epoch": "3",
            "mint": bytes(world.mint).hex(),
            "verifier_id": wire.public_key_hex(world.verifier),
            "controller_id": wire.public_key_hex(world.controller),
            "buyer_workload_sha256": "11" * 32,
            "seller_workload_sha256": "22" * 32,
            **{k: str(v) for k, v in numbers.items()},
            "funding_deadline": str(now + funding),
            "handover_deadline": str(now + handover),
            "resume_deadline": str(now + resume),
            "expires_at": str(now + expires),
            "dispute_window_secs": str(window),
            "min_response_secs": "30",
        }
        terms.update({k: str(v) for k, v in overrides.items() if k not in DEMO})
        return cls(world, terms)

    # -- derived ----------------------------------------------------------
    @property
    def terms_bytes(self) -> bytes:
        return wire.encode("terms", self.terms)

    @property
    def terms_hash(self) -> str:
        return wire.digest("terms", self.terms)

    @property
    def address(self) -> Pubkey:
        return ix.agreement_address(self.terms_bytes)

    @property
    def vault(self) -> Pubkey:
        return ix.vault_address(self.address)

    @property
    def bond_vault(self) -> Pubkey:
        return ix.bond_vault_address(self.address)

    def deadline(self, name: str) -> int:
        return int(self.terms[name])

    @property
    def window(self) -> int:
        return int(self.terms["dispute_window_secs"])

    def state(self):
        return decode_agreement(self.world.rpc.account_data(self.address))

    # -- instructions -----------------------------------------------------
    def open_ix(
        self,
        mint: Pubkey | None = None,
        terms: bytes | None = None,
        *,
        payer: Pubkey | None = None,
        rent_recipient: Pubkey | None = None,
    ):
        w = self.world
        return ix.open_agreement(
            payer or w.payer.pubkey(),
            mint or w.mint,
            terms or self.terms_bytes,
            controller=w.controller_keypair.pubkey(),
            rent_recipient=rent_recipient,
        )

    def parties_ixs(self, parties: Parties | None = None, *, key: Ed25519PrivateKey | None = None, **overrides):
        """The controller's signed binding of the four party keys."""
        key = key or self.world.controller
        message = bytearray(
            (parties or self.world.parties()).message(
                int(overrides.get("network_id", NETWORK_ID)),
                uuid.UUID(overrides.get("agreement_id", self.terms["agreement_id"])).bytes,
                bytes.fromhex(overrides.get("terms_hash", self.terms_hash)),
                bytes.fromhex(overrides.get("signer_id", wire.public_key_hex(key))),
            )
        )
        return ix.bind_parties(self.address, raw_public(key), key.sign(bytes(message)), bytes(message))

    def open(self, parties: Parties | None = None) -> Intent:
        """Open the terms and bind the party keys under the controller's signature."""
        intent = self.world.send(self.open_ix())
        self.world.send(self.parties_ixs(parties))
        return intent

    def consent(self, _role: int, key: Ed25519PrivateKey, **overrides) -> tuple[bytes, bytes, bytes]:
        """(public key, signature, canonical bytes) of a consent over these terms."""
        party = self.terms["seller_id" if _role == 2 else "provider_id"]
        role = overrides.pop("role", _role)
        fields = {
            "version": "1",
            "network_id": NETWORK_ID,
            "role": str(role),
            "party_id": party,
            "agreement_id": self.terms["agreement_id"],
            "terms_hash": self.terms_hash,
            "expires_at": str(self.world.rpc.chain_time() + 600),
            "signer_id": wire.public_key_hex(key),
        }
        fields.update({k: str(v) for k, v in overrides.items()})
        return signed("consent", fields, key)

    def enrolment(self, key: Ed25519PrivateKey, **overrides) -> tuple[bytes, bytes, bytes]:
        """The provider's enrolment grant for the seller worker key."""
        now = self.world.rpc.chain_time()
        fields = {
            "version": "1",
            "provider_id": self.terms["provider_id"],
            "pool_id": str(uuid.uuid4()),
            "worker_id": wire.public_key_hex(self.world.seller_worker),
            "resource_class": "1",
            "capacity": "1",
            "not_before": str(now - 3600),
            "expires_at": str(now + 86400),
            "signer_id": wire.public_key_hex(key),
        }
        fields.update({k: str(v) for k, v in overrides.items()})
        return signed("enrolment", fields, key)

    def seller_consent_ixs(self, key: Ed25519PrivateKey | None = None, **overrides):
        return ix.confirm_party(self.address, *self.consent(2, key or self.world.seller_key, **overrides))

    def provider_consent_ixs(self, key: Ed25519PrivateKey | None = None, **overrides):
        return ix.confirm_party(self.address, *self.consent(3, key or self.world.provider_key, **overrides))

    def enrolment_ixs(self, key: Ed25519PrivateKey | None = None, **overrides):
        return ix.confirm_party(self.address, *self.enrolment(key or self.world.provider_key, **overrides))

    def bind(self) -> Deal:
        """Confirm the seller, provider and stop keys from their owners' signed messages."""
        w = self.world
        w.send(self.seller_consent_ixs())
        w.send(self.provider_consent_ixs())
        w.send(self.enrolment_ixs())
        return self

    def opened(self) -> Deal:
        self.open()
        return self.bind()

    def fund_ix(self):
        w = self.world
        return ix.fund(w.buyer.pubkey(), self.address, w.tokens["buyer"], w.mint)

    def fund(self) -> Intent:
        return self.world.send(self.fund_ix(), [self.world.buyer])

    def fund_bond(self) -> Intent:
        w = self.world
        return w.send(ix.fund_bond(w.provider.pubkey(), self.address, w.tokens["provider"], w.mint), payer=w.provider)

    def funded(self) -> Deal:
        self.opened()
        if int(self.terms["bond_base_units"]):
            self.fund_bond()
        self.fund()
        return self

    def active(self) -> Deal:
        self.funded()
        self.world.send(self.release_ixs())
        return self

    def ack(self, _kind: int, _role: int, key: Ed25519PrivateKey, **overrides) -> tuple[bytes, bytes, bytes]:
        """(public key, signature, canonical bytes) of an acknowledgement; overrides may replace kind and role."""
        kind = overrides.pop("kind", _kind)
        role = overrides.pop("role", _role)
        fields = {
            "version": "1",
            "network_id": NETWORK_ID,
            "kind": str(kind),
            "role": str(role),
            "agreement_id": self.terms["agreement_id"],
            "terms_hash": self.terms_hash,
            "slot_id": self.terms["current_slot_id"],
            "lease_epoch": self.terms["current_slot_epoch"],
            "command_id": str(uuid.uuid4()),
            "subject_sha256": "33" * 32,
            "occurred_at": str(self.world.rpc.chain_time()),
            "signer_id": wire.public_key_hex(key),
        }
        fields.update({k: str(v) for k, v in overrides.items()})
        return signed("ack", fields, key)

    def command(self, _kind: int, *, key: Ed25519PrivateKey | None = None, **overrides) -> tuple[bytes, bytes, bytes]:
        """(public key, signature, canonical bytes) of a controller command for the current slot."""
        key = key or self.world.controller
        now = self.world.rpc.chain_time()
        fields = {
            "version": "1",
            "network_id": NETWORK_ID,
            "kind": str(_kind),
            "agreement_id": self.terms["agreement_id"],
            "terms_hash": self.terms_hash,
            "slot_id": self.terms["current_slot_id"],
            "lease_epoch": self.terms["current_slot_epoch"],
            "command_id": str(uuid.uuid4()),
            "issued_at": str(now),
            "respond_by": str(now + 60),
            "signer_id": wire.public_key_hex(key),
        }
        fields.update({k: str(v) for k, v in overrides.items()})
        return signed("command", fields, key)

    def release(self, *, by_provider: bool = False, key: Ed25519PrivateKey | None = None, command=None, **overrides):
        """(command, ack): a controller command and the answer to it. `command`
        is a dict of field overrides for the command (plus `key`), or a ready
        signed triple; other overrides apply to the acknowledgement."""
        w = self.world
        kind, role, signer = (3, 2, w.provider_key) if by_provider else (2, 1, w.seller_worker)
        command_id = str(uuid.uuid4())
        if not isinstance(command, tuple):
            command = self.command(kind, **{"command_id": command_id, **(command or {})})
        ack = self.ack(kind, role, key or signer, **{"command_id": command_id, **overrides})
        return command, ack

    def release_ixs(self, **kwargs):
        return ix.accept_release(self.address, *self.release(**kwargs))

    def resume_ixs(self, *, key: Ed25519PrivateKey | None = None, **overrides):
        fields = {"slot_id": self.terms["future_slot_id"], "lease_epoch": self.terms["future_slot_epoch"], **overrides}
        return ix.confirm_resume(self.address, *self.ack(5, 1, key or self.world.seller_worker, **fields))

    def receipt(self, units: int, *, key: Ed25519PrivateKey | None = None, **overrides) -> tuple[bytes, bytes, bytes]:
        """(public key, signature, canonical bytes) of the receipt that accepts
        job number `units`. One receipt accepts one job, so the sequence equals the count."""
        key = key or self.world.verifier
        now = overrides.pop("now", None) or self.world.rpc.chain_time()
        fields = {
            "version": "1",
            "network_id": NETWORK_ID,
            "program_id": self.terms["program_id"],
            "agreement_id": self.terms["agreement_id"],
            "terms_hash": self.terms_hash,
            "provider_id": self.terms["provider_id"],
            "buyer_id": self.terms["buyer_id"],
            "slot_id": self.terms["current_slot_id"],
            "lease_epoch": str(int(self.terms["current_slot_epoch"]) + 1),
            "job_id": str(uuid.uuid4()),
            "input_sha256": "44" * 32,
            "output_sha256": "55" * 32,
            "cumulative_accepted_units": str(units),
            "sequence": str(units),
            "issued_at": str(now),
            "expires_at": str(min(now + 120, self.deadline("expires_at"))),
            "verifier_id": wire.public_key_hex(key),
        }
        fields.update({k: str(v) for k, v in overrides.items()})
        return signed("receipt", fields, key)

    def meter_raw(self, key: bytes, signature: bytes, receipt: bytes):
        return ix.accept_meter(self.address, key, signature, receipt, payer=self.world.payer.pubkey())

    def meter_to(self, units: int, receipt=None) -> list[str]:
        """Accept jobs one receipt at a time until the chain's count is `units`.
        Receipts go two to a transaction and are sent in order without waiting
        for each; after every batch the count is read back from the chain, so
        a dropped or reordered transaction is simply sent again. Returns the
        signatures of the transactions that were sent. `receipt(n)` supplies
        receipt number `n` already signed, instead of one made here."""
        w = self.world
        sent: list[str] = []
        stalls = 0
        while (state := self.state()).accepted_units < units:
            done = state.accepted_units
            epoch = max(state.meter_epoch, int(self.terms["current_slot_epoch"]) + 1)
            now = w.rpc.chain_time()
            blockhash = Hash.from_string(w.rpc.latest_blockhash()[0])
            last = None
            upto = min(units, done + 2 * BATCH_TRANSACTIONS)
            for first in range(done + 1, upto + 1, 2):
                instructions = []
                for n in range(first, min(first + 2, upto + 1)):
                    triple = receipt(n) if receipt else self.receipt(n, now=now, lease_epoch=epoch)
                    instructions += self.meter_raw(*triple)
                message = Message.new_with_blockhash(instructions, w.payer.pubkey(), blockhash)
                last = str(
                    w.rpc.call(
                        "sendTransaction",
                        base64.b64encode(bytes(Transaction([w.payer], message, blockhash))).decode(),
                        {"encoding": "base64", "skipPreflight": True},
                    )
                )
                sent.append(last)
            deadline = time.monotonic() + 30
            # Wait for the level the count is read at. A transaction the node has only processed is
            # not yet in the confirmed state, and on a slow validator reading the count then looks
            # like no progress.
            while time.monotonic() < deadline and not landed(w.rpc.signature_status(last), w.rpc.commitment):
                time.sleep(0.1)
            stalls = stalls + 1 if self.state().accepted_units == done else 0
            head = sent[-len(range(done + 1, upto + 1, 2))]
            assert stalls < 5, (
                f"metering made no progress past {done}: "
                f"first transaction of the batch {w.rpc.signature_status(head)}, "
                f"cluster time {w.rpc.chain_time()}, wall time {int(time.time())}"
            )
        return sent

    def meter_ixs(self, units: int, **overrides):
        """Instructions for the receipt that accepts job number `units`. The
        chain accepts only the next job, so the jobs before it are metered first."""
        if units > 1:
            self.meter_to(min(units - 1, int(self.terms["max_units"])))
        return self.meter_raw(*self.receipt(units, **overrides))

    def payout_ix(self, recipient: Recipient, destination: Pubkey | None = None):
        w = self.world
        name = {Recipient.PROVIDER: "provider", Recipient.SELLER: "seller", Recipient.FEE: "fee"}.get(
            recipient, "buyer"
        )
        return ix.payout(self.address, recipient, destination or w.tokens[name], w.mint)

    def settle_and_pay(self, **settle_signers) -> Intent:
        """`settle` and every non-zero payout in one transaction."""
        w = self.world
        signers = []
        if "buyer" in settle_signers:
            signers = [w.buyer, w.provider]
            settle = ix.settle(self.address, buyer=w.buyer.pubkey(), provider=w.provider.pubkey())
        else:
            settle = ix.settle(self.address)
        intent = w.send(settle, signers)
        owed = self.state().owed
        pays = [self.payout_ix(r) for r in Recipient if owed[r]]
        if pays:
            w.send(pays)
        return intent

    def refund_ix(self, *, seller: bool = False, buyer_token: Pubkey | None = None):
        w = self.world
        return ix.expire_refund(
            self.address,
            buyer_token or w.tokens["buyer"],
            w.mint,
            seller=w.seller.pubkey() if seller else None,
        )
