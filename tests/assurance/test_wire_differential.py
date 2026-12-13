"""Do the Python and TypeScript encoders agree on hostile field values?

The golden vectors fix the agreed bytes for well-formed input. These cases ask
whether both encoders reject the same malformed input, because a value that one
side encodes and the other refuses cannot be verified on both sides.
"""

from __future__ import annotations

import pytest
from lifeboat_schema import vectors, wire

from .conftest import finding

HOSTILE_INTS = ["", " 1", "1 ", "+1", "-0", "01", "1_0", "1e3", "0x10", "1.0", "٥", "１", "²", "-1", str(2**64), "\n1"]
HOSTILE_HEX = [
    "ab" * 31 + "  ",
    "ab" * 31 + "\n\n",
    "AB" * 32,
    "ab" * 31 + "a",
    "ab" * 33,
    "ab" * 31 + "zz",
    "ab" * 31 + "ａ",
]
HOSTILE_UUIDS = [
    "{" + vectors.uid("slot-current") + "}",
    vectors.uid("slot-current").upper(),
    vectors.uid("slot-current").replace("-", ""),
    "urn:uuid:" + vectors.uid("slot-current"),
    vectors.uid("slot-current") + "\n",
]


def python_encode(message, fields):
    """hex, None for a clean rejection, or the name of an unexpected exception."""
    try:
        return wire.encode(message, fields).hex()
    except wire.WireError:
        return None
    except Exception as exc:  # noqa: BLE001 - the point is to see what leaks
        return type(exc).__name__


def mutations():
    out = []
    for message, (fields, _) in vectors.base_fields().items():
        for name, kind, *_ in wire.layouts()[message]["fields"]:
            pool = HOSTILE_INTS if kind in ("u8", "u16", "u32", "u64", "i64") else HOSTILE_UUIDS
            pool = HOSTILE_HEX if kind in ("bytes32", "pubkey") else pool
            out += [(message, name, {**fields, name: value}) for value in pool]
    return out


def test_encoders_agree_on_hostile_fields(ts_oracle):
    cases = mutations()
    assert len(cases) > 400
    typescript = ts_oracle([{"op": "encode", "message": m, "fields": f} for m, _, f in cases])
    python = [python_encode(m, f) for m, _, f in cases]
    differ = [(m, n, f[n], p, t) for (m, n, f), p, t in zip(cases, python, typescript, strict=True) if p != t]
    # No value is encoded by one side and refused by the other. The only differences
    # are Python raising the wrong exception type (ASR-07), which is still a refusal.
    assert [d for d in differ if d[3] not in ("AssertionError", "ValueError") or d[4] is not None] == []


@finding("ASR-07", "hex fields containing whitespace raise AssertionError instead of WireError in Python")
def test_python_encoder_rejects_whitespace_hex_cleanly():
    fields, _ = vectors.base_fields()["heartbeat"]
    assert python_encode("heartbeat", {**fields, "telemetry_sha256": "ab" * 31 + "  "}) is None


@finding("ASR-07", "non-decimal Unicode digits raise ValueError instead of WireError in Python")
def test_python_encoder_rejects_unicode_digits_cleanly():
    fields, _ = vectors.base_fields()["heartbeat"]
    assert python_encode("heartbeat", {**fields, "sequence": "²"}) is None


@finding("ASR-07", "wire.verify raises instead of returning False")
def test_python_verify_never_raises_on_malformed_fields():
    fields, signature = vectors.base_fields()["heartbeat"][0], "00" * 64
    assert wire.verify("heartbeat", {**fields, "telemetry_sha256": "ab" * 31 + "  "}, signature) is False


@pytest.mark.parametrize("message", ["terms", "receipt", "consent", "ack", "registration", "heartbeat"])
def test_domain_tags_cannot_be_confused(message):
    """A signature for one message type must never verify as another: no tag is a prefix of another."""
    tags = {m: spec["domain_tag"] for m, spec in wire.layouts().items()}
    lengths = {m: wire.message_length(m) for m in tags}
    for other, tag in tags.items():
        if other != message:
            assert not tag.startswith(tags[message]) and not tags[message].startswith(tag)
    assert len(set(tags.values())) == len(tags)
    assert lengths[message] == len(wire.encode(message, vectors.base_fields()[message][0]))
