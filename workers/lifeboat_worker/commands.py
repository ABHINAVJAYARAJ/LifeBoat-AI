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


def check_binding(command: dict, *, terms: dict, slot_id: str, lease_epoch: int, kind: str) -> dict:
    """Return the command's fields if it is bound to these terms, slot, epoch and kind, else raise CommandRejected.

    Binding (controller key, signature, network, agreement, terms hash, slot, epoch, kind,
    deadline within the terms) is `lifeboat_schema.collateral.command_reject_reason`.
    """
    if not terms.get(CONTROLLER_FIELD):
        raise CommandRejected("terms bind no controller key")
    f, sig = command.get("fields"), command.get("signature", "")
    if not isinstance(f, dict) or not isinstance(sig, str):
        raise CommandRejected("malformed command")
    try:
        reason = collateral.command_reject_reason(
            f, sig, terms=terms, slot_id=slot_id, lease_epoch=lease_epoch, kind=str(KIND[kind])
        )
    except (ValueError, KeyError, TypeError):
        reason = "malformed command"
    if reason:
        raise CommandRejected(reason)
    return f


def verify(
    command: dict,
    *,
    terms: dict,
    slot_id: str,
    lease_epoch: int,
    seen: MutableSet[str],
    kind: str,
    now: int | None = None,
) -> str:
    """Return the command kind name, or raise CommandRejected. Records the command id in `seen` on success.

    `check_binding`, then the worker's clock, the response window and replay.
    """
    f = check_binding(command, terms=terms, slot_id=slot_id, lease_epoch=lease_epoch, kind=kind)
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


class AckStore(dict):
    """command_id -> the ack this worker signed for it, fsynced next to its checkpoints.

    An id is spent only together with its signed ack (one record), so a restart or a lost
    output can re-emit the identical ack instead of losing it or signing a second one.
    A torn final record (crash mid-write) is ignored: its ack was never returned.
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        super().__init__()
        if not self.path.exists():
            return
        try:
            raw = self.path.read_bytes()
            text = raw.decode("utf-8")
            lines = text.split("\n")[:-1]  # drop the unterminated tail
            if not raw.endswith(b"\n") and raw:
                # Cut the torn tail so the next record starts on its own line.
                with open(self.path, "r+b") as fh:
                    fh.truncate(raw.rfind(b"\n") + 1)
                    fh.flush()
                    os.fsync(fh.fileno())
            for line in lines:
                rec = json.loads(line)
                if not isinstance(rec, dict) or not isinstance(rec.get("command_id"), str):
                    raise ValueError("bad record")
                ack = rec.get("ack")
                if not isinstance(ack, dict) or not isinstance(ack.get("fields"), dict):
                    raise ValueError("bad record")
                if not isinstance(ack.get("signature"), str):
                    raise ValueError("bad record")
                super().__setitem__(rec["command_id"], rec["ack"])
        except (OSError, ValueError) as exc:
            raise CommandRejected(f"command store {self.path.name} is unreadable: {exc}") from None

    def add(self, command_id: str, ack: dict) -> None:
        if command_id in self:
            raise CommandRejected("command replayed")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps({"command_id": command_id, "ack": ack}, separators=(",", ":"), sort_keys=True)
        with open(self.path, "a") as fh:
            fh.write(line + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        super().__setitem__(command_id, ack)
