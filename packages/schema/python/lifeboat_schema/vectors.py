"""Deterministic golden vectors for the canonical encodings and settlement arithmetic.

Keys derive from published TEST-ONLY seeds. Never use them outside tests.
Run `python -m lifeboat_schema.vectors` to rewrite packages/schema/vectors/.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from pathlib import Path

from . import settlement, wire

VECTORS_DIR = wire.SCHEMA_DIR / "vectors"
SEED_PREFIX = "LIFEBOAT_TEST_ONLY_SEED_V1:"
NAMESPACE = uuid.UUID("6c696665-626f-4174-8000-000000000001")
T0 = 1797148800  # 2026-12-13T08:00:00Z


def seed(role: str) -> bytes:
    return hashlib.sha256((SEED_PREFIX + role).encode()).digest()


def key(role: str):
    return wire.private_key_from_seed(seed(role))


def pub(role: str) -> str:
    return wire.public_key_hex(key(role))


def uid(name: str) -> str:
    return str(uuid.uuid5(NAMESPACE, name))


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def base_fields() -> dict[str, tuple[dict[str, str], str | None]]:
    """Field values and signing role for one valid instance of every message."""
    terms = {
        "version": "1",
        "network_id": "0",
        "program_id": pub("program"),
        "agreement_id": uid("agreement"),
        "buyer_id": uid("buyer"),
        "seller_id": uid("seller"),
        "provider_id": uid("provider"),
        "current_slot_id": uid("slot-current"),
        "current_slot_epoch": "7",
        "future_slot_id": uid("slot-future"),
        "future_slot_epoch": "3",
        "mint": pub("mint"),
        "verifier_id": pub("verifier"),
        "controller_id": pub("controller"),
        "buyer_workload_sha256": sha("buyer-workload-manifest"),
        "seller_workload_sha256": sha("seller-workload-manifest"),
        "escrow_base_units": "50000000",
        "rate_base_units": "12000",
        "max_units": "1000",
        "seller_comp_base_units": "15000000",
        "fee_rate_base_units": "3000",
        "fee_cap_base_units": "3000000",
        "bond_base_units": "25000000",
        "buyer_claim_cap_base_units": "20000000",
        "seller_claim_cap_base_units": "5000000",
        "late_rate_base_units": "1000000",
        "funding_deadline": str(T0 + 60),
        "handover_deadline": str(T0 + 180),
        "resume_deadline": str(T0 + 660),
        "expires_at": str(T0 + 960),
        "dispute_window_secs": "300",
        "min_response_secs": "30",
    }
    terms_hash = wire.digest("terms", terms)
    receipt = {
        "version": "1",
        "network_id": "0",
        "program_id": terms["program_id"],
        "agreement_id": terms["agreement_id"],
        "terms_hash": terms_hash,
        "provider_id": terms["provider_id"],
        "buyer_id": terms["buyer_id"],
        "slot_id": terms["current_slot_id"],
        "lease_epoch": "8",
        "job_id": uid("job-699"),
        "input_sha256": sha("job-699-input"),
        "output_sha256": sha("job-699-output"),
        "cumulative_accepted_units": "700",
        "sequence": "700",
        "issued_at": str(T0 + 200),
        "expires_at": str(T0 + 960),
        "verifier_id": pub("verifier"),
    }
    consent = {
        "version": "1",
        "network_id": "0",
        "role": "2",
        "party_id": terms["seller_id"],
        "agreement_id": terms["agreement_id"],
        "terms_hash": terms_hash,
        "expires_at": str(T0 + 60),
        "signer_id": pub("seller"),
    }
    ack = {
        "version": "1",
        "network_id": "0",
        "kind": "2",
        "role": "1",
        "agreement_id": terms["agreement_id"],
        "terms_hash": terms_hash,
        "slot_id": terms["current_slot_id"],
        "lease_epoch": "7",
        "command_id": uid("command-stop"),
        "subject_sha256": sha("seller-checkpoint-step-40"),
        "occurred_at": str(T0 + 90),
        "signer_id": pub("worker-seller"),
    }
    enrolment = {
        "version": "1",
        "provider_id": terms["provider_id"],
        "pool_id": uid("pool"),
        "worker_id": pub("worker-seller"),
        "resource_class": "1",
        "capacity": "1",
        "not_before": str(T0 - 3600),
        "expires_at": str(T0 + 86400),
        "signer_id": pub("provider"),
    }
    command = {
        "version": "1",
        "network_id": "0",
        "kind": "2",
        "agreement_id": terms["agreement_id"],
        "terms_hash": terms_hash,
        "slot_id": terms["current_slot_id"],
        "lease_epoch": "7",
        "command_id": uid("command-stop"),
        "issued_at": str(T0 + 85),
        "respond_by": str(T0 + 115),
        "signer_id": pub("controller"),
    }
    registration = {
        "version": "1",
        "provider_id": terms["provider_id"],
        "pool_id": uid("pool"),
        "resource_class": "1",
        "capacity": "1",
        "enrolment_sha256": wire.digest("enrolment", enrolment),
        "challenge": sha("challenge"),
        "issued_at": str(T0),
        "signer_id": pub("worker-seller"),
    }
    heartbeat = {
        "version": "1",
        "slot_id": terms["current_slot_id"],
        "lease_epoch": "7",
        "sequence": "42",
        "sent_at": str(T0 + 84),
        "telemetry_sha256": sha("telemetry"),
        "signer_id": pub("worker-seller"),
    }
    return {
        "terms": (terms, None),
        "receipt": (receipt, "verifier"),
        "consent": (consent, "seller"),
        "ack": (ack, "worker-seller"),
        "registration": (registration, "worker-seller"),
        "heartbeat": (heartbeat, "worker-seller"),
        "enrolment": (enrolment, "provider"),
        "command": (command, "controller"),
    }


def _flip(kind: str, value: str) -> str:
    """Flip the lowest bit of the first encoded byte of a field value."""
    if kind == "uuid":
        raw = bytearray(uuid.UUID(value).bytes)
        raw[0] ^= 1
        return str(uuid.UUID(bytes=bytes(raw)))
    if kind in ("bytes32", "pubkey"):
        raw = bytearray(bytes.fromhex(value))
        raw[0] ^= 1
        return raw.hex()
    return str(int(value) ^ 1)


def wire_cases() -> list[dict]:
    cases: list[dict] = []
    for message, (fields, role) in base_fields().items():
        spec = wire.layouts()[message]
        payload = wire.encode(message, fields)
        signature = wire.sign(message, fields, key(role)) if role else None
        cases.append(
            {
                "name": f"{message}/valid",
                "message": message,
                "fields": fields,
                "message_hex": payload.hex(),
                "sha256": hashlib.sha256(payload).hexdigest(),
                "signature_hex": signature,
                "expect": "valid",
            }
        )
        for field in spec["fields"]:
            name, kind = field[0], field[1]
            mutated = {**fields, name: _flip(kind, fields[name])}
            try:
                mutated_hex = wire.encode(message, mutated).hex()
                expect = "invalid_signature" if signature else "valid"
            except wire.WireError:
                mutated_hex, expect = None, "encode_error"
            cases.append(
                {
                    "name": f"{message}/flip/{name}",
                    "message": message,
                    "fields": mutated,
                    "message_hex": mutated_hex,
                    "sha256": hashlib.sha256(bytes.fromhex(mutated_hex)).hexdigest() if mutated_hex else None,
                    "signature_hex": signature,
                    "expect": expect,
                }
            )
        if not signature:
            continue
        tag = spec["domain_tag"]
        wrong_tag = tag[:-1] + "2"
        foreign = key(role).sign(wrong_tag.encode() + payload[len(tag) :]).hex()
        flipped = bytearray(bytes.fromhex(signature))
        flipped[0] ^= 1
        for name, sig in (("wrong_domain_tag", foreign), ("flipped_signature", flipped.hex())):
            cases.append(
                {
                    "name": f"{message}/{name}",
                    "message": message,
                    "fields": fields,
                    "message_hex": payload.hex(),
                    "sha256": hashlib.sha256(payload).hexdigest(),
                    "signature_hex": sig,
                    "expect": "invalid_signature",
                }
            )
        if any(f[0] == "network_id" for f in spec["fields"]):
            cases.append(
                {
                    "name": f"{message}/unassigned_network",
                    "message": message,
                    "fields": {**fields, "network_id": "2"},
                    "message_hex": None,
                    "sha256": None,
                    "signature_hex": signature,
                    "expect": "encode_error",
                }
            )
    return cases


DEMO_TERMS = {
    "escrow": 50_000_000,
    "rate": 12_000,
    "max_units": 1_000,
    "seller_comp": 15_000_000,
    "fee_rate": 3_000,
    "fee_cap": 3_000_000,
}


def settlement_cases() -> list[dict]:
    paths = [
        ("abort_before_interruption", 0, False, False),
        ("interrupted_handover_failed_seller_resumed", 0, True, True),
        ("interrupted_handover_failed_seller_not_resumed", 0, True, False),
        ("one_unit_resumed", 1, True, True),
        ("700_resumed", 700, True, True),
        ("700_not_resumed", 700, True, False),
        ("1000_resumed", 1000, True, True),
        ("1000_not_resumed", 1000, True, False),
        ("over_cap_rejected", 1001, True, True),
        ("units_without_interruption_rejected", 5, False, False),
        ("resume_without_interruption_rejected", 0, False, True),
    ]
    capped = {**DEMO_TERMS, "fee_rate": 5_000}
    underfunded = {**DEMO_TERMS, "escrow": 29_999_999}
    cases = []
    for terms, prefix, rows in (
        (DEMO_TERMS, "demo", paths),
        (capped, "fee_cap", [("700_resumed_fee_capped", 700, True, True), ("500_resumed_below_cap", 500, True, True)]),
        (underfunded, "underfunded", [("escrow_below_obligations_rejected", 0, False, False)]),
    ):
        for name, accepted, interrupted, resumed in rows:
            case = {
                "name": f"{prefix}/{name}",
                "terms": {k: str(v) for k, v in terms.items()},
                "accepted": str(accepted),
                "interrupted": interrupted,
                "resumed": resumed,
            }
            try:
                out = settlement.settle(
                    settlement.SettlementTerms(**terms),
                    accepted=accepted,
                    interrupted=interrupted,
                    resumed=resumed,
                )
                case["expect"] = {
                    "provider": str(out.provider),
                    "seller": str(out.seller),
                    "fee": str(out.fee),
                    "refund": str(out.refund),
                }
            except settlement.TermsError:
                case["expect"] = "error"
            cases.append(case)
    return cases


def documents() -> dict[str, dict]:
    roles = ["program", "mint", "verifier", "seller", "worker-seller", "provider", "controller"]
    header = {
        "warning": "TEST-ONLY keys derived from published seeds. Receipt approved for G1; others proposed.",
        "generator": "python -m lifeboat_schema.vectors",
    }
    return {
        "wire_v1.json": {
            **header,
            "seed_derivation": f'seed = SHA-256("{SEED_PREFIX}" + role); UUIDs are uuid5 of fixed names',
            "keys": {r: {"seed_hex": seed(r).hex(), "public_key_hex": pub(r)} for r in roles},
            "cases": wire_cases(),
        },
        "settlement_v1.json": {**header, "cases": settlement_cases()},
    }


def render(document: dict) -> str:
    return json.dumps(document, indent=2) + "\n"


def main(directory: Path = VECTORS_DIR) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for name, document in documents().items():
        (directory / name).write_text(render(document))


if __name__ == "__main__":
    main()
