"""Control-plane client for registration and signed heartbeats.

Transport is pluggable so tests can pass FastAPI's TestClient; the default uses
the standard library over HTTP(S). Registration fields follow the foundation
contract; registration carries a provider-signed enrolment grant; the worker never
holds the control plane's admin token.
"""

from __future__ import annotations

import base64
import hashlib
import json
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

from lifeboat_schema import wire

from .identity import Identity

NIL_UUID = "00000000-0000-0000-0000-000000000000"
RESOURCE_CLASS_CODE = {"cpu": "1", "gpu": "2"}


class ControlPlaneError(Exception):
    def __init__(self, status: int, detail):
        super().__init__(f"{status}: {detail}")
        self.status, self.detail = status, detail


def telemetry_sha256(telemetry: dict) -> str:
    """SHA-256 of the telemetry JSON, sorted keys, no insignificant whitespace (docs/worker-protocol.md)."""
    text = json.dumps(telemetry, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(text.encode()).hexdigest()


def _unix(iso: str) -> int:
    return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp())


def enrolment_fields(grant: dict) -> dict:
    """Canonical `enrolment` fields from the API form of a provider grant."""
    return {
        "version": "1",
        "provider_id": grant["provider_id"],
        "pool_id": grant["pool_id"],
        "worker_id": wire.base58_decode(grant["worker_id"]).hex(),
        "resource_class": RESOURCE_CLASS_CODE[grant["resource_class"]],
        "capacity": str(grant["capacity"]),
        "not_before": str(_unix(grant["not_before"])),
        "expires_at": str(_unix(grant["expires_at"])),
        "signer_id": wire.base58_decode(grant["signer_id"]).hex(),
    }


def sign_enrolment(
    provider_key,
    *,
    provider_id: str,
    pool_id: str,
    worker_id_hex: str,
    resource_class: str,
    capacity: int,
    not_before: int,
    expires_at: int,
) -> dict:
    """Provider-side: sign a grant authorising one worker key for one pool. Returns the API form."""
    fields = {
        "version": "1",
        "provider_id": provider_id,
        "pool_id": pool_id,
        "worker_id": worker_id_hex,
        "resource_class": RESOURCE_CLASS_CODE[resource_class],
        "capacity": str(capacity),
        "not_before": str(not_before),
        "expires_at": str(expires_at),
        "signer_id": wire.public_key_hex(provider_key),
    }
    signature = wire.sign("enrolment", fields, provider_key)
    return {
        "provider_id": provider_id,
        "pool_id": pool_id,
        "worker_id": wire.base58_encode(bytes.fromhex(worker_id_hex)),
        "resource_class": resource_class,
        "capacity": capacity,
        "not_before": _iso(not_before),
        "expires_at": _iso(expires_at),
        "signer_id": wire.base58_encode(bytes.fromhex(fields["signer_id"])),
        "signature": base64.b64encode(bytes.fromhex(signature)).decode(),
    }


def _iso(ts: int) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def urllib_transport(base_url: str, timeout: float = 5.0):
    def post(path: str, body: dict, headers: dict) -> tuple[int, dict]:
        req = urllib.request.Request(
            base_url.rstrip("/") + path,
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json", **headers},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as exc:
            try:
                return exc.code, json.loads(exc.read() or b"{}")
            except ValueError:
                return exc.code, {}

    return post


class ControlPlaneClient:
    def __init__(self, transport, clock=time.time):
        self.post, self.clock = transport, clock
        self._last_sequence = 0

    def _call(self, path: str, body: dict) -> dict:
        status, doc = self.post(path, body, {})
        if status >= 300:
            raise ControlPlaneError(status, doc.get("detail", doc))
        return doc

    def register(self, identity: Identity, enrolment: dict) -> dict:
        """Challenge-response registration under a provider-signed enrolment grant (API form).

        The grant fixes provider, pool, resource class and capacity; the worker
        signs them together with the grant digest and the one-time challenge.
        """
        if wire.base58_decode(enrolment["worker_id"]).hex() != identity.public_hex:
            raise ValueError("enrolment grant was issued for a different worker key")
        grant = enrolment_fields(enrolment)
        challenge = self._call("/nodes/challenge", enrolment)["challenge"]
        issued_at = int(self.clock())
        fields = {
            "version": "1",
            "provider_id": grant["provider_id"],
            "pool_id": grant["pool_id"],
            "resource_class": grant["resource_class"],
            "capacity": grant["capacity"],
            "enrolment_sha256": wire.digest("enrolment", grant),
            "challenge": challenge,
            "issued_at": str(issued_at),
            "signer_id": identity.public_hex,
        }
        signature = base64.b64encode(bytes.fromhex(identity.sign("registration", fields))).decode()
        return self._call(
            "/nodes/register",
            {
                "enrolment": enrolment,
                "challenge": challenge,
                "issued_at": _iso(issued_at),
                "signer_id": identity.public_b58,
                "signature": signature,
            },
        )

    def next_sequence(self) -> int:
        """Strictly increasing across restarts on a sane clock (microseconds), and within a process."""
        seq = max(self._last_sequence + 1, int(self.clock() * 1_000_000))
        self._last_sequence = seq
        return seq

    def heartbeat(self, identity: Identity, *, slot_id: str | None, lease_epoch: int, telemetry: dict) -> dict:
        sent_at = int(self.clock())
        seq = self.next_sequence()
        fields = {
            "version": "1",
            "slot_id": slot_id or NIL_UUID,
            "lease_epoch": str(lease_epoch),
            "sequence": str(seq),
            "sent_at": str(sent_at),
            "telemetry_sha256": telemetry_sha256(telemetry),
            "signer_id": identity.public_hex,
        }
        signature = identity.sign("heartbeat", fields)
        return self._call(
            f"/nodes/{identity.public_b58}/heartbeat",
            {
                "slot_id": slot_id,
                "lease_epoch": lease_epoch,
                "sequence": seq,
                "sent_at": _iso(sent_at),
                "telemetry": telemetry,
                "signer_id": identity.public_b58,
                "signature": base64.b64encode(bytes.fromhex(signature)).decode(),
            },
        )
