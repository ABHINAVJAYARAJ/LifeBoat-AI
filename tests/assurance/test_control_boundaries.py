"""Security boundaries of the control-plane skeleton (decisions 6, 7 and 8).

Each test states the property G1 needs. Where the foundation code does not have
it yet, the test is marked with its finding and fails the build once fixed.
"""

from __future__ import annotations

import time
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from lifeboat_control.app import create_app
from lifeboat_schema import vectors, wire

from ..conftest import AUTH, TOKEN
from ..test_control_api import (
    PROVIDER_ID,
    PROVIDER_KEY,
    PUB_B58,
    add_provider,
    enrolment,
    heartbeat,
    registration,
)
from .conftest import finding

ROOT = Path(__file__).resolve().parents[2]


def new_run(client, scenario="assurance"):
    body = {"scenario_id": scenario, "idempotency_key": uuid.uuid4().hex}
    return client.post("/runs", headers=AUTH, json=body).json()["run_id"]


# --- bearer authentication -------------------------------------------------

UI_TOKEN = "ui-token-0123456789"
UI = {"Authorization": f"Bearer {UI_TOKEN}"}
PROVIDER_BODY = {
    "provider_id": PROVIDER_ID,
    "signer_id": wire.base58_encode(bytes.fromhex(wire.public_key_hex(PROVIDER_KEY))),
}


@pytest.fixture()
def ui_client(tmp_path):
    with TestClient(create_app(tmp_path / "ui.sqlite3", TOKEN, UI_TOKEN)) as c:
        yield c


def protected_routes(run_id):
    """(method, path, valid body, needs the admin token)."""
    return [
        ("POST", "/runs", {"scenario_id": "assurance", "idempotency_key": uuid.uuid4().hex}, False),
        ("GET", f"/runs/{run_id}", None, False),
        ("GET", f"/runs/{run_id}/events", None, False),
        ("GET", "/market/offers", None, False),
        ("GET", f"/receipts/{uuid.uuid4()}", None, False),
        ("POST", "/providers", PROVIDER_BODY, True),
        ("POST", "/mandates", {}, True),
        ("POST", f"/runs/{run_id}/inject-failure", {}, True),
        ("POST", "/parties", {}, True),
        ("POST", f"/runs/{run_id}/evidence", {}, True),
        ("POST", f"/runs/{run_id}/commands", {}, True),
        ("POST", f"/runs/{run_id}/meter", {}, True),
        ("POST", f"/runs/{run_id}/read-token", None, True),
    ]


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
        {"Authorization": "Bearer None"},
        {"Authorization": f"Basic {TOKEN}"},
        {"X-Api-Key": TOKEN},
        {"Cookie": f"token={TOKEN}"},
    ],
)
def test_every_protected_route_rejects_bad_credentials(client, headers):
    """`client` has no UI token configured, so 'Bearer None' must not match an unset token."""
    for method, path, body, _ in protected_routes(new_run(client)):
        assert client.request(method, path, headers=headers, json=body).status_code == 403, (method, path)


def test_token_in_the_url_is_never_accepted(ui_client):
    """Decision 7: a credential in a query string ends up in logs, history and Referer headers."""
    run_id = new_run(ui_client)
    for token in (TOKEN, UI_TOKEN):
        for name in ("token", "access_token", "authorization", "api_key"):
            assert ui_client.get(f"/runs/{run_id}/events?{name}={token}").status_code == 403
            assert ui_client.get(f"/runs/{run_id}?{name}=Bearer%20{token}").status_code == 403


def test_every_route_declares_its_credential(app):
    """Without a token: only health and the three grant- or signature-authenticated worker calls."""
    by_dependency: dict[str, set[str]] = {"admin": set(), "ui": set(), "reader": set(), "none": set()}
    for route in app.routes:
        if route.path in ("/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc"):
            continue
        names = [d.dependency.__name__ for d in getattr(route, "dependencies", [])] or ["none"]
        for method in route.methods - {"HEAD"}:
            by_dependency[names[0]].add(f"{method} {route.path}")
    assert by_dependency["none"] == {
        "GET /health",
        "POST /nodes/challenge",
        "POST /nodes/register",
        "POST /nodes/{worker_id}/heartbeat",
    }
    assert by_dependency["admin"] == {
        "POST /providers",
        "POST /mandates",
        "POST /runs/{run_id}/inject-failure",
        "POST /parties",
        "POST /runs/{run_id}/evidence",
        "POST /runs/{run_id}/commands",
        "POST /runs/{run_id}/meter",
        "POST /runs/{run_id}/read-token",
    }
    assert by_dependency["reader"] == {"GET /runs/{run_id}", "GET /runs/{run_id}/events"}


def test_health_discloses_nothing_sensitive(ui_client):
    body = ui_client.get("/health").text
    assert TOKEN not in body and UI_TOKEN not in body and "simulated" in body


def test_the_ui_credential_cannot_reach_any_admin_route(ui_client):
    """Decision 7 (ASR-04, fixed in #5): the browser's credential reads runs and starts one, nothing else."""
    run_id = new_run(ui_client)
    ui_client.app.state.store.append_event(run_id, "run.rejected", "assurance", "CONFIGURED", {})  # ends the stream
    for method, path, body, admin_only in protected_routes(run_id):
        status = ui_client.request(method, path, headers=UI, json=body).status_code
        assert (status == 403) is admin_only, (method, path, status)
        assert ui_client.request(method, path, headers=AUTH, json=body).status_code != 403, (method, path)


@finding("ASR-04", "the UI token is one static secret for every browser and every run")
def test_the_ui_credential_is_scoped_to_one_run(ui_client):
    """Residual of decision 7: whoever extracts the token from the page can read every run, indefinitely.

    When per-run, expiring stream credentials exist, issue one for `mine` here and remove the marker.
    """
    mine, other = new_run(ui_client), new_run(ui_client)
    credential_for_mine = UI
    assert ui_client.get(f"/runs/{mine}", headers=credential_for_mine).status_code == 200
    assert ui_client.get(f"/runs/{other}", headers=credential_for_mine).status_code == 403


def test_unauthenticated_callers_get_403_before_any_validation_detail(client):
    assert client.post("/providers", json={"provider_id": "not-a-uuid"}).status_code == 403


def test_no_credential_is_committed_for_the_frontend():
    """No .env file and no token variable in web sources under apps/ (the terminal does not exist yet)."""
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


# --- worker onboarding (decision 8; ASR-02 and ASR-03, fixed in #5) --------


def test_declared_capacity_is_covered_by_both_signatures(client):
    body = registration(client)
    inflated = {**body, "enrolment": {**body["enrolment"], "capacity": 4096}}
    assert client.post("/nodes/register", json=inflated).status_code == 403
    worker = client.post("/nodes/register", json=body).json()
    assert (worker["capacity"], worker["provenance"]) == (1, "CONFIGURED")


def test_a_key_cannot_enrol_without_the_providers_grant(client):
    """A worker signature proves possession of a key, nothing more: the provider must have named that key."""
    stranger = vectors.key("buyer")
    add_provider(client)
    self_signed, _ = enrolment(worker=stranger, provider=stranger)
    assert client.post("/nodes/challenge", json=self_signed).status_code == 403
    unknown_provider, _ = enrolment(worker=stranger, provider_id=str(uuid.uuid4()))
    assert client.post("/nodes/challenge", json=unknown_provider).status_code == 403
    # A grant issued to another worker gives the stranger a challenge to no one's benefit.
    others_grant = enrolment()
    assert (
        client.post("/nodes/register", json=registration(client, key=stranger, grant=others_grant)).status_code == 403
    )
    # Without any grant there is no challenge at all, even with the admin token.
    assert client.post("/nodes/challenge", headers=AUTH).status_code == 422


def test_a_grant_cannot_be_moved_to_another_provider_or_reused_after_expiry(client):
    add_provider(client)
    second_provider, second_key = str(uuid.uuid4()), vectors.key("seller")
    assert add_provider(client, key=second_key, provider_id=second_provider).status_code == 201
    grant, _ = enrolment()
    assert client.post("/nodes/challenge", json={**grant, "provider_id": second_provider}).status_code == 403
    now = int(time.time())
    assert client.post("/nodes/challenge", json=enrolment(not_before=now - 7200, expires=now)[0]).status_code == 403
    assert client.post("/nodes/challenge", json=enrolment(not_before=now + 5)[0]).status_code == 403


def test_a_challenge_is_single_use_and_bound_to_nothing_weaker_than_the_grant(client):
    first = registration(client)
    assert client.post("/nodes/register", json=first).status_code == 201
    assert client.post("/nodes/register", json=first).status_code == 409
    again = registration(client)  # fresh challenge, same key
    assert client.post("/nodes/register", json=again).status_code == 409
    assert client.post("/nodes/register", json=again).status_code == 409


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
