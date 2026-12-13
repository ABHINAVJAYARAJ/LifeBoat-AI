"""Controller-signed commands (layout `command`): verified against the controller key bound in the terms.

A worker acts on a checkpoint/stop/revoke/isolation/resume command only if it is
signed by `terms["controller_id"]`, bound to these exact terms, addressed to the
worker's current slot and lease epoch, inside its response window and not seen
before. Anything else is refused; the worker keeps running its current lease.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import MutableSet
from pathlib import Path

from lifeboat_schema import collateral, wire

from .acks import KIND, KIND_NAME

CONTROLLER_FIELD = "controller_id"
CLOCK_SKEW_SECS = 30


class CommandRejected(ValueError):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def sign(
    controller_key,
    *,
    kind: str,
    terms: dict,
    slot_id: str,
    lease_epoch: int,
    command_id: str,
    issued_at: int,
    respond_by: int,
) -> dict:
    """Controller side (tests and local harness): sign a command over the canonical layout."""
    fields = {
        "version": "1",
        "network_id": terms["network_id"],
        "kind": str(KIND[kind]),
        "agreement_id": terms["agreement_id"],
        "terms_hash": wire.digest("terms", terms),
        "slot_id": slot_id,
        "lease_epoch": str(lease_epoch),
        "command_id": command_id,
        "issued_at": str(issued_at),
        "respond_by": str(respond_by),
        "signer_id": wire.public_key_hex(controller_key),
    }
    return {"fields": fields, "signature": wire.sign("command", fields, controller_key)}


def verify(
    command: dict,
    *,
    terms: dict,
    slot_id: str,
    lease_epoch: int,
    seen: MutableSet[str],
    kind: str | None = None,
    now: int | None = None,
) -> str:
    """Return the command kind name, or raise CommandRejected. Records the command id in `seen` on success.

    Binding (controller key, signature, network, agreement, terms hash, slot, epoch, kind,
    deadline within the terms) is `lifeboat_schema.collateral.command_reject_reason`; the
    worker adds its clock, the response window and replay.
    """
    if not terms.get(CONTROLLER_FIELD):
        raise CommandRejected("terms bind no controller key")
    f, sig = command.get("fields"), command.get("signature", "")
    if not isinstance(f, dict) or not isinstance(sig, str):
        raise CommandRejected("malformed command")
    try:
        want = str(KIND[kind]) if kind is not None else str(f.get("kind"))
        reason = collateral.command_reject_reason(
            f, sig, terms=terms, slot_id=slot_id, lease_epoch=lease_epoch, kind=want
        )
    except (ValueError, KeyError, TypeError):
        reason = "malformed command"
    if reason:
        raise CommandRejected(reason)
    now = int(time.time()) if now is None else now
    if int(f["issued_at"]) > now + CLOCK_SKEW_SECS:
        raise CommandRejected("issued in the future")
    if now > int(f["respond_by"]):
        raise CommandRejected("response window has passed")
    if f["command_id"] in seen:
        raise CommandRejected("command replayed")
    seen.add(f["command_id"])
    return KIND_NAME[int(f["kind"])]


def load(path: str | Path) -> dict:
    try:
        doc = json.loads(Path(path).read_text())
    except (OSError, ValueError) as exc:
        raise CommandRejected(f"unreadable command file: {exc}") from None
    if not isinstance(doc, dict):
        raise CommandRejected("malformed command")
    return doc


class SeenCommands(set):
    """Command ids this worker has acted on, kept durably next to its checkpoints so a restart cannot replay one."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        super().__init__(self.path.read_text().split() if self.path.exists() else ())

    def add(self, command_id: str) -> None:
        super().add(command_id)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "a") as fh:
            fh.write(command_id + "\n")
            fh.flush()
            os.fsync(fh.fileno())
