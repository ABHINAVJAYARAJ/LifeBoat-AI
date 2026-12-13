"""One swap driven end to end, shared by the simulated-ledger and local-validator lifecycle tests.

What always runs: the seller's training worker, the buyer's risk worker and the resumed seller are
real subprocesses on this host (CPU only); the verifier recomputes every row and signs one receipt
per accepted job; every saga transition is caused by that signed evidence posted to the
control-plane API; the control plane computes the integer split.

What never runs here: the provider's lease revocation and isolation acknowledgements are signed by a
test provider key in this process, the API is served in-process, lease fencing uses local lease
files, and everything is on one host with test keys. The control plane has no chain adapter: it
records the declared funding transaction and marks it `verified_on_chain: false`. Where a `Chain`
is passed, it is the test, not the controller, that submits the same signed evidence to the escrow
programme and reads balances back.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from lifeboat_control.verification.receipts import ReceiptValidator
from lifeboat_control.verification.receipts import to_api as receipt_to_api
from lifeboat_control.verification.risk import RiskInputs
from lifeboat_control.verification.verifier import Verifier
from lifeboat_schema import vectors, wire
from lifeboat_worker import acks, risk, telemetry, training
from lifeboat_worker import commands as worker_commands
from lifeboat_worker.client import ControlPlaneClient
from lifeboat_worker.fence import write_lease_file
from lifeboat_worker.identity import load_or_create

from .compute_helpers import run_cli
from .conftest import AUTH
from .test_control_api import add_provider, enrolment
from .test_orchestrator import ack, b58, consent, ok, pub, send, split, terms_body

LEASE_TTL = 120
CORRUPT_ROW = 137
FULL_SPLIT = (12_000_000, 15_000_000, 3_000_000, 20_000_000, 0)


class Chain:
    """Where the same signed evidence is also settled. The default settles nowhere: a simulated ledger."""

    def fund(self) -> dict:
        return {"settlement_mode": "simulated", "amount_base_units": "50000000"}

    def stop_command(self, command_id: str) -> None:
        """The controller's order to stop, issued after funding and before the worker answers it."""

    def release(self, stop_ack: dict) -> None: ...

    def meter(self, receipts: list[dict]) -> None: ...

    def resume(self, resume_ack: dict) -> None: ...

    def settle(self) -> None: ...


@dataclass
class Swap:
    snapshot: dict
    events: list[dict]
    receipts: list[dict]
    checkpoint_sha256: str
    pids: dict[str, int]


def run_swap(
    client,
    work: Path,
    f: dict,
    *,
    buyer: Ed25519PrivateKey,
    seller: Ed25519PrivateKey,
    provider: Ed25519PrivateKey,
    verifier_key: Ed25519PrivateKey,
    controller: Ed25519PrivateKey | None = None,
    chain: Chain | None = None,
) -> Swap:
    """Drive one full-delivery swap under terms `f`. `work/seller-worker.key` is used if it exists."""
    chain = chain or Chain()
    controller_key = controller or vectors.key("controller")

    def write_cmd(name: str, kind: str, cmd_slot: str, cmd_epoch: int, cmd_id: str) -> str:
        now_s = int(time.time())
        signed = worker_commands.sign(
            controller_key,
            kind=kind,
            terms=f,
            slot_id=cmd_slot,
            lease_epoch=cmd_epoch,
            command_id=cmd_id,
            issued_at=now_s,
            respond_by=max(
                now_s + 120,
                int(f["resume_deadline"] if kind == "resume" else f["handover_deadline"]),
            ),
        )
        path = work / f"cmd-{name}.json"
        path.write_text(json.dumps(signed))
        return str(path)

    work.mkdir(exist_ok=True)
    seller_key, buyer_key = work / "seller-worker.key", work / "buyer-worker.key"
    seller_worker, buyer_worker = load_or_create(seller_key), load_or_create(buyer_key)

    # Parties, provider and the seller's worker, enrolled over the API by the worker's own client.
    assert add_provider(client, key=provider, provider_id=f["provider_id"]).status_code == 201
    for role, party, key in (("buyer", f["buyer_id"], buyer), ("seller", f["seller_id"], seller)):
        body = {"role": role, "party_id": party, "signer_id": b58(pub(key))}
        assert client.post("/parties", headers=AUTH, json=body).status_code == 201

    def transport(path, body, headers):
        response = client.post(path, json=body, headers=headers)
        return response.status_code, response.json()

    node = ControlPlaneClient(transport)
    grant = enrolment(worker=seller_worker.key, provider=provider)[0]
    assert node.register(seller_worker, grant)["provider_id"] == f["provider_id"]

    (work / "terms.json").write_text(json.dumps(f))
    slot, future_slot = f["current_slot_id"], f["future_slot_id"]
    epoch, buyer_epoch = int(f["current_slot_epoch"]), int(f["current_slot_epoch"]) + 1
    resume_epoch = int(f["future_slot_epoch"]) + 1
    lease, future_lease = work / "slot.lease", work / "future-slot.lease"

    run_id = client.post(
        "/runs", headers=AUTH, json={"scenario_id": "flex-swap-v1", "idempotency_key": "integrated-0001"}
    ).json()["run_id"]

    def state():
        return client.get(f"/runs/{run_id}", headers=AUTH).json()["state"]

    ok(client, run_id, "offer.quoted", terms=terms_body(f))
    signed_consents = [
        consent(f, "buyer", buyer, f["buyer_id"]),
        consent(f, "seller", seller, f["seller_id"]),
        consent(f, "provider", provider, f["provider_id"]),
    ]
    ok(client, run_id, "consent.accepted", consents=signed_consents)
    ok(client, run_id, "slot.future_locked")
    ok(client, run_id, "escrow.funded", detail=chain.fund())

    # Uninterrupted reference run, to compare the resumed seller against.
    code, reference = run_cli(["train", "--key", str(work / "ref.key"), "--dir", "ref", "--no-lease"], work)
    assert code == 0 and reference["step"] == 100

    # The seller's worker trains under its lease, checkpoints at step 40 on a stop command and exits.
    write_lease_file(lease, slot, epoch, seller_worker.public_hex, LEASE_TTL)
    node.heartbeat(seller_worker, slot_id=slot, lease_epoch=epoch, telemetry=telemetry.sample())
    commands = {name: vectors.uid(f"integrated-{name}") for name in ("checkpoint", "stop", "resume")}
    chain.stop_command(commands["stop"])
    seller_lease = ["--key", str(seller_key), "--lease-file", str(lease), "--slot", slot, "--epoch", str(epoch)]
    code, stopped = run_cli(
        [
            "train",
            *seller_lease,
            "--dir",
            "seller",
            "--stop-at",
            "40",
            "--terms",
            "terms.json",
            "--checkpoint-command",
            write_cmd("checkpoint", "checkpoint", slot, epoch, commands["checkpoint"]),
            "--stop-command",
            write_cmd("stop", "stop", slot, epoch, commands["stop"]),
        ],
        work,
    )
    assert code == 0 and stopped["step"] == 40 and stopped["stopped_by_command"]
    checkpoint_sha = stopped["checkpoint_sha256"]
    checkpoint_ack, stop_ack = stopped["acks"]

    # A stop acknowledgement cannot stand in for the checkpoint, and the buyer cannot start early.
    assert send(client, run_id, "checkpoint.verified", ack=acks.to_api(stop_ack)).status_code == 422
    ok(client, run_id, "checkpoint.verified", ack=acks.to_api(checkpoint_ack))
    ok(client, run_id, "workload.interrupted", ack=acks.to_api(stop_ack))
    chain.release(stop_ack)
    assert send(client, run_id, "workload.started").status_code == 409
    ok(client, run_id, "lease.revoked", ack=ack(f, "lease.revoked", key=provider))
    ok(client, run_id, "isolation.confirmed", ack=ack(f, "isolation.confirmed", key=provider))
    swap = ok(client, run_id, "swap.committed")
    assert swap["state"] == "SWAP_COMMITTED"

    # The lease moves to the buyer's worker; the seller's old lease is fenced before it does any work.
    write_lease_file(lease, slot, buyer_epoch, buyer_worker.public_hex, LEASE_TTL)
    code, fenced = run_cli(["train", *seller_lease, "--dir", "seller", "--target", "100"], work)
    assert code == 3 and fenced["outcome"] == "fenced" and fenced["checkpoint"][1] == checkpoint_sha
    assert ok(client, run_id, "workload.started")["state"] == "BUYER_RUNNING"

    # The buyer's worker computes 1,000 rows, one of them corrupted on purpose.
    exposure, shocks = risk.generate_inputs()
    inputs_sha = risk.write_inputs(work / "risk-inputs.lbin", exposure, shocks)
    verifier = Verifier(work / "verifier.sqlite3", verifier_key, f, RiskInputs(exposure, shocks))
    verifier.set_lease(slot, buyer_epoch, settled_sequence=0)
    risk_args = [
        "risk",
        "--key",
        str(buyer_key),
        "--lease-file",
        str(lease),
        "--slot",
        slot,
        "--epoch",
        str(buyer_epoch),
        "--inputs",
        "risk-inputs.lbin",
        "--inputs-sha256",
        inputs_sha,
        "--agreement-id",
        f["agreement_id"],
    ]
    code, first = run_cli([*risk_args, "--out", "results.jsonl", "--corrupt-row", str(CORRUPT_ROW)], work)
    assert code == 0 and first["fault_injected_rows"] == [CORRUPT_ROW]
    results = risk.read_results(work / "results.jsonl")
    decisions = []
    for start in range(0, len(results), 100):
        decisions += verifier.submit_batch(results[start : start + 100], slot_id=slot, lease_epoch=buyer_epoch)
    assert [(d.row, d.reason) for d in decisions if not d.accepted] == [(CORRUPT_ROW, "wrong_output")]

    posted = 0

    def accepted_events():
        # Read from the event log directly: the event stream stays open until the run is closed.
        events = client.app.state.store.events_after(run_id, 0)
        return sum(event["type"] == "receipt.accepted" for event in events)

    def post_new_receipts():
        nonlocal posted
        signed = verifier.receipts()
        for receipt in signed[posted:]:
            out = ok(client, run_id, "receipt.accepted", receipt=receipt_to_api(receipt))
            assert out["type"] == "receipt.accepted", out
        posted = len(signed)
        chain.meter(signed)
        return signed

    receipts = post_new_receipts()
    assert len(receipts) == 999
    # Delivery is not complete and nothing is paid for the corrupt row until it is redone.
    assert accepted_events() == 999

    # A replayed receipt changes nothing.
    replay = ok(client, run_id, "receipt.accepted", receipt=receipt_to_api(receipts[0]))
    assert replay["type"] == "receipt.rejected" and accepted_events() == 999

    missing = sorted(set(range(1000)) - verifier.accepted_rows())
    assert missing == [CORRUPT_ROW]
    # Refresh the buyer lease before redoing the corrupt row: metering 999 receipts on a loaded validator can exceed 120s.
    write_lease_file(lease, slot, buyer_epoch, wire.public_key_hex(buyer_worker), LEASE_TTL)
    code, second = run_cli([*risk_args, "--out", "rerun.jsonl", "--rows", str(CORRUPT_ROW)], work)
    assert code == 0 and second["pid"] != first["pid"]
    redone = verifier.submit_batch(risk.read_results(work / "rerun.jsonl"), slot_id=slot, lease_epoch=buyer_epoch)
    assert [d.accepted for d in redone] == [True]
    receipts = post_new_receipts()
    assert len(receipts) == 1000

    # An independent validator agrees with the control plane on every receipt, in order.
    validator = ReceiptValidator(f, slot_id=slot, lease_epoch=buyer_epoch)
    for receipt in receipts:
        validator.validate(receipt)
    assert validator.cumulative == 1000 and len({r["fields"]["job_id"] for r in receipts}) == 1000

    assert ok(client, run_id, "delivery.accepted")["state"] == "DELIVERY_ACCEPTED"
    # Settlement waits for the seller: the fee is only known once it has resumed or the deadline passed.
    assert send(client, run_id, "settlement.confirmed").status_code == 409

    # The seller resumes from its step-40 checkpoint on the later slot, in a new process.
    write_lease_file(future_lease, future_slot, resume_epoch, seller_worker.public_hex, LEASE_TTL)
    code, resumed = run_cli(
        [
            "train",
            "--key",
            str(seller_key),
            "--lease-file",
            str(future_lease),
            "--slot",
            future_slot,
            "--epoch",
            str(resume_epoch),
            "--dir",
            "seller",
            "--terms",
            "terms.json",
            "--resume-command",
            write_cmd("resume", "resume", future_slot, resume_epoch, commands["resume"]),
        ],
        work,
    )
    assert code == 0 and resumed["step"] == 100 and resumed["restored_from"]["step"] == 40
    assert resumed["checkpoint_sha256"] == reference["checkpoint_sha256"]
    assert training.weights_equal(str(work / "ref" / "step-000100.ckpt"), str(work / "seller" / "step-000100.ckpt"))
    (resume_ack,) = resumed["acks"]
    assert resume_ack["fields"]["subject_sha256"] == checkpoint_sha
    assert ok(client, run_id, "workload.resumed", ack=acks.to_api(resume_ack))["state"] == "SELLER_RESUMED"
    chain.resume(resume_ack)

    ok(client, run_id, "settlement.confirmed")
    chain.settle()
    ok(client, run_id, "run.closed")
    snapshot = client.get(f"/runs/{run_id}", headers=AUTH).json()
    assert snapshot["state"] == "CLOSED" and snapshot["interrupted"] and snapshot["resumed"]
    assert split(snapshot) == FULL_SPLIT
    assert snapshot["agreement"]["terms_hash"] == wire.digest("terms", f)
    assert accepted_events() == 1000
    pids = {
        "reference": reference["pid"],
        "seller_checkpoint": stopped["pid"],
        "buyer_risk": first["pid"],
        "buyer_rerun": second["pid"],
        "seller_resume": resumed["pid"],
    }
    return Swap(snapshot, client.app.state.store.events_after(run_id, 0), receipts, checkpoint_sha, pids)
