"""Worker authentication, fencing, heartbeats and signed acknowledgements."""

import json
import time

import pytest
from fastapi.testclient import TestClient
from lifeboat_control.app import create_app
from lifeboat_control.app import telemetry_sha256 as control_telemetry_sha256
from lifeboat_schema import models, vectors, wire
from lifeboat_worker import acks, commands, telemetry, training
from lifeboat_worker.client import ControlPlaneClient, ControlPlaneError, sign_enrolment, telemetry_sha256
from lifeboat_worker.fence import (
    Fenced,
    FileFence,
    HeartbeatFence,
    Lease,
    LeaseUnverified,
    write_lease_file,
)
from lifeboat_worker.g1 import write_command
from lifeboat_worker.identity import load_or_create

from .compute_helpers import run_cli, spawn_cli, terms_now
from .conftest import AUTH, TOKEN

SLOT = vectors.uid("slot-current")


def lease_file(path, epoch, worker, ttl=60):
    write_lease_file(path, SLOT, epoch, worker, ttl)


def test_file_fence_rules(tmp_path):
    me = "aa" * 32
    path = tmp_path / "lease"
    fence = FileFence(path, Lease(SLOT, 7), me)
    with pytest.raises(LeaseUnverified):
        fence.check()
    lease_file(path, 7, me)
    fence.check()
    lease_file(path, 8, me)
    with pytest.raises(Fenced):
        fence.check()
    lease_file(path, 7, "bb" * 32)
    with pytest.raises(Fenced):
        fence.check()
    lease_file(path, 7, me, ttl=-1)
    with pytest.raises(LeaseUnverified):
        fence.check()


class FlipFence:
    """Fence that reports a newer epoch after `n` successful checks."""

    def __init__(self, n):
        self.lease, self.n, self.calls = Lease(SLOT, 7), n, 0

    def check(self):
        self.calls += 1
        if self.calls > self.n:
            raise Fenced("newer epoch")


def test_fenced_worker_stops_before_the_next_chunk(tmp_path):
    fence = FlipFence(3)
    with pytest.raises(Fenced):
        training.train(str(tmp_path), 100, fence)
    assert sorted(p.name for p in tmp_path.glob("step-*")) == [training.checkpoint_name(s) for s in (10, 20, 30)]


def test_heartbeat_fence_ttl_and_epoch():
    now = [0.0]
    replies = []

    def beat():
        r = replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    fence = HeartbeatFence(Lease(SLOT, 7), beat, ttl_secs=10, clock=lambda: now[0])
    replies.append(OSError("down"))
    with pytest.raises(LeaseUnverified):
        fence.check()  # never confirmed: fail safe
    replies.append({"lease_epoch": 7, "fenced": False})
    fence.check()
    now[0] = 5
    replies.append(OSError("partition"))
    fence.check()  # within TTL
    now[0] = 11
    replies.append(OSError("partition"))
    with pytest.raises(LeaseUnverified):
        fence.check()
    replies.append({"lease_epoch": 8, "fenced": True})
    with pytest.raises(Fenced):
        fence.check()


def test_stale_epoch_worker_process_is_fenced(tmp_path):
    ident = load_or_create(tmp_path / "w.key")
    lease_file(tmp_path / "lease", 8, ident.public_hex)
    args = ["train", "--key", "w.key", "--lease-file", "lease", "--slot", SLOT, "--epoch", "7", "--dir", "c"]
    rc, out = run_cli(args, tmp_path)
    assert rc == 3 and out["outcome"] == "fenced"
    assert not (tmp_path / "c").exists() or not list((tmp_path / "c").glob("step-*"))


def test_expired_lease_pauses_worker(tmp_path):
    ident = load_or_create(tmp_path / "w.key")
    lease_file(tmp_path / "lease", 7, ident.public_hex, ttl=-1)
    args = ["train", "--key", "w.key", "--lease-file", "lease", "--slot", SLOT, "--epoch", "7", "--dir", "c"]
    rc, out = run_cli(args, tmp_path)
    assert rc == 4 and out["outcome"] == "lease_unverified"


# --- control plane -------------------------------------------------------


PROVIDER_KEY = vectors.key("provider")
PROVIDER_ID = vectors.uid("provider")


@pytest.fixture()
def control(tmp_path):
    app = create_app(tmp_path / "control.sqlite3", TOKEN)
    with TestClient(app) as http:
        signer = wire.base58_encode(bytes.fromhex(wire.public_key_hex(PROVIDER_KEY)))
        r = http.post("/providers", headers=AUTH, json={"provider_id": PROVIDER_ID, "signer_id": signer})
        assert r.status_code == 201

        def transport(path, body, headers):
            r = http.post(path, json=body, headers=headers)
            return r.status_code, r.json()

        yield app, ControlPlaneClient(transport)


def grant(ident, key=PROVIDER_KEY, **changes):
    now = int(time.time())
    kwargs = dict(
        provider_id=PROVIDER_ID,
        pool_id=vectors.uid("pool"),
        worker_id_hex=ident.public_hex,
        resource_class="cpu",
        capacity=1,
        not_before=now - 60,
        expires_at=now + 3600,
    )
    kwargs.update(changes)
    return sign_enrolment(key, **kwargs)


def test_telemetry_digest_matches_control_plane():
    sample = telemetry.sample()
    assert telemetry_sha256(sample) == control_telemetry_sha256(sample)
    assert sample["provenance"] == "MEASURED" and sample["resource_class"] == "cpu"
    assert sample["process"]["rss_bytes"] > 0
    json.dumps(sample, allow_nan=False)


def test_enrolled_worker_registers_and_heartbeats(control, tmp_path):
    app, client = control
    ident = load_or_create(tmp_path / "w.key")
    worker = client.register(ident, grant(ident))
    assert worker["worker_id"] == ident.public_b58
    ack = client.heartbeat(ident, slot_id=None, lease_epoch=0, telemetry=telemetry.sample())
    assert ack["fenced"] is False
    assert client.heartbeat(ident, slot_id=None, lease_epoch=0, telemetry={})["sequence"] > ack["sequence"]


def test_registration_needs_a_valid_grant_for_this_key(control, tmp_path):
    app, client = control
    ident = load_or_create(tmp_path / "w.key")
    other = load_or_create(tmp_path / "other.key")
    with pytest.raises(ValueError):
        client.register(ident, grant(other))
    for bad in (grant(ident, key=vectors.key("intruder")), grant(ident, expires_at=int(time.time()) - 1)):
        with pytest.raises(ControlPlaneError) as exc:
            client.register(ident, bad)
        assert exc.value.status == 403


def test_unregistered_heartbeat_is_rejected(control, tmp_path):
    app, client = control
    ident = load_or_create(tmp_path / "w.key")
    with pytest.raises(ControlPlaneError) as exc:
        client.heartbeat(ident, slot_id=None, lease_epoch=0, telemetry={})
    assert exc.value.status == 403


def test_heartbeat_fence_against_control_plane(control, tmp_path):
    app, client = control
    ident = load_or_create(tmp_path / "w.key")
    client.register(ident, grant(ident))
    # Lease grants belong to the Principal's saga; set the worker row directly for this test.
    store = app.state.store

    def set_lease(epoch):
        db = store._connect()
        db.execute("UPDATE workers SET slot_id=?, lease_epoch=? WHERE worker_id=?", (SLOT, epoch, ident.public_hex))
        db.commit()
        db.close()

    set_lease(7)
    fence = HeartbeatFence(
        Lease(SLOT, 7), lambda: client.heartbeat(ident, slot_id=SLOT, lease_epoch=7, telemetry=telemetry.sample())
    )
    fence.check()
    set_lease(8)
    with pytest.raises(Fenced):
        fence.check()


def test_heartbeat_sequence_is_monotonic_across_clients(tmp_path):
    c1 = ControlPlaneClient(None)
    first = c1.next_sequence()
    time.sleep(0.001)
    assert ControlPlaneClient(None).next_sequence() > first


# --- acknowledgements ----------------------------------------------------


def test_acks_sign_existing_layout_and_verify(tmp_path):
    terms = terms_now()
    ident = load_or_create(tmp_path / "w.key")
    cmd, subject = vectors.uid("cmd"), "ab" * 32
    ack = acks.build(
        ident,
        kind="stop",
        role="worker",
        terms=terms,
        slot_id=SLOT,
        lease_epoch=7,
        command_id=cmd,
        subject_sha256=subject,
    )
    assert len(wire.encode("ack", ack["fields"])) == wire.message_length("ack")
    acks.verify(
        ack,
        terms=terms,
        signer_hex=ident.public_hex,
        kind="stop",
        slot_id=SLOT,
        lease_epoch=7,
        command_id=cmd,
        subject_sha256=subject,
    )
    models.Ack(**acks.to_api(ack))
    bad = [
        {"lease_epoch": 6},
        {"kind": "checkpoint"},
        {"command_id": vectors.uid("other")},
        {"subject_sha256": "cd" * 32},
        {"signer_hex": "00" * 32},
        {"terms": {**terms, "max_units": "999"}},
    ]
    for override in bad:
        kwargs = dict(
            terms=terms,
            signer_hex=ident.public_hex,
            kind="stop",
            slot_id=SLOT,
            lease_epoch=7,
            command_id=cmd,
            subject_sha256=subject,
        )
        kwargs.update(override)
        with pytest.raises(acks.AckRejected):
            acks.verify(ack, **kwargs)
    tampered = {
        "fields": {**ack["fields"], "occurred_at": str(int(ack["fields"]["occurred_at"]) + 1)},
        "signature": ack["signature"],
    }
    with pytest.raises(acks.AckRejected, match="signature"):
        acks.verify(tampered, terms=terms, signer_hex=ident.public_hex, kind="stop", slot_id=SLOT, lease_epoch=7)


def test_worker_process_signs_checkpoint_stop_and_resume_acks(tmp_path):
    terms = terms_now()
    (tmp_path / "terms.json").write_text(json.dumps(terms))
    ident = load_or_create(tmp_path / "w.key")
    lease_file(tmp_path / "lease", 7, ident.public_hex)
    base = [
        "train",
        "--key",
        "w.key",
        "--lease-file",
        "lease",
        "--slot",
        SLOT,
        "--epoch",
        "7",
        "--dir",
        "c",
        "--terms",
        "terms.json",
    ]
    rc, out = run_cli(
        [
            *base,
            "--stop-at",
            "40",
            "--checkpoint-command",
            write_command(tmp_path, "c1", "checkpoint", terms, SLOT, 7),
            "--stop-command",
            write_command(tmp_path, "c2", "stop", terms, SLOT, 7),
        ],
        tmp_path,
    )
    assert rc == 0 and [a["fields"]["kind"] for a in out["acks"]] == ["1", "2"]
    for a, kind in zip(out["acks"], ("checkpoint", "stop"), strict=True):
        acks.verify(
            a,
            terms=terms,
            signer_hex=ident.public_hex,
            kind=kind,
            slot_id=SLOT,
            lease_epoch=7,
            subject_sha256=out["checkpoint_sha256"],
        )
    rc, res = run_cli([*base, "--resume-command", write_command(tmp_path, "c3", "resume", terms, SLOT, 7)], tmp_path)
    assert rc == 0 and res["step"] == 100
    acks.verify(
        res["acks"][0],
        terms=terms,
        signer_hex=ident.public_hex,
        kind="resume",
        slot_id=SLOT,
        lease_epoch=7,
        command_id=vectors.uid("c3"),
        subject_sha256=out["checkpoint_sha256"],
    )


def _forged_stop(tmp_path, terms, key=None, **changes):
    now = int(time.time())
    args = dict(
        kind="stop",
        terms=terms,
        slot_id=SLOT,
        lease_epoch=7,
        command_id=vectors.uid("forged"),
        issued_at=now,
        respond_by=now + 30,
    )
    args.update(changes)
    path = tmp_path / "forged.json"
    path.write_text(json.dumps(commands.sign(key or vectors.key("buyer"), **args)))
    return str(path)


@pytest.mark.parametrize(
    "case",
    ["wrong signer", "wrong epoch", "wrong kind", "unsigned"],
)
def test_worker_refuses_an_unverified_command_before_acting(tmp_path, case):
    terms = terms_now()
    (tmp_path / "terms.json").write_text(json.dumps(terms))
    ident = load_or_create(tmp_path / "w.key")
    lease_file(tmp_path / "lease", 7, ident.public_hex)
    base = ["train", "--key", "w.key", "--lease-file", "lease", "--slot", SLOT, "--epoch", "7"]
    base += ["--dir", "c", "--terms", "terms.json", "--stop-at", "40"]
    controller = vectors.key("controller")
    if case == "wrong signer":
        flag = ["--stop-command", _forged_stop(tmp_path, terms)]
    elif case == "wrong epoch":
        flag = ["--stop-command", _forged_stop(tmp_path, terms, controller, lease_epoch=6)]
    elif case == "wrong kind":
        flag = ["--stop-command", write_command(tmp_path, "c1", "resume", terms, SLOT, 7)]
    elif case == "unsigned":
        doc = json.loads(open(write_command(tmp_path, "c1", "stop", terms, SLOT, 7)).read())
        (tmp_path / "unsigned.json").write_text(json.dumps({"fields": doc["fields"], "signature": ""}))
        flag = ["--stop-command", "unsigned.json"]
    rc, out = run_cli([*base, *flag], tmp_path)
    assert rc == 6 and out["outcome"] == "command_rejected" and out["acks"] == []
    assert training.checkpoint_name(40) not in [p.name for p in (tmp_path / "c").glob("*.ckpt")]


def _cmd_setup(tmp_path):
    terms = terms_now()
    (tmp_path / "terms.json").write_text(json.dumps(terms))
    ident = load_or_create(tmp_path / "w.key")
    lease_file(tmp_path / "lease", 7, ident.public_hex)
    base = ["train", "--key", "w.key", "--lease-file", "lease", "--slot", SLOT, "--epoch", "7"]
    return terms, ident, base + ["--dir", "c", "--terms", "terms.json"]


def test_a_redelivered_stop_reemits_its_ack_and_does_nothing_else(tmp_path):
    terms, _, base = _cmd_setup(tmp_path)
    stop = ["--stop-command", write_command(tmp_path, "c1", "stop", terms, SLOT, 7)]
    rc, first = run_cli([*base, "--stop-at", "40", *stop], tmp_path)
    assert rc == 0 and len(first["acks"]) == 1
    # A replay asking to stop somewhere else gets the same proof back and moves nothing.
    rc, again = run_cli([*base, "--stop-at", "50", *stop], tmp_path)
    assert rc == 0 and again["outcome"] == "redelivered" and again["acks"] == first["acks"]
    assert training.checkpoint_name(50) not in [p.name for p in (tmp_path / "c").glob("*.ckpt")]
    # A redelivery needs no checkpoint state: a corrupt LATEST pointer does not hide the stored ack.
    (tmp_path / "c" / "LATEST").write_text("{")
    rc, again = run_cli([*base, "--stop-at", "40", *stop], tmp_path)
    assert rc == 0 and again["acks"] == first["acks"]
    # The same id signed for another kind is still a replay.
    other = ["--resume-command", write_command(tmp_path, "c1", "resume", terms, SLOT, 7)]
    rc, out = run_cli([*base, *other], tmp_path)
    assert rc == 6 and "replayed" in out["reason"]


def test_a_stop_pair_cut_off_after_the_checkpoint_ack_completes_on_redelivery(tmp_path):
    terms, ident, base = _cmd_setup(tmp_path)
    pair = [
        "--checkpoint-command",
        write_command(tmp_path, "c1", "checkpoint", terms, SLOT, 7),
        "--stop-command",
        write_command(tmp_path, "c2", "stop", terms, SLOT, 7),
    ]
    rc, first = run_cli([*base, "--stop-at", "40", *pair], tmp_path)
    assert rc == 0 and len(first["acks"]) == 2
    # Simulate a crash after the checkpoint ack was stored and before the stop ack was.
    store = tmp_path / "c" / "commands.seen"
    store.write_text(store.read_text().splitlines(keepends=True)[0])
    rc, again = run_cli([*base, "--stop-at", "40", *pair], tmp_path)
    assert rc == 0 and again["outcome"] == "redelivered" and again["acks"][0] == first["acks"][0]
    acks.verify(
        again["acks"][1],
        terms=terms,
        signer_hex=ident.public_hex,
        kind="stop",
        slot_id=SLOT,
        lease_epoch=7,
        command_id=vectors.uid("c2"),
        subject_sha256=first["checkpoint_sha256"],
    )
    rc, third = run_cli([*base, "--stop-at", "40", *pair], tmp_path)
    assert rc == 0 and third["acks"] == again["acks"]


def test_a_new_stop_beside_a_redelivered_one_is_refused_once_training_moved_on(tmp_path):
    terms, _, base = _cmd_setup(tmp_path)
    ckpt = ["--checkpoint-command", write_command(tmp_path, "c1", "checkpoint", terms, SLOT, 7)]
    rc, _ = run_cli([*base, "--stop-at", "40", *ckpt], tmp_path)
    assert rc == 0
    rc, _ = run_cli([*base, "--target", "60"], tmp_path)
    assert rc == 0
    stop = ["--stop-command", write_command(tmp_path, "c3", "stop", terms, SLOT, 7)]
    rc, out = run_cli([*base, "--stop-at", "80", *ckpt, *stop], tmp_path)
    assert rc == 6 and "moved on" in out["reason"] and out["acks"] == []
    rc, out = run_cli([*base, "--stop-at", "80", *stop], tmp_path)  # the stop id was not spent
    assert rc == 0 and out["step"] == 80 and len(out["acks"]) == 1


def _start_resume(tmp_path, terms, base):
    rc, stopped = run_cli(
        [*base, "--stop-at", "40", "--stop-command", write_command(tmp_path, "c1", "stop", terms, SLOT, 7)], tmp_path
    )
    assert rc == 0
    resume = ["--resume-command", write_command(tmp_path, "c2", "resume", terms, SLOT, 7)]
    proc = spawn_cli([*base, *resume, "--delay-ms", "800"], tmp_path)
    store = tmp_path / "c" / "commands.seen"
    deadline = time.time() + 30
    while time.time() < deadline and vectors.uid("c2") not in (store.read_text() if store.exists() else ""):
        time.sleep(0.02)
    return stopped, resume, proc


@pytest.mark.parametrize("failure", ["fenced", "lease lapsed", "killed"])
def test_a_signed_resume_ack_survives_failure_and_redelivery(tmp_path, failure):
    """ASR19-01: once the resume ack is signed it is in every output and re-emitted, never lost or re-signed."""
    terms, ident, base = _cmd_setup(tmp_path)
    stopped, resume, proc = _start_resume(tmp_path, terms, base)
    if failure == "killed":
        proc.kill()
        proc.communicate(timeout=10)
        lost = None
    else:
        lease_file(
            tmp_path / "lease", 8 if failure == "fenced" else 7, ident.public_hex, ttl=60 if failure == "fenced" else -1
        )
        stdout, _ = proc.communicate(timeout=30)
        out = json.loads(stdout.strip().splitlines()[-1])
        assert proc.returncode == (3 if failure == "fenced" else 4) and len(out["acks"]) == 1
        lost = out["acks"][0]
    lease_file(tmp_path / "lease", 7, ident.public_hex)
    rc, res = run_cli([*base, *resume], tmp_path)
    assert rc == 0 and res["step"] == 100 and len(res["acks"]) == 1
    if lost is not None:
        assert res["acks"][0] == lost  # identical signature, not a second ack
    acks.verify(
        res["acks"][0],
        terms=terms,
        signer_hex=ident.public_hex,
        kind="resume",
        slot_id=SLOT,
        lease_epoch=7,
        command_id=vectors.uid("c2"),
        subject_sha256=stopped["checkpoint_sha256"],
    )


def test_an_ack_signed_after_the_response_window_is_flagged_late(tmp_path):
    """ASR19-02: the window is re-checked when the ack is signed."""
    terms, _, base = _cmd_setup(tmp_path)
    stop = _forged_stop(tmp_path, terms, vectors.key("controller"), respond_by=int(time.time()) + 1)
    rc, out = run_cli([*base, "--stop-at", "40", "--stop-command", stop, "--delay-ms", "600"], tmp_path)
    assert rc == 0 and len(out["acks"]) == 1
    respond_by = json.loads(open(tmp_path / stop).read())["fields"]["respond_by"]
    assert int(out["acks"][0]["fields"]["occurred_at"]) > int(respond_by)
    assert out["late_acks"] == [vectors.uid("forged")]
    rc, again = run_cli([*base, "--stop-at", "40", "--stop-command", stop], tmp_path)
    assert rc == 0 and again["acks"] == out["acks"] and again["late_acks"] == [vectors.uid("forged")]  # ASR19-06
    stop2 = write_command(tmp_path, "c9", "stop", terms, SLOT, 7)
    rc, out = run_cli([*base, "--stop-at", "50", "--stop-command", stop2], tmp_path)
    assert rc == 0 and out["late_acks"] == []


@pytest.mark.parametrize(
    "tamper",
    ["empty ack", "no fields", "other epoch", "other slot", "other terms", "bad signature", "other signer"],
)
def test_a_stored_ack_is_checked_before_it_is_reemitted(tmp_path, tamper):
    """ASR19-05/07: a malformed or foreign stored ack fails closed (exit 6) instead of being re-emitted."""
    terms, _, base = _cmd_setup(tmp_path)
    stop = ["--stop-command", write_command(tmp_path, "c1", "stop", terms, SLOT, 7)]
    rc, first = run_cli([*base, "--stop-at", "40", *stop], tmp_path)
    assert rc == 0
    store = tmp_path / "c" / "commands.seen"
    rec = json.loads(store.read_text())
    a = rec["ack"]
    if tamper == "empty ack":
        rec["ack"] = {}
    elif tamper == "no fields":
        rec["ack"] = {"signature": a["signature"]}
    elif tamper == "other epoch":
        a["fields"]["lease_epoch"] = "8"
    elif tamper == "other slot":
        a["fields"]["slot_id"] = vectors.uid("other-slot")
    elif tamper == "other terms":
        a["fields"]["terms_hash"] = "00" * 32
    elif tamper == "bad signature":
        a["signature"] = "00" * 64
    else:
        rec["ack"] = acks.build(
            load_or_create(tmp_path / "other.key"),
            kind="stop",
            role="worker",
            terms=terms,
            slot_id=SLOT,
            lease_epoch=7,
            command_id=vectors.uid("c1"),
            subject_sha256=first["checkpoint_sha256"],
        )
    store.write_text(json.dumps(rec) + "\n")
    rc, out = run_cli([*base, "--stop-at", "40", *stop], tmp_path)
    assert rc == 6 and out["outcome"] == "command_rejected" and out["acks"] == []


def test_an_unreadable_command_store_is_refused_with_exit_6(tmp_path):
    terms, _, base = _cmd_setup(tmp_path)
    (tmp_path / "c").mkdir()
    (tmp_path / "c" / "commands.seen").write_bytes(b"\xff\xfe\n")
    rc, out = run_cli(
        [*base, "--stop-at", "40", "--stop-command", write_command(tmp_path, "c1", "stop", terms, SLOT, 7)], tmp_path
    )
    assert rc == 6 and "unreadable" in out["reason"] and out["acks"] == []


def test_a_rejected_invocation_spends_no_command(tmp_path):
    terms = terms_now()
    (tmp_path / "terms.json").write_text(json.dumps(terms))
    ident = load_or_create(tmp_path / "w.key")
    lease_file(tmp_path / "lease", 7, ident.public_hex)
    base = ["train", "--key", "w.key", "--lease-file", "lease", "--slot", SLOT, "--epoch", "7"]
    base += ["--dir", "c", "--terms", "terms.json", "--stop-at", "40"]
    good = ["--checkpoint-command", write_command(tmp_path, "c1", "checkpoint", terms, SLOT, 7)]
    rc, out = run_cli([*base, *good, "--stop-command", _forged_stop(tmp_path, terms)], tmp_path)
    assert rc == 6 and out["acks"] == []
    stop = ["--stop-command", write_command(tmp_path, "c2", "stop", terms, SLOT, 7)]
    rc, out = run_cli([*base, *good, *stop], tmp_path)
    assert rc == 0 and [a["fields"]["kind"] for a in out["acks"]] == ["1", "2"]


def test_a_stop_command_without_a_stop_step_is_refused(tmp_path):
    terms = terms_now()
    (tmp_path / "terms.json").write_text(json.dumps(terms))
    ident = load_or_create(tmp_path / "w.key")
    lease_file(tmp_path / "lease", 7, ident.public_hex)
    base = ["train", "--key", "w.key", "--lease-file", "lease", "--slot", SLOT, "--epoch", "7"]
    base += ["--dir", "c", "--terms", "terms.json"]
    rc, out = run_cli([*base, "--stop-command", write_command(tmp_path, "c1", "stop", terms, SLOT, 7)], tmp_path)
    assert rc == 6 and "--stop-at" in out["reason"] and not list((tmp_path / "c").glob("*.ckpt"))
