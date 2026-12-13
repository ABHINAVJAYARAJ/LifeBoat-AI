import hashlib
import json

import pytest
from lifeboat_schema import vectors, wire

DOC = json.loads((vectors.VECTORS_DIR / "wire_v1.json").read_text())
EXPECTED_LENGTHS = {
    "terms": 400,
    "receipt": 302,
    "consent": 127,
    "ack": 180,
    "registration": 165,
    "heartbeat": 127,
    "enrolment": 140,
    "command": 159,
}


def test_committed_vectors_match_generator():
    for name, document in vectors.documents().items():
        assert (vectors.VECTORS_DIR / name).read_text() == vectors.render(document), name


def test_message_lengths():
    assert {m: wire.message_length(m) for m in wire.layouts()} == EXPECTED_LENGTHS


@pytest.mark.parametrize("case", DOC["cases"], ids=lambda c: c["name"])
def test_wire_case(case):
    message, fields, expect = case["message"], case["fields"], case["expect"]
    if expect == "encode_error":
        with pytest.raises(wire.WireError):
            wire.encode(message, fields)
        if case["signature_hex"]:
            assert not wire.verify(message, fields, case["signature_hex"])
        return
    payload = wire.encode(message, fields)
    assert payload.hex() == case["message_hex"]
    assert hashlib.sha256(payload).hexdigest() == case["sha256"]
    if case["signature_hex"] is None:
        return
    assert wire.verify(message, fields, case["signature_hex"]) is (expect == "valid")


def test_every_signed_field_has_a_negative_case():
    names = {c["name"] for c in DOC["cases"]}
    for message, spec in wire.layouts().items():
        for field in spec["fields"]:
            assert f"{message}/flip/{field[0]}" in names


def test_receipt_binds_terms():
    base = vectors.base_fields()
    terms, _ = base["terms"]
    receipt, _ = base["receipt"]
    assert receipt["terms_hash"] == wire.digest("terms", terms)
    changed = {**terms, "fee_rate_base_units": "3001"}
    assert wire.digest("terms", changed) != receipt["terms_hash"]


def test_sign_rejects_foreign_signer():
    receipt, _ = vectors.base_fields()["receipt"]
    with pytest.raises(wire.WireError):
        wire.sign("receipt", receipt, vectors.key("seller"))


@pytest.mark.parametrize(
    "bad",
    [
        {"lease_epoch": "08"},
        {"lease_epoch": "-1"},
        {"lease_epoch": str(2**64)},
        {"agreement_id": "NOT-A-UUID"},
        {"input_sha256": "AB" * 32},
        {"input_sha256": "ab" * 31},
        {"issued_at": 5},
        {"extra": "1"},
    ],
)
def test_malformed_fields_rejected(bad):
    receipt, _ = vectors.base_fields()["receipt"]
    with pytest.raises(wire.WireError):
        wire.encode("receipt", {**receipt, **bad})


def test_missing_field_rejected():
    receipt, _ = vectors.base_fields()["receipt"]
    receipt.pop("sequence")
    with pytest.raises(wire.WireError):
        wire.encode("receipt", receipt)


def test_base58_roundtrip():
    for raw in (bytes(32), bytes.fromhex(vectors.pub("verifier")), b"\0\0\x01" + bytes(29)):
        assert wire.base58_decode(wire.base58_encode(raw)) == raw
    # System program id: 32 zero bytes.
    assert wire.base58_encode(bytes(32)) == "1" * 32
