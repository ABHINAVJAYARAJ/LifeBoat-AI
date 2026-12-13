"""Synthetic integer risk workload: exposure (rows x k) times shock matrix (k x k).

Each row is one job with a deterministic job id and SHA-256 input and output
commitments. Work runs in bounded chunks; the fence is checked before each
chunk and results are appended and fsynced per chunk, so a killed worker loses
at most its current chunk. No real financial data.

The verifier has its own implementation of the commitments
(`lifeboat_control.verification.risk`); a test checks the two agree.
"""

from __future__ import annotations

import hashlib
import json
import os
import struct
import uuid
from pathlib import Path

import numpy as np

from . import checkpoint
from .fence import Fence

JOB_NAMESPACE = uuid.UUID("6c696665-626f-4174-8000-00000000a15c")
ROWS, K = 1000, 64
EXPOSURE_BOUND, SHOCK_BOUND = 500, 20


def generate_inputs(seed: int = 23, rows: int = ROWS, k: int = K) -> tuple[np.ndarray, np.ndarray]:
    rng = np.random.default_rng(seed)
    exposure = rng.integers(-EXPOSURE_BOUND, EXPOSURE_BOUND + 1, size=(rows, k), dtype=np.int64)
    shocks = rng.integers(-SHOCK_BOUND, SHOCK_BOUND + 1, size=(k, k), dtype=np.int64)
    return exposure, shocks


def write_inputs(path: str | Path, exposure: np.ndarray, shocks: np.ndarray) -> str:
    data = checkpoint.encode({"exposure": exposure, "shocks": shocks}, {"kind": "lifeboat.risk.inputs.v1"})
    checkpoint.atomic_write(Path(path), data)
    return hashlib.sha256(data).hexdigest()


def read_inputs(path: str | Path, expected_sha256: str | None = None) -> tuple[np.ndarray, np.ndarray]:
    arrays, meta, _ = checkpoint.read(path, expected_sha256)
    if meta.get("kind") != "lifeboat.risk.inputs.v1":
        raise checkpoint.CheckpointCorrupt("not a risk input file")
    return arrays["exposure"], arrays["shocks"]


def job_id(agreement_id: str, row: int) -> str:
    return str(uuid.uuid5(JOB_NAMESPACE, f"{agreement_id}:{row}"))


def shocks_sha256(shocks: np.ndarray) -> bytes:
    return hashlib.sha256(np.ascontiguousarray(shocks, dtype="<i8").tobytes()).digest()


def input_commitment(row: int, exposure_row: np.ndarray, shocks_digest: bytes) -> str:
    raw = b"LIFEBOAT_RISK_ROW_V1" + struct.pack("<I", row) + shocks_digest
    raw += np.ascontiguousarray(exposure_row, dtype="<i8").tobytes()
    return hashlib.sha256(raw).hexdigest()


def output_commitment(job: str, output_row) -> str:
    raw = b"LIFEBOAT_RISK_OUT_V1" + uuid.UUID(job).bytes + np.asarray(output_row, dtype="<i8").tobytes()
    return hashlib.sha256(raw).hexdigest()


def execute(
    agreement_id: str,
    exposure: np.ndarray,
    shocks: np.ndarray,
    rows: list[int],
    fence: Fence,
    out_path: str | Path,
    *,
    chunk_rows: int = 50,
    corrupt_rows: frozenset[int] = frozenset(),
    on_chunk=None,
) -> int:
    """Compute `rows`, appending one JSON line per job. Returns the number of rows written.

    `corrupt_rows` is a labelled fault injection: the worker commits to a wrong output.
    """
    if chunk_rows < 1:
        raise ValueError("chunk_rows must be positive")
    digest = shocks_sha256(shocks)
    written = 0
    path = Path(out_path)
    torn = path.exists() and path.stat().st_size > 0 and not path.read_bytes().endswith(b"\n")
    with open(path, "a", encoding="utf-8") as fh:
        if torn:
            fh.write("\n")
        for start in range(0, len(rows), chunk_rows):
            fence.check()
            chunk = rows[start : start + chunk_rows]
            out = exposure[chunk] @ shocks
            lines = []
            for i, row in enumerate(chunk):
                values = [int(v) for v in out[i]]
                if row in corrupt_rows:
                    values[0] += 1
                jid = job_id(agreement_id, row)
                lines.append(
                    json.dumps(
                        {
                            "row": row,
                            "job_id": jid,
                            "input_sha256": input_commitment(row, exposure[row], digest),
                            "output": values,
                            "output_sha256": output_commitment(jid, values),
                            "pid": os.getpid(),
                        },
                        separators=(",", ":"),
                    )
                )
            fh.write("\n".join(lines) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
            written += len(chunk)
            if on_chunk:
                on_chunk(written)
    return written


def read_results(path: str | Path) -> list[dict]:
    """Parse the result log, ignoring a torn final line left by a killed worker."""
    results = []
    if not Path(path).exists():
        return results
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        try:
            results.append(json.loads(line))
        except ValueError:
            continue
    return results
