"""G1 Compute evidence run (single host, CPU only, TEST-ONLY keys).

Drives real worker subprocesses through the Compute half of the happy path and
writes one execution JSON with provenance labels:

 1. reference training run 0 -> 100 (uninterrupted) in its own process;
 2. seller worker (lease epoch 7) checkpoints at step 40 on a stop command, signs
    checkpoint + stop acks, and exits;
 3. the slot lease moves to the buyer worker at epoch 8; a relaunched seller
    worker at epoch 7 is fenced before doing any work;
 4. buyer worker computes 1,000 risk rows with one labelled corrupt row; the
    verifier recomputes every row, rejects the corrupt one, signs 999 receipts;
    the corrupt row is recomputed by a fresh worker process and accepted;
    duplicate and stale-epoch resubmissions are rejected;
 5. an independent validator checks all 1,000 receipts in order;
 6. seller resumes from the step-40 checkpoint on the future slot in a new
    process, signs a resume ack and reaches step 100 with weights bitwise equal
    to the reference.

Usage: python -m lifeboat_worker.g1 [--workdir DIR] [--out evidence.json]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from lifeboat_control.verification.receipts import ReceiptValidator
from lifeboat_control.verification.risk import RiskInputs
from lifeboat_control.verification.verifier import Verifier
from lifeboat_schema import collateral, settlement, vectors, wire

from . import acks, commands, risk, telemetry, training
from .fence import write_lease_file
from .identity import load_or_create

LEASE_TTL = 120
RISK_MANIFEST = hashlib.sha256(b"lifeboat.risk.matmul.v1:rows=1000:k=64:seed=23").hexdigest()


def terms_now(now: int | None = None) -> dict:
    """Golden-vector demo terms (TEST-ONLY keys) with deadlines moved to the present."""
    now = int(time.time()) if now is None else now
    terms = dict(vectors.base_fields()["terms"][0])
    terms.update(
        {
            "funding_deadline": str(now + 60),
            "handover_deadline": str(now + 180),
            "resume_deadline": str(now + 660),
            "expires_at": str(now + 960),
            "buyer_workload_sha256": RISK_MANIFEST,
            "seller_workload_sha256": training.TrainConfig().manifest_sha256(),
        }
    )
    return terms


def write_command(work: Path, name: str, kind: str, terms: dict, slot_id: str, lease_epoch: int) -> str:
    """Controller stand-in: sign a command with the TEST-ONLY controller key bound in the demo terms."""
    now = int(time.time())
    respond_by = now + int(terms["min_response_secs"])
    step_deadline = collateral.STEP_DEADLINE.get(str(acks.KIND[kind]))
    if step_deadline:  # a provider-owned step may not be asked to answer before its deadline in the terms
        respond_by = max(respond_by, int(terms[step_deadline]))
    cmd = commands.sign(
        vectors.key("controller"),
        kind=kind,
        terms=terms,
        slot_id=slot_id,
        lease_epoch=lease_epoch,
        command_id=vectors.uid(name),
        issued_at=now,
        respond_by=respond_by,
    )
    path = work / f"{name}.json"
    path.write_text(json.dumps(cmd))
    return str(path)


def run_worker(args: list[str], cwd: Path) -> tuple[int, dict, float]:
    start = time.perf_counter()
    proc = subprocess.run(
        [sys.executable, "-m", "lifeboat_worker", *args], cwd=cwd, capture_output=True, text=True, timeout=300
    )
    elapsed = round((time.perf_counter() - start) * 1000, 3)
    if not proc.stdout.strip():
        raise RuntimeError(f"worker produced no output: {proc.stderr}")
    return proc.returncode, json.loads(proc.stdout.strip().splitlines()[-1]), elapsed


def main(argv: list[str] | None = None) -> dict:
    parser = argparse.ArgumentParser()
    parser.add_argument("--workdir")
    parser.add_argument("--out")
    args = parser.parse_args(argv)
    work = Path(args.workdir or tempfile.mkdtemp(prefix="lifeboat-g1-")).resolve()
    work.mkdir(parents=True, exist_ok=True)
    if any(work.iterdir()):
        raise SystemExit(f"{work} is not empty; the G1 run needs a fresh work directory")
    t_start = time.time()
    terms = terms_now()
    (work / "terms.json").write_text(json.dumps(terms))
    seller_key, buyer_key = work / "seller-worker.key", work / "buyer-worker.key"
    seller, buyer = load_or_create(seller_key), load_or_create(buyer_key)
    slot, future_slot = terms["current_slot_id"], terms["future_slot_id"]
    epoch0 = int(terms["current_slot_epoch"])
    lease = work / "slot.lease"
    future_lease = work / "future-slot.lease"
    evidence: dict = {
        "label": "G1 Compute evidence: single host, CPU only, TEST-ONLY keys, local lease files",
        "provenance": {
            "timings_pids_hashes": "MEASURED",
            "terms_and_rates": "CONFIGURED (golden-vector demo terms, deadlines rebased to now)",
            "gpu": "UNKNOWN (no GPU attached; nothing ran on a GPU)",
            "hosts": "single host; two-host failover not demonstrated",
        },
        "host": {"platform": platform.platform(), "python": platform.python_version()},
        "telemetry_sample": telemetry.sample(),
        "steps": {},
    }
    steps = evidence["steps"]

    # 1. reference
    rc, ref, ms = run_worker(["train", "--key", str(work / "ref.key"), "--dir", "ref", "--no-lease"], work)
    assert rc == 0 and ref["step"] == 100
    steps["reference"] = {"pid": ref["pid"], "process_ms": ms, "final_checkpoint_sha256": ref["checkpoint_sha256"]}

    # 2. seller checkpoints at 40 on a stop command
    write_lease_file(lease, slot, epoch0, seller.public_hex, LEASE_TTL)
    common = ["--key", str(seller_key), "--lease-file", str(lease), "--slot", slot, "--epoch", str(epoch0)]
    rc, stop, ms = run_worker(
        [
            "train",
            *common,
            "--dir",
            "seller",
            "--stop-at",
            "40",
            "--terms",
            "terms.json",
            "--checkpoint-command",
            write_command(work, "cmd-checkpoint", "checkpoint", terms, slot, epoch0),
            "--stop-command",
            write_command(work, "cmd-stop", "stop", terms, slot, epoch0),
        ],
        work,
    )
    assert rc == 0 and stop["step"] == 40 and stop["stopped_by_command"]
    for ack, kind, cmd in zip(stop["acks"], ("checkpoint", "stop"), ("cmd-checkpoint", "cmd-stop"), strict=True):
        acks.verify(
            ack,
            terms=terms,
            signer_hex=seller.public_hex,
            kind=kind,
            slot_id=slot,
            lease_epoch=epoch0,
            command_id=vectors.uid(cmd),
            subject_sha256=stop["checkpoint_sha256"],
        )
    ckpt40 = work / "seller" / training.checkpoint_name(40)
    steps["seller_checkpoint"] = {
        "pid": stop["pid"],
        "process_ms": ms,
        "step": 40,
        "checkpoint_sha256": stop["checkpoint_sha256"],
        "checkpoint_bytes": ckpt40.stat().st_size,
        "checkpoint_write_ms": stop["checkpoints"][-1]["write_ms"],
        "acks_verified": ["checkpoint", "stop"],
        "process_exited": True,
    }

    # 3. lease moves to the buyer worker; the old epoch is fenced
    epoch1 = epoch0 + 1
    write_lease_file(lease, slot, epoch1, buyer.public_hex, LEASE_TTL)
    rc, fenced, _ = run_worker(["train", *common, "--dir", "seller", "--target", "100"], work)
    assert rc == 3 and fenced["outcome"] == "fenced"
    steps["stale_seller_fenced"] = {
        "exit_code": rc,
        "reason": fenced["reason"],
        "checkpoint_unchanged": fenced["checkpoint"][1] == stop["checkpoint_sha256"],
    }

    # 4. buyer computes, verifier checks every row
    exposure, shocks = risk.generate_inputs()
    inputs_sha = risk.write_inputs(work / "risk-inputs.lbin", exposure, shocks)
    verifier = Verifier(work / "verifier.sqlite3", vectors.key("verifier"), terms, RiskInputs(exposure, shocks))
    verifier.set_lease(slot, epoch1, settled_sequence=0)
    bcommon = ["--key", str(buyer_key), "--lease-file", str(lease), "--slot", slot, "--epoch", str(epoch1)]
    risk_args = [
        "risk",
        *bcommon,
        "--inputs",
        "risk-inputs.lbin",
        "--inputs-sha256",
        inputs_sha,
        "--agreement-id",
        terms["agreement_id"],
    ]
    rc, run1, ms = run_worker([*risk_args, "--out", "buyer-results.jsonl", "--corrupt-row", "137"], work)
    assert rc == 0
    results = risk.read_results(work / "buyer-results.jsonl")
    t0 = time.perf_counter()
    decisions = []
    for i in range(0, len(results), 100):
        decisions += verifier.submit_batch(results[i : i + 100], slot_id=slot, lease_epoch=epoch1)
    verify_ms = round((time.perf_counter() - t0) * 1000, 3)
    rejected = [(d.row, d.reason) for d in decisions if not d.accepted]
    assert rejected == [(137, "wrong_output")], rejected
    missing = sorted(set(range(1000)) - verifier.accepted_rows())
    rc, run2, ms2 = run_worker([*risk_args, "--out", "rerun.jsonl", "--rows", ",".join(map(str, missing))], work)
    rerun = verifier.submit_batch(risk.read_results(work / "rerun.jsonl"), slot_id=slot, lease_epoch=epoch1)
    assert all(d.accepted for d in rerun)
    dup = verifier.submit_batch(results[:10], slot_id=slot, lease_epoch=epoch1)
    stale = verifier.submit_batch(results[10:20], slot_id=slot, lease_epoch=epoch0)
    assert {d.reason for d in dup} == {"duplicate"} and {d.reason for d in stale} == {"stale_epoch"}
    steps["buyer_risk"] = {
        "pid": run1["pid"],
        "process_ms": ms,
        "rows": len(results),
        "fault_injected_rows": [137],
        "verification": "full independent recomputation of every row",
        "verify_ms_1000_rows": verify_ms,
        "rejected_first_pass": rejected,
        "rerun_pid": run2["pid"],
        "rerun_rows": missing,
        "duplicate_resubmission": "10/10 rejected duplicate",
        "stale_epoch_resubmission": "10/10 rejected stale_epoch",
        "accepted_unique_jobs": verifier.cumulative(),
    }

    # 5. independent receipt validation
    validator = ReceiptValidator(terms, slot_id=slot, lease_epoch=epoch1)
    receipts = verifier.receipts()
    for r in receipts:
        validator.validate(r)
        verifier.mark_posted(r)
    last = receipts[-1]
    steps["receipts"] = {
        "count": len(receipts),
        "validated_cumulative": validator.cumulative,
        "message_bytes": len(wire.encode("receipt", last["fields"])),
        "signature_bytes": len(bytes.fromhex(last["signature"])),
        "last": {
            "sequence": last["fields"]["sequence"],
            "job_id": last["fields"]["job_id"],
            "signature": last["signature"],
        },
    }

    # 6. seller resumes on the future slot in a new process
    fepoch = int(terms["future_slot_epoch"]) + 1
    write_lease_file(future_lease, future_slot, fepoch, seller.public_hex, LEASE_TTL)
    rc, res, ms = run_worker(
        [
            "train",
            "--key",
            str(seller_key),
            "--lease-file",
            str(future_lease),
            "--slot",
            future_slot,
            "--epoch",
            str(fepoch),
            "--dir",
            "seller",
            "--terms",
            "terms.json",
            "--resume-command",
            write_command(work, "cmd-resume", "resume", terms, future_slot, fepoch),
        ],
        work,
    )
    assert rc == 0 and res["step"] == 100 and res["restored_from"]["step"] == 40
    acks.verify(
        res["acks"][0],
        terms=terms,
        signer_hex=seller.public_hex,
        kind="resume",
        slot_id=future_slot,
        lease_epoch=fepoch,
        command_id=vectors.uid("cmd-resume"),
        subject_sha256=stop["checkpoint_sha256"],
    )
    exact = training.weights_equal(str(work / "ref" / "step-000100.ckpt"), str(work / "seller" / "step-000100.ckpt"))
    assert exact and res["checkpoint_sha256"] == ref["checkpoint_sha256"]
    steps["seller_resume"] = {
        "pid": res["pid"],
        "process_ms": ms,
        "restored_step": 40,
        "restore_read_ms": res["restored_from"]["read_ms"],
        "final_step": 100,
        "weights_bitwise_equal_reference": exact,
        "final_checkpoint_sha256_equals_reference": True,
        "ack_verified": "resume",
    }
    pids = {steps[k]["pid"] for k in ("reference", "seller_checkpoint", "buyer_risk", "seller_resume")}
    assert len(pids) == 4

    s = settlement.settle(
        settlement.SettlementTerms(
            escrow=int(terms["escrow_base_units"]),
            rate=int(terms["rate_base_units"]),
            max_units=int(terms["max_units"]),
            seller_comp=int(terms["seller_comp_base_units"]),
            fee_rate=int(terms["fee_rate_base_units"]),
            fee_cap=int(terms["fee_cap_base_units"]),
        ),
        accepted=validator.cumulative,
        interrupted=True,
        resumed=True,
    )
    evidence["settlement_preview"] = {"label": "integer arithmetic only; not on-chain", **s.__dict__}
    evidence["wall_s"] = round(time.time() - t_start, 3)
    evidence["workdir"] = str(work)
    if args.out:
        Path(args.out).write_text(json.dumps(evidence, indent=2, sort_keys=True) + "\n")
    return evidence


if __name__ == "__main__":
    os.environ.setdefault("PYTHONHASHSEED", "0")
    print(json.dumps(main(), indent=2, sort_keys=True))
