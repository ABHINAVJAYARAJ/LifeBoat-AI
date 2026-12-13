"""Controller-signed commands (layout `command`): verified against the controller key bound in the terms.

A worker acts on a checkpoint/stop/revoke/isolation/resume command only if it is
signed by `terms["controller_id"]`, bound to these exact terms, addressed to the
worker's current slot and lease epoch, inside its response window and not seen
before. Anything else is refused; the worker keeps running its current lease.
"""

from __future__ import annotations

import time
from collections.abc import MutableSet

from lifeboat_schema import wire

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
    now: int | None = None,
) -> str:
    """Return the command kind name, or raise CommandRejected. Records the command id in `seen` on success."""
    controller = terms.get(CONTROLLER_FIELD)
    if not controller:
        raise CommandRejected("terms bind no controller key")
    f, sig = command.get("fields") or {}, command.get("signature", "")
    if f.get("signer_id") != controller:
        raise CommandRejected("not signed by the controller named in the terms")
    try:
        ok = wire.verify("command", f, sig)
    except (ValueError, KeyError, TypeError):
        ok = False
    if not ok:
        raise CommandRejected("signature invalid")
    expect = {
        "network_id": terms["network_id"],
        "agreement_id": terms["agreement_id"],
        "terms_hash": wire.digest("terms", terms),
        "slot_id": slot_id,
    }
    for name, value in expect.items():
        if f[name] != value:
            raise CommandRejected(f"{name} mismatch")
    if int(f["lease_epoch"]) != lease_epoch:
        raise CommandRejected("lease epoch is not the worker's current epoch")
    now = int(time.time()) if now is None else now
    issued, respond_by = int(f["issued_at"]), int(f["respond_by"])
    if issued > now + CLOCK_SKEW_SECS or respond_by <= issued:
        raise CommandRejected("issued in the future or empty response window")
    if now > respond_by:
        raise CommandRejected("response window has passed")
    if f["command_id"] in seen:
        raise CommandRejected("command replayed")
    seen.add(f["command_id"])
    return KIND_NAME[int(f["kind"])]
