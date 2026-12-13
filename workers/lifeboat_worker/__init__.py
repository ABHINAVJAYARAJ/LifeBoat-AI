"""LifeBoat compute worker: authenticated identity, fenced execution, durable checkpoints.

BLAS thread counts are pinned to 1 before NumPy loads so that every process
computes bit-identical floating point results (determinism is a protocol
requirement: a resumed run must equal the uninterrupted reference exactly).
"""

import os

for _var in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
    os.environ.setdefault(_var, "1")

__version__ = "0.1.0"
