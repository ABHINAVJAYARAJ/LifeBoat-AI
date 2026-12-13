import base64
import json
import sqlite3
import time
import uuid
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from lifeboat_control.app import create_app, telemetry_sha256
from lifeboat_schema import vectors, wire
from lifeboat_schema.saga import HAPPY_PATH

from .conftest import AUTH, TOKEN

HAPPY = [event for _, event in HAPPY_PATH]


def new_run(client, key="idem-key-0001", scenario="flex-swap-v1"):
    return client.post("/runs", headers=AUTH, json={"scenario_id": scenario, "idempotency_key": key})


def parse_sse(text):
    events = []
    for block in text.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.split("\n") if not line.startswith(":"))
        if lines:
            events.append((int(lines["id"]), lines["event"], json.loads(lines["data"])))
    return events


def test_health_is_public_and_labels_settlement_mode(client):
    body = client.get("/health").json()
    assert body["status"] == "ok" and body["settlement_mode"] == "simulated" and body["schema_version"] == 1


def test_token_required_and_must_be_configured(client, tmp_path):
    assert new_run(client).status_code == 202
    assert client.post("/runs", json={"scenario_id": "x", "idempotency_key": "idem-key-0002"}).status_code == 403
    bad = {"Authorization": "Bearer wrong"}
    for method, path in [
        ("get", f"/runs/{uuid.uuid4()}"),
        ("get", f"/runs/{uuid.uuid4()}/events"),
        ("post", "/nodes/challenge"),
        ("get", "/market/offers"),
    ]:
        assert getattr(client, method)(path, headers=bad).status_code == 403
    with pytest.raises(RuntimeError):
        create_app(tmp_path / "x.sqlite3", "short")


def test_run_creation_is_idempotent(client):
    first = new_run(client).json()
    again = new_run(client).json()
    assert first == again and first["state"] == "OBSERVE"
    assert new_run(client, scenario="other").status_code == 409
    assert new_run(client, key="idem-key-0003").json()["run_id"] != first["run_id"]


def test_invalid_requests_are_422_and_unknown_run_404(client):
    assert (
        client.post(
            "/runs", headers=AUTH, json={"scenario_id": "Bad Id", "idempotency_key": "idem-key-0001"}
        ).status_code
        == 422
    )
    assert (
        client.post("/runs", headers=AUTH, json={"scenario_id": "ok", "idempotency_key": "k", "x": 1}).status_code
        == 422
    )
    assert client.get(f"/runs/{uuid.uuid4()}", headers=AUTH).status_code == 404
    assert client.get(f"/runs/{uuid.uuid4()}/events", headers=AUTH).status_code == 404


def test_snapshot_and_sse_replay(app, client):
    run_id = new_run(client).json()["run_id"]
    store = app.state.store
    for event in HAPPY[1:]:
        store.append_event(run_id, event, "control", "CONFIGURED", {})
    snap = client.get(f"/runs/{run_id}", headers=AUTH).json()
    assert snap["state"] == "CLOSED" and snap["latest_seq"] == 14 and snap["interrupted"] and snap["resumed"]
    assert snap["ledger"] is None and snap["workers"] == []

    full = parse_sse(client.get(f"/runs/{run_id}/events", headers=AUTH).text)
    assert [e[0] for e in full] == list(range(1, 15))
    assert [e[1] for e in full] == HAPPY
    assert all(e[2]["seq"] == e[0] and e[2]["run_id"] == run_id and e[2]["schema_version"] == 1 for e in full)

    resumed = parse_sse(client.get(f"/runs/{run_id}/events", headers={**AUTH, "Last-Event-ID": "9"}).text)
    assert [e[0] for e in resumed] == [10, 11, 12, 13, 14]
    assert client.get(f"/runs/{run_id}/events", headers={**AUTH, "Last-Event-ID": "abc"}).status_code == 422


def test_store_rejects_illegal_transition_and_keeps_log_unchanged(app, client):
    from lifeboat_control.store import Conflict

    run_id = new_run(client).json()["run_id"]
    store = app.state.store
    with pytest.raises(Conflict):
        store.append_event(run_id, "escrow.funded", "control", "CONFIGURED", {})
    assert store.get_run(run_id)["latest_seq"] == 1
    assert len(store.events_after(run_id, 0)) == 1


def test_state_survives_restart_and_uses_wal(tmp_path):
    path = tmp_path / "durable.sqlite3"
    with TestClient(create_app(path, TOKEN)) as first:
        run_id = new_run(first).json()["run_id"]
        first.app.state.store.append_event(run_id, "offer.quoted", "control", "CONFIGURED", {})
    with TestClient(create_app(path, TOKEN)) as second:
        assert second.get(f"/runs/{run_id}", headers=AUTH).json()["state"] == "QUOTED"
        assert new_run(second).json()["run_id"] == run_id
    assert sqlite3.connect(path).execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_unowned_endpoints_answer_501_not_fake_data(client):
    assert client.get("/market/offers", headers=AUTH).status_code == 501
    assert client.post("/mandates", headers=AUTH, json={}).status_code == 501
    assert client.get(f"/receipts/{uuid.uuid4()}", headers=AUTH).status_code == 501
    assert client.post(f"/runs/{uuid.uuid4()}/inject-failure", headers=AUTH, json={}).status_code == 501


# --- worker registration and heartbeat ---------------------------------------

KEY = vectors.key("worker-seller")
PUB_HEX = wire.public_key_hex(KEY)
PUB_B58 = wire.base58_encode(bytes.fromhex(PUB_HEX))


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def b64(sig_hex):
    return base64.b64encode(bytes.fromhex(sig_hex)).decode()


def registration(client, key=KEY, challenge=None, issued=None):
    challenge = challenge or client.post("/nodes/challenge", headers=AUTH).json()["challenge"]
    issued = issued or int(time.time())
    pub = wire.public_key_hex(key)
    body = {
        "provider_id": vectors.uid("provider"),
        "pool_id": vectors.uid("pool"),
        "resource_class": "cpu",
        "capacity": 1,
        "challenge": challenge,
        "issued_at": iso(issued),
        "signer_id": wire.base58_encode(bytes.fromhex(pub)),
    }
    fields = {
        "version": "1",
        "provider_id": body["provider_id"],
        "pool_id": body["pool_id"],
        "resource_class": "1",
        "challenge": challenge,
        "issued_at": str(issued),
        "signer_id": pub,
    }
    body["signature"] = b64(wire.sign("registration", fields, key))
    return body


def heartbeat(sequence, epoch=0, slot=None, key=KEY, sent=None, telemetry=None):
    sent = sent or int(time.time())
    telemetry = telemetry if telemetry is not None else {"cpu_percent": 12, "provenance": "MEASURED"}
    pub = wire.public_key_hex(key)
    fields = {
        "version": "1",
        "slot_id": slot or "00000000-0000-0000-0000-000000000000",
        "lease_epoch": str(epoch),
        "sequence": str(sequence),
        "sent_at": str(sent),
        "telemetry_sha256": telemetry_sha256(telemetry),
        "signer_id": pub,
    }
    return {
        "slot_id": slot,
        "lease_epoch": epoch,
        "sequence": sequence,
        "sent_at": iso(sent),
        "telemetry": telemetry,
        "signer_id": wire.base58_encode(bytes.fromhex(pub)),
        "signature": b64(wire.sign("heartbeat", fields, key)),
    }


def test_worker_registers_with_signed_challenge(client):
    response = client.post("/nodes/register", json=registration(client))
    assert response.status_code == 201
    worker = response.json()
    assert worker["worker_id"] == PUB_B58 and worker["status"] == "registered" and worker["lease_epoch"] == 0


def test_registration_rejections(client):
    body = registration(client)
    tampered = {**body, "capacity": 1, "pool_id": str(uuid.uuid4())}
    assert client.post("/nodes/register", json=tampered).status_code == 403
    other = vectors.key("seller")
    forged = {**body, "signer_id": wire.base58_encode(bytes.fromhex(wire.public_key_hex(other)))}
    assert client.post("/nodes/register", json=forged).status_code == 403
    assert client.post("/nodes/register", json=registration(client, challenge="ab" * 32)).status_code == 409
    assert client.post("/nodes/register", json=registration(client, issued=int(time.time()) - 600)).status_code == 403
    assert client.post("/nodes/register", json=body).status_code == 201
    assert client.post("/nodes/register", json=body).status_code == 409  # challenge replay
    assert client.post("/nodes/register", json=registration(client)).status_code == 409  # same key again


def test_heartbeat_sequence_signature_and_fencing(client):
    client.post("/nodes/register", json=registration(client))
    url = f"/nodes/{PUB_B58}/heartbeat"
    ok = client.post(url, json=heartbeat(1))
    assert ok.status_code == 200 and ok.json() == {
        "worker_id": PUB_B58,
        "sequence": 1,
        "lease_epoch": 0,
        "fenced": False,
    }
    assert client.post(url, json=heartbeat(1)).status_code == 409  # replay
    idle = heartbeat(2)
    idle["slot_id"] = "00000000-0000-0000-0000-000000000000"
    assert client.post(url, json=idle).json()["fenced"] is False
    assert client.post(url, json=heartbeat(3)).status_code == 200
    assert client.post(url, json=heartbeat(3)).status_code == 409  # out of order
    stale_epoch = client.post(url, json=heartbeat(4, epoch=5, slot=vectors.uid("slot-current")))
    assert stale_epoch.status_code == 200 and stale_epoch.json()["fenced"] is True
    tampered = heartbeat(5)
    tampered["telemetry"]["cpu_percent"] = 99
    assert client.post(url, json=tampered).status_code == 403
    assert client.post(url, json=heartbeat(6, sent=int(time.time()) - 600)).status_code == 403
    other = vectors.key("seller")
    assert client.post(url, json=heartbeat(7, key=other)).status_code == 403
    other_b58 = wire.base58_encode(bytes.fromhex(wire.public_key_hex(other)))
    assert client.post(f"/nodes/{other_b58}/heartbeat", json=heartbeat(1, key=other)).status_code == 403
