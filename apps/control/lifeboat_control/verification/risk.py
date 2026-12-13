"""Verifier-side commitments and checks for the integer risk workload.

Deliberately a separate implementation from the worker's (`lifeboat_worker.risk`):
the verifier never imports worker code. A cross-implementation test pins both
to the same bytes.
"""

from __future__ import annotations

import hashlib
import secrets
import uuid

import numpy as np

JOB_NAMESPACE = uuid.UUID("6c696665-626f-4174-8000-00000000a15c")
EXPOSURE_BOUND, SHOCK_BOUND = 500, 20
# Mersenne prime 2^31 - 1: every intermediate below fits in int64 for the bounds above.
FREIVALDS_PRIME = 2**31 - 1


def job_id(agreement_id: str, row: int) -> str:
    return str(uuid.uuid5(JOB_NAMESPACE, f"{agreement_id}:{row}"))


def input_commitment(row: int, exposure_row: np.ndarray, shocks_digest: bytes) -> str:
    h = hashlib.sha256()
    h.update(b"LIFEBOAT_RISK_ROW_V1")
    h.update(row.to_bytes(4, "little"))
    h.update(shocks_digest)
    h.update(b"".join(int(v).to_bytes(8, "little", signed=True) for v in exposure_row))
    return h.hexdigest()


def output_commitment(job: str, output_row) -> str:
    h = hashlib.sha256()
    h.update(b"LIFEBOAT_RISK_OUT_V1")
    h.update(uuid.UUID(job).bytes)
    h.update(b"".join(int(v).to_bytes(8, "little", signed=True) for v in output_row))
    return h.hexdigest()


class RiskInputs:
    """The verifier's own copy of the committed inputs, with range checks that rule out int64 overflow."""

    def __init__(self, exposure: np.ndarray, shocks: np.ndarray):
        exposure = np.asarray(exposure, dtype=np.int64)
        shocks = np.asarray(shocks, dtype=np.int64)
        rows, k = exposure.shape
        if shocks.shape != (k, k):
            raise ValueError("shock matrix must be k x k")
        if np.abs(exposure).max() > EXPOSURE_BOUND or np.abs(shocks).max() > SHOCK_BOUND:
            raise ValueError("inputs outside the supported bounds")
        self.exposure, self.shocks, self.rows, self.k = exposure, shocks, rows, k
        self.output_bound = k * EXPOSURE_BOUND * SHOCK_BOUND
        self.shocks_digest = hashlib.sha256(shocks.astype("<i8").tobytes()).digest()
        self._input_commitments: dict[int, str] = {}

    def input_commitment(self, row: int) -> str:
        if row not in self._input_commitments:
            self._input_commitments[row] = input_commitment(row, self.exposure[row], self.shocks_digest)
        return self._input_commitments[row]

    def recompute(self, rows: list[int]) -> np.ndarray:
        """Exact recomputation (the authoritative check)."""
        return self.exposure[rows] @ self.shocks

    def freivalds(self, rows: list[int], outputs: np.ndarray, rounds: int = 2) -> np.ndarray:
        """Per-row Freivalds check over GF(p) with randomness drawn after outputs are committed.

        For a row whose claimed output differs from the true product over the
        integers, every entry difference is below p in absolute value (range
        checked by the caller), so the row is non-zero mod p and each round
        accepts it with probability at most 1/p. False-accept bound per row:
        p^-rounds (about 2.2e-19 for 2 rounds).
        """
        p = FREIVALDS_PRIME
        ok = np.ones(len(rows), dtype=bool)
        for _ in range(rounds):
            r = np.array([secrets.randbelow(p) for _ in range(self.k)], dtype=np.int64)
            br = (self.shocks @ r) % p
            lhs = (self.exposure[rows] @ br) % p
            rhs = (outputs @ r) % p
            ok &= lhs == rhs
        return ok
