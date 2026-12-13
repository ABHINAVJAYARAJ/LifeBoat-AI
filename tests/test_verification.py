"""Independent row-level verification, durable accepted ids and signed receipts (T03, T05, T07)."""

import os
import signal
import threading
import time

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from lifeboat_control.verification import receipts as rc
from lifeboat_control.verification import risk as vrisk
from lifeboat_control.verification.receipts import ReceiptRejected, ReceiptValidator
from lifeboat_control.verification.verifier import LeaseConflict, PostRejected, Verifier
from lifeboat_schema import models, vectors, wire
from lifeboat_worker import risk
from lifeboat_worker.fence import Lease, StaticFence, write_lease_file
from lifeboat_worker.identity import load_or_create

from .compute_helpers import run_cli, spawn_cli, terms_now

FENCE = StaticFence(Lease(vectors.uid("slot-current"), 8))
VERIFIER_KEY = vectors.key("verifier")


@pytest.fixture(scope="module")
def inputs():
    return risk.generate_inputs()


@pytest.fixture(scope="module")
def honest(tmp_path_factory, inputs):
    terms = terms_now()
    out = tmp_path_factory.mktemp("honest") / "results.jsonl"
    risk.execute(terms["agreement_id"], *inputs, list(range(1000)), FENCE, out)
    return terms, risk.read_results(out)


def make_verifier(tmp_path, terms, inputs, epoch=8, policy="full", clock=time.time, name="v.sqlite3"):
    v = Verifier(tmp_path / name, VERIFIER_KEY, terms, vrisk.RiskInputs(*inputs), policy=policy, clock=clock)
    if epoch is not None:
        try:
            v.set_lease(terms["current_slot_id"], epoch, settled_sequence=0)
        except LeaseConflict:
            pass
    return v


def submit(v, terms, jobs, epoch=8, slot=None):
    return v.submit_batch(jobs, slot_id=slot or terms["current_slot_id"], lease_epoch=epoch)


def test_worker_and_verifier_commitments_agree(inputs):
    exposure, shocks = inputs
    vin = vrisk.RiskInputs(exposure, shocks)
    digest = risk.shocks_sha256(shocks)
    for row in (0, 1, 499, 999):
        assert risk.input_commitment(row, exposure[row], digest) == vin.input_commitment(row)
        jid = risk.job_id("agreement", row)
        assert jid == vrisk.job_id("agreement", row)
        out = (exposure[row] @ shocks).tolist()
        assert risk.output_commitment(jid, out) == vrisk.output_commitment(jid, out)


@pytest.mark.parametrize("policy", ["full", "freivalds"])
def test_1000_rows_accepted_and_corrupt_row_rejected(tmp_path, inputs, honest, policy):
    terms, results = honest
    jobs = [dict(j) for j in results]
    jobs[137] = {**jobs[137], "output": [jobs[137]["output"][0] + 1, *jobs[137]["output"][1:]]}
    jobs[137]["output_sha256"] = vrisk.output_commitment(jobs[137]["job_id"], jobs[137]["output"])
    v = make_verifier(tmp_path, terms, inputs, policy=policy)
    decisions = []
    for i in range(0, 1000, 250):
        decisions += submit(v, terms, jobs[i : i + 250])
    assert [(d.row, d.reason) for d in decisions if not d.accepted] == [(137, "wrong_output")]
    assert v.cumulative() == 999
    assert submit(v, terms, [results[137]])[0].accepted
    assert v.cumulative() == 1000 and v.accepted_rows() == set(range(1000))


def test_rejection_reasons(tmp_path, inputs, honest):
    terms, results = honest
    v = make_verifier(tmp_path, terms, inputs)
    j = dict(results[5])
    k = len(j["output"])
    big = [vrisk.EXPOSURE_BOUND * vrisk.SHOCK_BOUND * k + 1] + j["output"][1:]
    cases = {
        "wrong_job_id": {**j, "job_id": risk.job_id(terms["agreement_id"], 6)},
        "input_commitment_mismatch": {**j, "input_sha256": "00" * 32},
        "output_commitment_mismatch": {**j, "output_sha256": "00" * 32},
        "output_out_of_range": {**j, "output": big, "output_sha256": vrisk.output_commitment(j["job_id"], big)},
        "malformed_output": {**j, "output": j["output"][:-1]},
        "row_out_of_range": {**j, "row": 1000},
        "malformed_job": {"row": 5},
    }
    for reason, job in cases.items():
        d = submit(v, terms, [job])[0]
        assert (d.accepted, d.reason) == (False, reason)
    bool_out = {**j, "output": [True] + j["output"][1:]}
    assert submit(v, terms, [bool_out])[0].reason == "malformed_output"
    assert v.cumulative() == 0
    assert {r["reason"] for r in v.rejections()} >= set(cases)


def test_duplicates_within_and_across_batches(tmp_path, inputs, honest):
    terms, results = honest
    v = make_verifier(tmp_path, terms, inputs)
    d = submit(v, terms, [results[0], results[0], results[1]])
    assert [x.reason for x in d] == [None, "duplicate", None]
    assert [x.reason for x in submit(v, terms, results[:2])] == ["duplicate", "duplicate"]
    assert v.cumulative() == 2


def test_accepted_ids_survive_restart(tmp_path, inputs, honest):
    terms, results = honest
    v = make_verifier(tmp_path, terms, inputs)
    submit(v, terms, results[:300])
    v2 = make_verifier(tmp_path, terms, inputs, epoch=None)
    assert v2.cumulative() == 300
    assert {d.reason for d in submit(v2, terms, results[:300])} == {"duplicate"}
    assert all(d.accepted for d in submit(v2, terms, results[300:310]))
    assert int(v2.receipts()[-1]["fields"]["sequence"]) == 310


def test_ledger_refuses_different_terms(tmp_path, inputs, honest):
    terms, _ = honest
    make_verifier(tmp_path, terms, inputs)
    with pytest.raises(ValueError, match="different terms"):
        make_verifier(tmp_path, {**terms, "rate_base_units": "13000"}, inputs)


def test_verifier_key_must_match_terms(tmp_path, inputs, honest):
    terms, _ = honest
    with pytest.raises(ValueError):
        Verifier(tmp_path / "x", vectors.key("intruder"), terms, vrisk.RiskInputs(*inputs))


def test_cumulative_stops_at_max_units(tmp_path, inputs, honest):
    terms, results = honest
    capped = {**terms, "max_units": "10"}
    v = make_verifier(tmp_path, capped, inputs)
    decisions = submit(v, capped, results[:15])
    assert [d.reason for d in decisions] == [None] * 10 + ["over_cap"] * 5
    assert v.cumulative() == 10
    assert submit(v, capped, results[15:16])[0].reason == "over_cap"


def test_g1_harness_end_to_end(tmp_path):
    from lifeboat_worker import g1

    ev = g1.main(["--workdir", str(tmp_path / "g1")])
    s = ev["steps"]
    assert s["seller_checkpoint"]["step"] == 40 and s["stale_seller_fenced"]["exit_code"] == 3
    assert s["buyer_risk"]["rejected_first_pass"] == [(137, "wrong_output")]
    assert s["buyer_risk"]["accepted_unique_jobs"] == 1000 and s["receipts"]["validated_cumulative"] == 1000
    assert s["seller_resume"]["weights_bitwise_equal_reference"] is True
    assert ev["settlement_preview"]["provider"] == 12_000_000 and ev["settlement_preview"]["refund"] == 20_000_000


def test_lease_fencing(tmp_path, inputs, honest):
    terms, results = honest
    v = make_verifier(tmp_path, terms, inputs, epoch=None)
    assert submit(v, terms, results[:1])[0].reason == "no_lease"
    v.set_lease(terms["current_slot_id"], 8, settled_sequence=0)
    with pytest.raises(LeaseConflict):
        v.set_lease(terms["current_slot_id"], 8, settled_sequence=0)
    with pytest.raises(LeaseConflict):
        v.set_lease(terms["current_slot_id"], 7, settled_sequence=0)
    assert submit(v, terms, results[:1], epoch=7)[0].reason == "stale_epoch"
    assert submit(v, terms, results[:1], slot=vectors.uid("other-slot"))[0].reason == "wrong_slot"
    assert submit(v, terms, results[:1])[0].accepted


def test_expired_agreement(tmp_path, inputs, honest):
    terms, results = honest
    v = make_verifier(tmp_path, terms, inputs, clock=lambda: int(terms["expires_at"]))
    assert submit(v, terms, results[:1])[0].reason == "agreement_expired"


def test_concurrent_submissions_accept_each_job_once(tmp_path, inputs, honest):
    terms, results = honest
    make_verifier(tmp_path, terms, inputs)
    out = []

    def worker():
        v = make_verifier(tmp_path, terms, inputs, epoch=None)
        out.extend(submit(v, terms, results[:200]))

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    accepted = [d for d in out if d.accepted]
    assert len(accepted) == 200 and len({d.job_id for d in accepted}) == 200
    v = make_verifier(tmp_path, terms, inputs, epoch=None)
    assert v.cumulative() == 200
    assert [int(r["fields"]["cumulative_accepted_units"]) for r in v.receipts()] == list(range(1, 201))


@settings(max_examples=40, deadline=None)
@given(row=st.integers(0, 999), col=st.integers(0, 63), delta=st.integers(-640000, 640000).filter(bool))
def test_any_single_entry_tamper_is_rejected(tmp_path_factory, inputs, honest, row, col, delta):
    terms, results = honest
    job = dict(results[row])
    out = list(job["output"])
    out[col] += delta
    if abs(out[col]) > vrisk.EXPOSURE_BOUND * vrisk.SHOCK_BOUND * 64:
        return
    job["output"], job["output_sha256"] = out, vrisk.output_commitment(job["job_id"], out)
    vin = vrisk.RiskInputs(*inputs)
    assert not (vin.recompute([row]) == np.array([out])).all()
    assert not vin.freivalds([row], np.array([out], dtype=np.int64))[0]


# --- receipts ------------------------------------------------------------


@pytest.fixture()
def receipts(tmp_path, inputs, honest):
    terms, results = honest
    v = make_verifier(tmp_path, terms, inputs)
    submit(v, terms, results[:5])
    return terms, v.receipts()


def validator(terms, epoch=8):
    return ReceiptValidator(terms, slot_id=terms["current_slot_id"], lease_epoch=epoch)


def resign(fields, key=VERIFIER_KEY):
    return {"fields": fields, "signature": wire.sign("receipt", fields, key)}


def test_receipts_use_the_302_byte_layout_and_validate(receipts):
    terms, rs = receipts
    val = validator(terms)
    for r in rs:
        assert len(wire.encode("receipt", r["fields"])) == 302 and len(r["signature"]) == 128
        val.validate(r)
        models.Receipt(**rc.to_api(r))
    assert val.cumulative == 5


@pytest.mark.parametrize(
    "field,value,reason",
    [
        ("provider_id", vectors.uid("someone"), "wrong_provider_id"),
        ("buyer_id", vectors.uid("someone"), "wrong_buyer_id"),
        ("terms_hash", "11" * 32, "wrong_terms_hash"),
        ("program_id", "22" * 32, "wrong_program_id"),
        ("network_id", "1", "wrong_network_id"),
        ("agreement_id", vectors.uid("other-agreement"), "wrong_agreement_id"),
    ],
)
def test_receipt_binding_mismatches(receipts, field, value, reason):
    terms, rs = receipts
    with pytest.raises(ReceiptRejected) as exc:
        validator(terms).validate(resign({**rs[0]["fields"], field: value}))
    assert exc.value.reason == reason


def test_receipt_signature_and_signer(receipts):
    terms, rs = receipts
    forged = {"fields": rs[0]["fields"], "signature": rs[1]["signature"]}
    with pytest.raises(ReceiptRejected, match="bad_signature"):
        validator(terms).validate(forged)
    other = vectors.key("intruder")
    impostor = resign({**rs[0]["fields"], "verifier_id": wire.public_key_hex(other)}, key=other)
    with pytest.raises(ReceiptRejected, match="wrong_verifier_id"):
        validator(terms).validate(impostor)
    tampered = {"fields": {**rs[0]["fields"], "cumulative_accepted_units": "2"}, "signature": rs[0]["signature"]}
    with pytest.raises(ReceiptRejected, match="bad_signature"):
        validator(terms).validate(tampered)


def test_receipt_replay_order_epoch_expiry_cap(receipts):
    terms, rs = receipts
    val = validator(terms)
    val.validate(rs[0])
    for r, reason in ((rs[0], "duplicate_job"), (rs[2], "non_contiguous")):
        with pytest.raises(ReceiptRejected, match=reason):
            val.validate(r)
    replay = resign({**rs[1]["fields"], "sequence": "1", "cumulative_accepted_units": "1"})
    with pytest.raises(ReceiptRejected, match="replayed_sequence"):
        val.validate(replay)
    with pytest.raises(ReceiptRejected, match="stale_epoch"):
        validator(terms, epoch=9).validate(rs[0])
    with pytest.raises(ValueError, match="bound"):
        ReceiptValidator(terms, slot_id=vectors.uid("x"), lease_epoch=8)
    with pytest.raises(ReceiptRejected, match="wrong_slot"):
        validator(terms).validate(resign({**rs[0]["fields"], "slot_id": terms["future_slot_id"]}))
    late = ReceiptValidator(
        terms, slot_id=terms["current_slot_id"], lease_epoch=8, clock=lambda: int(terms["expires_at"])
    )
    with pytest.raises(ReceiptRejected, match="expired"):
        late.validate(rs[0])
    capped = {**terms, "max_units": "1"}
    capped_fields = {**rs[1]["fields"], "terms_hash": wire.digest("terms", capped)}
    cv = validator(capped)
    cv.validate(resign({**rs[0]["fields"], "terms_hash": wire.digest("terms", capped)}))
    with pytest.raises(ReceiptRejected, match="over_cap"):
        cv.validate(resign(capped_fields))


# --- worker kill and failover (T07 groundwork) ----------------------------


def test_worker_killed_mid_run_failover_keeps_accepted_ids(tmp_path, inputs):
    terms = terms_now()
    slot = terms["current_slot_id"]
    a, b = load_or_create(tmp_path / "a.key"), load_or_create(tmp_path / "b.key")
    sha = risk.write_inputs(tmp_path / "in.lbin", *inputs)
    lease = tmp_path / "lease"
    write_lease_file(lease, slot, 8, a.public_hex, 60)
    common = [
        "risk",
        "--lease-file",
        "lease",
        "--slot",
        slot,
        "--inputs",
        "in.lbin",
        "--inputs-sha256",
        sha,
        "--agreement-id",
        terms["agreement_id"],
        "--chunk-rows",
        "50",
    ]
    proc = spawn_cli([*common, "--key", "a.key", "--epoch", "8", "--out", "a.jsonl", "--delay-ms", "100"], tmp_path)
    deadline = time.time() + 30
    while time.time() < deadline and len(risk.read_results(tmp_path / "a.jsonl")) < 300:
        time.sleep(0.02)
    os.kill(proc.pid, signal.SIGKILL)
    proc.wait(timeout=10)
    partial = risk.read_results(tmp_path / "a.jsonl")
    assert 300 <= len(partial) < 1000

    v = make_verifier(tmp_path, terms, inputs)
    val = validator(terms)
    for d in submit(v, terms, partial):
        val.validate(d.receipt)
        v.mark_posted(d.receipt)
    accepted_before = v.accepted_rows()
    assert len(accepted_before) == len(partial) == v.posted_cumulative()

    # Failover: the lease moves to worker B at epoch 9; only unaccepted rows are re-purchased.
    # ASR14-05: advance settlement's lease BEFORE reading settled_sequence for the verifier.
    write_lease_file(lease, slot, 9, b.public_hex, 60)
    val.advance_lease(slot, 9)
    v.set_lease(slot, 9, settled_sequence=val.sequence)
    code, out = run_cli([*common, "--key", "a.key", "--epoch", "8", "--out", "stale.jsonl"], tmp_path)
    assert code == 3  # the old worker is fenced if it comes back
    late = submit(v, terms, partial[:20], epoch=8)
    assert {d.reason for d in late} == {"stale_epoch"}
    remaining = sorted(set(range(1000)) - accepted_before)
    code, out = run_cli(
        [*common, "--key", "b.key", "--epoch", "9", "--out", "b.jsonl", "--rows", ",".join(map(str, remaining))],
        tmp_path,
    )
    assert code == 0 and out["rows_written"] == len(remaining)
    assert all(d.accepted for d in submit(v, terms, risk.read_results(tmp_path / "b.jsonl"), epoch=9))
    assert v.cumulative() == 1000 and v.accepted_rows() == set(range(1000))
    for r in v.receipts()[len(partial) :]:
        val.validate(r)
        v.mark_posted(r)
    assert val.cumulative == v.posted_cumulative() == 1000


def test_failover_voids_unposted_receipt_and_resigns_it_once(tmp_path, inputs, honest):
    terms, results = honest
    slot = terms["current_slot_id"]
    v, val = make_verifier(tmp_path, terms, inputs), validator(terms)
    first = submit(v, terms, results[:3])
    for d in first[:2]:
        val.validate(d.receipt)
        v.mark_posted(d.receipt)
    unposted = first[2].receipt  # signed at epoch 8, never posted
    assert (v.cumulative(), v.posted_cumulative()) == (3, 2)

    val.advance_lease(slot, 9)
    v.set_lease(slot, 9, settled_sequence=val.sequence)
    assert (v.cumulative(), v.posted_cumulative()) == (2, 2)
    assert results[2]["row"] not in v.accepted_rows()
    with pytest.raises(ReceiptRejected, match="stale_epoch"):
        val.validate(unposted)
    with pytest.raises(PostRejected, match="void"):
        v.mark_posted(unposted)

    again = submit(v, terms, [results[2]], epoch=9)
    assert again[0].accepted
    f = again[0].receipt["fields"]
    assert (f["lease_epoch"], f["sequence"], f["cumulative_accepted_units"]) == ("9", "3", "3")
    assert val.validate(again[0].receipt) == 3
    v.mark_posted(again[0].receipt)
    v.mark_posted(again[0].receipt)  # idempotent
    assert {d.reason for d in submit(v, terms, results[:3], epoch=9)} == {"duplicate"}
    with pytest.raises(ReceiptRejected):
        val.validate(unposted)
    assert val.cumulative == v.posted_cumulative() == v.cumulative() == 3
    assert [r["fields"]["sequence"] for r in v.receipts()] == ["1", "2", "3"]
    assert len(v.receipts(include_void=True)) == 4


@pytest.mark.parametrize("order", [[2, 3, 4, 5], [3, 2, 4, 5]])
def test_failover_racing_mark_posted_keeps_settled_work(tmp_path, inputs, honest, order):
    """ASR14-01: settlement accepted receipt 3, then failover ran before mark_posted(3)."""
    terms, results = honest
    slot = terms["current_slot_id"]
    v, val = make_verifier(tmp_path, terms, inputs), validator(terms)
    first = submit(v, terms, results[:3])
    for d in first[:2]:
        val.validate(d.receipt)
        v.mark_posted(d.receipt)
    val.validate(first[2].receipt)  # accepted by settlement; mark_posted lost the race

    val.advance_lease(slot, 9)
    v.set_lease(slot, 9, settled_sequence=val.sequence)
    assert val.cumulative == v.posted_cumulative() == v.cumulative() == 3
    v.mark_posted(first[2].receipt)  # a late mark_posted is a no-op, not a rejection

    for d in submit(v, terms, [results[i] for i in order], epoch=9):
        if d.accepted:
            val.validate(d.receipt)
            v.mark_posted(d.receipt)
        else:
            assert d.reason == "duplicate" and d.row == results[2]["row"]
    assert val.cumulative == v.posted_cumulative() == v.cumulative() == 6
    assert v.accepted_rows() == {results[i]["row"] for i in range(6)}
    assert len({r["fields"]["job_id"] for r in v.receipts()}) == len(v.receipts()) == 6


def test_failover_refuses_a_settled_sequence_the_verifier_cannot_explain(tmp_path, inputs, honest):
    terms, results = honest
    slot = terms["current_slot_id"]
    v, val = make_verifier(tmp_path, terms, inputs), validator(terms)
    ds = submit(v, terms, results[:2])
    val.validate(ds[0].receipt)
    v.mark_posted(ds[0].receipt)
    for bad in (0, 3, -1, True):
        with pytest.raises(LeaseConflict):
            v.set_lease(slot, 9, settled_sequence=bad)
    assert (v.posted_cumulative(), v.cumulative()) == (1, 2)  # refused failovers change nothing
    v.set_lease(slot, 9, settled_sequence=1)
    assert (v.posted_cumulative(), v.cumulative()) == (1, 1)


def test_receipts_post_in_sequence_order(tmp_path, inputs, honest):
    terms, results = honest
    v = make_verifier(tmp_path, terms, inputs)
    ds = submit(v, terms, results[:2])
    with pytest.raises(PostRejected, match="order"):
        v.mark_posted(ds[1].receipt)
    with pytest.raises(PostRejected, match="unknown"):
        v.mark_posted({**ds[0].receipt, "signature": ds[1].receipt["signature"]})
    v.mark_posted(ds[0].receipt)
    v.mark_posted(ds[1].receipt)
    assert v.posted_cumulative() == 2


def test_ledger_without_receipt_status_is_refused(tmp_path, inputs):
    import sqlite3

    terms = terms_now()
    db = sqlite3.connect(tmp_path / "old.sqlite3")
    db.execute(
        "CREATE TABLE accepted (agreement_id TEXT NOT NULL, job_id TEXT NOT NULL, PRIMARY KEY (agreement_id, job_id))"
    )
    db.commit()
    db.close()
    with pytest.raises(ValueError, match="fresh ledger"):
        Verifier(tmp_path / "old.sqlite3", VERIFIER_KEY, terms, vrisk.RiskInputs(*inputs))


def test_asr14_05_advance_lease_before_reading_settled_sequence(tmp_path, inputs, honest):
    """ASR14-05: advance settlement lease before reading settled_sequence to block in-flight old-epoch receipts."""
    terms, results = honest
    slot = terms["current_slot_id"]
    v, val = make_verifier(tmp_path, terms, inputs), validator(terms)
    first = submit(v, terms, results[:3])
    for d in first[:2]:
        val.validate(d.receipt)
        v.mark_posted(d.receipt)
    in_flight = first[2].receipt  # signed at epoch 8, still in flight toward settlement

    # Step 1: advance settlement's lease first so no old-epoch receipt can land after the snapshot.
    val.advance_lease(slot, 9)
    with pytest.raises(ReceiptRejected, match="stale_epoch"):
        val.validate(in_flight)

    # Step 2: snapshot settled_sequence and move the verifier to epoch 9.
    settled = val.sequence
    assert settled == 2
    v.set_lease(slot, 9, settled_sequence=settled)
    assert (v.cumulative(), v.posted_cumulative()) == (2, 2)

    # Step 3: re-compute row 2 under epoch 9; sequence 3 lands cleanly without duplicate/gap.
    resigned = submit(v, terms, [results[2]], epoch=9)
    assert resigned[0].accepted
    assert val.validate(resigned[0].receipt) == 3
    v.mark_posted(resigned[0].receipt)
    assert val.cumulative == v.posted_cumulative() == 3
