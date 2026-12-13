"""Host-generated Ed25519 worker identity.

The private key is created on the host, written with mode 0600 and never leaves
it. `worker_id` is the raw public key. A signature proves possession of this
key only; it says nothing about hardware, capacity or provider authority.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from lifeboat_schema import wire


@dataclass(frozen=True)
class Identity:
    key: Ed25519PrivateKey

    @property
    def public_hex(self) -> str:
        return wire.public_key_hex(self.key)

    @property
    def public_b58(self) -> str:
        return wire.base58_encode(bytes.fromhex(self.public_hex))

    def sign(self, message: str, fields: dict) -> str:
        return wire.sign(message, fields, self.key)


def load_or_create(path: str | Path) -> Identity:
    """Load the key at `path`, creating it with mode 0600 if absent. Refuses group/world-readable keys."""
    path = Path(path)
    if path.exists():
        mode = path.stat().st_mode & 0o777
        if mode & 0o077:
            raise PermissionError(f"{path} is accessible by other users (mode {oct(mode)})")
        seed = path.read_bytes()
        if len(seed) != 32:
            raise ValueError(f"{path} is not a 32-byte Ed25519 seed")
        return Identity(Ed25519PrivateKey.from_private_bytes(seed))
    path.parent.mkdir(parents=True, exist_ok=True)
    seed = os.urandom(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, seed)
        os.fsync(fd)
    finally:
        os.close(fd)
    return Identity(Ed25519PrivateKey.from_private_bytes(seed))
