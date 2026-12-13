"""Controller-driven end-to-end escrow lifecycle on a real local validator.

Unlike `tests/chain/test_lifecycle.py` (where the test harness submits to the chain), here the
control plane itself (`EscrowChainAdapter` -> `lifeboat_chain.AgreementClient`) submits `open`,
`bind_parties`, `confirm_party` (reusing the exact signed consents and enrolment grant accepted by
the saga), `fund`, `accept_release`, `meter_to`, `confirm_resume`, `settle`, `payout`, and
`close_jobs`, and refuses to advance the saga unless on-chain state confirms.

Also covers:
- Buyer worker failover mid-run (`run.recovering` -> `workload.started` at epoch + 1).
- ASR14-05 ordering: controller advances `buyer_epoch` before reading `settled_sequence`, rejecting
  in-flight old-epoch receipts and letting the verifier void unposted work cleanly.
- `create_app` environment variable wiring (`LIFEBOAT_CHAIN_MODE`, `LIFEBOAT_RPC_URL`,
  `LIFEBOAT_PROGRAM_ID`, `LIFEBOAT_PAYER_KEYPAIR`).
- Chain failure safety: a failed on-chain submission leaves the saga state unchanged.
"""

from __future__ import annotations

import json
import os
import time
import uuid

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from lifeboat_chain import State
from lifeboat_control.app import create_app
from lifeboat_control.chain import ChainConfig, EscrowChainAdapter
from lifeboat_control.verification.receipts import to_api as receipt_to_api
from lifeboat_control.verification.risk import RiskInputs
from lifeboat_control.verification.verifier import Verifier
from lifeboat_schema import wire
from lifeboat_worker import acks, risk, training
from lifeboat_worker.client import ControlPlaneClient
from lifeboat_worker.fence import write_lease_file
from lifeboat_worker.g1 import RISK_MANIFEST
from lifeboat_worker.identity import load_or_create
from solders.keypair import Keypair

from ..compute_helpers import run_cli
from ..conftest import AUTH
from ..conftest import TOKEN as API_TOKEN
from ..lifecycle import CORRUPT_ROW, FULL_SPLIT, LEASE_TTL
from ..test_control_api import PROVIDER_ID, add_provider, enrolment
from ..test_orchestrator import ack, b58, consent, new_run, ok, pub, send, terms_body
from .harness import TOKEN, Deal, as_wire_key, raw_public

PARTIES = ("buyer", "provider", "seller", "fee")


def _write_key(path, key: Ed25519PrivateKey):
    path.touch(mode=0o600)
    path.write_bytes(key.private_bytes_raw())
    return path


def _register_all(client, f, buyer, seller, provider, seller_key_path):
    assert add_provider(client, key=provider, provider_id=f["provider_id"]).status_code == 201
    for role, party, key in (("buyer", f["buyer_id"], buyer), ("seller", f["seller_id"], seller)):
        body = {"role": role, "party_id": party, "signer_id": b58(pub(key))}
        assert client.post("/parties", headers=AUTH, json=body).status_code == 201

    def transport(path, body, headers):
        response = client.post(path, json=body, headers=headers)
        return response.status_code, response.json()

    seller_worker = load_or_create(seller_key_path)
    node = ControlPlaneClient(transport)
    grant = enrolment(worker=seller_worker.key, provider=provider)[0]
    assert node.register(seller_worker, grant)["provider_id"] == f["provider_id"]


def _signed_consents(f, buyer, seller, provider):
    return [
        consent(f, "buyer", buyer, f["buyer_id"]),
        consent(f, "seller", seller, f["seller_id"]),
        consent(f, "provider", provider, f["provider_id"]),
    ]


def _make_adapter(world, tmp_path) -> EscrowChainAdapter:
    return EscrowChainAdapter(
        ChainConfig(
            rpc_url=world.rpc.url,
            journal_path=tmp_path / "adapter-journal.sqlite3",
            payer=world.payer,
            controller=as_wire_key(world.controller) if isinstance(world.controller, Keypair) else world.controller,
            buyer=world.buyer,
            provider=world.provider,
            seller=world.seller,
            mint=world.mint,
            tokens=world.tokens,
            settlement_mode="local_validator",
            commitment="confirmed",
            wait_secs=30.0,
        ),
        rpc=world.rpc,
    )


def test_controller_drives_full_escrow_lifecycle_with_failover_on_local_validator(world, tmp_path):
    deal = Deal.build(
        world,
        provider_id=PROVIDER_ID,
        buyer_workload_sha256=RISK_MANIFEST,
        seller_workload_sha256=training.TrainConfig().manifest_sha256(),
    )
    f = deal.terms
    slot, future_slot = f["current_slot_id"], f["future_slot_id"]
    epoch, buyer_epoch = int(f["current_slot_epoch"]), int(f["current_slot_epoch"]) + 1
    resume_epoch = int(f["future_slot_epoch"]) + 1
    failover_epoch = buyer_epoch + 1

    work = tmp_path / "work"
    work.mkdir()
    # Seller worker uses the exact key bound on chain in `bind_parties`.
    seller_key = work / "seller-worker.key"
    seller_key.touch(mode=0o600)
    seller_key.write_bytes(world.seller_worker.private_bytes_raw())
    buyer_a = Ed25519PrivateKey.generate()
    buyer_b = Ed25519PrivateKey.generate()
    buyer_a_key = _write_key(work / "buyer-a.key", buyer_a)
    buyer_b_key = _write_key(work / "buyer-b.key", buyer_b)

    lease = work / "current.lease"
    future_lease = work / "future.lease"
    write_lease_file(lease, slot, epoch, wire.public_key_hex(world.seller_worker), LEASE_TTL)
    (work / "terms.json").write_text(json.dumps(f))

    # Reference training run 0 -> 100 for bitwise weight verification at resume.
    code, ref = run_cli(
        ["train", "--key", str(seller_key), "--no-lease", "--dir", "reference", "--target", "100"], work
    )
    assert code == 0 and ref["step"] == 100

    before = world.balances()
    adapter = _make_adapter(world, tmp_path)
    app = create_app(tmp_path / "lifeboat.sqlite3", API_TOKEN, chain_adapter=adapter)

    with TestClient(app) as client:
        health = client.get("/health").json()
        assert health["settlement_mode"] == "local_validator"

        _register_all(
            client,
            f,
            as_wire_key(world.buyer),
            world.seller_key,
            world.provider_key,
            seller_key,
        )
        run_id = new_run(client).json()["run_id"]
        ok(client, run_id, "offer.quoted", terms=terms_body(f))
        ok(
            client,
            run_id,
            "consent.accepted",
            consents=_signed_consents(f, as_wire_key(world.buyer), world.seller_key, world.provider_key),
        )
        ok(client, run_id, "slot.future_locked")

        # 1. Controller opens, binds parties, confirms consents+enrolment, and funds escrow on chain.
        funded_res = ok(
            client,
            run_id,
            "escrow.funded",
            detail={
                "settlement_mode": "local_validator",
                "amount_base_units": f["escrow_base_units"],
                "seller_worker_id": wire.base58_encode(raw_public(world.seller_worker)),
            },
        )
        assert funded_res["state"] == "FUNDED"
        events = client.app.state.store.events_after(run_id, 0)
        funded_ev = next(e for e in events if e["type"] == "escrow.funded")
        assert funded_ev["payload"]["verified_on_chain"] is True
        assert funded_ev["provenance"] == "MEASURED"
        assert funded_ev["payload"]["on_chain_balances"]["vault"] == 50 * TOKEN
        assert funded_ev["payload"]["on_chain_balances"]["buyer"] == before["buyer"] - 50 * TOKEN
        chain_sigs = dict(funded_ev["payload"]["chain_signatures"])
        assert set(chain_sigs) >= {
            "open",
            "bind_parties",
            "confirm_seller",
            "confirm_provider",
            "confirm_enrolment",
            "fund",
        }

        # 2. Controller issues and persists canonical stop command; seller checkpoints & stops at step 40.
        cmd_resp = client.post(
            f"/runs/{run_id}/commands",
            json={"kind": "stop", "respond_secs": 120},
            headers=AUTH,
        )
        assert cmd_resp.status_code == 201, cmd_resp.text
        stop_cmd = cmd_resp.json()
        (work / "stop-cmd.json").write_text(
            json.dumps({"fields": stop_cmd["fields"], "signature": stop_cmd["signature"]})
        )
        controller_ed = adapter.config.controller
        now_cmd = int(time.time())
        ckpt_fields = {
            "version": "1",
            "network_id": f["network_id"],
            "kind": "1",
            "agreement_id": f["agreement_id"],
            "terms_hash": wire.digest("terms", f),
            "slot_id": f["current_slot_id"],
            "lease_epoch": f["current_slot_epoch"],
            "command_id": str(uuid.uuid4()),
            "issued_at": str(now_cmd),
            "respond_by": str(now_cmd + 120),
            "signer_id": wire.public_key_hex(controller_ed),
        }
        (work / "ckpt-cmd.json").write_text(
            json.dumps({"fields": ckpt_fields, "signature": wire.sign("command", ckpt_fields, controller_ed)})
        )
        resume_fields = {
            "version": "1",
            "network_id": f["network_id"],
            "kind": "5",
            "agreement_id": f["agreement_id"],
            "terms_hash": wire.digest("terms", f),
            "slot_id": f["future_slot_id"],
            "lease_epoch": str(resume_epoch),
            "command_id": str(uuid.uuid4()),
            "issued_at": str(now_cmd),
            "respond_by": f["resume_deadline"],
            "signer_id": wire.public_key_hex(controller_ed),
        }
        (work / "resume-cmd.json").write_text(
            json.dumps({"fields": resume_fields, "signature": wire.sign("command", resume_fields, controller_ed)})
        )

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
                "ckpt-cmd.json",
                "--stop-command",
                "stop-cmd.json",
            ],
            work,
        )
        assert code == 0 and stopped["step"] == 40 and stopped["stopped_by_command"]
        checkpoint_sha = stopped["checkpoint_sha256"]
        checkpoint_ack, stop_ack = stopped["acks"]

        ok(client, run_id, "checkpoint.verified", ack=acks.to_api(checkpoint_ack))
        # Controller submits accept_release(controller_command, stop_ack) on chain.
        ok(client, run_id, "workload.interrupted", ack=acks.to_api(stop_ack))
        interrupted_ev = next(
            e for e in client.app.state.store.events_after(run_id, 0) if e["type"] == "workload.interrupted"
        )
        assert interrupted_ev["payload"]["verified_on_chain"] is True
        chain_sigs["release"] = interrupted_ev["payload"]["tx_signature"]
        assert deal.state().state is State.ACTIVE and deal.state().interrupted

        ok(client, run_id, "lease.revoked", ack=ack(f, "lease.revoked", key=world.provider_key))
        ok(client, run_id, "isolation.confirmed", ack=ack(f, "isolation.confirmed", key=world.provider_key))
        assert ok(client, run_id, "swap.committed")["state"] == "SWAP_COMMITTED"

        # Fence stale seller worker and start buyer worker A at buyer_epoch.
        write_lease_file(lease, slot, buyer_epoch, wire.public_key_hex(buyer_a), LEASE_TTL)
        code, fenced = run_cli(["train", *seller_lease, "--dir", "seller", "--target", "100"], work)
        assert code == 3 and fenced["outcome"] == "fenced" and fenced["checkpoint"][1] == checkpoint_sha
        assert ok(client, run_id, "workload.started")["state"] == "BUYER_RUNNING"

        # 3. Buyer worker A computes first 400 rows (row 137 corrupted -> 399 verified).
        exposure, shocks = risk.generate_inputs()
        inputs_sha = risk.write_inputs(work / "risk-inputs.lbin", exposure, shocks)
        verifier = Verifier(work / "verifier.sqlite3", world.verifier, f, RiskInputs(exposure, shocks))
        verifier.set_lease(slot, buyer_epoch, settled_sequence=0)

        first_rows = ",".join(str(i) for i in range(400))
        risk_common = [
            "risk",
            "--lease-file",
            str(lease),
            "--slot",
            slot,
            "--inputs",
            "risk-inputs.lbin",
            "--inputs-sha256",
            inputs_sha,
            "--agreement-id",
            f["agreement_id"],
        ]
        code, part_a = run_cli(
            [
                *risk_common,
                "--key",
                str(buyer_a_key),
                "--epoch",
                str(buyer_epoch),
                "--rows",
                first_rows,
                "--out",
                "part_a.jsonl",
                "--corrupt-row",
                str(CORRUPT_ROW),
            ],
            work,
        )
        assert code == 0 and part_a["fault_injected_rows"] == [CORRUPT_ROW]
        decisions_a = verifier.submit_batch(
            risk.read_results(work / "part_a.jsonl"), slot_id=slot, lease_epoch=buyer_epoch
        )
        assert [(d.row, d.reason) for d in decisions_a if not d.accepted] == [(CORRUPT_ROW, "wrong_output")]
        signed_a = verifier.receipts()
        assert len(signed_a) == 399

        # Post 398 of the 399 receipts to controller; leave receipt #399 unposted (in-flight race).
        for receipt in signed_a[:398]:
            assert ok(client, run_id, "receipt.accepted", receipt=receipt_to_api(receipt))["type"] == "receipt.accepted"
            verifier.mark_posted(receipt)
        in_flight_receipt = signed_a[398]

        # 4. Failover: worker A fails -> controller flushes 398 receipts on chain and enters RECOVERING.
        rec_res = ok(client, run_id, "run.recovering", detail={"reason": "buyer_worker_a_failed"})
        assert rec_res["state"] == "RECOVERING"
        mid_state = deal.state()
        assert (
            mid_state.accepted_units == 398 and mid_state.last_sequence == 398 and mid_state.meter_epoch == buyer_epoch
        )

        # Advance lease to worker B at failover_epoch (ASR14-05: advance buyer_epoch BEFORE reading settled_sequence).
        write_lease_file(lease, slot, failover_epoch, wire.public_key_hex(buyer_b), LEASE_TTL)
        start_b = ok(client, run_id, "workload.started", detail={"worker": "buyer-b"})
        assert start_b["state"] == "BUYER_RUNNING"
        started_events = [e for e in client.app.state.store.events_after(run_id, 0) if e["type"] == "workload.started"]
        assert started_events[-1]["payload"]["lease_epoch"] == failover_epoch
        assert started_events[-1]["payload"]["settled_sequence"] == 398

        # ASR14-05 proof: the in-flight old-epoch receipt #399 is now rejected for stale lease epoch!
        stale = ok(client, run_id, "receipt.accepted", receipt=receipt_to_api(in_flight_receipt))
        assert stale["type"] == "receipt.rejected" and "lease epoch" in stale["reason"]

        # Verifier voids unposted receipt #399 and moves to failover_epoch.
        verifier.set_lease(slot, failover_epoch, settled_sequence=398)
        assert verifier.cumulative() == 398

        # Worker B computes all remaining unaccepted rows (602 rows: row 137 + voided row + rows 400..999).
        remaining = sorted(set(range(1000)) - verifier.accepted_rows())
        assert len(remaining) == 602 and CORRUPT_ROW in remaining
        code, part_b = run_cli(
            [
                *risk_common,
                "--key",
                str(buyer_b_key),
                "--epoch",
                str(failover_epoch),
                "--rows",
                ",".join(map(str, remaining)),
                "--out",
                "part_b.jsonl",
            ],
            work,
        )
        assert code == 0 and part_b["rows_written"] == 602
        decisions_b = verifier.submit_batch(
            risk.read_results(work / "part_b.jsonl"), slot_id=slot, lease_epoch=failover_epoch
        )
        assert all(d.accepted for d in decisions_b)
        signed_all = verifier.receipts()
        assert len(signed_all) == 1000
        for receipt in signed_all[398:]:
            assert ok(client, run_id, "receipt.accepted", receipt=receipt_to_api(receipt))["type"] == "receipt.accepted"
            verifier.mark_posted(receipt)

        # Controller flushes receipts 399..1000 on chain on delivery.accepted.
        assert ok(client, run_id, "delivery.accepted")["state"] == "DELIVERY_ACCEPTED"
        metered_state = deal.state()
        assert (
            metered_state.accepted_units == 1000
            and metered_state.last_sequence == 1000
            and metered_state.meter_epoch == failover_epoch
        )

        # 5. Seller resumes 40 -> 100 on future slot; controller submits confirm_resume on chain.
        write_lease_file(future_lease, future_slot, resume_epoch, wire.public_key_hex(world.seller_worker), LEASE_TTL)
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
                "--target",
                "100",
                "--terms",
                "terms.json",
                "--resume-command",
                "resume-cmd.json",
            ],
            work,
        )
        assert code == 0 and resumed["step"] == 100 and resumed["restored_from"]["step"] == 40
        assert resumed["checkpoint_sha256"] == ref["checkpoint_sha256"]
        assert ok(client, run_id, "workload.resumed", ack=acks.to_api(resumed["acks"][0]))["state"] == "SELLER_RESUMED"
        resumed_ev = next(e for e in client.app.state.store.events_after(run_id, 0) if e["type"] == "workload.resumed")
        assert resumed_ev["payload"]["verified_on_chain"] is True
        chain_sigs["resume"] = resumed_ev["payload"]["tx_signature"]
        assert deal.state().resumed

        # 6. Controller settles, pays all 4 recipients, closes jobs, and confirms balances on chain.
        assert ok(client, run_id, "settlement.confirmed")["state"] == "SETTLED"
        assert ok(client, run_id, "run.closed")["state"] == "CLOSED"

        settled_ev = next(
            e for e in client.app.state.store.events_after(run_id, 0) if e["type"] == "settlement.confirmed"
        )
        assert settled_ev["payload"]["verified_on_chain"] is True
        assert settled_ev["provenance"] == "MEASURED"
        chain_sigs["settle"] = settled_ev["payload"]["tx_signature"]
        chain_sigs["payout"] = settled_ev["payload"]["payout_signature"]

        snap = client.get(f"/runs/{run_id}", headers=AUTH).json()
        assert snap["state"] == "CLOSED"
        assert snap["ledger"]["settlement_mode"] == "local_validator"
        assert snap["ledger"]["chain_status"] == "confirmed"
        assert snap["ledger"]["provenance"] == "MEASURED"

    adapter.close()

    # Final on-chain verification directly from the validator.
    after = world.balances(deal)
    final_state = deal.state()
    assert final_state.state is State.CLOSED and final_state.remaining_locked == 0
    assert final_state.owed == final_state.paid == FULL_SPLIT[:4]
    assert after["vault"] == 0
    assert {k: after[k] - before[k] for k in PARTIES} == {
        "buyer": -30 * TOKEN,
        "provider": 12 * TOKEN,
        "seller": 15 * TOKEN,
        "fee": 3 * TOKEN,
    }
    for step, sig in chain_sigs.items():
        status = world.rpc.signature_status(sig)
        assert status and status.get("err") is None, f"{step}: {status}"


def test_chain_failure_does_not_advance_saga(world, tmp_path):
    """If on-chain funding fails (wrong controller key), the saga stays in FUTURE_LOCKED."""
    deal = Deal.build(
        world,
        provider_id=PROVIDER_ID,
        buyer_workload_sha256=RISK_MANIFEST,
        seller_workload_sha256=training.TrainConfig().manifest_sha256(),
    )
    f = deal.terms
    wrong_controller = Ed25519PrivateKey.generate()
    adapter = EscrowChainAdapter(
        ChainConfig(
            rpc_url=world.rpc.url,
            journal_path=tmp_path / "bad-journal.sqlite3",
            payer=world.payer,
            controller=wrong_controller,
            buyer=world.buyer,
            provider=world.provider,
            mint=world.mint,
            tokens=world.tokens,
            settlement_mode="local_validator",
        ),
        rpc=world.rpc,
    )
    app = create_app(tmp_path / "fail.sqlite3", API_TOKEN, chain_adapter=adapter)
    with TestClient(app) as client:
        seller_key_fail = _write_key(tmp_path / "seller-fail.key", world.seller_worker)
        _register_all(
            client,
            f,
            as_wire_key(world.buyer),
            world.seller_key,
            world.provider_key,
            seller_key_fail,
        )
        run_id = new_run(client).json()["run_id"]
        ok(client, run_id, "offer.quoted", terms=terms_body(f))
        ok(
            client,
            run_id,
            "consent.accepted",
            consents=_signed_consents(f, as_wire_key(world.buyer), world.seller_key, world.provider_key),
        )
        ok(client, run_id, "slot.future_locked")

        # ASR37-03: simulated funding must be refused when a chain adapter is configured.
        sim_resp = send(
            client,
            run_id,
            "escrow.funded",
            detail={"settlement_mode": "simulated", "amount_base_units": f["escrow_base_units"]},
        )
        assert sim_resp.status_code == 409
        assert client.get(f"/runs/{run_id}", headers=AUTH).json()["state"] == "FUTURE_LOCKED"

        resp = send(
            client,
            run_id,
            "escrow.funded",
            detail={
                "settlement_mode": "local_validator",
                "amount_base_units": f["escrow_base_units"],
                "seller_worker_id": wire.base58_encode(raw_public(world.seller_worker)),
            },
        )
        assert resp.status_code == 502
        assert client.get(f"/runs/{run_id}", headers=AUTH).json()["state"] == "FUTURE_LOCKED"
    adapter.close()


def test_create_app_selects_chain_adapter_from_env(world, tmp_path, monkeypatch):
    """create_app reads env vars and /health probes RPC, programme executability, and payer SOL (ASR37-02)."""
    from lifeboat_chain import instructions as ix

    monkeypatch.setenv("LIFEBOAT_CHAIN_MODE", "offline")
    app_offline = create_app(tmp_path / "off.sqlite3", API_TOKEN)
    assert app_offline.state.chain_adapter is None
    with TestClient(app_offline) as c:
        health = c.get("/health").json()
        assert health["status"] == "ok" and health["settlement_mode"] == "simulated"

    # Unfunded payer + dead RPC port -> degraded (never reports local_validator without live probe).
    unfunded_payer = Keypair()
    unfunded_path = tmp_path / "unfunded.json"
    unfunded_path.write_text(json.dumps(list(bytes(unfunded_payer))))
    monkeypatch.setenv("LIFEBOAT_CHAIN_MODE", "local-validator")
    monkeypatch.setenv("LIFEBOAT_RPC_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("LIFEBOAT_PROGRAM_ID", str(ix.PROGRAM_ID))
    monkeypatch.setenv("LIFEBOAT_PAYER_KEYPAIR", str(unfunded_path))
    app_dead = create_app(tmp_path / "dead.sqlite3", API_TOKEN)
    assert app_dead.state.chain_adapter is not None
    with TestClient(app_dead) as c:
        health = c.get("/health").json()
        assert health["status"] == "degraded" and health["settlement_mode"] == "degraded"

    # Live RPC + valid programme but unfunded payer -> degraded.
    monkeypatch.setenv("LIFEBOAT_RPC_URL", world.rpc.url)
    app_unfunded = create_app(tmp_path / "unfunded.sqlite3", API_TOKEN)
    with TestClient(app_unfunded) as c:
        health = c.get("/health").json()
        assert health["status"] == "degraded" and health["settlement_mode"] == "degraded"

    # Live RPC + funded payer + non-existent programme ID -> degraded.
    funded_path = tmp_path / "funded.json"
    funded_path.write_text(json.dumps(list(bytes(world.payer))))
    monkeypatch.setenv("LIFEBOAT_PAYER_KEYPAIR", str(funded_path))
    monkeypatch.setenv("LIFEBOAT_PROGRAM_ID", str(Keypair().pubkey()))
    app_missing_prog = create_app(tmp_path / "missing-prog.sqlite3", API_TOKEN)
    with TestClient(app_missing_prog) as c:
        health = c.get("/health").json()
        assert health["status"] == "degraded" and health["settlement_mode"] == "degraded"

    # Live RPC + deployed executable programme + funded payer -> ok / local_validator.
    monkeypatch.setenv("LIFEBOAT_PROGRAM_ID", str(ix.PROGRAM_ID))
    app_local = create_app(tmp_path / "local.sqlite3", API_TOKEN)
    assert app_local.state.chain_adapter is not None
    assert app_local.state.chain_adapter.config.rpc_url == world.rpc.url
    assert app_local.state.chain_adapter.config.payer.pubkey() == world.payer.pubkey()
    with TestClient(app_local) as c:
        health = c.get("/health").json()
        assert health["status"] == "ok" and health["settlement_mode"] == "local_validator"

    # Devnet config wiring + mainnet URL rejection.
    monkeypatch.setenv("LIFEBOAT_CHAIN_MODE", "devnet")
    monkeypatch.setenv("LIFEBOAT_RPC_URL", "https://api.mainnet-beta.solana.com")
    monkeypatch.setenv("LIFEBOAT_PROGRAM_ID", "DLJakY5aPt25HH2PZorWzYVLACr7cx1VFYFfSQaQte5H")
    monkeypatch.setenv("LIFEBOAT_NETWORK_ID", "1")
    with pytest.raises(RuntimeError, match="mainnet"):
        create_app(tmp_path / "mainnet.sqlite3", API_TOKEN)

    monkeypatch.setenv("LIFEBOAT_RPC_URL", "http://127.0.0.1:1")
    app_devnet = create_app(tmp_path / "devnet.sqlite3", API_TOKEN)
    assert app_devnet.state.chain_adapter is not None
    assert app_devnet.state.chain_adapter.network_id == 1
    assert app_devnet.state.chain_adapter.config.program_id == "DLJakY5aPt25HH2PZorWzYVLACr7cx1VFYFfSQaQte5H"
    with TestClient(app_devnet) as c:
        health = c.get("/health").json()
        assert health["status"] == "degraded" and health["settlement_mode"] == "degraded"

    monkeypatch.setenv("LIFEBOAT_CHAIN_MODE", "bogus")
    with pytest.raises(RuntimeError, match="LIFEBOAT_CHAIN_MODE"):
        create_app(tmp_path / "bad.sqlite3", API_TOKEN)
    os.environ.pop("LIFEBOAT_CHAIN_MODE", None)


def test_demo_runs_reaches_closed_on_local_validator_from_env(world, tmp_path, monkeypatch):
    """ASR37-01: one-click POST /demo/runs with env-built adapter reaches CLOSED on real local validator."""
    from lifeboat_chain import instructions as ix

    payer_path = tmp_path / "demo-payer.json"
    payer_path.write_text(json.dumps(list(bytes(world.payer))))
    monkeypatch.setenv("LIFEBOAT_CHAIN_MODE", "local-validator")
    monkeypatch.setenv("LIFEBOAT_RPC_URL", world.rpc.url)
    monkeypatch.setenv("LIFEBOAT_PROGRAM_ID", str(ix.PROGRAM_ID))
    monkeypatch.setenv("LIFEBOAT_NETWORK_ID", "0")
    monkeypatch.setenv("LIFEBOAT_PAYER_KEYPAIR", str(payer_path))
    monkeypatch.setenv("LIFEBOAT_DEMO_OPERATOR", "1")
    monkeypatch.setenv("LIFEBOAT_DEMO_UNITS", "40")

    app = create_app(tmp_path / "demo-chain.sqlite3", API_TOKEN)
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        health = client.get("/health").json()
        assert health["status"] == "ok" and health["settlement_mode"] == "local_validator"

        res = client.post("/demo/runs")
        assert res.status_code == 201, res.text
        body = res.json()
        app.state.demo_runner.wait(timeout=180.0)
        assert app.state.demo_runner.last_error is None, app.state.demo_runner.last_error

        headers = {"Authorization": f"Bearer {body['token']}"}
        snap = client.get(f"/runs/{body['run_id']}", headers=headers).json()
        assert snap["state"] == "CLOSED"
        assert snap["interrupted"] is True
        assert snap["resumed"] is True
        assert snap["ledger"]["settlement_mode"] == "local_validator"
        assert snap["ledger"]["chain_status"] == "confirmed"
        assert snap["ledger"]["tx_signature"]
        # 40 accepted units inside agreed terms: provider=480_000, seller=15_000_000, fee=120_000, refund=34_400_000.
        assert snap["ledger"]["provider_payable_base_units"] == "480000"
        assert snap["ledger"]["seller_payable_base_units"] == "15000000"
        assert snap["ledger"]["fee_payable_base_units"] == "120000"
        assert snap["ledger"]["refund_base_units"] == "34400000"

        # Confirm on-chain token balances directly from the validator.
        adapter = app.state.chain_adapter
        assert world.rpc.token_balance(adapter.tokens["provider"]) == 480_000
        assert world.rpc.token_balance(adapter.tokens["seller"]) == 15_000_000
        assert world.rpc.token_balance(adapter.tokens["fee"]) == 120_000
        assert world.rpc.token_balance(adapter.tokens["buyer"]) == 34_400_000
        assert world.rpc.signature_status(snap["ledger"]["tx_signature"])["err"] is None
