"""Adversarial receipt cases (release gate 2) against the reference acceptance model.

What this proves: the rule set in receipt_rules.py rejects every listed attack and
never changes state on a rejection. What it does not prove: that the Compute verifier
or the escrow program implement these rules. Neither exists yet; `ATTACKS` is the
case list they must be run against.
"""

from __future__ import annotations

import copy
import random
import uuid

import pytest
from lifeboat_schema import vectors, wire
from lifeboat_schema.settlement import SettlementTerms, settle

from .receipt_rules import ReceiptLedger, Rejected

TERMS, _ = vectors.base_fields()["terms"]
BASE, _ = vectors.base_fields()["receipt"]
VERIFIER = vectors.key("verifier")
NOW = int(BASE["issued_at"]) + 1


def job(n: int) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_OID, f"job-{n}"))


def receipt(n: int, key=VERIFIER, **changes) -> tuple[dict, str]:
    """The honest receipt for the n-th accepted job, then `changes`, signed by `key`."""
    fields = {**BASE, "job_id": job(n), "sequence": str(n), "cumulative_accepted_units": str(n), **changes}
    if key is not VERIFIER and "verifier_id" not in changes:
        fields["verifier_id"] = wire.public_key_hex(key)
    return fields, wire.sign("receipt", fields, key)


def ledger() -> ReceiptLedger:
    return ReceiptLedger(dict(TERMS), BASE["slot_id"], int(BASE["lease_epoch"]))


def test_fixture_is_consistent_with_the_committed_vectors():
    assert wire.public_key_hex(VERIFIER) == TERMS["verifier_id"] == BASE["verifier_id"]
    assert BASE["terms_hash"] == wire.digest("terms", TERMS)
    assert len(wire.encode("receipt", BASE)) == 302


def test_honest_stream_reaches_the_cap_and_no_further():
    book = ledger()
    cap = int(TERMS["max_units"])
    for n in range(1, cap + 1):
        assert book.accept(*receipt(n), NOW) == n
    with pytest.raises(Rejected, match="cap"):
        book.accept(*receipt(cap + 1), NOW)
    assert book.settle() == cap


OTHER_TERMS = {**TERMS, "rate_base_units": str(int(TERMS["rate_base_units"]) * 10)}
ATTACKS = {
    "forged signature": lambda: (receipt(4)[0], "00" * 64),
    "signature from another receipt": lambda: (receipt(4)[0], receipt(5)[1]),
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
    book = ledger()
    for n in (1, 2, 3):
        book.accept(*receipt(n), NOW)
    before = copy.deepcopy(book)
    fields, signature = ATTACKS[name]()
    with pytest.raises(Rejected):
        book.accept(fields, signature, NOW)
    assert book == before
    assert book.accept(*receipt(4), NOW) == 4, "an honest receipt is still accepted afterwards"


def test_failover_fences_the_old_epoch_and_keeps_accepted_work():
    """Decision 5: safe lease-epoch transition. Work accepted before the failover stays paid once."""
    book = ledger()
    old = int(BASE["lease_epoch"])
    for n in (1, 2, 3):
        book.accept(*receipt(n), NOW)
    in_flight = receipt(4)  # signed under the old epoch, delivered after the failover
    book.advance_epoch(old + 1)
    with pytest.raises(Rejected, match="epoch"):
        book.accept(*in_flight, NOW)
    with pytest.raises(Rejected, match="sequence|count"):  # the new worker may not restart the count
        book.accept(*receipt(1, lease_epoch=str(old + 1), job_id=job(99)), NOW)
    with pytest.raises(Rejected, match="job"):  # nor redo a job that was already paid
        book.accept(*receipt(4, lease_epoch=str(old + 1), job_id=job(2)), NOW)
    assert book.accept(*receipt(4, lease_epoch=str(old + 1)), NOW) == 4
    for bad in (old, old + 1, 0):
        with pytest.raises(Rejected):
            book.advance_epoch(bad)


def test_settlement_closes_the_ledger():
    book = ledger()
    book.accept(*receipt(1), NOW)
    assert book.settle() == 1
    with pytest.raises(Rejected):
        book.settle()
    with pytest.raises(Rejected):
        book.accept(*receipt(2), NOW)


def test_random_adversarial_stream_pays_each_job_exactly_once():
    """Honest receipts interleaved with replays, attacks and failovers: payable = unique accepted jobs."""
    rng = random.Random(302)
    book = ledger()
    epoch = int(BASE["lease_epoch"])
    honest_sent: list[tuple[dict, str]] = []
    for _ in range(4_000):
        roll = rng.random()
        if roll < 0.45 and book.accepted < int(TERMS["max_units"]):
            item = receipt(book.accepted + 1, lease_epoch=str(epoch))
            assert book.accept(*item, NOW) == len(honest_sent) + 1
            honest_sent.append(item)
            continue
        if roll < 0.5:
            epoch += rng.randrange(1, 4)
            book.advance_epoch(epoch)
            continue
        before = (book.accepted, book.sequence, len(book.jobs))
        if honest_sent and roll < 0.75:
            attempt = rng.choice(honest_sent)
        else:
            fields, signature = ATTACKS[rng.choice(list(ATTACKS))]()
            fields = {**fields, "lease_epoch": str(epoch)} if rng.random() < 0.5 else fields
            attempt = (
                fields,
                wire.sign("receipt", fields, VERIFIER) if fields["verifier_id"] == TERMS["verifier_id"] else signature,
            )
        try:
            book.accept(*attempt, NOW)
        except Rejected:
            assert (book.accepted, book.sequence, len(book.jobs)) == before
        else:
            # Only the genuinely next honest receipt may get through.
            assert attempt[0]["job_id"] == job(before[0] + 1) and int(attempt[0]["lease_epoch"]) == epoch
            honest_sent.append(attempt)
    assert book.accepted == len(book.jobs) == book.sequence == len(honest_sent) > 500
    terms = SettlementTerms(
        escrow=int(TERMS["escrow_base_units"]),
        rate=int(TERMS["rate_base_units"]),
        max_units=int(TERMS["max_units"]),
        seller_comp=int(TERMS["seller_comp_base_units"]),
        fee_rate=int(TERMS["fee_rate_base_units"]),
        fee_cap=int(TERMS["fee_cap_base_units"]),
    )
    result = settle(terms, accepted=book.settle(), interrupted=True, resumed=True)
    assert result.provider == len(honest_sent) * terms.rate and result.total == terms.escrow
