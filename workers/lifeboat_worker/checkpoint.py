"""Durable, content-addressed checkpoints.

File format (deterministic, so identical state gives identical bytes and hash):

    b"LBCKPT01" | u32 LE header length | header JSON (sorted keys, compact) | array bytes

The header lists every array with dtype, shape, offset, length and SHA-256, and
carries JSON metadata (step, RNG state, dataset cursor, commitments). The
checkpoint's identity is the SHA-256 of the whole file. Writes are atomic: temp
file in the same directory, fsync, rename, fsync of the directory.
"""

from __future__ import annotations

import hashlib
import json
import os
import struct
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np

MAGIC = b"LBCKPT01"
ALLOWED_DTYPES = {"<f8", "<i8", "<u8"}
LATEST = "LATEST"


class CheckpointCorrupt(Exception):
    """The checkpoint does not match its own manifest or the expected hash."""


@dataclass(frozen=True)
class CheckpointInfo:
    path: str
    sha256: str
    bytes: int
    write_ms: float | None = None
    read_ms: float | None = None


def _canonical(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def encode(arrays: dict[str, np.ndarray], meta: dict) -> bytes:
    entries, payload, offset = [], bytearray(), 0
    for name in sorted(arrays):
        arr = np.ascontiguousarray(arrays[name])
        dtype = arr.dtype.newbyteorder("<").str if arr.dtype.byteorder == ">" else arr.dtype.str
        if dtype not in ALLOWED_DTYPES:
            raise ValueError(f"{name}: dtype {arr.dtype} not allowed")
        raw = arr.astype(dtype, copy=False).tobytes(order="C")
        entries.append(
            {
                "name": name,
                "dtype": dtype,
                "shape": list(arr.shape),
                "offset": offset,
                "nbytes": len(raw),
                "sha256": hashlib.sha256(raw).hexdigest(),
            }
        )
        payload += raw
        offset += len(raw)
    header = _canonical({"format": 1, "arrays": entries, "meta": meta})
    return MAGIC + struct.pack("<I", len(header)) + header + bytes(payload)


def decode(data: bytes, expected_sha256: str | None = None) -> tuple[dict[str, np.ndarray], dict]:
    if expected_sha256 is not None and hashlib.sha256(data).hexdigest() != expected_sha256:
        raise CheckpointCorrupt("content hash does not match the expected checkpoint hash")
    if len(data) < 12 or data[:8] != MAGIC:
        raise CheckpointCorrupt("bad magic")
    (hlen,) = struct.unpack("<I", data[8:12])
    try:
        header = json.loads(data[12 : 12 + hlen])
    except (ValueError, UnicodeDecodeError) as exc:
        raise CheckpointCorrupt("header is not valid JSON") from exc
    if not isinstance(header, dict) or header.get("format") != 1:
        raise CheckpointCorrupt("unknown checkpoint format")
    body = data[12 + hlen :]
    arrays, expected_offset = {}, 0
    for entry in header["arrays"]:
        if entry["dtype"] not in ALLOWED_DTYPES or entry["offset"] != expected_offset:
            raise CheckpointCorrupt(f"{entry.get('name')}: bad manifest entry")
        raw = body[entry["offset"] : entry["offset"] + entry["nbytes"]]
        if len(raw) != entry["nbytes"] or hashlib.sha256(raw).hexdigest() != entry["sha256"]:
            raise CheckpointCorrupt(f"{entry['name']}: array bytes do not match the manifest")
        arr = np.frombuffer(raw, dtype=entry["dtype"])
        if arr.size != int(np.prod(entry["shape"], dtype=np.int64)):
            raise CheckpointCorrupt(f"{entry['name']}: shape does not match length")
        arrays[entry["name"]] = arr.reshape(entry["shape"]).copy()
        expected_offset += entry["nbytes"]
    if expected_offset != len(body):
        raise CheckpointCorrupt("trailing bytes after the last array")
    return arrays, header["meta"]


def _fsync_dir(directory: Path) -> None:
    if os.name == "nt":  # Windows cannot open a directory; the rename there is already durable-or-absent
        return
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_write(path: Path, data: bytes) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with open(tmp, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    _fsync_dir(path.parent)


def write(directory: str | Path, name: str, arrays: dict[str, np.ndarray], meta: dict) -> CheckpointInfo:
    """Write a checkpoint and then point LATEST at it. Both writes are atomic and durable."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    start = time.perf_counter()
    data = encode(arrays, meta)
    digest = hashlib.sha256(data).hexdigest()
    path = directory / name
    atomic_write(path, data)
    atomic_write(directory / LATEST, _canonical({"name": name, "sha256": digest}))
    return CheckpointInfo(str(path), digest, len(data), write_ms=round((time.perf_counter() - start) * 1000, 3))


def read(path: str | Path, expected_sha256: str | None = None) -> tuple[dict[str, np.ndarray], dict, CheckpointInfo]:
    start = time.perf_counter()
    data = Path(path).read_bytes()
    arrays, meta = decode(data, expected_sha256)
    info = CheckpointInfo(
        str(path), hashlib.sha256(data).hexdigest(), len(data), read_ms=round((time.perf_counter() - start) * 1000, 3)
    )
    return arrays, meta, info


def latest(directory: str | Path) -> tuple[str, str] | None:
    """(file name, sha256) from the LATEST pointer, or None if no checkpoint was ever committed."""
    pointer = Path(directory) / LATEST
    if not pointer.exists():
        return None
    try:
        doc = json.loads(pointer.read_bytes())
        return doc["name"], doc["sha256"]
    except (ValueError, KeyError, TypeError) as exc:
        raise CheckpointCorrupt("LATEST pointer is unreadable") from exc


def file_sha256(path: str | Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()
