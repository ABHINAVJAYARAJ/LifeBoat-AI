"""The saga driven over the API by signed evidence only (apps/control/lifeboat_control/orchestrator.py)."""

import sqlite3
import time
import uuid

import pytest
from lifeboat_control.orchestrator import provider_seen_at
from lifeboat_control.store import Store
from lifeboat_schema import receipts, vectors, wire
from lifeboat_schema.collateral import Cause, StepEvidence, attribute
from lifeboat_schema.receipts import MeterState

from .conftest import AUTH
from .test_control_api import KEY as WORKER
from .test_control_api import PROVIDER_ID, PROVIDER_KEY, b64, iso, new_run, registration

BUYER, SELLER, VERIFIER = vectors.key("buyer"), vectors.key("seller"), vectors.key("verifier")
BUYER_ID, SELLER_ID = vectors.uid("buyer"), vectors.uid("seller")
NIL = "00" * 32
TERMS = vectors.base_fields()["terms"][0]


def pub(key):
    return wire.public_key_hex(key)


def b58(hex_key):
    return wire.base58_encode(bytes.fromhex(hex_key))


def terms_fields(agreement="agreement", bonded=False, **changes):
    now = int(time.time())
    fields = {
        **TERMS,
        "agreement_id": vectors.uid(agreement),
        "buyer_id": BUYER_ID,
        "seller_id": SELLER_ID,
        "provider_id": PROVIDER_ID,
        "verifier_id": pub(VERIFIER),
        "bond_base_units": "25000000" if bonded else "0",
        "buyer_claim_cap_base_units": "20000000" if bonded else "0",
        "seller_claim_cap_base_units": "5000000" if bonded else "0",
        "late_rate_base_units": "1000000" if bonded else "0",
        "funding_deadline": str(now + 100),
        "handover_deadline": str(now + 200),
        "resume_deadline": str(now + 300),
        "expires_at": str(now + 400),
        **changes,
    }
    return fields


def terms_body(f):
    body = dict(f)
    for name in ("program_id", "mint", "verifier_id", "controller_id"):
        body[name] = b58(f[name])
    for name in ("funding_deadline", "handover_deadline", "resume_deadline", "expires_at"):
        body[name] = iso(int(f[name]))
    for name in ("version", "network_id", "current_slot_epoch", "future_slot_epoch", "max_units"):
        body[name] = int(f[name])
    body["dispute_window_secs"], body["min_response_secs"] = int(f["dispute_window_secs"]), int(f["min_response_secs"])
    return body


def consent(f, role, key, party, **changes):
    fields = {
        "version": "1",
        "network_id": f["network_id"],
        "role": {"buyer": "1", "seller": "2", "provider": "3"}[role],
        "party_id": party,
        "agreement_id": f["agreement_id"],
        "terms_hash": wire.digest("terms", f),
        "expires_at": f["expires_at"],
        "signer_id": pub(key),
        **changes,
    }
    return {
        "role": role,
        "party_id": fields["party_id"],
        "agreement_id": fields["agreement_id"],
        "terms_hash": fields["terms_hash"],
        "expires_at": iso(int(fields["expires_at"])),
        "signer_id": b58(fields["signer_id"]),
        "signature": b64(wire.sign("consent", fields, key)),
    }


def consents(f):
    return [
        consent(f, "buyer", BUYER, BUYER_ID),
        consent(f, "seller", SELLER, SELLER_ID),
        consent(f, "provider", PROVIDER_KEY, PROVIDER_ID),
    ]


ACK = {
    "checkpoint.verified": ("checkpoint", "worker"),
    "workload.interrupted": ("stop", "worker"),
    "lease.revoked": ("revoke", "provider"),
    "isolation.confirmed": ("isolation", "provider"),
    "workload.resumed": ("resume", "worker"),
}


def ack(f, event, key=None, **changes):
    kind, role = ACK[event]
    key = key or (WORKER if role == "worker" else PROVIDER_KEY)
    resume = kind == "resume"
    fields = {
        "version": "1",
        "network_id": f["network_id"],
        "kind": str(["checkpoint", "stop", "revoke", "isolation", "resume"].index(kind) + 1),
        "role": "1" if role == "worker" else "2",
        "agreement_id": f["agreement_id"],
        "terms_hash": wire.digest("terms", f),
        "slot_id": f["future_slot_id"] if resume else f["current_slot_id"],
        "lease_epoch": str(int(f["future_slot_epoch"]) + 1) if resume else f["current_slot_epoch"],
        "command_id": str(uuid.uuid4()),
        "subject_sha256": NIL,
        "occurred_at": str(int(time.time())),
        "signer_id": pub(key),
        **changes,
    }
    return {
        "kind": kind,
        "role": role,
        "agreement_id": fields["agreement_id"],
        "terms_hash": fields["terms_hash"],
        "slot_id": fields["slot_id"],
        "lease_epoch": int(fields["lease_epoch"]),
        "command_id": fields["command_id"],
        "subject_sha256": fields["subject_sha256"],
        "occurred_at": iso(int(fields["occurred_at"])),
        "signer_id": b58(fields["signer_id"]),
        "signature": b64(wire.sign("ack", fields, key)),
    }


def receipt_fields(f, units, sequence, key=VERIFIER, **changes):
    now = int(time.time())
    return {
        "version": "1",
        "network_id": f["network_id"],
        "program_id": f["program_id"],
        "agreement_id": f["agreement_id"],
        "terms_hash": wire.digest("terms", f),
        "provider_id": f["provider_id"],
        "buyer_id": f["buyer_id"],
        "slot_id": f["current_slot_id"],
        "lease_epoch": str(int(f["current_slot_epoch"]) + 1),
        "job_id": str(uuid.uuid4()),
        "input_sha256": NIL,
        "output_sha256": NIL,
        "cumulative_accepted_units": str(units),
        "sequence": str(sequence),
        "issued_at": str(now),
        "expires_at": str(now + 60),
        "verifier_id": pub(key),
        **changes,
    }


def receipt(f, units, sequence, key=VERIFIER, **changes):
    fields = receipt_fields(f, units, sequence, key, **changes)
    body = {**fields, "signature": b64(wire.sign("receipt", fields, key))}
    body["program_id"], body["verifier_id"] = b58(fields["program_id"]), b58(fields["verifier_id"])
    body["issued_at"], body["expires_at"] = iso(int(fields["issued_at"])), iso(int(fields["expires_at"]))
    for name in ("version", "network_id", "lease_epoch", "cumulative_accepted_units", "sequence"):
        body[name] = int(fields[name])
    return body


def send(client, run_id, type_, **body):
    return client.post(f"/runs/{run_id}/evidence", headers=AUTH, json={"type": type_, **body})


def ok(client, run_id, type_, **body):
    response = send(client, run_id, type_, **body)
    assert response.status_code == 201, response.text
    return response.json()


FUND = {"settlement_mode": "simulated", "amount_base_units": "50000000"}


@pytest.fixture()
def parties(client):
    assert client.post("/nodes/register", json=registration(client)).status_code == 201
    for role, party, key in (("buyer", BUYER_ID, BUYER), ("seller", SELLER_ID, SELLER)):
        body = {"role": role, "party_id": party, "signer_id": b58(pub(key))}
        assert client.post("/parties", headers=AUTH, json=body).status_code == 201


def advance(client, f, upto, run_key="idem-key-0001", fund=FUND):
    """Drive a new run with valid evidence until `upto` has been recorded."""
    run_id = new_run(client, key=run_key).json()["run_id"]
    steps = [
        ("offer.quoted", lambda: {"terms": terms_body(f)}),
        ("consent.accepted", lambda: {"consents": consents(f)}),
        ("slot.future_locked", dict),
        ("escrow.funded", lambda: {"detail": fund}),
        ("checkpoint.verified", lambda: {"ack": ack(f, "checkpoint.verified")}),
        ("workload.interrupted", lambda: {"ack": ack(f, "workload.interrupted")}),
        ("lease.revoked", lambda: {"ack": ack(f, "lease.revoked")}),
        ("isolation.confirmed", lambda: {"ack": ack(f, "isolation.confirmed")}),
        ("swap.committed", dict),
        ("workload.started", dict),
    ]
    for type_, body in steps:
        ok(client, run_id, type_, **body())
        if type_ == upto:
            return run_id
    raise AssertionError(upto)


def finish(client, run_id, f):
    ok(client, run_id, "delivery.accepted")
    ok(client, run_id, "workload.resumed", ack=ack(f, "workload.resumed"))
    ok(client, run_id, "settlement.confirmed")
    ok(client, run_id, "run.closed")
    return client.get(f"/runs/{run_id}", headers=AUTH).json()


def deliver(client, run_id, f, upto, start=0, **changes):
    """One receipt per accepted unit: the stream is contiguous."""
    for n in range(start + 1, upto + 1):
        out = ok(client, run_id, "receipt.accepted", receipt=receipt(f, n, n, **changes))
        assert out["type"] == "receipt.accepted", out
    return out


def split(snapshot):
    ledger = snapshot["ledger"]
    names = ("provider_payable", "seller_payable", "fee_payable", "refund", "remaining_locked")
    return tuple(int(ledger[f"{n}_base_units"]) for n in names)


@pytest.mark.parametrize(
    ("units", "expected"),
    [
        (1000, (12_000_000, 15_000_000, 3_000_000, 20_000_000, 0)),
        (700, (8_400_000, 15_000_000, 2_100_000, 24_500_000, 0)),
    ],
)
def test_lifecycle_over_the_api_settles_the_approved_split(client, parties, units, expected):
    f = terms_fields()
    run_id = advance(client, f, "workload.started")
    assert deliver(client, run_id, f, units)["state"] == "BUYER_RUNNING"
    snapshot = finish(client, run_id, f)
    assert snapshot["state"] == "CLOSED" and snapshot["interrupted"] and snapshot["resumed"]
    assert split(snapshot) == expected and sum(expected) == 50_000_000
    assert snapshot["ledger"]["settlement_mode"] == "simulated" and snapshot["ledger"]["tx_signature"] is None
    assert snapshot["agreement"]["terms_hash"] == wire.digest("terms", f) and snapshot["collateral"] is None
    events = client.get(f"/runs/{run_id}/events", headers=AUTH).text
    assert '"verified_on_chain":false' in events


def test_agreement_with_funded_collateral_shows_the_locked_bond(client, parties):
    f = terms_fields(bonded=True)
    run_id = advance(client, f, "escrow.funded", fund={**FUND, "bond_funded": True})
    collateral = client.get(f"/runs/{run_id}", headers=AUTH).json()["collateral"]
    assert collateral["bond_base_units"] == collateral["remaining_locked_base_units"] == "25000000"
    unbonded = terms_fields("other")
    other = new_run(client, key="idem-key-0002").json()["run_id"]
    ok(client, other, "offer.quoted", terms=terms_body(unbonded))
    ok(client, other, "consent.accepted", consents=consents(unbonded))
    ok(client, other, "slot.future_locked")
    assert send(client, other, "escrow.funded", detail={**FUND, "bond_funded": True}).status_code == 409


def test_seller_is_paid_after_verified_interruption_even_if_handover_fails(client, parties, monkeypatch):
    f = terms_fields()
    run_id = advance(client, f, "workload.interrupted")
    assert send(client, run_id, "run.aborting").status_code == 409  # not a full refund any more
    ok(client, run_id, "run.recovering")
    monkeypatch.setattr(time, "time", lambda: float(int(f["resume_deadline"]) + 1))
    ok(client, run_id, "settlement.confirmed")
    snapshot = client.get(f"/runs/{run_id}", headers=AUTH).json()
    assert split(snapshot) == (0, 15_000_000, 0, 35_000_000, 0)


def test_abort_before_interruption_refunds_in_full(client, parties):
    f = terms_fields()
    run_id = advance(client, f, "checkpoint.verified")
    ok(client, run_id, "run.aborting")
    ok(client, run_id, "settlement.confirmed")
    assert split(client.get(f"/runs/{run_id}", headers=AUTH).json()) == (0, 0, 0, 50_000_000, 0)


def test_settlement_waits_for_the_resume_deadline_while_the_seller_has_not_resumed(client, parties, monkeypatch):
    f = terms_fields()
    run_id = advance(client, f, "workload.started")
    deliver(client, run_id, f, 1000)
    ok(client, run_id, "delivery.accepted")
    deadline = int(f["resume_deadline"])
    for now in (int(time.time()), deadline):
        monkeypatch.setattr(time, "time", lambda now=now: float(now))
        early = send(client, run_id, "settlement.confirmed")
        assert early.status_code == 409 and "resume_deadline" in early.text
    assert client.get(f"/runs/{run_id}", headers=AUTH).json()["state"] == "DELIVERY_ACCEPTED"
    # A resumption in time is still accepted afterwards and earns the fee.
    monkeypatch.undo()
    monkeypatch.setattr(time, "time", lambda: float(deadline))
    ok(client, run_id, "workload.resumed", ack=ack(f, "workload.resumed", occurred_at=str(deadline)))
    ok(client, run_id, "settlement.confirmed")
    assert split(client.get(f"/runs/{run_id}", headers=AUTH).json()) == (
        12_000_000,
        15_000_000,
        3_000_000,
        20_000_000,
        0,
    )

    # Never resumed: settlement is allowed once the deadline has passed, with no fee.
    g = terms_fields("other")
    other = advance(client, g, "workload.started", run_key="idem-key-0002")
    deliver(client, other, g, 1000)
    ok(client, other, "delivery.accepted")
    ok(client, other, "run.recovering")
    early = send(client, other, "settlement.confirmed")
    assert early.status_code == 409 and "resume_deadline" in early.text
    monkeypatch.setattr(time, "time", lambda: float(int(g["resume_deadline"]) + 1))
    ok(client, other, "settlement.confirmed")
    assert split(client.get(f"/runs/{other}", headers=AUTH).json()) == (12_000_000, 15_000_000, 0, 23_000_000, 0)


def test_late_resumption_pays_no_platform_fee(client, parties, monkeypatch):
    f = terms_fields()
    run_id = advance(client, f, "workload.started")
    deliver(client, run_id, f, 1000)
    ok(client, run_id, "delivery.accepted")
    late = int(f["resume_deadline"]) + 1
    monkeypatch.setattr(time, "time", lambda: float(late))
    out = ok(client, run_id, "workload.resumed", ack=ack(f, "workload.resumed", occurred_at=str(late)))
    assert out["state"] == "SELLER_RESUMED"
    ok(client, run_id, "settlement.confirmed")
    assert split(client.get(f"/runs/{run_id}", headers=AUTH).json()) == (12_000_000, 15_000_000, 0, 23_000_000, 0)


def test_rejected_evidence_appends_nothing(client, parties):
    f = terms_fields()
    run_id = new_run(client).json()["run_id"]
    seq = lambda: client.get(f"/runs/{run_id}", headers=AUTH).json()["latest_seq"]  # noqa: E731
    past = terms_fields(funding_deadline=str(int(time.time()) - 1))
    assert send(client, run_id, "offer.quoted", terms=terms_body(past)).status_code == 422
    underfunded = terms_fields(escrow_base_units="29999999")
    assert send(client, run_id, "offer.quoted", terms=terms_body(underfunded)).status_code == 422
    assert (
        send(client, run_id, "offer.quoted", terms=terms_body(terms_fields(provider_id=vectors.uid("x")))).status_code
        == 409
    )
    ok(client, run_id, "offer.quoted", terms=terms_body(f))

    forged = [consent(f, "buyer", SELLER, BUYER_ID), *consents(f)[1:]]
    assert send(client, run_id, "consent.accepted", consents=forged).status_code == 403
    other_terms = [consent(f, "buyer", BUYER, BUYER_ID, terms_hash="11" * 32), *consents(f)[1:]]
    assert send(client, run_id, "consent.accepted", consents=other_terms).status_code == 403
    assert send(client, run_id, "consent.accepted", consents=consents(f)[:2]).status_code == 422
    assert send(client, run_id, "escrow.funded", detail=FUND).status_code == 409  # out of order
    ok(client, run_id, "consent.accepted", consents=consents(f))
    ok(client, run_id, "slot.future_locked")

    assert send(client, run_id, "escrow.funded", detail={**FUND, "amount_base_units": "49999999"}).status_code == 409
    assert send(client, run_id, "escrow.funded", detail={**FUND, "tx_signature": "made-up"}).status_code == 422
    assert (
        send(
            client, run_id, "escrow.funded", detail={"settlement_mode": "devnet", "amount_base_units": "50000000"}
        ).status_code
        == 422
    )
    ok(client, run_id, "escrow.funded", detail=FUND)

    before = seq()
    event = "checkpoint.verified"
    assert send(client, run_id, event).status_code == 422
    assert send(client, run_id, event, ack=ack(f, "lease.revoked")).status_code == 422  # wrong kind
    assert send(client, run_id, event, ack=ack(f, event, key=SELLER)).status_code == 403  # unregistered worker
    assert send(client, run_id, event, ack=ack(f, event, lease_epoch="6")).status_code == 409  # stale lease epoch
    assert send(client, run_id, event, ack=ack(f, event, terms_hash="11" * 32)).status_code == 403
    tampered = {**ack(f, event), "subject_sha256": "22" * 32}
    assert send(client, run_id, event, ack=tampered).status_code == 403
    assert send(client, run_id, event, ack=ack(f, event, occurred_at=str(int(time.time()) + 600))).status_code == 409
    assert send(client, run_id, "telemetry.sample").status_code == 422
    assert send(client, run_id, "run.created").status_code == 422
    assert seq() == before
    good = ack(f, event)
    ok(client, run_id, event, ack=good)
    # The same signed command cannot be replayed for a later step of the same kind.
    assert send(client, run_id, "workload.interrupted", ack={**good}).status_code == 422
    stop = ack(f, "workload.interrupted")
    ok(client, run_id, "workload.interrupted", ack=stop)
    assert send(client, run_id, "workload.interrupted", ack=stop).status_code == 409
    assert seq() == before + 2
    assert send(client, str(uuid.uuid4()), "run.rejected").status_code == 404
    assert client.post(f"/runs/{run_id}/evidence", json={"type": "run.disputed"}).status_code == 403


def test_evidence_from_one_run_cannot_move_another(client, parties):
    """Saga isolation: every signed message is bound to one agreement, and an agreement to one run."""
    f, g = terms_fields("agreement"), terms_fields("another-agreement")
    first = advance(client, f, "escrow.funded")
    second = advance(client, g, "escrow.funded", run_key="idem-key-0002")
    # The same agreement cannot be quoted into a second run.
    third = new_run(client, key="idem-key-0003").json()["run_id"]
    assert send(client, third, "offer.quoted", terms=terms_body(f)).status_code == 409
    # Evidence signed for the first agreement is refused on the second run, and the reverse.
    assert send(client, second, "checkpoint.verified", ack=ack(f, "checkpoint.verified")).status_code == 403
    assert send(client, first, "checkpoint.verified", ack=ack(g, "checkpoint.verified")).status_code == 403
    assert send(client, second, "consent.accepted", consents=consents(f)).status_code in (403, 409)
    for run_id, terms in ((first, f), (second, g)):
        for event in ("checkpoint.verified", "workload.interrupted", "lease.revoked", "isolation.confirmed"):
            ok(client, run_id, event, ack=ack(terms, event))
        ok(client, run_id, "swap.committed")
        ok(client, run_id, "workload.started")
    crossed = ok(client, second, "receipt.accepted", receipt=receipt(f, 1000, 1))
    assert crossed["type"] == "receipt.rejected" and "agreement_id" in crossed["reason"]
    ok(client, first, "receipt.accepted", receipt=receipt(f, 400, 1))
    states = [client.get(f"/runs/{r}", headers=AUTH).json() for r in (first, second)]
    ok(client, second, "delivery.accepted")
    ok(client, second, "workload.resumed", ack=ack(g, "workload.resumed"))
    ok(client, second, "settlement.confirmed")
    assert split(client.get(f"/runs/{second}", headers=AUTH).json()) == (0, 15_000_000, 0, 35_000_000, 0)
    after = client.get(f"/runs/{first}", headers=AUTH).json()
    assert after == states[0] and after["state"] == "BUYER_RUNNING"


def test_receipt_rejections_never_raise_the_payable_amount(client, parties):
    f = terms_fields()
    run_id = advance(client, f, "swap.committed")
    assert send(client, run_id, "receipt.accepted", receipt=receipt(f, 10, 1)).status_code == 409  # buyer not running
    ok(client, run_id, "workload.started")
    forged = send(client, run_id, "receipt.accepted", receipt=receipt(f, 1000, 1, key=SELLER))
    assert forged.status_code == 403
    first = receipt(f, 1, 1)
    ok(client, run_id, "receipt.accepted", receipt=first)
    now = int(time.time())
    bad = [
        first,  # replay
        receipt(f, 2, 1),  # stale sequence
        receipt(f, 1, 2),  # no progress
        receipt(f, 3, 2),  # a batch: two units in one receipt
        receipt(f, 2, 3),  # a gap in the sequence
        receipt(f, 300, 300),  # skipping ahead
        receipt(f, 2, 2, job_id=first["job_id"]),  # duplicate job
        receipt(f, 2, 2, lease_epoch=f["current_slot_epoch"]),  # the seller's fenced epoch
        receipt(f, 2, 2, lease_epoch=str(int(f["current_slot_epoch"]) + 2)),  # an epoch not granted
        receipt(f, 2, 2, provider_id=vectors.uid("x")),
        receipt(f, 2, 2, slot_id=f["future_slot_id"]),
        receipt(f, 2, 2, network_id="1"),
        receipt(f, 2, 2, expires_at=str(now - 1)),
        receipt(f, 2, 2, issued_at=str(now + 600), expires_at=str(now + 700)),
        receipt(f, 2, 2, issued_at=str(now + 20), expires_at=str(now + 10)),  # expires before it was issued
    ]
    for body in bad:
        out = ok(client, run_id, "receipt.accepted", receipt=body)
        assert out["type"] == "receipt.rejected" and out["reason"], body
    deliver(client, run_id, f, 300, start=1)
    snapshot = finish(client, run_id, f)
    assert split(snapshot) == (3_600_000, 15_000_000, 900_000, 30_500_000, 0)


def test_failover_grants_a_higher_epoch_and_carries_the_count_over(client, parties):
    f = terms_fields()
    run_id = advance(client, f, "workload.started")
    old, new = int(f["current_slot_epoch"]) + 1, int(f["current_slot_epoch"]) + 2
    deliver(client, run_id, f, 400)
    ok(client, run_id, "run.recovering")
    assert send(client, run_id, "receipt.accepted", receipt=receipt(f, 401, 401)).status_code == 409
    assert ok(client, run_id, "workload.started")["state"] == "BUYER_RUNNING"
    stale = ok(client, run_id, "receipt.accepted", receipt=receipt(f, 401, 401, lease_epoch=str(old)))
    assert stale["type"] == "receipt.rejected" and "epoch" in stale["reason"]
    reset = ok(client, run_id, "receipt.accepted", receipt=receipt(f, 1, 401, lease_epoch=str(new)))
    assert reset["type"] == "receipt.rejected"  # the count never restarts on the new lease
    deliver(client, run_id, f, 1000, start=400, lease_epoch=str(new))
    assert split(finish(client, run_id, f)) == (12_000_000, 15_000_000, 3_000_000, 20_000_000, 0)


def test_a_receipt_signed_but_unposted_before_failover_is_void_and_its_work_is_resigned(client, parties):
    """The carried sequence and count are the last accepted values, never anything signed but unposted."""
    f = terms_fields()
    run_id = advance(client, f, "workload.started")
    old, new = int(f["current_slot_epoch"]) + 1, int(f["current_slot_epoch"]) + 2
    deliver(client, run_id, f, 400)
    job = str(uuid.uuid4())
    unposted = receipt(f, 401, 401, lease_epoch=str(old), job_id=job)  # signed at the old epoch, never posted
    ok(client, run_id, "run.recovering")
    ok(client, run_id, "workload.started")
    refused = ok(client, run_id, "receipt.accepted", receipt=unposted)
    assert refused["type"] == "receipt.rejected" and "epoch" in refused["reason"]
    # It does not block: the same work, signed again under the new epoch from the carried values, is paid.
    resigned = receipt(f, 401, 401, lease_epoch=str(new), job_id=job)
    assert ok(client, run_id, "receipt.accepted", receipt=resigned)["type"] == "receipt.accepted"
    again = ok(client, run_id, "receipt.accepted", receipt=receipt(f, 402, 402, lease_epoch=str(new), job_id=job))
    assert again["type"] == "receipt.rejected"  # exactly once
    assert ok(client, run_id, "receipt.accepted", receipt=unposted)["type"] == "receipt.rejected"
    deliver(client, run_id, f, 1000, start=401, lease_epoch=str(new))
    assert split(finish(client, run_id, f)) == (12_000_000, 15_000_000, 3_000_000, 20_000_000, 0)


def test_reference_rule_accepts_the_golden_receipt_against_the_golden_terms():
    receipt_case = next(c for c in vectors.documents()["wire_v1.json"]["cases"] if c["name"] == "receipt/valid")
    r, sig = receipt_case["fields"], receipt_case["signature_hex"]
    now = int(r["issued_at"])

    def check(meter, used=(), at=now, terms=TERMS):
        return receipts.reject_reason(r, sig, terms=terms, meter=meter, used_job_ids=used, now=at)

    active = int(TERMS["current_slot_epoch"]) + 1
    units, sequence = int(r["cumulative_accepted_units"]) - 1, int(r["sequence"]) - 1
    before = MeterState(active, units, sequence)  # the ledger just before this receipt
    assert int(r["lease_epoch"]) == active  # terms epoch 7 is the seller's lease; the buyer's first lease is 8
    assert check(before) is None
    assert "epoch" in check(MeterState(active + 1, units, sequence))  # after failover the old epoch is fenced
    assert "no buyer lease" in check(MeterState(active - 1, units, sequence))
    assert check(before, used=[r["job_id"]]) == "job was already accepted"
    assert check(before, at=int(r["expires_at"])) == "expired or dated in the future"
    # Contiguity: a gap or a batch is refused, and so is anything past the cap.
    assert "plus one" in check(MeterState(active, units - 1, sequence))
    assert "plus one" in check(MeterState(active, units, sequence - 1))
    moved = receipts.fail_over(receipts.accept(before, r), active + 1)
    assert (moved.accepted_units, moved.sequence) == (int(r["cumulative_accepted_units"]), int(r["sequence"]))
    with pytest.raises(ValueError):
        receipts.fail_over(moved, active + 1)
    other = {**TERMS, "verifier_id": pub(SELLER)}
    assert receipts.reject_reason(r, sig, terms=other, meter=before, used_job_ids=(), now=now)


def test_backdated_acknowledgements_do_not_beat_a_deadline(client, parties, monkeypatch):
    """Assurance ASR-11/ASR-14: timing is judged on when the controller received the acknowledgement."""
    f = terms_fields()
    run_id = advance(client, f, "workload.started")
    deliver(client, run_id, f, 10)
    ok(client, run_id, "delivery.accepted")
    early = ack(f, "workload.resumed", occurred_at=str(int(time.time()) - 3600))
    assert send(client, run_id, "workload.resumed", ack=early).status_code == 409  # dated before the interruption
    deadline = int(f["resume_deadline"])
    monkeypatch.setattr(time, "time", lambda: float(deadline + 1))
    backdated = ok(client, run_id, "workload.resumed", ack=ack(f, "workload.resumed", occurred_at=str(deadline)))
    assert backdated["state"] == "SELLER_RESUMED"
    ok(client, run_id, "settlement.confirmed")
    assert split(client.get(f"/runs/{run_id}", headers=AUTH).json()) == (120_000, 15_000_000, 0, 34_880_000, 0)


def test_buyer_cannot_restart_without_isolation_or_after_the_seller_resumed(client, parties):
    """Assurance ASR-05 and ASR-06, over the API."""
    f = terms_fields()
    run_id = advance(client, f, "lease.revoked")
    ok(client, run_id, "run.recovering")
    assert send(client, run_id, "workload.started").status_code == 409  # isolation never confirmed
    g = terms_fields("second")
    other = advance(client, g, "workload.started", run_key="idem-key-0002")
    deliver(client, other, g, 5)
    ok(client, other, "delivery.accepted")
    ok(client, other, "workload.resumed", ack=ack(g, "workload.resumed"))
    ok(client, other, "run.disputed")
    ok(client, other, "run.recovering")
    assert send(client, other, "workload.started").status_code == 409  # the seller is back on the slot
    ok(client, other, "settlement.confirmed")
    assert split(client.get(f"/runs/{other}", headers=AUTH).json()) == (60_000, 15_000_000, 15_000, 34_925_000, 0)


def test_funding_needs_live_consent_and_the_signed_network(client, parties, monkeypatch):
    f = terms_fields()
    run_id = new_run(client).json()["run_id"]
    ok(client, run_id, "offer.quoted", terms=terms_body(f))
    soon = str(int(time.time()) + 50)
    short = [
        consent(f, role, key, party, expires_at=soon)
        for role, key, party in (("buyer", BUYER, BUYER_ID), ("seller", SELLER, SELLER_ID))
    ]
    ok(client, run_id, "consent.accepted", consents=[*short, consents(f)[2]])
    ok(client, run_id, "slot.future_locked")
    chain = {"amount_base_units": "50000000", "tx_signature": "declared-not-verified"}
    wrong = "devnet" if f["network_id"] == "0" else "local_validator"
    assert send(client, run_id, "escrow.funded", detail={**chain, "settlement_mode": wrong}).status_code == 409
    monkeypatch.setattr(time, "time", lambda: float(soon))  # still before the funding deadline
    assert send(client, run_id, "escrow.funded", detail=FUND).status_code == 409


def test_no_buyer_lease_after_the_handover_deadline(client, parties, monkeypatch):
    f = terms_fields()
    run_id = advance(client, f, "isolation.confirmed")
    monkeypatch.setattr(time, "time", lambda: float(int(f["handover_deadline"]) + 1))
    assert send(client, run_id, "swap.committed").status_code == 409
    assert client.get(f"/runs/{run_id}", headers=AUTH).json()["state"] == "ISOLATION_CONFIRMED"


def test_resume_must_name_the_verified_checkpoint(client, parties):
    f = terms_fields()
    run_id = advance(client, f, "workload.started")
    ok(client, run_id, "delivery.accepted")
    other = ack(f, "workload.resumed", subject_sha256="33" * 32)
    assert send(client, run_id, "workload.resumed", ack=other).status_code == 409
    ok(client, run_id, "workload.resumed", ack=ack(f, "workload.resumed"))


def test_small_order_keys_cannot_be_put_on_file(client):
    identity = b58((bytes([1]) + bytes(31)).hex())
    body = {"role": "buyer", "party_id": BUYER_ID, "signer_id": identity}
    assert client.post("/parties", headers=AUTH, json=body).status_code == 403
    assert (
        client.post("/providers", headers=AUTH, json={"provider_id": PROVIDER_ID, "signer_id": identity}).status_code
        == 403
    )


def test_reference_rule_refuses_a_receipt_past_the_cap():
    f = terms_fields(max_units="3", escrow_base_units="50000000")
    r = receipt_fields(f, 4, 4)
    sig = wire.sign("receipt", r, VERIFIER)
    meter = MeterState(int(f["current_slot_epoch"]) + 1, 3, 3)
    reason = receipts.reject_reason(r, sig, terms=f, meter=meter, used_job_ids=(), now=int(time.time()))
    assert reason == "cumulative units exceed the cap"


def test_only_provider_signed_evidence_makes_a_silent_provider_reachable(client, parties):
    """Assurance F3: a worker's messages do not prove the provider could read the chain."""
    f = terms_fields()
    run_id = advance(client, f, "workload.interrupted")  # worker acknowledgements only so far
    events = lambda: client.app.state.store.events_after(run_id, 0)  # noqa: E731
    assert provider_seen_at(events()) is None
    respond_by = int(time.time()) + 20
    command = dict(command_signed_at=respond_by - 90, command_anchored_at=respond_by - 80)

    def cause():
        evidence = StepEvidence(respond_by, **command, provider_seen_at=provider_seen_at(events()))
        return attribute(evidence, now=respond_by + 301, dispute_window_secs=300, min_response_secs=10)

    assert cause() is Cause.UNATTRIBUTED
    revoke = ack(f, "lease.revoked")
    ok(client, run_id, "lease.revoked", ack=revoke)  # signed by the provider's registered key
    received = events()[-1]["payload"]["observed_at"]
    assert provider_seen_at(events()) == received  # when the controller received it, not the signed time
    assert cause() is Cause.PROVIDER_DEFAULT


def test_a_backdated_provider_message_does_not_place_the_provider_inside_a_window(client, parties, monkeypatch):
    f = terms_fields()
    run_id = advance(client, f, "workload.interrupted")
    signed_at = int(time.time())
    monkeypatch.setattr(time, "time", lambda: float(signed_at + 150))
    ok(client, run_id, "lease.revoked", ack=ack(f, "lease.revoked", occurred_at=str(signed_at)))
    events = client.app.state.store.events_after(run_id, 0)
    assert provider_seen_at(events) == signed_at + 150


def test_settlement_records_the_handover_attribution(client, parties, monkeypatch):
    """The attribution rule runs on the run's own evidence. Without signed commands it never finds a default."""
    f = terms_fields(bonded=True)
    run_id = advance(client, f, "workload.interrupted", fund={**FUND, "bond_funded": True})
    late = int(f["handover_deadline"]) + 5
    monkeypatch.setattr(time, "time", lambda: float(late))
    ok(client, run_id, "lease.revoked", ack=ack(f, "lease.revoked", occurred_at=str(late - 10)))
    ok(client, run_id, "run.recovering")
    monkeypatch.setattr(time, "time", lambda: float(int(f["resume_deadline"]) + 1))
    ok(client, run_id, "settlement.confirmed")
    settled = client.app.state.store.events_after(run_id, 0)[-1]["payload"]
    assert settled["attribution"] == {"handover": "CONTROLLER_FAILURE", "provider_seen_at": late}
    monkeypatch.undo()
    g = terms_fields("second")
    on_time = advance(client, g, "lease.revoked", run_key="idem-key-0002")
    ok(client, on_time, "run.recovering")
    monkeypatch.setattr(time, "time", lambda: float(int(g["resume_deadline"]) + 1))
    ok(client, on_time, "settlement.confirmed")
    assert client.app.state.store.events_after(on_time, 0)[-1]["payload"]["attribution"]["handover"] == "NONE"


def test_a_revocation_stored_without_a_receipt_time_is_not_attributed(client, parties, monkeypatch):
    """Events written before receipt times were recorded still settle; their timing is unknown."""
    f = terms_fields()
    run_id = advance(client, f, "lease.revoked")
    db = sqlite3.connect(client.app.state.store.path)
    db.execute("UPDATE events SET payload=json_remove(payload, '$.observed_at') WHERE type='lease.revoked'")
    db.commit()
    db.close()
    ok(client, run_id, "run.recovering")
    monkeypatch.setattr(time, "time", lambda: float(int(f["resume_deadline"]) + 1))
    ok(client, run_id, "settlement.confirmed")
    settled = client.app.state.store.events_after(run_id, 0)[-1]["payload"]
    assert settled["attribution"] == {"handover": None, "provider_seen_at": None}


def test_resume_is_compared_with_the_signed_stop_time_and_judged_on_receipt(client, parties, monkeypatch):
    """A stop report that arrives late must not block a correctly dated resumption."""
    f = terms_fields()
    run_id = advance(client, f, "checkpoint.verified")
    stopped = int(time.time())
    monkeypatch.setattr(time, "time", lambda: float(stopped + 120))  # the stop report arrives two minutes late
    ok(client, run_id, "workload.interrupted", ack=ack(f, "workload.interrupted", occurred_at=str(stopped)))
    ok(client, run_id, "run.recovering")
    resumed = ack(f, "workload.resumed", occurred_at=str(stopped + 60))
    assert ok(client, run_id, "workload.resumed", ack=resumed)["state"] == "SELLER_RESUMED"
    events = client.app.state.store.events_after(run_id, 0)
    assert events[-1]["payload"]["within_resume_deadline"] is True


def test_upgrading_a_database_adds_the_isolation_flag_from_the_event_log(client, parties):
    """A database written before the isolation guard has no `isolated` column."""
    f, g = terms_fields(), terms_fields("second")
    isolated = advance(client, f, "workload.started")
    not_isolated = advance(client, g, "lease.revoked", run_key="idem-key-0002")
    store = client.app.state.store

    def flags():
        db = sqlite3.connect(store.path)
        try:
            return dict(db.execute("SELECT run_id, isolated FROM runs"))
        finally:
            db.close()

    db = sqlite3.connect(store.path)
    db.execute("ALTER TABLE runs DROP COLUMN isolated")
    db.commit()
    db.close()
    Store(store.path)
    assert flags() == {isolated: 1, not_isolated: 0}  # only a recorded isolation.confirmed counts
    Store(store.path)  # opening again changes nothing
    assert flags() == {isolated: 1, not_isolated: 0}
    ok(client, not_isolated, "run.recovering")
    assert send(client, not_isolated, "workload.started").status_code == 409
    ok(client, isolated, "run.recovering")
    assert ok(client, isolated, "workload.started")["state"] == "BUYER_RUNNING"
