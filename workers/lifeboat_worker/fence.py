"""Lease fencing checked before every bounded chunk of work.

The lease epoch is a fencing token. A worker that cannot confirm it still holds
the current epoch within the lease TTL must not start another chunk: that is
the fail-safe answer to a network partition. Lease expiry never frees capacity
on the controller side; it only stops this worker.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

LEASE_TTL_SECS = 10  # docs/worker-protocol.md (proposed)


class Fenced(Exception):
    """The controller holds a newer epoch or a different slot owner: stop now."""


class LeaseUnverified(Exception):
    """The lease could not be confirmed within its TTL (partition, controller down): pause."""


@dataclass(frozen=True)
class Lease:
    slot_id: str
    lease_epoch: int


class Fence(Protocol):
    lease: Lease

    def check(self) -> None: ...


class StaticFence:
    """Fence for reference runs that hold no transferable lease (labelled as such in evidence)."""

    def __init__(self, lease: Lease):
        self.lease = lease

    def check(self) -> None:
        return None


class FileFence:
    """Single-host development lease: a JSON file written atomically by the controller harness.

    `{"slot_id", "lease_epoch", "worker_id", "expires_at"}`. Used only in the labelled
    single-host mode until the controller's lease/command endpoint exists.
    """

    def __init__(self, path: str | Path, lease: Lease, worker_id: str, clock=time.time):
        self.path, self.lease, self.worker_id, self.clock = Path(path), lease, worker_id, clock

    def check(self) -> None:
        try:
            doc = json.loads(self.path.read_bytes())
        except (OSError, ValueError) as exc:
            raise LeaseUnverified(f"lease file unreadable: {exc}") from exc
        if (
            doc.get("slot_id") != self.lease.slot_id
            or doc.get("lease_epoch") != self.lease.lease_epoch
            or doc.get("worker_id") != self.worker_id
        ):
            raise Fenced(
                f"held epoch {self.lease.lease_epoch} on {self.lease.slot_id}; "
                f"controller has epoch {doc.get('lease_epoch')} on {doc.get('slot_id')} for {doc.get('worker_id')}"
            )
        if self.clock() > doc.get("expires_at", 0):
            raise LeaseUnverified("lease expired without renewal")


class HeartbeatFence:
    """Fence driven by signed heartbeats to the control plane.

    `beat()` must return the controller's HeartbeatAck JSON or raise on transport failure.
    """

    def __init__(self, lease: Lease, beat, ttl_secs: float = LEASE_TTL_SECS, clock=time.monotonic):
        self.lease, self.beat, self.ttl, self.clock = lease, beat, ttl_secs, clock
        self.confirmed_at: float | None = None

    def check(self) -> None:
        try:
            ack = self.beat()
        except Exception as exc:  # transport failure: fall through to the TTL rule
            if self.confirmed_at is None or self.clock() - self.confirmed_at > self.ttl:
                raise LeaseUnverified(f"lease not confirmed within {self.ttl}s: {exc}") from exc
            return
        if ack.get("fenced") or ack.get("lease_epoch") != self.lease.lease_epoch:
            raise Fenced(f"controller epoch {ack.get('lease_epoch')}, held {self.lease.lease_epoch}")
        self.confirmed_at = self.clock()


def write_lease_file(path: str | Path, slot_id: str, lease_epoch: int, worker_id: str, ttl_secs: float) -> None:
    from .checkpoint import atomic_write

    doc = {"slot_id": slot_id, "lease_epoch": lease_epoch, "worker_id": worker_id, "expires_at": time.time() + ttl_secs}
    atomic_write(Path(path), json.dumps(doc, sort_keys=True).encode())
