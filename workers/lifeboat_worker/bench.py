"""Timing measurements for timeout calibration: `python -m lifeboat_worker.bench --reps 30 --out FILE`.

Single host, CPU only. Every number is MEASURED on the machine that runs this; the
script makes no claim about other hardware, networks, providers or chains.
"""

from __future__ import annotations

import argparse
import json
import math
import platform
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import numpy as np
from lifeboat_control.verification.receipts import ReceiptValidator
from lifeboat_control.verification.risk import RiskInputs
from lifeboat_control.verification.verifier import Verifier
from lifeboat_schema import vectors

from . import checkpoint, risk, telemetry, training
from .fence import Lease, StaticFence
from .g1 import run_worker, terms_now


def stats(samples_ms: list[float]) -> dict:
    xs = sorted(samples_ms)
    n = len(xs)
    return {
        "n": n,
        "median_ms": round(xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2, 3),
        "p95_ms": round(xs[max(0, math.ceil(0.95 * n) - 1)], 3),
        "min_ms": round(xs[0], 3),
        "max_ms": round(xs[-1], 3),
    }


def timed(fn) -> tuple[float, object]:
    t = time.perf_counter()
    out = fn()
    return (time.perf_counter() - t) * 1000, out


def bench_checkpoint(work: Path, reps: int) -> dict:
    cfg = training.TrainConfig()
    t = training.Trainer(cfg)
    t.init_state()
    for _ in range(40):
        t.train_step()
    arrays, meta = t.state()
    writes, reads, chunks, size = [], [], [], 0
    for i in range(reps):
        ms, info = timed(lambda i=i: checkpoint.write(work / "ckpt", f"b{i:03d}.ckpt", arrays, meta))
        writes.append(ms)
        size = info.bytes
        path = work / "ckpt" / f"b{i:03d}.ckpt"
        restored = training.Trainer(cfg)

        def restore(path=path, restored=restored):
            a, m, _ = checkpoint.read(path)
            restored.load_state(a, m)

        reads.append(timed(restore)[0])
        chunks.append(timed(lambda r=restored: [r.train_step() for _ in range(10)])[0])
    return {
        "checkpoint_bytes": size,
        "write_atomic_fsync": stats(writes),
        "read_verify_load": stats(reads),
        "train_chunk_10_steps": stats(chunks),
    }


def bench_processes(work: Path, reps: int) -> dict:
    key = str(work / "w.key")
    startup, to_ckpt, cold_restore, resume_full = [], [], [], []
    for i in range(reps):
        startup.append(
            timed(lambda: subprocess.run([sys.executable, "-c", "import lifeboat_worker.__main__"], check=True))[0]
        )
        rc, out, ms = run_worker(["train", "--key", key, "--dir", f"s{i}", "--no-lease", "--stop-at", "40"], work)
        assert rc == 0 and out["step"] == 40, out
        to_ckpt.append(ms)
        shutil.copytree(work / f"s{i}", work / f"r{i}")
        rc, out, ms = run_worker(["train", "--key", key, "--dir", f"r{i}", "--no-lease", "--target", "50"], work)
        assert rc == 0 and out["step"] == 50, out
        cold_restore.append(ms)
        rc, out, ms = run_worker(["train", "--key", key, "--dir", f"s{i}", "--no-lease", "--target", "100"], work)
        assert rc == 0 and out["step"] == 100, out
        resume_full.append(ms)
    return {
        "python_import_worker": stats(startup),
        "process_start_to_checkpoint_at_40": stats(to_ckpt),
        "process_restore_40_plus_one_chunk": stats(cold_restore),
        "process_resume_40_to_100": stats(resume_full),
    }


def bench_verification(work: Path, reps: int) -> dict:
    terms = terms_now()
    slot, epoch = terms["current_slot_id"], int(terms["current_slot_epoch"]) + 1
    exposure, shocks = risk.generate_inputs()
    inputs = RiskInputs(exposure, shocks)
    fence = StaticFence(Lease(slot, epoch))
    produce = []
    for i in range(reps):
        out = work / f"results-{i}.jsonl"
        produce.append(
            timed(lambda out=out: risk.execute(terms["agreement_id"], exposure, shocks, list(range(1000)), fence, out))[
                0
            ]
        )
    results = risk.read_results(out)
    rows = [r["row"] for r in results]
    claimed = np.array([r["output"] for r in results], dtype=np.int64)
    res: dict = {"worker_compute_1000_rows_in_process": stats(produce), "rows": len(results)}
    for policy in ("full", "freivalds"):
        arith, checks, batch = [], [], []
        for i in range(reps):
            if policy == "full":
                arith.append(timed(lambda: (inputs.recompute(rows) == claimed).all(axis=1))[0])
            else:
                arith.append(timed(lambda: inputs.freivalds(rows, claimed))[0])
            v = Verifier(work / f"{policy}-{i}.sqlite3", vectors.key("verifier"), terms, inputs, policy=policy)
            v.set_lease(slot, epoch, settled_sequence=0)
            checks.append(timed(lambda v=v: v._check(results))[0])
            ms, decisions = timed(lambda v=v: v.submit_batch(results, slot_id=slot, lease_epoch=epoch))
            assert all(d.accepted for d in decisions)
            batch.append(ms)
        res[policy] = {
            "arithmetic_only_1000_rows": stats(arith),
            "all_checks_1000_rows": stats(checks),
            "submit_batch_1000_rows_sign_and_commit": stats(batch),
            "rows_per_second_submit_median": round(1000 / (stats(batch)["median_ms"] / 1000)),
        }
    receipts = v.receipts()
    validate = []
    for _ in range(reps):
        val = ReceiptValidator(terms, lease_epoch=epoch)
        validate.append(timed(lambda val=val: [val.validate(r) for r in receipts])[0])
    res["validate_1000_receipts"] = stats(validate)
    return res


def main(argv: list[str] | None = None) -> dict:
    p = argparse.ArgumentParser()
    p.add_argument("--reps", type=int, default=30)
    p.add_argument("--out")
    args = p.parse_args(argv)
    work = Path(tempfile.mkdtemp(prefix="lifeboat-bench-"))
    try:
        result = {
            "label": "Timeout calibration measurements: single host, CPU only, TEST-ONLY keys",
            "provenance": "MEASURED timings; CONFIGURED demo workload sizes; no GPU, network, provider or chain timing",
            "host": {"platform": platform.platform(), "python": platform.python_version()},
            "telemetry_sample": telemetry.sample(),
            "measured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "checkpoint": bench_checkpoint(work, args.reps),
            "processes": bench_processes(work, args.reps),
            "verification": bench_verification(work, args.reps),
        }
    finally:
        shutil.rmtree(work, ignore_errors=True)
    text = json.dumps(result, indent=2)
    if args.out:
        Path(args.out).write_text(text + "\n")
    print(text)
    return result


if __name__ == "__main__":
    main()
