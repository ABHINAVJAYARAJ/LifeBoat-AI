"""Signed acknowledgements (layout `ack`, docs/worker-protocol.md)."""

from __future__ import annotations

import base64
import time
from datetime import datetime, timezone

from lifeboat_schema import wire

from .identity import Identity

KIND = {"checkpoint": 1, "stop": 2, "revoke": 3, "isolation": 4, "resume": 5}
ROLE = {"worker": 1, "provider": 2}
KIND_NAME = {v: k for k, v in KIND.items()}
ROLE_NAME = {v: k for k, v in ROLE.items()}


class AckRejected(ValueError):
    pass


def build(
    identity: Identity,
    *,
    kind: str,
    role: str,
    terms: dict,
    slot_id: str,
    lease_epoch: int,
    command_id: str,
    subject_sha256: str,
    occurred_at: int | None = None,
) -> dict:
    fields = {
        "version": "1",
        "network_id": terms["network_id"],
        "kind": str(KIND[kind]),
        "role": str(ROLE[role]),
        "agreement_id": terms["agreement_id"],
        "terms_hash": wire.digest("terms", terms),
        "slot_id": slot_id,
        "lease_epoch": str(lease_epoch),
        "command_id": command_id,
        "subject_sha256": subject_sha256,
        "occurred_at": str(int(time.time()) if occurred_at is None else occurred_at),
        "signer_id": identity.public_hex,
    }
    return {"fields": fields, "signature": identity.sign("ack", fields)}


def verify(
    ack: dict,
    *,
    terms: dict,
    signer_hex: str,
    kind: str,
    slot_id: str,
    lease_epoch: int,
    command_id: str | None = None,
    subject_sha256: str | None = None,
) -> None:
    """Raise AckRejected unless `ack` is a valid signature by `signer_hex` for exactly these terms and command."""
    f = ack.get("fields", {})
    expect = {
        "network_id": terms["network_id"],
        "agreement_id": terms["agreement_id"],
        "terms_hash": wire.digest("terms", terms),
        "kind": str(KIND[kind]),
        "slot_id": slot_id,
        "lease_epoch": str(lease_epoch),
        "signer_id": signer_hex,
    }
    if command_id is not None:
        expect["command_id"] = command_id
    if subject_sha256 is not None:
        expect["subject_sha256"] = subject_sha256
    for name, value in expect.items():
        if f.get(name) != value:
            raise AckRejected(f"{name} mismatch")
    if not wire.verify("ack", f, ack.get("signature", "")):
        raise AckRejected("signature invalid")


def to_api(ack: dict) -> dict:
    """Transport form (models.Ack): base58 keys, base64 signature, ISO timestamps."""
    f = ack["fields"]
    return {
        "kind": KIND_NAME[int(f["kind"])],
        "role": ROLE_NAME[int(f["role"])],
        "agreement_id": f["agreement_id"],
        "terms_hash": f["terms_hash"],
        "slot_id": f["slot_id"],
        "lease_epoch": int(f["lease_epoch"]),
        "command_id": f["command_id"],
        "subject_sha256": f["subject_sha256"],
        "occurred_at": datetime.fromtimestamp(int(f["occurred_at"]), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "signer_id": wire.base58_encode(bytes.fromhex(f["signer_id"])),
        "signature": base64.b64encode(bytes.fromhex(ack["signature"])).decode(),
    }
