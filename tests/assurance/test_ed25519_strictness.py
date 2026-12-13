"""ASR-01: do the three reference verifiers agree on Ed25519 edge cases?

Decision 5 of the G1 approval asks for strict signature validation. The golden
vectors contain only honestly generated signatures, so they cannot show a
difference between a strict verifier and a permissive one. These cases can.

Measured here: Rust (`verify_strict`) and Node 24 (OpenSSL 3.5) reject small-order
public keys; Python `cryptography` 51 (OpenSSL 4.1) accepts them. Nothing in the
repository pins that behaviour, so each verifier is tested on its own.
"""

from __future__ import annotations

import base64
import time

import pytest
from lifeboat_schema import vectors, wire

from ..conftest import AUTH
from ..test_control_api import PROVIDER_ID, PROVIDER_KEY, add_provider, iso
from .conftest import finding

L = 2**252 + 27742317777372353535851937790883648493  # order of the Ed25519 base point
IDENTITY = bytes([1]) + bytes(31)  # the neutral element: a public key with no private key
IDENTITY_NON_CANONICAL = bytes.fromhex("ee" + "ff" * 30 + "7f")  # y = p + 1, the same point
ORDER_TWO = bytes.fromhex("ec" + "ff" * 30 + "7f")  # y = -1
# R = identity, S = 0 satisfies [S]B = R + [k]A for every message when A is the identity.
KEYLESS_SIGNATURE = IDENTITY + bytes(32)


def heartbeat_fields(signer: bytes, sequence: int = 1) -> dict[str, str]:
    return {
        "version": "1",
        "slot_id": vectors.uid("slot-current"),
        "lease_epoch": "7",
        "sequence": str(sequence),
        "sent_at": str(vectors.T0),
        "telemetry_sha256": vectors.sha("telemetry"),
        "signer_id": signer.hex(),
    }


def honest():
    key = vectors.key("worker-seller")
    fields = heartbeat_fields(bytes.fromhex(wire.public_key_hex(key)))
    return fields, bytes.fromhex(wire.sign("heartbeat", fields, key))


def cases() -> dict[str, tuple[dict[str, str], bytes, bool]]:
    """name -> (fields, signature, whether a strict RFC 8032 verifier accepts)."""
    fields, signature = honest()
    s = int.from_bytes(signature[32:], "little")
    # A permissive verifier accepts this signature for about half of all messages; find one if it does.
    order_two = next(
        (
            f
            for f in (heartbeat_fields(ORDER_TWO, n) for n in range(1, 64))
            if wire.verify("heartbeat", f, KEYLESS_SIGNATURE.hex())
        ),
        heartbeat_fields(ORDER_TWO, 1),
    )
    return {
        "honest": (fields, signature, True),
        "non_canonical_s": (fields, signature[:32] + (s + L).to_bytes(32, "little"), False),
        "identity_key_any_message": (heartbeat_fields(IDENTITY), KEYLESS_SIGNATURE, False),
        "identity_key_non_canonical_encoding": (heartbeat_fields(IDENTITY_NON_CANONICAL), KEYLESS_SIGNATURE, False),
        "order_two_key": (order_two, KEYLESS_SIGNATURE, False),
    }


CASES = cases()
PERMISSIVE = ["identity_key_any_message", "identity_key_non_canonical_encoding", "order_two_key"]
ASR01 = finding(
    "ASR-01", "the Python verifier accepts small-order public keys; the Rust and Node verifiers reject them"
)


def marked(name):
    return pytest.param(name, marks=ASR01) if name in PERMISSIVE else name


@pytest.mark.parametrize("name", [marked(n) for n in CASES])
def test_python_verifier_is_strict(name):
    fields, signature, strict_accepts = CASES[name]
    assert wire.verify("heartbeat", fields, signature.hex()) is strict_accepts


@pytest.mark.parametrize("name", list(CASES))
def test_typescript_verifier_is_strict(name, ts_oracle):
    fields, signature, strict_accepts = CASES[name]
    request = {"op": "verify", "message": "heartbeat", "fields": fields, "signature": signature.hex()}
    assert ts_oracle([request]) == [strict_accepts]


@pytest.mark.parametrize("name", list(CASES))
def test_rust_verifier_is_strict(name, rust_oracle):
    fields, signature, strict_accepts = CASES[name]
    request = {
        "op": "verify",
        "public_key": fields["signer_id"],
        "message": wire.encode("heartbeat", fields).hex(),
        "signature": signature.hex(),
    }
    assert rust_oracle([request]) == [{"valid": strict_accepts}]


@pytest.mark.parametrize("name", [marked(n) for n in CASES])
def test_three_verifiers_agree(name, rust_oracle, ts_oracle):
    """A signature that one component accepts and another rejects is a settlement dispute waiting to happen."""
    fields, signature, _ = CASES[name]
    python = wire.verify("heartbeat", fields, signature.hex())
    typescript = ts_oracle([{"op": "verify", "message": "heartbeat", "fields": fields, "signature": signature.hex()}])
    rust = rust_oracle(
        [
            {
                "op": "verify",
                "public_key": fields["signer_id"],
                "message": wire.encode("heartbeat", fields).hex(),
                "signature": signature.hex(),
            }
        ]
    )
    assert [python, typescript[0], rust[0]["valid"]] == [python] * 3


def test_keyless_signature_verifies_for_every_message_in_python():
    """Evidence for ASR-01: under the identity key one fixed signature verifies for any content."""
    accepted = sum(
        wire.verify("heartbeat", heartbeat_fields(IDENTITY, n), KEYLESS_SIGNATURE.hex()) for n in range(1, 201)
    )
    if accepted != 200:
        pytest.fail(f"ASR-01 may be fixed: {accepted}/200 accepted; update the finding")


SMALL_ORDER_B58 = wire.base58_encode(IDENTITY)


@ASR01
def test_a_small_order_provider_key_is_refused(client):
    """With this key on file, anyone can issue enrolment grants for the provider."""
    body = {"provider_id": PROVIDER_ID, "signer_id": SMALL_ORDER_B58}
    assert client.post("/providers", headers=AUTH, json=body).status_code in (403, 422)


@ASR01
def test_grants_cannot_be_forged_under_a_small_order_provider_key(client):
    """Impact: no private key is used below, yet a worker identity ends up registered and heartbeating."""
    client.post("/providers", headers=AUTH, json={"provider_id": PROVIDER_ID, "signer_id": SMALL_ORDER_B58})
    now = int(time.time())
    keyless = base64.b64encode(KEYLESS_SIGNATURE).decode()
    grant = {
        "provider_id": PROVIDER_ID,
        "pool_id": vectors.uid("pool"),
        "worker_id": SMALL_ORDER_B58,
        "resource_class": "gpu",
        "capacity": 4096,
        "not_before": iso(now - 60),
        "expires_at": iso(now + 3600),
        "signer_id": SMALL_ORDER_B58,
        "signature": keyless,
    }
    challenge = client.post("/nodes/challenge", json=grant)
    register = {
        "enrolment": grant,
        "challenge": challenge.json().get("challenge", "00" * 32),
        "issued_at": iso(now),
        "signer_id": SMALL_ORDER_B58,
        "signature": keyless,
    }
    registered = client.post("/nodes/register", json=register)
    beat = {
        "slot_id": None,
        "lease_epoch": 0,
        "sequence": 1,
        "sent_at": iso(now),
        "telemetry": {"gpu_util": 99},
        "signer_id": SMALL_ORDER_B58,
        "signature": keyless,
    }
    heartbeat = client.post(f"/nodes/{SMALL_ORDER_B58}/heartbeat", json=beat)
    assert (challenge.status_code, registered.status_code, heartbeat.status_code) == (403, 403, 403)


@ASR01
def test_a_provider_cannot_enrol_a_small_order_worker_key(client):
    """An honest provider key, but the worker identity it names is one anyone can speak for."""
    add_provider(client)

    now = int(time.time())
    fields = {
        "version": "1",
        "provider_id": PROVIDER_ID,
        "pool_id": vectors.uid("pool"),
        "worker_id": IDENTITY.hex(),
        "resource_class": "1",
        "capacity": "1",
        "not_before": str(now - 60),
        "expires_at": str(now + 3600),
        "signer_id": wire.public_key_hex(PROVIDER_KEY),
    }
    grant = {
        "provider_id": PROVIDER_ID,
        "pool_id": fields["pool_id"],
        "worker_id": SMALL_ORDER_B58,
        "resource_class": "cpu",
        "capacity": 1,
        "not_before": iso(now - 60),
        "expires_at": iso(now + 3600),
        "signer_id": wire.base58_encode(bytes.fromhex(fields["signer_id"])),
        "signature": base64.b64encode(bytes.fromhex(wire.sign("enrolment", fields, PROVIDER_KEY))).decode(),
    }
    assert client.post("/nodes/challenge", json=grant).status_code == 403
