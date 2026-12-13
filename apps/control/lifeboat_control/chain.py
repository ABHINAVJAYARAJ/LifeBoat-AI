"""Controller-to-chain escrow adapter for the `lifeboat_escrow` Solana programme.

Delegates `open`, `bind_parties`, `confirm_party`, `fund`, `fund_bond`,
`accept_release`, `meter_to`, `confirm_resume`, `settle`, `payout`,
`return_bond`, and `close_jobs` to `lifeboat_chain.AgreementClient` (SQLite-
journalled, idempotent) and verifies every transition by reading back confirmed
on-chain `Agreement` state and SPL token balances.

Only imports `lifeboat_chain` / `solders` when an on-chain mode is active, so
the control plane still runs in `offline` (simulated) mode without the optional
`chain` extra.
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from lifeboat_schema import wire

CLOCK_MARGIN_SECS = 30
PARTY_NAMES = ("buyer", "provider", "seller", "fee")
MAINNET_GENESIS_HASH = "5eykt4UsFv8P8NJdTREpY1vzqKqZKvdpKuc147dw2N9d"
DEVNET_GENESIS_HASH = "EtWTRABZaYq6iMfeYKouRu166VU2xqa1wcaWoxPkrZBG"
MODE_TO_SETTLEMENT = {
    "offline": None,
    "simulated": None,
    "local-validator": "local_validator",
    "local_validator": "local_validator",
    "devnet": "devnet",
}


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
    payer: Any  # solders.keypair.Keypair (fee payer, mint creator, upgrade authority)
    controller: Any  # cryptography Ed25519PrivateKey (matches terms.controller_id)
    buyer: Any  # solders.keypair.Keypair
    provider: Any  # solders.keypair.Keypair
    mint: Any | None = None  # solders.pubkey.Pubkey (optional; created on demand on local-validator)
    tokens: dict[str, Any] | None = None  # {"buyer", "seller", "provider", "fee"} -> Pubkey
    settlement_mode: str = "local_validator"
    commitment: str = "confirmed"
    wait_secs: float = 30.0
    seller: Any | None = None  # optional solders.keypair.Keypair for early expire_refund
    program_id: str | None = None
    network_id: int | None = None


def _triple(message: str, signed: dict[str, Any]) -> tuple[bytes, bytes, bytes]:
    """(public_key_bytes, signature_bytes, canonical_message_bytes) for a signed wire message."""
    fields = signed["fields"]
    signer = fields["verifier_id" if message == "receipt" else "signer_id"]
    return bytes.fromhex(signer), bytes.fromhex(signed["signature"]), wire.encode(message, fields)


def load_solana_keypair(path: str | Path):
    """Load a standard Solana CLI 64-byte JSON keypair file."""
    from solders.keypair import Keypair

    raw = json.loads(Path(path).read_text())
    if not isinstance(raw, list) or len(raw) != 64:
        raise ChainError(f"keypair file {path} must be a 64-byte JSON integer array")
    return Keypair.from_bytes(bytes(raw))


def _ed25519_from_keypair(kp):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    return Ed25519PrivateKey.from_private_bytes(bytes(kp)[:32])


def adapter_from_env(db_path: str | Path) -> EscrowChainAdapter | None:
    """Build an `EscrowChainAdapter` from environment variables, or None for `offline` mode.

    Reads:
      - `LIFEBOAT_CHAIN_MODE`: `offline` (default) | `local-validator` | `devnet`
      - `LIFEBOAT_RPC_URL`: Solana JSON-RPC URL (default `http://127.0.0.1:8899` for local-validator)
      - `LIFEBOAT_PROGRAM_ID`: escrow programme public key (forwarded to `LIFEBOAT_ESCROW_PROGRAM_ID`)
      - `LIFEBOAT_PAYER_KEYPAIR`: path to Solana JSON keypair (fee payer, mint creator, upgrade authority)
    Optional overrides:
      - `LIFEBOAT_CONTROLLER_KEYPAIR`, `LIFEBOAT_BUYER_KEYPAIR`, `LIFEBOAT_PROVIDER_KEYPAIR`
      - `LIFEBOAT_MINT`, `LIFEBOAT_BUYER_TOKEN`, `LIFEBOAT_SELLER_TOKEN`,
        `LIFEBOAT_PROVIDER_TOKEN`, `LIFEBOAT_FEE_TOKEN`, `LIFEBOAT_CHAIN_JOURNAL`
    """
    raw_mode = os.environ.get("LIFEBOAT_CHAIN_MODE", "offline").strip().lower()
    if raw_mode not in MODE_TO_SETTLEMENT:
        raise RuntimeError(f"LIFEBOAT_CHAIN_MODE must be one of offline, local-validator, devnet (got {raw_mode!r})")
    settlement_mode = MODE_TO_SETTLEMENT[raw_mode]
    if settlement_mode is None:
        return None

    program_id = os.environ.get("LIFEBOAT_PROGRAM_ID") or os.environ.get("LIFEBOAT_ESCROW_PROGRAM_ID")
    if program_id:
        os.environ["LIFEBOAT_PROGRAM_ID"] = program_id
        os.environ["LIFEBOAT_ESCROW_PROGRAM_ID"] = program_id

    default_network = 0 if settlement_mode == "local_validator" else 1
    raw_net = os.environ.get("LIFEBOAT_NETWORK_ID")
    if raw_net is not None and raw_net.strip() != "":
        try:
            network_id = int(raw_net.strip())
        except ValueError as exc:
            raise RuntimeError(f"LIFEBOAT_NETWORK_ID must be 0 or 1 (got {raw_net!r})") from exc
        if network_id not in (0, 1):
            raise RuntimeError(f"LIFEBOAT_NETWORK_ID must be 0 or 1 (got {network_id})")
    else:
        network_id = default_network

    rpc_url = os.environ.get("LIFEBOAT_RPC_URL")
    if not rpc_url:
        if settlement_mode == "local_validator":
            rpc_url = "http://127.0.0.1:8899"
        else:
            raise RuntimeError("LIFEBOAT_RPC_URL must be set when LIFEBOAT_CHAIN_MODE=devnet")
    if "mainnet" in rpc_url.lower():
        raise RuntimeError(f"refusing to connect escrow adapter to a mainnet RPC URL ({rpc_url!r})")

    payer_path = os.environ.get("LIFEBOAT_PAYER_KEYPAIR")
    if not payer_path:
        raise RuntimeError(f"LIFEBOAT_PAYER_KEYPAIR must be set when LIFEBOAT_CHAIN_MODE={raw_mode}")
    payer = load_solana_keypair(payer_path)

    from solders.pubkey import Pubkey

    controller_kp = (
        load_solana_keypair(os.environ["LIFEBOAT_CONTROLLER_KEYPAIR"])
        if os.environ.get("LIFEBOAT_CONTROLLER_KEYPAIR")
        else payer
    )
    buyer_kp = (
        load_solana_keypair(os.environ["LIFEBOAT_BUYER_KEYPAIR"]) if os.environ.get("LIFEBOAT_BUYER_KEYPAIR") else payer
    )
    provider_kp = (
        load_solana_keypair(os.environ["LIFEBOAT_PROVIDER_KEYPAIR"])
        if os.environ.get("LIFEBOAT_PROVIDER_KEYPAIR")
        else payer
    )
    mint = Pubkey.from_string(os.environ["LIFEBOAT_MINT"]) if os.environ.get("LIFEBOAT_MINT") else None
    tokens: dict[str, Any] | None = None
    if all(os.environ.get(f"LIFEBOAT_{p.upper()}_TOKEN") for p in PARTY_NAMES):
        tokens = {p: Pubkey.from_string(os.environ[f"LIFEBOAT_{p.upper()}_TOKEN"]) for p in PARTY_NAMES}

    journal = os.environ.get("LIFEBOAT_CHAIN_JOURNAL") or f"{db_path}.chain.sqlite3"
    config = ChainConfig(
        rpc_url=rpc_url,
        journal_path=journal,
        payer=payer,
        controller=_ed25519_from_keypair(controller_kp),
        buyer=buyer_kp,
        provider=provider_kp,
        mint=mint,
        tokens=tokens,
        settlement_mode=settlement_mode,
        program_id=program_id,
        network_id=network_id,
    )
    return EscrowChainAdapter(config)


class EscrowChainAdapter:
    """Submits control-plane saga actions to `lifeboat_escrow` via `AgreementClient`."""

    def __init__(self, config: ChainConfig, *, rpc: Any | None = None, client: Any | None = None):
        if config.program_id:
            os.environ["LIFEBOAT_PROGRAM_ID"] = config.program_id
            os.environ["LIFEBOAT_ESCROW_PROGRAM_ID"] = config.program_id
        from lifeboat_chain import Rpc
        from solders.keypair import Keypair

        self.config = config
        self.settlement_mode = config.settlement_mode
        self.network_id = (
            config.network_id
            if config.network_id is not None
            else (0 if config.settlement_mode == "local_validator" else 1)
        )
        self._injected_client = client
        self._lock = threading.Lock()
        self.rpc = rpc or Rpc(config.rpc_url, commitment=config.commitment)
        self._controller_keypair = Keypair.from_seed(config.controller.private_bytes_raw())
        self.mint = config.mint
        self.tokens: dict[str, Any] = dict(config.tokens) if config.tokens else {}
        self._cluster_verified = False

    def close(self) -> None:
        return None

    def _verify_cluster(self) -> None:
        """Refuse Solana mainnet-beta in all modes and require Devnet genesis hash in devnet mode."""
        if self._cluster_verified:
            return
        genesis = self.rpc.call("getGenesisHash")
        if genesis == MAINNET_GENESIS_HASH:
            raise ChainError("refusing to submit escrow transactions to Solana mainnet-beta")
        if self.settlement_mode == "devnet" and genesis != DEVNET_GENESIS_HASH:
            raise ChainError(f"LIFEBOAT_CHAIN_MODE=devnet requires Solana devnet genesis hash, got {genesis!r}")
        self._cluster_verified = True

    MIN_PAYER_LAMPORTS = 50_000_000  # 0.05 SOL

    def probe_health(self) -> tuple[bool, str, int | None]:
        """Probe RPC reachability, cluster identity, programme executability, config PDA, and payer SOL."""
        from lifeboat_chain import instructions as ix
        from solders.pubkey import Pubkey

        payer_lamports: int | None = None
        try:
            self._verify_cluster()
            if not self.rpc.healthy():
                return False, "degraded", None
            program_id = self.config.program_id or str(ix.PROGRAM_ID)
            acct = self.rpc.call(
                "getAccountInfo",
                program_id,
                {"encoding": "base64", "commitment": self.config.commitment},
            )
            value = acct.get("value") if isinstance(acct, dict) else None
            if not value or not value.get("executable"):
                return False, "degraded", None
            payer_lamports = int(self.rpc.lamports(self.config.payer.pubkey()))
            if payer_lamports < self.MIN_PAYER_LAMPORTS:
                return False, "degraded", payer_lamports
            if self.settlement_mode == "devnet":
                cfg_addr = Pubkey.find_program_address([b"config"], Pubkey.from_string(program_id))[0]
                cfg_data = self.rpc.account_data(cfg_addr)
                if cfg_data is None or len(cfg_data) < 41:
                    return False, "degraded", payer_lamports
                if Pubkey.from_bytes(cfg_data[9:41]) != self.config.payer.pubkey():
                    return False, "degraded", payer_lamports
        except Exception:
            return False, "degraded", payer_lamports
        return True, self.settlement_mode, payer_lamports

    @contextmanager
    def _client(self):
        """Thread-safe `EscrowClient` handle (FastAPI runs sync endpoints in a worker threadpool)."""
        from lifeboat_chain import EscrowClient

        with self._lock:
            self._verify_cluster()
            if self._injected_client is not None:
                yield self._injected_client
                return
            client = EscrowClient(self.rpc, self.config.journal_path)
            try:
                yield client
            finally:
                client.close()

    def chain_time(self) -> int:
        return int(self.rpc.chain_time())

    def await_clock(self, signed_at: int, *, timeout: float = 120.0) -> None:
        """Wait until the cluster clock is within `CLOCK_MARGIN_SECS` of a wall-clock signed timestamp."""
        target = signed_at - CLOCK_MARGIN_SECS
        deadline = time.monotonic() + timeout
        while self.chain_time() < target:
            if time.monotonic() >= deadline:
                raise ChainError(f"cluster clock {self.chain_time()} did not reach {target} within {timeout}s")
            time.sleep(0.25)

    def _agreement_client(self, client, terms: dict[str, str]):
        from lifeboat_chain import AgreementClient

        if self.mint is None:
            raise ChainError("chain adapter has no SPL mint configured (set LIFEBOAT_MINT or ChainConfig.mint)")
        return AgreementClient(client, wire.encode("terms", terms), self.mint, self.config.payer)

    def ensure_mint_and_tokens(self, *, escrow_base_units: int, decimals: int = 6) -> None:
        """Ensure an SPL test mint, party token accounts, and buyer balance exist for autonomous runs."""
        from lifeboat_chain import instructions as ix
        from lifeboat_chain import spl
        from solders.keypair import Keypair

        with self._client() as client:
            if self.mint is None:
                mint_kp = Keypair()
                rent = int(self.rpc.call("getMinimumBalanceForRentExemption", spl.MINT_SIZE))
                self._require_confirmed(
                    "setup:create_mint",
                    client.submit(
                        f"setup:create_mint:{mint_kp.pubkey()}",
                        spl.create_mint(
                            self.config.payer.pubkey(),
                            mint_kp.pubkey(),
                            self.config.payer.pubkey(),
                            decimals,
                            rent,
                            ix.TOKEN_PROGRAM_ID,
                        ),
                        self.config.payer,
                        [mint_kp],
                        wait_secs=self.config.wait_secs,
                    ),
                )
                self.mint = mint_kp.pubkey()

            config_data = self.rpc.account_data(ix.config_address())
            if config_data is not None and len(config_data) >= 41:
                from solders.pubkey import Pubkey

                fee_owner = Pubkey.from_bytes(config_data[9:41])
            else:
                self._require_confirmed(
                    "setup:configure_fee_wallet",
                    client.submit(
                        f"setup:configure:{self.config.payer.pubkey()}",
                        [ix.configure(self.config.payer.pubkey(), self.config.payer.pubkey())],
                        self.config.payer,
                        [],
                        wait_secs=self.config.wait_secs,
                    ),
                )
                fee_owner = self.config.payer.pubkey()

            owners = {
                "buyer": self.config.buyer.pubkey(),
                "provider": self.config.provider.pubkey(),
                "seller": (self.config.seller or self.config.payer).pubkey(),
                "fee": fee_owner,
            }
            acct_rent: int | None = None
            for name in PARTY_NAMES:
                if name in self.tokens:
                    continue
                if acct_rent is None:
                    acct_rent = int(self.rpc.call("getMinimumBalanceForRentExemption", spl.ACCOUNT_SIZE))
                acct_kp = Keypair()
                self._require_confirmed(
                    f"setup:token_account:{name}",
                    client.submit(
                        f"setup:token_account:{name}:{acct_kp.pubkey()}",
                        spl.create_token_account(
                            self.config.payer.pubkey(),
                            acct_kp.pubkey(),
                            self.mint,
                            owners[name],
                            acct_rent,
                            ix.TOKEN_PROGRAM_ID,
                        ),
                        self.config.payer,
                        [acct_kp],
                        wait_secs=self.config.wait_secs,
                    ),
                )
                self.tokens[name] = acct_kp.pubkey()

            buyer_balance = int(self.rpc.token_balance(self.tokens["buyer"]))
            if buyer_balance < escrow_base_units:
                deficit = escrow_base_units - buyer_balance
                self._require_confirmed(
                    "setup:mint_to_buyer",
                    client.submit(
                        f"setup:mint_to:{self.tokens['buyer']}:{uuid.uuid4()}",
                        [
                            spl.mint_to(
                                self.mint,
                                self.tokens["buyer"],
                                self.config.payer.pubkey(),
                                deficit,
                            )
                        ],
                        self.config.payer,
                        [],
                        wait_secs=self.config.wait_secs,
                    ),
                )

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

        out = {name: int(self.rpc.token_balance(account)) for name, account in self.tokens.items()}
        if agreement is not None:
            vault = ix.vault_address(agreement)
            if self.rpc.account_data(vault) is not None:
                out["vault"] = int(self.rpc.token_balance(vault))
            bond_vault = ix.bond_vault_address(agreement)
            if self.rpc.account_data(bond_vault) is not None:
                out["bond_vault"] = int(self.rpc.token_balance(bond_vault))
        return out

    def _require_confirmed(self, step: str, intent):
        from lifeboat_chain import Outcome

        if intent.outcome is not Outcome.CONFIRMED:
            raise ChainError(
                f"on-chain step {step!r} did not confirm: outcome={intent.outcome.value} "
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
        respond_secs: int = 120,
        funded_at: int | None = None,
    ) -> dict[str, Any]:
        """Sign a canonical controller `command` bound to the agreement's terms.

        Dated by the wall clock (clamped >= funded_at) so workers dating their acks by the wall clock
        always answer within `[issued_at, respond_by]`.
        """
        controller_hex = wire.public_key_hex(self.config.controller)
        if controller_hex != terms["controller_id"]:
            raise ChainError("adapter controller key does not match terms.controller_id")
        now = int(time.time())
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
        from solders.pubkey import Pubkey

        controller_hex = wire.public_key_hex(self.config.controller)
        if controller_hex != terms["controller_id"]:
            raise ChainError("adapter controller key does not match terms.controller_id")
        if "buyer" not in self.tokens:
            raise ChainError("chain adapter has no buyer token account configured")

        with self._client() as client:
            ag = self._agreement_client(client, terms)
            terms_hash = bytes.fromhex(wire.digest("terms", terms))
            balances_before = self.balances()
            signatures: dict[str, str] = {}

            signatures["open"] = self._require_confirmed(f"{run_id}:open", ag.open(self._controller_keypair)).signature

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
            signatures["bind_parties"] = self._require_confirmed(
                f"{run_id}:bind_parties",
                ag.bind_parties((bytes.fromhex(controller_hex), self.config.controller.sign(parties_msg), parties_msg)),
            ).signature

            for label, message_type, signed_doc in (
                ("seller", "consent", seller_consent),
                ("provider", "consent", provider_consent),
                ("enrolment", "enrolment", seller_enrolment),
            ):
                signatures[f"confirm_{label}"] = self._require_confirmed(
                    f"{run_id}:confirm_{label}",
                    ag.confirm_party(label, _triple(message_type, signed_doc)),
                ).signature

            if bond_funded and int(terms["bond_base_units"]) > 0:
                if "provider" not in self.tokens:
                    raise ChainError("chain adapter has no provider token account configured for bond funding")
                signatures["fund_bond"] = self._require_confirmed(
                    f"{run_id}:fund_bond",
                    ag.fund_bond(self.config.provider, self.tokens["provider"]),
                ).signature

            fund_intent = self._require_confirmed(
                f"{run_id}:fund",
                ag.fund(self.config.buyer, self.tokens["buyer"]),
            )
            signatures["fund"] = fund_intent.signature

            state = ag.state()
            if state is None:
                raise ChainError("agreement account missing after fund")
            balances_after = self.balances(ag.address)
            expected_escrow = int(terms["escrow_base_units"])
            if state.state is not State.FUNDED or not state.parties_bound or state.deposited != expected_escrow:
                raise ChainError(
                    f"unexpected on-chain state after fund: state={state.state.name} "
                    f"parties_bound={state.parties_bound} deposited={state.deposited}"
                )
            if balances_after.get("vault", 0) < expected_escrow:
                raise ChainError(f"vault balance {balances_after.get('vault')} < escrow {expected_escrow}")

            return ChainFundingResult(
                agreement_address=str(ag.address),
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

        with self._client() as client:
            ag = self._agreement_client(client, terms)
            current = ag.state()
            if current is None:
                raise ChainError("agreement is not open on chain")
            if current.state is State.ACTIVE and current.interrupted:
                existing = client.intent(f"{ag.address}:accept_release")
                return ChainStepResult(
                    agreement_address=str(ag.address),
                    tx_signature=existing.signature if existing else "",
                    chain_state=current.state.name,
                )

            self.await_clock(max(int(command["fields"]["issued_at"]), int(ack["fields"]["occurred_at"])))
            intent = self._require_confirmed(
                f"{run_id}:accept_release",
                ag.accept_release(_triple("command", command), _triple("ack", ack)),
            )
            state = ag.state()
            if state is None or state.state is not State.ACTIVE or not state.interrupted:
                raise ChainError(
                    f"unexpected on-chain state after accept_release: state={state.state.name if state else None}"
                )
            return ChainStepResult(
                agreement_address=str(ag.address),
                tx_signature=intent.signature,
                chain_state=state.state.name,
            )

    def meter_to(self, run_id: str, terms: dict[str, str], receipts: list[dict[str, Any]]) -> ChainMeterResult:
        """Submit already-signed verifier receipts through `AgreementClient.meter_to`."""
        from lifeboat_chain.agreement import MeteringStalled

        with self._client() as client:
            ag = self._agreement_client(client, terms)
            target = len(receipts)
            if target > 0:
                self.await_clock(max(int(r["fields"]["issued_at"]) for r in receipts))

            sent: list[Any] = []
            for attempt in range(5):
                try:
                    sent.extend(
                        ag.meter_to(
                            target,
                            receipt=lambda n: _triple("receipt", receipts[n - 1]),
                            wait_secs=self.config.wait_secs,
                        )
                    )
                    break
                except MeteringStalled as exc:
                    if attempt == 4:
                        raise ChainError(f"metering stalled for run {run_id}: {exc}") from exc
                    time.sleep(1.0)

            final_state = ag.state()
            if final_state is None:
                raise ChainError("agreement account missing after meter_to")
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
                agreement_address=str(ag.address),
                accepted_units=final_state.accepted_units,
                last_sequence=final_state.last_sequence,
                meter_epoch=final_state.meter_epoch,
                tx_signatures=sent,
                chain_state=final_state.state.name,
            )

    def confirm_resume(self, run_id: str, terms: dict[str, str], *, ack: dict[str, Any]) -> ChainStepResult:
        """Submit the seller worker's signed resume acknowledgement to `confirm_resume`."""
        with self._client() as client:
            ag = self._agreement_client(client, terms)
            self.await_clock(int(ack["fields"]["occurred_at"]))
            intent = self._require_confirmed(
                f"{run_id}:confirm_resume",
                ag.confirm_resume(_triple("ack", ack)),
            )
            state = ag.state()
            if state is None or not state.resumed:
                raise ChainError("on-chain agreement did not mark resumed=True after confirm_resume")
            return ChainStepResult(
                agreement_address=str(ag.address),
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
        """Settle on chain (`settle` + `payout` + `close_jobs`, or `expire_refund`) and verify balances."""
        from lifeboat_chain import Recipient, State
        from lifeboat_chain import instructions as ix

        with self._client() as client:
            ag = self._agreement_client(client, terms)
            balances_before = self.balances(ag.address)

            if not interrupted:
                if self.config.seller is None and self.chain_time() <= int(terms["handover_deadline"]):
                    raise ChainError("expire_refund is not eligible before handover_deadline without seller signature")
                signers = [self.config.seller] if self.config.seller is not None else []
                seller_pub = self.config.seller.pubkey() if self.config.seller is not None else None
                refund_intent = self._require_confirmed(
                    f"{run_id}:expire_refund",
                    client.submit(
                        f"{ag.address}:expire_refund",
                        [ix.expire_refund(ag.address, self.tokens["buyer"], self.mint, seller=seller_pub)],
                        self.config.payer,
                        signers,
                        wait_secs=self.config.wait_secs,
                    ),
                )
                state = ag.state()
                if state is not None and state.bond_deposited > state.bond_returned:
                    self._require_confirmed(f"{run_id}:return_bond", ag.return_bond(self.tokens["provider"]))
                    state = ag.state()
                balances_after = self.balances(ag.address)
                if state is None or state.state is not State.CLOSED or state.remaining_locked != 0:
                    raise ChainError(
                        f"expire_refund did not close agreement: state={state.state.name if state else None}"
                    )
                return ChainSettleResult(
                    agreement_address=str(ag.address),
                    settle_signature=refund_intent.signature,
                    payout_signature=None,
                    owed=(0, 0, 0, int(terms["escrow_base_units"])),
                    paid=(0, 0, 0, int(terms["escrow_base_units"])),
                    balances_before=balances_before,
                    balances_after=balances_after,
                    chain_state=state.state.name,
                )

            if mutual:
                raise ChainError("mutual early settlement requires buyer+provider signatures (not wired in adapter)")

            settle_intent = self._require_confirmed(f"{run_id}:settle", ag.settle())
            settled_state = ag.state()
            if settled_state is None:
                raise ChainError("agreement missing after settle")
            last_payout_sig: str | None = None
            for recipient, name in (
                (Recipient.PROVIDER, "provider"),
                (Recipient.SELLER, "seller"),
                (Recipient.FEE, "fee"),
                (Recipient.BUYER, "buyer"),
            ):
                if settled_state.owed[int(recipient)] > settled_state.paid[int(recipient)]:
                    payout_intent = self._require_confirmed(
                        f"{run_id}:payout:{name}",
                        ag.payout(recipient, self.tokens[name]),
                    )
                    last_payout_sig = payout_intent.signature

            if settled_state.bond_deposited > settled_state.bond_returned:
                self._require_confirmed(f"{run_id}:return_bond", ag.return_bond(self.tokens["provider"]))

            final_state = ag.state()
            if final_state is None:
                raise ChainError("agreement missing after payouts")
            if final_state.state is not State.CLOSED or final_state.owed != final_state.paid:
                raise ChainError(
                    f"on-chain settlement incomplete: state={final_state.state.name} "
                    f"owed={final_state.owed} paid={final_state.paid}"
                )
            if final_state.remaining_locked != 0:
                raise ChainError(f"remaining_locked={final_state.remaining_locked} after payouts")

            if self.rpc.account_data(ix.jobs_address(ag.address)) is not None:
                self._require_confirmed(f"{run_id}:close_jobs", ag.close_jobs())

            balances_after = self.balances(ag.address)

            return ChainSettleResult(
                agreement_address=str(ag.address),
                settle_signature=settle_intent.signature,
                payout_signature=last_payout_sig,
                owed=tuple(final_state.owed),
                paid=tuple(final_state.paid),
                balances_before=balances_before,
                balances_after=balances_after,
                chain_state=final_state.state.name,
            )
