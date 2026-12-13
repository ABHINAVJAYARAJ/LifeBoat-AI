"""Security boundaries of the control-plane skeleton (decisions 6, 7 and 8).

Each test states the property G1 needs. Where the foundation code does not have
it yet, the test is marked with its finding and fails the build once fixed.
"""

from __future__ import annotations

import base64
import time
import uuid
from pathlib import Path

import pytest
from lifeboat_schema import vectors, wire

from ..conftest import AUTH, TOKEN
from ..test_control_api import PUB_B58, heartbeat, registration
from .conftest import finding

ROOT = Path(__file__).resolve().parents[2]


def new_run(client, scenario="assurance"):
    body = {"scenario_id": scenario, "idempotency_key": uuid.uuid4().hex}
    return client.post("/runs", headers=AUTH, json=body).json()["run_id"]


# --- bearer authentication -------------------------------------------------


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": TOKEN},
        {"Authorization": f"bearer {TOKEN}"},
        {"Authorization": f"Bearer {TOKEN} "},
        {"Authorization": f"Bearer {TOKEN[:-1]}"},
        {"Authorization": f"Bearer {TOKEN}x"},
        {"Authorization": "Bearer "},
        {"Authorization": f"Basic {TOKEN}"},
        {"X-Api-Key": TOKEN},
        {"Cookie": f"token={TOKEN}"},
    ],
)
def test_every_protected_route_rejects_bad_credentials(client, headers):
    run_id = new_run(client)
    routes = [
        ("POST", "/runs"),
        ("GET", f"/runs/{run_id}"),
        ("GET", f"/runs/{run_id}/events"),
        ("POST", "/nodes/challenge"),
        ("GET", "/market/offers"),
        ("POST", "/mandates"),
        ("GET", f"/receipts/{uuid.uuid4()}"),
        ("POST", f"/runs/{run_id}/inject-failure"),
    ]
    for method, path in routes:
        assert client.request(method, path, headers=headers, json={}).status_code == 403, (method, path)


def test_token_in_the_url_is_never_accepted(client):
    """Decision 7: a credential in a query string ends up in logs, history and Referer headers."""
    run_id = new_run(client)
    for name in ("token", "access_token", "authorization", "api_key"):
        assert client.get(f"/runs/{run_id}/events?{name}={TOKEN}").status_code == 403
        assert client.get(f"/runs/{run_id}?{name}=Bearer%20{TOKEN}").status_code == 403


def test_every_route_except_health_and_signed_worker_calls_needs_the_token(app):
    open_routes = set()
    for route in app.routes:
        dependencies = [d.dependency.__name__ for d in getattr(route, "dependencies", [])]
        if "authed" not in dependencies and route.path not in (
            "/openapi.json",
            "/docs",
            "/docs/oauth2-redirect",
            "/redoc",
        ):
            open_routes.add(route.path)
    assert open_routes == {"/health", "/nodes/register", "/nodes/{worker_id}/heartbeat"}


def test_health_discloses_nothing_sensitive(client):
    body = client.get("/health").text
    assert TOKEN not in body and "simulated" in body


@finding("ASR-04", "one shared admin token: there is no read-only or run-scoped credential a browser could hold")
def test_the_credential_that_reads_the_stream_cannot_issue_commands(client):
    """Decision 7: the terminal needs a credential that reads one run's events and does nothing else.

    The only credential today is LIFEBOAT_API_TOKEN. It opens the stream, and it also creates
    runs and mints worker challenges, so a browser holding it holds a privileged credential.
    When scoped credentials exist, point `stream_credential` at one and remove the marker.
    """
    stream_credential = AUTH
    run_id = new_run(client)
    app = client.app
    app.state.store.append_event(run_id, "run.rejected", "assurance", "CONFIGURED", {})
    assert client.get(f"/runs/{run_id}/events", headers=stream_credential).status_code == 200
    assert client.post("/nodes/challenge", headers=stream_credential).status_code == 403
    body = {"scenario_id": "x", "idempotency_key": uuid.uuid4().hex}
    assert client.post("/runs", headers=stream_credential, json=body).status_code == 403


def test_no_credential_is_committed_for_the_frontend():
    """No .env file and no token-looking literal under apps/ (the terminal does not exist yet)."""
    hits = []
    for path in (ROOT / "apps").rglob("*"):
        if not path.is_file() or "node_modules" in path.parts or "__pycache__" in path.parts:
            continue
        if path.name.startswith(".env"):
            hits.append(str(path))
        elif path.suffix in (".ts", ".tsx", ".js", ".json", ".html") and "LIFEBOAT_API_TOKEN" in path.read_text(
            errors="ignore"
        ):
            hits.append(str(path))
    assert hits == []


# --- worker onboarding (decision 8) ---------------------------------------


@finding("ASR-02", "capacity is outside the signed registration bytes and is stored as declared")
def test_declared_capacity_is_covered_by_the_signature(client):
    body = registration(client)
    assert client.post("/nodes/register", json={**body, "capacity": 4096}).status_code == 403


@finding("ASR-02", "self-declared worker attributes are served with provenance MEASURED")
def test_declared_capacity_is_not_labelled_measured(client):
    worker = client.post("/nodes/register", json=registration(client)).json()
    assert worker["provenance"] != "MEASURED"


@finding("ASR-03", "a challenge is not bound to a provider: any key can enrol under any provider_id")
def test_registration_needs_provider_approval(client):
    """The challenge is minted with the admin token and names no provider, pool or key.

    Whoever holds one challenge can enrol an arbitrary key as a worker of a provider that
    never approved it. A valid signature proves possession of that key and nothing more.
    """
    stranger = vectors.key("buyer")
    body = registration(client, key=stranger)
    body["provider_id"] = str(uuid.uuid4())  # a provider that was never told about this key
    fields = {
        "version": "1",
        "provider_id": body["provider_id"],
        "pool_id": body["pool_id"],
        "resource_class": "1",
        "challenge": body["challenge"],
        "issued_at": str(int(time.time())),
        "signer_id": wire.public_key_hex(stranger),
    }
    body["issued_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(fields["issued_at"])))
    body["signature"] = base64.b64encode(bytes.fromhex(wire.sign("registration", fields, stranger))).decode()
    assert client.post("/nodes/register", json=body).status_code == 403


def test_registration_signature_binds_every_signed_field(client):
    body = registration(client)
    for name, value in [
        ("provider_id", str(uuid.uuid4())),
        ("pool_id", str(uuid.uuid4())),
        ("resource_class", "gpu"),
        ("challenge", "cd" * 32),
        ("issued_at", "2026-12-13T08:00:01Z"),
    ]:
        assert client.post("/nodes/register", json={**body, name: value}).status_code in (403, 409), name
    assert client.post("/nodes/register", json=body).status_code == 201


def test_a_challenge_is_single_use_even_when_registration_fails(client):
    """A challenge burned by a duplicate-key attempt must not be reusable (no oracle for key enumeration)."""
    first = registration(client)
    assert client.post("/nodes/register", json=first).status_code == 201
    second = registration(client)
    assert client.post("/nodes/register", json=second).status_code == 409
    assert client.post("/nodes/register", json=second).status_code == 409


# --- fencing and stale state ------------------------------------------------


def test_a_fenced_heartbeat_is_reported_and_never_adopts_the_workers_epoch(client, app):
    client.post("/nodes/register", json=registration(client))
    url = f"/nodes/{PUB_B58}/heartbeat"
    slot = vectors.uid("slot-current")
    for sequence, epoch in enumerate((1, 5, 2**53 - 1), start=1):
        ack = client.post(url, json=heartbeat(sequence, epoch=epoch, slot=slot)).json()
        assert ack == {"worker_id": PUB_B58, "sequence": sequence, "lease_epoch": 0, "fenced": True}
    row = app.state.store.get_worker(wire.base58_decode(PUB_B58).hex())
    assert (row["lease_epoch"], row["slot_id"]) == (0, None)


def test_heartbeat_replay_and_reordering_are_rejected(client):
    client.post("/nodes/register", json=registration(client))
    url = f"/nodes/{PUB_B58}/heartbeat"
    captured = heartbeat(5)
    assert client.post(url, json=captured).status_code == 200
    assert client.post(url, json=captured).status_code == 409
    for older in (1, 4, 5):
        assert client.post(url, json=heartbeat(older)).status_code == 409
    assert client.post(url, json=heartbeat(6, sent=int(time.time()) + 3600)).status_code == 403


def test_one_workers_heartbeat_cannot_be_posted_for_another(client):
    client.post("/nodes/register", json=registration(client))
    other = vectors.key("seller")
    client.post("/nodes/register", json=registration(client, key=other))
    other_b58 = wire.base58_encode(bytes.fromhex(wire.public_key_hex(other)))
    assert client.post(f"/nodes/{other_b58}/heartbeat", json=heartbeat(1)).status_code == 403
    mixed = {**heartbeat(1, key=other), "signer_id": PUB_B58}
    assert client.post(f"/nodes/{PUB_B58}/heartbeat", json=mixed).status_code == 403


# --- event log ----------------------------------------------------------------


def test_events_of_one_run_never_leak_into_another(client, app):
    first, second = new_run(client, "one"), new_run(client, "two")
    app.state.store.append_event(first, "offer.quoted", "market", "CONFIGURED", {"marker": "only-first"})
    assert all(e["run_id"] == second for e in app.state.store.events_after(second, 0))
    assert "only-first" not in str(app.state.store.events_after(second, 0))


def test_event_log_refuses_illegal_and_post_terminal_events(client, app):
    run_id = new_run(client)
    store = app.state.store
    for illegal in ("settlement.confirmed", "workload.started", "run.created", "made.up"):
        with pytest.raises(Exception):  # noqa: B017 - any refusal is acceptable, silence is not
            store.append_event(run_id, illegal, "assurance", "CONFIGURED", {})
    store.append_event(run_id, "run.rejected", "assurance", "CONFIGURED", {})
    with pytest.raises(Exception):  # noqa: B017
        store.append_event(run_id, "offer.quoted", "assurance", "CONFIGURED", {})
    assert [e["seq"] for e in store.events_after(run_id, 0)] == [1, 2]
