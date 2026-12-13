"""Deterministic toy training workload with complete, verifiable checkpoints.

A two-layer MLP (tanh hidden layer, dropout, sigmoid output) trained with Adam on
a synthetic dataset. Every source of state that affects the next step is in the
checkpoint: weights, Adam moments and step count, the PCG64 generator state
(minibatch shuffling and dropout masks), the current epoch permutation and the
dataset cursor. A run stopped at step 40 and resumed in a new process therefore
produces bit-identical weights to an uninterrupted run.

This is CPU work; it is never reported as GPU work.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import asdict, dataclass

import numpy as np

from . import checkpoint
from .fence import Fence


@dataclass(frozen=True)
class TrainConfig:
    data_seed: int = 17
    init_seed: int = 4242
    samples: int = 8192
    features: int = 32
    hidden: int = 64
    batch: int = 256
    lr: float = 0.01
    beta1: float = 0.9
    beta2: float = 0.999
    eps: float = 1e-8
    dropout: float = 0.1
    total_steps: int = 100

    def manifest_sha256(self) -> str:
        """Commitment to the workload definition (the seller workload manifest)."""
        doc = {"kind": "lifeboat.train.mlp.v1", **asdict(self)}
        return hashlib.sha256(json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


PARAMS = ("W1", "b1", "W2", "b2")


def dataset(cfg: TrainConfig) -> tuple[np.ndarray, np.ndarray, str]:
    rng = np.random.default_rng(cfg.data_seed)
    x = rng.normal(size=(cfg.samples, cfg.features))
    teacher = rng.normal(size=(cfg.features, 8))
    y = (np.tanh(x @ teacher) @ rng.normal(size=8) > 0).astype(np.float64)
    digest = hashlib.sha256(x.tobytes() + y.tobytes()).hexdigest()
    return x, y, digest


def _rng_to_meta(rng: np.random.Generator) -> dict:
    st = rng.bit_generator.state
    if st["bit_generator"] != "PCG64":
        raise ValueError("only PCG64 is supported")
    return {
        "bit_generator": "PCG64",
        "state": str(st["state"]["state"]),
        "inc": str(st["state"]["inc"]),
        "has_uint32": int(st["has_uint32"]),
        "uinteger": str(st["uinteger"]),
    }


def _rng_from_meta(meta: dict) -> np.random.Generator:
    bg = np.random.PCG64()
    bg.state = {
        "bit_generator": "PCG64",
        "state": {"state": int(meta["state"]), "inc": int(meta["inc"])},
        "has_uint32": int(meta["has_uint32"]),
        "uinteger": int(meta["uinteger"]),
    }
    return np.random.Generator(bg)


class Trainer:
    def __init__(self, cfg: TrainConfig):
        self.cfg = cfg
        self.x, self.y, self.dataset_sha256 = dataset(cfg)
        self.step = 0

    def init_state(self) -> None:
        cfg = self.cfg
        self.rng = np.random.Generator(np.random.PCG64(cfg.init_seed))
        self.p = {
            "W1": self.rng.normal(0, 1 / np.sqrt(cfg.features), size=(cfg.features, cfg.hidden)),
            "b1": np.zeros(cfg.hidden),
            "W2": self.rng.normal(0, 1 / np.sqrt(cfg.hidden), size=(cfg.hidden,)),
            "b2": np.zeros(1),
        }
        self.m = {k: np.zeros_like(v) for k, v in self.p.items()}
        self.v = {k: np.zeros_like(v) for k, v in self.p.items()}
        self.adam_t = 0
        self.epoch = 0
        self.perm = self.rng.permutation(cfg.samples).astype(np.int64)
        self.cursor = 0
        self.step = 0
        self.last_loss = None

    def state(self) -> tuple[dict[str, np.ndarray], dict]:
        arrays = {"perm": self.perm}
        for k in PARAMS:
            arrays[f"param.{k}"] = self.p[k]
            arrays[f"adam_m.{k}"] = self.m[k]
            arrays[f"adam_v.{k}"] = self.v[k]
        meta = {
            "kind": "lifeboat.train.mlp.v1",
            "step": self.step,
            "epoch": self.epoch,
            "cursor": self.cursor,
            "adam_t": self.adam_t,
            "rng": _rng_to_meta(self.rng),
            "dataset_sha256": self.dataset_sha256,
            "workload_sha256": self.cfg.manifest_sha256(),
            "loss": None if self.last_loss is None else repr(self.last_loss),
        }
        return arrays, meta

    def load_state(self, arrays: dict[str, np.ndarray], meta: dict) -> None:
        if meta.get("workload_sha256") != self.cfg.manifest_sha256():
            raise checkpoint.CheckpointCorrupt("checkpoint belongs to a different workload")
        if meta.get("dataset_sha256") != self.dataset_sha256:
            raise checkpoint.CheckpointCorrupt("dataset commitment does not match")
        self.p = {k: arrays[f"param.{k}"] for k in PARAMS}
        self.m = {k: arrays[f"adam_m.{k}"] for k in PARAMS}
        self.v = {k: arrays[f"adam_v.{k}"] for k in PARAMS}
        self.perm = arrays["perm"]
        self.step, self.epoch, self.cursor = int(meta["step"]), int(meta["epoch"]), int(meta["cursor"])
        self.adam_t = int(meta["adam_t"])
        self.rng = _rng_from_meta(meta["rng"])
        self.last_loss = None if meta["loss"] is None else float(meta["loss"])

    def train_step(self) -> float:
        cfg, p = self.cfg, self.p
        if self.cursor + cfg.batch > cfg.samples:
            self.epoch += 1
            self.perm = self.rng.permutation(cfg.samples).astype(np.int64)
            self.cursor = 0
        idx = self.perm[self.cursor : self.cursor + cfg.batch]
        self.cursor += cfg.batch
        xb, yb = self.x[idx], self.y[idx]
        a1 = np.tanh(xb @ p["W1"] + p["b1"])
        mask = (self.rng.random(a1.shape) >= cfg.dropout) / (1.0 - cfg.dropout)
        h = a1 * mask
        z2 = h @ p["W2"] + p["b2"][0]
        prob = 1.0 / (1.0 + np.exp(-z2))
        loss = float(np.mean(np.logaddexp(0.0, z2) - yb * z2))
        dz2 = (prob - yb) / len(idx)
        grads = {"W2": h.T @ dz2, "b2": np.array([dz2.sum()])}
        dz1 = np.outer(dz2, p["W2"]) * mask * (1.0 - a1**2)
        grads["W1"] = xb.T @ dz1
        grads["b1"] = dz1.sum(axis=0)
        self.adam_t += 1
        for k in PARAMS:
            self.m[k] = cfg.beta1 * self.m[k] + (1 - cfg.beta1) * grads[k]
            self.v[k] = cfg.beta2 * self.v[k] + (1 - cfg.beta2) * grads[k] ** 2
            m_hat = self.m[k] / (1 - cfg.beta1**self.adam_t)
            v_hat = self.v[k] / (1 - cfg.beta2**self.adam_t)
            p[k] = p[k] - cfg.lr * m_hat / (np.sqrt(v_hat) + cfg.eps)
        self.step += 1
        self.last_loss = loss
        return loss


def checkpoint_name(step: int) -> str:
    return f"step-{step:06d}.ckpt"


def train(
    ckpt_dir: str,
    target_step: int,
    fence: Fence,
    *,
    cfg: TrainConfig | None = None,
    chunk_steps: int = 10,
    stop_at_step: int | None = None,
    on_chunk=None,
) -> dict:
    """Train from the latest verified checkpoint in `ckpt_dir` towards `target_step`.

    The fence is checked before every chunk; a checkpoint is committed after every
    chunk. `stop_at_step` is the stop command: the worker stops at that chunk
    boundary with a durable checkpoint. Raises Fenced / LeaseUnverified /
    CheckpointCorrupt without writing anything further.
    """
    cfg = cfg or TrainConfig()
    if not 0 < target_step <= cfg.total_steps:
        raise ValueError("target_step out of range")
    if chunk_steps < 1:
        raise ValueError("chunk_steps must be positive")
    started = time.perf_counter()
    trainer = Trainer(cfg)
    restored = None
    pointer = checkpoint.latest(ckpt_dir)
    if pointer:
        name, digest = pointer
        arrays, meta, info = checkpoint.read(os.path.join(ckpt_dir, name), expected_sha256=digest)
        trainer.load_state(arrays, meta)
        restored = {"step": trainer.step, "sha256": info.sha256, "bytes": info.bytes, "read_ms": info.read_ms}
    else:
        trainer.init_state()
    restore_ms = round((time.perf_counter() - started) * 1000, 3)
    checkpoints, compute_ms = [], 0.0
    stopped_by_command = False
    while trainer.step < target_step:
        if stop_at_step is not None and trainer.step >= stop_at_step:
            stopped_by_command = True
            break
        fence.check()
        limit = target_step if stop_at_step is None or stop_at_step <= trainer.step else min(target_step, stop_at_step)
        n = min(chunk_steps, limit - trainer.step)
        t0 = time.perf_counter()
        for _ in range(n):
            trainer.train_step()
        compute_ms += (time.perf_counter() - t0) * 1000
        arrays, meta = trainer.state()
        info = checkpoint.write(ckpt_dir, checkpoint_name(trainer.step), arrays, meta)
        record = {"step": trainer.step, "sha256": info.sha256, "bytes": info.bytes, "write_ms": info.write_ms}
        checkpoints.append(record)
        if on_chunk:
            on_chunk({**record, "restored_sha256": restored["sha256"] if restored else None})
    if stop_at_step is not None and trainer.step >= stop_at_step and (trainer.step < target_step or checkpoints):
        stopped_by_command = True
    final = checkpoint.latest(ckpt_dir)
    return {
        "pid": os.getpid(),
        "resource_class": "cpu",
        "workload_sha256": cfg.manifest_sha256(),
        "dataset_sha256": trainer.dataset_sha256,
        "restored_from": restored,
        "restore_ms": restore_ms,
        "step": trainer.step,
        "stopped_by_command": stopped_by_command,
        "checkpoint_sha256": final[1] if final else None,
        "checkpoints": checkpoints,
        "compute_ms": round(compute_ms, 3),
        "loss": trainer.last_loss,
        "wall_ms": round((time.perf_counter() - started) * 1000, 3),
    }


def weights_equal(ckpt_a: str, ckpt_b: str) -> bool:
    """Exact (bitwise) equality of model weights between two checkpoint files."""
    a, _, _ = checkpoint.read(ckpt_a)
    b, _, _ = checkpoint.read(ckpt_b)
    return all(np.array_equal(a[f"param.{k}"], b[f"param.{k}"]) for k in PARAMS) and all(
        a[f"param.{k}"].tobytes() == b[f"param.{k}"].tobytes() for k in PARAMS
    )
