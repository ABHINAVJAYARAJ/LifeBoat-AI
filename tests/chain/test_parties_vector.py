"""The Python encoder of LIFEBOAT_PARTIES_V1 against the escrow-side golden
vector the Rust parser is also tested on. Needs no validator."""

import json
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from lifeboat_chain import Parties
from solders.pubkey import Pubkey

VECTORS = Path(__file__).parents[2] / "programs/lifeboat_escrow/tests/parties_v1.json"


def test_parties_message_matches_the_golden_vector(monkeypatch):
    vectors = json.loads(VECTORS.read_text())
    case = next(c for c in vectors["cases"] if c["expect"] == "valid")
    f = case["fields"]
    monkeypatch.setattr("lifeboat_chain.instructions.PROGRAM_ID", Pubkey.from_bytes(bytes.fromhex(f["program_id"])))
    parties = Parties(
        *(
            Pubkey.from_bytes(bytes.fromhex(f[name]))
            for name in ("buyer_wallet", "seller_wallet", "provider_wallet", "seller_worker_id")
        )
    )
    message = parties.message(
        int(f["network_id"]),
        bytes.fromhex(f["agreement_id"]),
        bytes.fromhex(f["terms_hash"]),
        bytes.fromhex(f["signer_id"]),
    )
    assert message.hex() == case["message_hex"]
    assert len(message) == vectors["length"]
    Ed25519PublicKey.from_public_bytes(bytes.fromhex(f["signer_id"])).verify(
        bytes.fromhex(case["signature_hex"]), message
    )
