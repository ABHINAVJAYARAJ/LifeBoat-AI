"""One swap from checkpoint to settlement with the escrow on a real local validator.

The seller's stop acknowledgement, every verifier receipt and the seller's resume acknowledgement
are the same signed bytes the control-plane saga accepted; here they are also submitted to the
escrow programme, and the SPL token balances are read back from the node before and after.

Limits: one host, CPU only, throwaway keys, a throwaway test mint (not USDC), no Devnet. The control
plane has no chain adapter, so it records the funding transaction as declared and unverified; the
controller's stop command is signed by the test with the controller key named in the terms.
"""

import time

from lifeboat_chain import State
from lifeboat_chain import instructions as ix
from lifeboat_schema import wire
from lifeboat_worker import training
from lifeboat_worker.g1 import RISK_MANIFEST

from ..lifecycle import FULL_SPLIT, Chain, run_swap
from ..test_control_api import PROVIDER_ID
from .harness import TOKEN, Deal, as_wire_key, raw_public

PARTIES = ("buyer", "provider", "seller", "fee")


def triple(message: str, signed: dict) -> tuple[bytes, bytes, bytes]:
    """(signer, signature, canonical bytes) of a message a worker or the verifier signed."""
    fields = signed["fields"]
    signer = fields["verifier_id" if message == "receipt" else "signer_id"]
    return bytes.fromhex(signer), bytes.fromhex(signed["signature"]), wire.encode(message, fields)


RESPONSE_SECS = 120  # the stop command's response time; the terms require at least 30
CLOCK_MARGIN_SECS = 30  # inside the programme's 60-second allowance for a message dated ahead of the cluster


class LocalValidator(Chain):
    def __init__(self, world, deal):
        self.world, self.deal = world, deal
        self.signatures: dict[str, str] = {}
        self.command = None

    def fund(self) -> dict:
        before = self.world.balances()
        self.signatures["fund"] = self.deal.fund().signature
        after = self.world.balances(self.deal)
        assert after["vault"] == 50 * TOKEN and after["buyer"] == before["buyer"] - 50 * TOKEN
        return {
            "settlement_mode": "local_validator",
            "amount_base_units": str(50 * TOKEN),
            "tx_signature": self.signatures["fund"],
        }

    def await_clock(self, signed_at: int) -> None:
        """Wait until the cluster clock is within `CLOCK_MARGIN_SECS` of a time signed by the wall clock.

        A loaded validator's clock runs behind the wall clock, and the workers and the verifier
        date their messages by the wall clock. The programme refuses a message dated more than 60
        seconds after the cluster's time, so evidence is submitted once the cluster has caught up,
        as a relayer would; nothing about the message or the programme's check changes.
        """
        self.world.wait_chain_time(signed_at - CLOCK_MARGIN_SECS, timeout=600)

    def stop_command(self, command_id: str) -> None:
        # Dated by the wall clock, the clock the worker dates its answer by. The harness default
        # dates a command by the cluster clock, and on a loaded validator that clock runs behind:
        # the worker's answer then reads as given after `respond_by` and the programme refuses it.
        issued_at = int(time.time())
        self.command = self.deal.command(
            2, command_id=command_id, issued_at=issued_at, respond_by=issued_at + RESPONSE_SECS
        )

    def release(self, stop_ack: dict) -> None:
        self.await_clock(int(stop_ack["fields"]["occurred_at"]))
        intent = self.world.send(ix.accept_release(self.deal.address, self.command, triple("ack", stop_ack)))
        self.signatures["release"] = intent.signature
        assert self.deal.state().state is State.ACTIVE

    def meter(self, receipts: list[dict]) -> None:
        self.await_clock(max(int(r["fields"]["issued_at"]) for r in receipts))
        self.deal.meter_to(len(receipts), receipt=lambda n: triple("receipt", receipts[n - 1]))
        assert self.deal.state().accepted_units == len(receipts)

    def resume(self, resume_ack: dict) -> None:
        self.await_clock(int(resume_ack["fields"]["occurred_at"]))
        intent = self.world.send(ix.confirm_resume(self.deal.address, *triple("ack", resume_ack)))
        self.signatures["resume"] = intent.signature

    def settle(self) -> None:
        self.signatures["settle"] = self.deal.settle_and_pay().signature


def test_one_swap_settles_on_the_local_validator_from_the_evidence_the_saga_accepted(world, tmp_path):
    from fastapi.testclient import TestClient
    from lifeboat_control.app import create_app

    from ..conftest import TOKEN as API_TOKEN

    deal = Deal.build(
        world,
        provider_id=PROVIDER_ID,
        buyer_workload_sha256=RISK_MANIFEST,
        seller_workload_sha256=training.TrainConfig().manifest_sha256(),
    )
    # The stop key bound on chain is the key the seller's worker process signs with.
    work = tmp_path / "work"
    work.mkdir()
    key_file = work / "seller-worker.key"
    key_file.touch(mode=0o600)
    key_file.write_bytes(world.seller_worker.private_bytes_raw())

    before = world.balances()
    deal.opened()
    chain = LocalValidator(world, deal)
    with TestClient(create_app(tmp_path / "lifeboat.sqlite3", API_TOKEN)) as client:
        swap = run_swap(
            client,
            work,
            deal.terms,
            buyer=as_wire_key(world.buyer),
            seller=world.seller_key,
            provider=world.provider_key,
            verifier_key=world.verifier,
            controller=as_wire_key(world.controller),
            chain=chain,
        )

    after = world.balances(deal)
    state = deal.state()
    assert state.state is State.CLOSED and state.accepted_units == 1000 and state.remaining_locked == 0
    assert state.owed == state.paid == FULL_SPLIT[:4]
    assert after["vault"] == 0
    assert {k: after[k] - before[k] for k in PARTIES} == {
        "buyer": -30 * TOKEN,
        "provider": 12 * TOKEN,
        "seller": 15 * TOKEN,
        "fee": 3 * TOKEN,
    }
    # The chain was fed the saga's own evidence: same terms, same worker key, same receipts.
    assert state.interrupted and state.resumed and state.last_sequence == 1000
    assert bytes(state.seller_ack_key) == raw_public(world.seller_worker) == bytes.fromhex(stop_signer(swap))
    assert state.terms_hash.hex() == swap.snapshot["agreement"]["terms_hash"]
    assert state.meter_epoch == int(swap.receipts[-1]["fields"]["lease_epoch"])
    # What the control plane says about the chain is only what it was told.
    ledger = swap.snapshot["ledger"]
    assert ledger["settlement_mode"] == "local_validator" and ledger["tx_signature"] == chain.signatures["fund"]
    funded = next(e for e in swap.events if e["type"] == "escrow.funded")
    assert funded["payload"]["verified_on_chain"] is False
    for name in ("fund", "release", "resume", "settle"):
        status = world.rpc.signature_status(chain.signatures[name])
        assert status and status.get("err") is None, name


def stop_signer(swap) -> str:
    stopped = next(e for e in swap.events if e["type"] == "workload.interrupted")
    return wire.base58_decode(stopped["payload"]["ack"]["signer_id"]).hex()
