"""Assurance's receipt attack list (PR #7, tests/assurance/test_receipt_rules.py) run against the real validator.

Cases are copied from the Assurance reference model so the Compute validator is held
to the same rules (ASR-10: lease-epoch transition). Keep in sync when PR #7 lands.
"""

from __future__ import annotations

import copy
import random
import uuid

import pytest
from lifeboat_control.verification.receipts import ReceiptRejected, ReceiptValidator
from lifeboat_schema import vectors, wire

TERMS, _ = vectors.base_fields()["terms"]
BASE, _ = vectors.base_fields()["receipt"]
VERIFIER = vectors.key("verifier")
NOW = int(BASE["issued_at"]) + 1


def job(n: int) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_OID, f"job-{n}"))


def receipt(n: int, key=VERIFIER, **changes) -> dict:
    fields = {**BASE, "job_id": job(n), "sequence": str(n), "cumulative_accepted_units": str(n), **changes}
    if key is not VERIFIER and "verifier_id" not in changes:
        fields["verifier_id"] = wire.public_key_hex(key)
    return {"fields": fields, "signature": wire.sign("receipt", fields, key)}


def validator() -> ReceiptValidator:
    return ReceiptValidator(
        dict(TERMS), slot_id=BASE["slot_id"], lease_epoch=int(BASE["lease_epoch"]), clock=lambda: NOW
    )


def state(v):
    return (v.cumulative, v.sequence, frozenset(v.job_ids), v.lease_epoch)


def test_fixture_matches_vectors():
    assert BASE["terms_hash"] == wire.digest("terms", TERMS) and len(wire.encode("receipt", BASE)) == 302


def test_honest_stream_reaches_the_cap_and_no_further():
    v = validator()
    cap = int(TERMS["max_units"])
    for n in range(1, cap + 1):
        assert v.validate(receipt(n)) == n
    with pytest.raises(ReceiptRejected, match="over_cap"):
        v.validate(receipt(cap + 1))


OTHER_TERMS = {**TERMS, "rate_base_units": str(int(TERMS["rate_base_units"]) * 10)}
ATTACKS = {
    "forged signature": lambda: {"fields": receipt(4)["fields"], "signature": "00" * 64},
    "signature from another receipt": lambda: {"fields": receipt(4)["fields"], "signature": receipt(5)["signature"]},
    "signed by a non-verifier key": lambda: receipt(4, key=vectors.key("buyer")),
    "signed by the provider's worker": lambda: receipt(4, key=vectors.key("worker-seller")),
    "wrong provider": lambda: receipt(4, provider_id=vectors.uid("someone-else")),
    "wrong buyer": lambda: receipt(4, buyer_id=vectors.uid("someone-else")),
    "wrong agreement": lambda: receipt(4, agreement_id=vectors.uid("another-agreement")),
    "wrong program": lambda: receipt(4, program_id="11" * 32),
    "wrong network": lambda: receipt(4, network_id="1" if BASE["network_id"] == "0" else "0"),
    "terms with a higher rate": lambda: receipt(4, terms_hash=wire.digest("terms", OTHER_TERMS)),
    "wrong slot": lambda: receipt(4, slot_id=TERMS["future_slot_id"]),
    "stale epoch": lambda: receipt(4, lease_epoch=str(int(BASE["lease_epoch"]) - 1)),
    "future epoch": lambda: receipt(4, lease_epoch=str(int(BASE["lease_epoch"]) + 1)),
    "expired": lambda: receipt(4, expires_at=str(NOW)),
    "outlives the agreement": lambda: receipt(4, expires_at=str(int(TERMS["expires_at"]) + 1)),
    "issued in the future": lambda: receipt(4, issued_at=str(NOW + 31)),
    "duplicate job, new sequence": lambda: receipt(4, job_id=job(2)),
    "exact replay of an accepted receipt": lambda: receipt(3),
    "replay of an older receipt": lambda: receipt(1),
    "sequence gap": lambda: receipt(4, sequence="5"),
    "sequence reused": lambda: receipt(4, sequence="3"),
    "count jumps by two": lambda: receipt(4, cumulative_accepted_units="5"),
    "count jumps to the cap": lambda: receipt(4, cumulative_accepted_units=TERMS["max_units"]),
    "count does not grow": lambda: receipt(4, cumulative_accepted_units="3"),
    "count decreases": lambda: receipt(4, cumulative_accepted_units="1"),
}


@pytest.mark.parametrize("name", list(ATTACKS))
def test_attack_is_rejected_and_changes_nothing(name):
    v = validator()
    for n in (1, 2, 3):
        v.validate(receipt(n))
    before = copy.deepcopy(state(v))
    with pytest.raises(ReceiptRejected):
        v.validate(ATTACKS[name]())
    assert state(v) == before
    assert v.validate(receipt(4)) == 4


def test_failover_fences_the_old_epoch_and_keeps_accepted_work():
    v = validator()
    old = int(BASE["lease_epoch"])
    for n in (1, 2, 3):
        v.validate(receipt(n))
    in_flight = receipt(4)
    v.advance_lease(BASE["slot_id"], old + 1)
    with pytest.raises(ReceiptRejected, match="epoch"):
        v.validate(in_flight)
    with pytest.raises(ReceiptRejected, match="sequence|contiguous"):
        v.validate(receipt(1, lease_epoch=str(old + 1), job_id=job(99)))
    with pytest.raises(ReceiptRejected, match="duplicate"):
        v.validate(receipt(4, lease_epoch=str(old + 1), job_id=job(2)))
    assert v.validate(receipt(4, lease_epoch=str(old + 1))) == 4
    for bad in (old, old + 1, 0):
        with pytest.raises(ValueError):
            v.advance_lease(BASE["slot_id"], bad)


def test_random_adversarial_stream_pays_each_job_exactly_once():
    rng = random.Random(302)
    v = validator()
    epoch = int(BASE["lease_epoch"])
    honest = []
    for _ in range(4_000):
        roll = rng.random()
        if roll < 0.45 and v.cumulative < int(TERMS["max_units"]):
            item = receipt(v.cumulative + 1, lease_epoch=str(epoch))
            assert v.validate(item) == len(honest) + 1
            honest.append(item)
            continue
        if roll < 0.5:
            epoch += rng.randrange(1, 4)
            v.advance_lease(BASE["slot_id"], epoch)
            continue
        before = state(v)
        if honest and roll < 0.75:
            attempt = rng.choice(honest)
        else:
            attempt = ATTACKS[rng.choice(list(ATTACKS))]()
            fields = attempt["fields"]
            if rng.random() < 0.5:
                fields = {**fields, "lease_epoch": str(epoch)}
                if fields["verifier_id"] == TERMS["verifier_id"]:
                    attempt = {"fields": fields, "signature": wire.sign("receipt", fields, VERIFIER)}
        try:
            v.validate(attempt)
        except ReceiptRejected:
            assert state(v) == before
        else:
            assert attempt["fields"]["job_id"] == job(before[0] + 1) and int(attempt["fields"]["lease_epoch"]) == epoch
            honest.append(attempt)
    assert v.cumulative == len(v.job_ids) == v.sequence == len(honest) > 500
