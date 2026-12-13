"""Canonical signed-byte encodings, driven by packages/schema/layouts.json.

JSON is a transport representation only. Field values here are the vector
representation: integers as decimal strings, UUIDs as canonical strings, and
bytes32/pubkey as lowercase hex.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

SCHEMA_DIR = Path(__file__).resolve().parents[2]
LAYOUTS_PATH = SCHEMA_DIR / "layouts.json"

_INT_TYPES = {
    "u8": (1, False),
    "u16": (2, False),
    "u32": (4, False),
    "u64": (8, False),
    "i64": (8, True),
}
_SIZES = {"uuid": 16, "bytes32": 32, "pubkey": 32, **{k: v[0] for k, v in _INT_TYPES.items()}}


class WireError(ValueError):
    """A field is missing, malformed or out of range."""


@lru_cache(maxsize=1)
def layouts() -> dict:
    return json.loads(LAYOUTS_PATH.read_text())["messages"]


def message_length(message: str) -> int:
    spec = layouts()[message]
    return len(spec["domain_tag"]) + sum(_SIZES[f[1]] for f in spec["fields"])


def _encode_field(name: str, kind: str, rules: dict, value: object) -> bytes:
    if not isinstance(value, str):
        raise WireError(f"{name}: expected string, got {type(value).__name__}")
    if kind in _INT_TYPES:
        size, signed = _INT_TYPES[kind]
        if not value.lstrip("-").isdigit() or (value.startswith("-") and not signed):
            raise WireError(f"{name}: not a canonical integer")
        number = int(value)
        if str(number) != value:
            raise WireError(f"{name}: not a canonical integer")
        if "allowed" in rules and number not in rules["allowed"]:
            raise WireError(f"{name}: value {number} not allowed")
        try:
            return number.to_bytes(size, "little", signed=signed)
        except OverflowError as exc:
            raise WireError(f"{name}: out of range for {kind}") from exc
    if kind == "uuid":
        try:
            parsed = uuid.UUID(value)
        except ValueError as exc:
            raise WireError(f"{name}: invalid UUID") from exc
        if str(parsed) != value:
            raise WireError(f"{name}: UUID not in canonical lowercase form")
        return parsed.bytes
    if kind in ("bytes32", "pubkey"):
        if len(value) != 64 or value != value.lower():
            raise WireError(f"{name}: expected 64 lowercase hex characters")
        try:
            return bytes.fromhex(value)
        except ValueError as exc:
            raise WireError(f"{name}: invalid hex") from exc
    raise WireError(f"{name}: unknown type {kind}")


def encode(message: str, fields: Mapping[str, object]) -> bytes:
    """Return the canonical bytes of `message`. Rejects unknown or missing fields."""
    spec = layouts()[message]
    names = [f[0] for f in spec["fields"]]
    extra = set(fields) - set(names)
    if extra:
        raise WireError(f"unknown fields: {sorted(extra)}")
    out = bytearray(spec["domain_tag"].encode("ascii"))
    for field in spec["fields"]:
        name, kind = field[0], field[1]
        rules = field[2] if len(field) > 2 else {}
        if name not in fields:
            raise WireError(f"{name}: missing")
        out += _encode_field(name, kind, rules, fields[name])
    assert len(out) == message_length(message)
    return bytes(out)


def digest(message: str, fields: Mapping[str, object]) -> str:
    """SHA-256 of the canonical bytes, lowercase hex (used for terms_hash)."""
    return hashlib.sha256(encode(message, fields)).hexdigest()


def private_key_from_seed(seed: bytes) -> Ed25519PrivateKey:
    return Ed25519PrivateKey.from_private_bytes(seed)


def public_key_hex(key: Ed25519PrivateKey) -> str:
    return key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex()


def sign(message: str, fields: Mapping[str, object], key: Ed25519PrivateKey) -> str:
    """Pure Ed25519 (RFC 8032) signature over the canonical bytes, lowercase hex.

    The signer field must equal the key's public key.
    """
    spec = layouts()[message]
    if not spec["signed"]:
        raise WireError(f"{message} is not a signed message")
    if fields.get(spec["signer_field"]) != public_key_hex(key):
        raise WireError(f"{spec['signer_field']} does not match the signing key")
    return key.sign(encode(message, fields)).hex()


_P = 2**255 - 19
_L = 2**252 + 27742317777372353535851937790883648493
_D = -121665 * pow(121666, -1, _P) % _P
_SQRT_M1 = pow(2, (_P - 1) // 4, _P)


def _point(raw: bytes) -> tuple[int, int] | None:
    """Decode a canonical Ed25519 point, or None."""
    y = int.from_bytes(raw, "little") & (2**255 - 1)
    if len(raw) != 32 or y >= _P:
        return None
    x2 = (y * y - 1) * pow(_D * y * y + 1, -1, _P) % _P
    x = pow(x2, (_P + 3) // 8, _P)
    if (x * x - x2) % _P:
        x = x * _SQRT_M1 % _P
    if (x * x - x2) % _P:
        return None
    sign = raw[31] >> 7
    if x == 0 and sign:
        return None
    return (_P - x if x & 1 != sign else x), y


def _double(point: tuple[int, int]) -> tuple[int, int]:
    x, y = point
    k = _D * x * x * y * y % _P
    return 2 * x * y * pow(1 + k, -1, _P) % _P, (y * y + x * x) * pow(1 - k, -1, _P) % _P


def _small_order(raw: bytes) -> bool:
    """True if the encoding is not a canonical point or its order divides 8."""
    point = _point(raw)
    return point is None or _double(_double(_double(point))) == (0, 1)


def usable_public_key(key_hex: str) -> bool:
    """False for a key no honest party can hold: non-canonical or of small order."""
    try:
        return not _small_order(bytes.fromhex(key_hex))
    except ValueError:
        return False


def verify(message: str, fields: Mapping[str, object], signature_hex: str) -> bool:
    """True only if the fields encode and the signature verifies under the signer field.

    Strict: non-canonical or small-order public keys and R values are rejected,
    and S must be below the group order, matching ed25519-dalek's verify_strict.
    A small-order key would otherwise accept one constant signature for any message.
    """
    spec = layouts()[message]
    if not spec["signed"]:
        return False
    try:
        payload = encode(message, fields)
        signature = bytes.fromhex(signature_hex)
        key = bytes.fromhex(fields[spec["signer_field"]])
        if len(signature) != 64 or _small_order(key) or _small_order(signature[:32]):
            return False
        if int.from_bytes(signature[32:], "little") >= _L:
            return False
        public = Ed25519PublicKey.from_public_bytes(key)
        public.verify(signature, payload)
    except (WireError, ValueError, InvalidSignature, KeyError, TypeError):
        return False
    return True


_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def base58_encode(raw: bytes) -> str:
    number = int.from_bytes(raw, "big")
    out = ""
    while number:
        number, rem = divmod(number, 58)
        out = _B58[rem] + out
    return "1" * (len(raw) - len(raw.lstrip(b"\0"))) + out


def base58_decode(text: str) -> bytes:
    number = 0
    for char in text:
        index = _B58.find(char)
        if index < 0:
            raise WireError("invalid base58 character")
        number = number * 58 + index
    body = number.to_bytes((number.bit_length() + 7) // 8, "big")
    return b"\0" * (len(text) - len(text.lstrip("1"))) + body
