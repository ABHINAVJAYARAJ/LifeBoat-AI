"""Server-side autonomous demo lifecycle runner for `POST /demo/runs`.

Drives one real compute + verification + failover + settlement lifecycle directly
against the control plane's `Store`, `orchestrator`, and configured `EscrowChainAdapter`
(without ever exposing admin credentials to the browser).
"""

from __future__ import annotations

import base64
import json
import logging
import os
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from lifeboat_schema import models, wire

from . import orchestrator
from .store import Store

logger = logging.getLogger(__name__)

DEMO_SCENARIO_ID = "flex-swap-v1"
DEMO_POOL_ID = "22222222-2222-4222-8222-222222222222"
DEMO_CORRUPT_ROW = 137
DEMO_LEASE_TTL_SECS = 600
NIL_SHA256 = "00" * 32


def _iso(ts: int) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def _b58_hex(hex_str: str) -> str:
    return wire.base58_encode(bytes.fromhex(hex_str))


def _b58_pub(key: Ed25519PrivateKey) -> str:
    return _b58_hex(wire.public_key_hex(key))


def _b64_sig(sig_hex: str) -> str:
    return base64.b64encode(bytes.fromhex(sig_hex)).decode("ascii")


def _write_key(path: Path, key: Ed25519PrivateKey) -> Path:
    path.touch(mode=0o600)
    path.write_bytes(key.private_bytes_raw())
    return path


def _run_worker(args: list[str], cwd: Path) -> tuple[int, dict[str, Any]]:
    proc = subprocess.run(
        [sys.executable, "-m", "lifeboat_worker", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if not proc.stdout.strip():
        raise RuntimeError(f"lifeboat_worker {args[0]} failed (exit {proc.returncode}): {proc.stderr.strip()}")
    return proc.returncode, json.loads(proc.stdout)


def _terms_body(f: dict[str, str]) -> dict[str, Any]:
    body: dict[str, Any] = dict(f)
    for name in ("program_id", "mint", "verifier_id", "controller_id"):
        body[name] = _b58_hex(f[name])
    for name in ("funding_deadline", "handover_deadline", "resume_deadline", "expires_at"):
        body[name] = _iso(int(f[name]))
    for name in (
        "version",
        "network_id",
        "current_slot_epoch",
        "future_slot_epoch",
        "max_units",
        "dispute_window_secs",
        "min_response_secs",
    ):
        body[name] = int(f[name])
    return body


def _signed_consent(f: dict[str, str], role: str, key: Ed25519PrivateKey, party_id: str) -> dict[str, Any]:
    fields = {
        "version": "1",
        "network_id": f["network_id"],
        "role": {"buyer": "1", "seller": "2", "provider": "3"}[role],
        "party_id": party_id,
        "agreement_id": f["agreement_id"],
        "terms_hash": wire.digest("terms", f),
        "expires_at": f["expires_at"],
        "signer_id": wire.public_key_hex(key),
    }
    return {
        "role": role,
        "party_id": party_id,
        "agreement_id": f["agreement_id"],
        "terms_hash": fields["terms_hash"],
        "expires_at": _iso(int(fields["expires_at"])),
        "signer_id": _b58_pub(key),
        "signature": _b64_sig(wire.sign("consent", fields, key)),
    }


def _provider_ack(f: dict[str, str], kind: str, key: Ed25519PrivateKey, *, subject_sha256: str = NIL_SHA256) -> dict:
    kind_num = {"revoke": "3", "isolation": "4"}[kind]
    now = int(time.time())
    fields = {
        "version": "1",
        "network_id": f["network_id"],
        "kind": kind_num,
        "role": "2",
        "agreement_id": f["agreement_id"],
        "terms_hash": wire.digest("terms", f),
        "slot_id": f["current_slot_id"],
        "lease_epoch": f["current_slot_epoch"],
        "command_id": str(uuid4()),
        "subject_sha256": subject_sha256,
        "occurred_at": str(now),
        "signer_id": wire.public_key_hex(key),
    }
    return {
        "kind": kind,
        "role": "provider",
        "agreement_id": f["agreement_id"],
        "terms_hash": fields["terms_hash"],
        "slot_id": fields["slot_id"],
        "lease_epoch": int(fields["lease_epoch"]),
        "command_id": fields["command_id"],
        "subject_sha256": subject_sha256,
        "occurred_at": _iso(now),
        "signer_id": _b58_pub(key),
        "signature": _b64_sig(wire.sign("ack", fields, key)),
    }


def run_autonomous_lifecycle(store: Store, run_id: str, chain_adapter: Any | None) -> None:
    """Execute one real end-to-end LifeBoat lifecycle against `store` and `chain_adapter`."""
    from lifeboat_worker import acks, risk, training
    from lifeboat_worker.fence import write_lease_file
    from lifeboat_worker.g1 import RISK_MANIFEST

    from lifeboat_control.verification.receipts import to_api as receipt_to_api
    from lifeboat_control.verification.risk import RiskInputs
    from lifeboat_control.verification.verifier import Verifier

    verifier_key = Ed25519PrivateKey.generate()
    seller_worker = Ed25519PrivateKey.generate()
    buyer_a = Ed25519PrivateKey.generate()
    buyer_b = Ed25519PrivateKey.generate()

    if chain_adapter is not None:
        from .chain import _ed25519_from_keypair

        buyer = _ed25519_from_keypair(chain_adapter.config.buyer)
        provider = _ed25519_from_keypair(chain_adapter.config.provider)
        seller = _ed25519_from_keypair(chain_adapter.config.seller or chain_adapter.config.payer)
        controller_key = chain_adapter.config.controller
        network_id = str(chain_adapter.network_id)
        from lifeboat_chain import instructions as ix

        program_id_b58 = chain_adapter.config.program_id or str(ix.PROGRAM_ID)
        program_id_hex = wire.base58_decode(program_id_b58).hex()
        chain_adapter.ensure_mint_and_tokens(escrow_base_units=50_000_000)
        mint_hex = bytes(chain_adapter.mint).hex()
    else:
        buyer = Ed25519PrivateKey.generate()
        seller = Ed25519PrivateKey.generate()
        provider = Ed25519PrivateKey.generate()
        controller_key = Ed25519PrivateKey.generate()
        network_id = "0"
        program_id_hex = "11" * 32
        mint_hex = "22" * 32

    provider_id = str(uuid4())
    buyer_id = str(uuid4())
    seller_id = str(uuid4())
    agreement_id = str(uuid4())
    slot = str(uuid4())
    future_slot = str(uuid4())
    epoch = 7
    buyer_epoch = epoch + 1
    failover_epoch = buyer_epoch + 1
    future_epoch = 3
    resume_epoch = future_epoch + 1

    default_units = 100 if (chain_adapter is not None and chain_adapter.settlement_mode == "devnet") else 1000
    raw_units = os.environ.get("LIFEBOAT_DEMO_UNITS", str(default_units)).strip()
    target_units = int(raw_units)
    if not (4 <= target_units <= 1000):
        raise ValueError(f"LIFEBOAT_DEMO_UNITS must be between 4 and 1000 (got {target_units})")

    now = int(time.time())
    terms = {
        "version": "1",
        "network_id": network_id,
        "program_id": program_id_hex,
        "agreement_id": agreement_id,
        "mint": mint_hex,
        "buyer_id": buyer_id,
        "seller_id": seller_id,
        "provider_id": provider_id,
        "verifier_id": wire.public_key_hex(verifier_key),
        "controller_id": wire.public_key_hex(controller_key),
        "current_slot_id": slot,
        "current_slot_epoch": str(epoch),
        "future_slot_id": future_slot,
        "future_slot_epoch": str(future_epoch),
        "escrow_base_units": "50000000",
        "rate_base_units": "12000",
        "max_units": str(target_units),
        "seller_comp_base_units": "15000000",
        "fee_rate_base_units": "3000",
        "fee_cap_base_units": "3000000",
        "bond_base_units": "0",
        "buyer_claim_cap_base_units": "0",
        "seller_claim_cap_base_units": "0",
        "late_rate_base_units": "0",
        "funding_deadline": str(now + 600),
        "handover_deadline": str(now + 900),
        "resume_deadline": str(now + 1200),
        "expires_at": str(now + 1800),
        "dispute_window_secs": "60",
        "min_response_secs": "30",
        "buyer_workload_sha256": RISK_MANIFEST,
        "seller_workload_sha256": training.TrainConfig().manifest_sha256(),
    }

    # Register parties, provider, and seller worker enrolment in store.
    store.add_party("buyer", buyer_id, wire.public_key_hex(buyer))
    store.add_party("seller", seller_id, wire.public_key_hex(seller))
    store.add_party("provider", provider_id, wire.public_key_hex(provider))
    store.add_provider(provider_id, wire.public_key_hex(provider))

    enrol_fields = {
        "version": "1",
        "provider_id": provider_id,
        "pool_id": DEMO_POOL_ID,
        "worker_id": wire.public_key_hex(seller_worker),
        "resource_class": "1",
        "capacity": "1",
        "not_before": str(now - 60),
        "expires_at": str(now + 3600),
        "signer_id": wire.public_key_hex(provider),
    }
    enrolment = {
        "provider_id": provider_id,
        "pool_id": DEMO_POOL_ID,
        "worker_id": _b58_pub(seller_worker),
        "resource_class": "cpu",
        "capacity": 1,
        "not_before": _iso(now - 60),
        "expires_at": _iso(now + 3600),
        "signer_id": _b58_pub(provider),
        "signature": _b64_sig(wire.sign("enrolment", enrol_fields, provider)),
    }
    challenge = uuid4().hex + uuid4().hex
    store.add_challenge(wire.public_key_hex(seller_worker), challenge, now + 60, now)
    store.register_worker(
        challenge,
        now,
        {
            "worker_id": wire.public_key_hex(seller_worker),
            "provider_id": provider_id,
            "pool_id": DEMO_POOL_ID,
            "resource_class": "cpu",
            "capacity": 1,
            "enrolment": json.dumps(enrolment),
        },
    )

    def submit(event_type: str, **kwargs: Any) -> tuple[int, str]:
        body = models.Evidence.model_validate({"type": event_type, **kwargs})
        return orchestrator.submit_evidence(store, run_id, body, int(time.time()), chain_adapter)

    with tempfile.TemporaryDirectory(prefix="lifeboat-demo-") as tmp:
        work = Path(tmp)
        seller_key_path = _write_key(work / "seller-worker.key", seller_worker)
        buyer_a_key_path = _write_key(work / "buyer-a.key", buyer_a)
        buyer_b_key_path = _write_key(work / "buyer-b.key", buyer_b)
        lease = work / "current.lease"
        future_lease = work / "future.lease"
        write_lease_file(lease, slot, epoch, wire.public_key_hex(seller_worker), DEMO_LEASE_TTL_SECS)
        (work / "terms.json").write_text(json.dumps(terms))

        # 1. Quote, consents, future lock, and escrow funding (on-chain when adapter is active).
        submit("offer.quoted", terms=_terms_body(terms))
        submit(
            "consent.accepted",
            consents=[
                _signed_consent(terms, "buyer", buyer, buyer_id),
                _signed_consent(terms, "seller", seller, seller_id),
                _signed_consent(terms, "provider", provider, provider_id),
            ],
        )
        submit("slot.future_locked")
        if chain_adapter is not None:
            submit(
                "escrow.funded",
                detail={
                    "settlement_mode": chain_adapter.settlement_mode,
                    "amount_base_units": terms["escrow_base_units"],
                },
            )
        else:
            submit(
                "escrow.funded",
                detail={"settlement_mode": "simulated", "amount_base_units": terms["escrow_base_units"]},
            )

        # 2. Controller-signed stop & resume commands -> seller checkpoints at step 40 -> accept_release.
        stop_command_id = str(uuid4())
        resume_command_id = str(uuid4())
        if chain_adapter is not None:
            ag_row = store.read("SELECT funded_at FROM agreements WHERE run_id=?", (run_id,))[0]
            stop_cmd = chain_adapter.issue_command(
                terms, kind=2, command_id=stop_command_id, respond_secs=120, funded_at=ag_row["funded_at"]
            )
            store.save_command(run_id, stop_command_id, 2, stop_cmd["fields"], stop_cmd["signature"])
        else:
            cmd_now = int(time.time())
            stop_fields = {
                "version": "1",
                "network_id": terms["network_id"],
                "kind": "2",
                "agreement_id": terms["agreement_id"],
                "terms_hash": wire.digest("terms", terms),
                "slot_id": terms["current_slot_id"],
                "lease_epoch": terms["current_slot_epoch"],
                "command_id": stop_command_id,
                "issued_at": str(cmd_now),
                "respond_by": str(cmd_now + 120),
                "signer_id": wire.public_key_hex(controller_key),
            }
            stop_cmd = {"fields": stop_fields, "signature": wire.sign("command", stop_fields, controller_key)}
        (work / "stop-cmd.json").write_text(json.dumps(stop_cmd))

        resume_now = int(time.time())
        resume_fields = {
            "version": "1",
            "network_id": terms["network_id"],
            "kind": "5",
            "agreement_id": terms["agreement_id"],
            "terms_hash": wire.digest("terms", terms),
            "slot_id": terms["future_slot_id"],
            "lease_epoch": str(resume_epoch),
            "command_id": resume_command_id,
            "issued_at": str(resume_now),
            "respond_by": terms["resume_deadline"],
            "signer_id": wire.public_key_hex(controller_key),
        }
        (work / "resume-cmd.json").write_text(
            json.dumps({"fields": resume_fields, "signature": wire.sign("command", resume_fields, controller_key)})
        )

        ckpt_command_id = str(uuid4())
        ckpt_now = int(time.time())
        ckpt_fields = {
            "version": "1",
            "network_id": terms["network_id"],
            "kind": "1",
            "agreement_id": terms["agreement_id"],
            "terms_hash": wire.digest("terms", terms),
            "slot_id": terms["current_slot_id"],
            "lease_epoch": terms["current_slot_epoch"],
            "command_id": ckpt_command_id,
            "issued_at": str(ckpt_now),
            "respond_by": str(ckpt_now + 120),
            "signer_id": wire.public_key_hex(controller_key),
        }
        (work / "ckpt-cmd.json").write_text(
            json.dumps({"fields": ckpt_fields, "signature": wire.sign("command", ckpt_fields, controller_key)})
        )

        seller_lease = [
            "--key",
            str(seller_key_path),
            "--lease-file",
            str(lease),
            "--slot",
            slot,
            "--epoch",
            str(epoch),
        ]
        code, stopped = _run_worker(
            [
                "train",
                *seller_lease,
                "--dir",
                "seller",
                "--target",
                "100",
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
        if code != 0 or stopped["step"] != 40:
            raise RuntimeError(f"seller checkpoint failed: exit={code} result={stopped}")
        checkpoint_ack, stop_ack = stopped["acks"]
        submit("checkpoint.verified", ack=acks.to_api(checkpoint_ack))
        submit("workload.interrupted", ack=acks.to_api(stop_ack))

        # Fence seller, switch lease to buyer A, start buyer workload.
        write_lease_file(lease, slot, buyer_epoch, wire.public_key_hex(buyer_a), DEMO_LEASE_TTL_SECS)
        submit("lease.revoked", ack=_provider_ack(terms, "revoke", provider))
        submit("isolation.confirmed", ack=_provider_ack(terms, "isolation", provider))
        submit("swap.committed")
        submit("workload.started", detail={"worker": "buyer-a"})

        # 3. Buyer worker A computes rows 0..split_a-1 (1 corrupt row rejected), then fails over.
        split_a = 400 if target_units == 1000 else max(3, target_units // 2)
        corrupt_row = DEMO_CORRUPT_ROW if DEMO_CORRUPT_ROW < split_a else split_a // 2
        post_a = split_a - 2

        exposure, shocks = risk.generate_inputs()
        inputs_sha = risk.write_inputs(work / "risk-inputs.lbin", exposure, shocks)
        verifier = Verifier(
            work / "verifier.sqlite3",
            verifier_key,
            terms,
            RiskInputs(exposure, shocks),
        )
        verifier.set_lease(slot, buyer_epoch, settled_sequence=0)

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
            agreement_id,
        ]
        code, _ = _run_worker(
            [
                *risk_common,
                "--key",
                str(buyer_a_key_path),
                "--epoch",
                str(buyer_epoch),
                "--rows",
                ",".join(str(i) for i in range(split_a)),
                "--out",
                "part_a.jsonl",
                "--corrupt-row",
                str(corrupt_row),
            ],
            work,
        )
        if code != 0:
            raise RuntimeError(f"buyer worker A failed with exit {code}")
        verifier.submit_batch(risk.read_results(work / "part_a.jsonl"), slot_id=slot, lease_epoch=buyer_epoch)
        signed_a = verifier.receipts()
        for receipt in signed_a[:post_a]:
            submit("receipt.accepted", receipt=receipt_to_api(receipt))
            verifier.mark_posted(receipt)

        # 4. Failover (ASR14-05: advance lease before reading settled_sequence).
        submit("run.recovering", detail={"reason": "buyer_worker_a_failed"})
        write_lease_file(lease, slot, failover_epoch, wire.public_key_hex(buyer_b), DEMO_LEASE_TTL_SECS)
        submit("workload.started", detail={"worker": "buyer-b"})
        verifier.set_lease(slot, failover_epoch, settled_sequence=post_a)

        remaining = sorted(set(range(target_units)) - verifier.accepted_rows())
        code, _ = _run_worker(
            [
                *risk_common,
                "--key",
                str(buyer_b_key_path),
                "--epoch",
                str(failover_epoch),
                "--rows",
                ",".join(map(str, remaining)),
                "--out",
                "part_b.jsonl",
            ],
            work,
        )
        if code != 0:
            raise RuntimeError(f"buyer worker B failed with exit {code}")
        verifier.submit_batch(risk.read_results(work / "part_b.jsonl"), slot_id=slot, lease_epoch=failover_epoch)
        for receipt in verifier.receipts()[post_a:]:
            submit("receipt.accepted", receipt=receipt_to_api(receipt))
            verifier.mark_posted(receipt)
        submit("delivery.accepted")

        # 5. Seller resumes 40 -> 100 on future slot -> confirm_resume -> settle & payout -> CLOSED.
        write_lease_file(
            future_lease, future_slot, resume_epoch, wire.public_key_hex(seller_worker), DEMO_LEASE_TTL_SECS
        )
        code, resumed = _run_worker(
            [
                "train",
                "--key",
                str(seller_key_path),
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
        if code != 0 or resumed["step"] != 100:
            raise RuntimeError(f"seller resume failed: exit={code} result={resumed}")
        submit("workload.resumed", ack=acks.to_api(resumed["acks"][0]))
        submit("settlement.confirmed")
        submit("run.closed")


class DemoRunner:
    """Guards single-active-run execution for `POST /demo/runs`."""

    def __init__(self, store: Store, chain_adapter: Any | None, runner_fn=None):
        self._store = store
        self._chain_adapter = chain_adapter
        self._runner_fn = runner_fn or run_autonomous_lifecycle
        self._lock = threading.Lock()
        self._active_run_id: str | None = None
        self._thread: threading.Thread | None = None
        self.last_error: str | None = None

    @property
    def active_run_id(self) -> str | None:
        with self._lock:
            return self._active_run_id

    def start(self) -> str:
        """Create a run and launch the background lifecycle thread, or raise ActiveRunError if one is active."""
        with self._lock:
            if self._active_run_id is not None:
                raise ActiveRunError(f"demo run {self._active_run_id} is already active")
            mode = self._chain_adapter.settlement_mode if self._chain_adapter else "simulated"
            run_id, _ = self._store.create_run(
                DEMO_SCENARIO_ID,
                f"demo-{uuid4().hex}",
                {"operator": "demo", "settlement_mode": mode},
            )
            self._active_run_id = run_id
            self.last_error = None

            def _worker():
                try:
                    self._runner_fn(self._store, run_id, self._chain_adapter)
                except Exception as exc:  # pragma: no cover - surfaced in logs + run events + last_error
                    logger.exception("demo run %s failed", run_id)
                    self.last_error = str(exc)
                    for failure_event in ("run.rejected", "run.aborting", "run.disputed"):
                        try:
                            self._store.append_event(
                                run_id,
                                failure_event,
                                "controller",
                                "MEASURED",
                                {"error": str(exc)},
                            )
                            break
                        except Exception:
                            continue
                finally:
                    with self._lock:
                        if self._active_run_id == run_id:
                            self._active_run_id = None

            thread = threading.Thread(target=_worker, name=f"lifeboat-demo-{run_id[:8]}", daemon=True)
            self._thread = thread
            thread.start()
            return run_id

    def wait(self, timeout: float = 120.0) -> None:
        thread = self._thread
        if thread is not None:
            thread.join(timeout=timeout)


class ActiveRunError(RuntimeError):
    """Raised when `POST /demo/runs` is called while another demo run is active."""
