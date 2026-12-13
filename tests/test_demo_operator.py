"""Tests for the loopback-gated `POST /demo/runs` operator runner."""

from __future__ import annotations

import threading

from fastapi.testclient import TestClient
from lifeboat_control.app import READ_TOKEN_PREFIX, create_app

API_TOKEN = "demo-admin-token-0123456789abcdef"
UI_TOKEN = "demo-ui-token-fedcba9876543210"


def test_demo_route_absent_unless_flag_is_one(tmp_path, monkeypatch):
    monkeypatch.delenv("LIFEBOAT_DEMO_OPERATOR", raising=False)
    monkeypatch.setenv("LIFEBOAT_CHAIN_MODE", "offline")
    app = create_app(tmp_path / "control.sqlite3", api_token=API_TOKEN, ui_token=UI_TOKEN)
    client = TestClient(app, client=("127.0.0.1", 50000))
    assert client.post("/demo/runs").status_code == 404

    monkeypatch.setenv("LIFEBOAT_DEMO_OPERATOR", "0")
    app_zero = create_app(tmp_path / "control-zero.sqlite3", api_token=API_TOKEN, ui_token=UI_TOKEN)
    assert TestClient(app_zero, client=("127.0.0.1", 50000)).post("/demo/runs").status_code == 404


def test_demo_route_refuses_non_loopback_clients_and_forwarded_headers(tmp_path, monkeypatch):
    monkeypatch.setenv("LIFEBOAT_DEMO_OPERATOR", "1")
    monkeypatch.setenv("LIFEBOAT_CHAIN_MODE", "offline")
    started = []
    app = create_app(
        tmp_path / "control.sqlite3",
        api_token=API_TOKEN,
        ui_token=UI_TOKEN,
        demo_runner_fn=lambda store, run_id, adapter: started.append(run_id),
    )

    # Default TestClient host ("testclient") is not a loopback IP -> 403.
    assert TestClient(app).post("/demo/runs").status_code == 403
    # Public IP -> 403.
    assert TestClient(app, client=("198.51.100.10", 50000)).post("/demo/runs").status_code == 403
    # Loopback client with non-loopback X-Forwarded-For -> 403.
    loopback = TestClient(app, client=("127.0.0.1", 50000))
    assert loopback.post("/demo/runs", headers={"X-Forwarded-For": "203.0.113.9"}).status_code == 403
    assert loopback.post("/demo/runs", headers={"X-Forwarded-For": "127.0.0.1, 10.0.0.5"}).status_code == 403
    # RFC 7239 Forwarded header -> 403.
    assert loopback.post("/demo/runs", headers={"Forwarded": "for=127.0.0.1"}).status_code == 403
    # Non-loopback Origin header -> 403; loopback Origin -> 201.
    assert loopback.post("/demo/runs", headers={"Origin": "https://evil.example"}).status_code == 403
    assert started == []

    good_origin = loopback.post("/demo/runs", headers={"Origin": "http://localhost:5173"})
    assert good_origin.status_code == 201, good_origin.text
    app.state.demo_runner.wait(timeout=5.0)
    assert len(started) == 1

    # IPv6 loopback ::1 is accepted.
    v6 = TestClient(app, client=("::1", 50000))
    res = v6.post("/demo/runs")
    assert res.status_code == 201, res.text
    app.state.demo_runner.wait(timeout=5.0)
    assert len(started) == 2


def test_demo_route_rejects_second_concurrent_run_with_409_and_scopes_token(tmp_path, monkeypatch):
    monkeypatch.setenv("LIFEBOAT_DEMO_OPERATOR", "1")
    monkeypatch.setenv("LIFEBOAT_CHAIN_MODE", "offline")
    release = threading.Event()
    entered = threading.Event()

    def blocked_runner(store, run_id, adapter):
        entered.set()
        release.wait(timeout=10.0)

    app = create_app(
        tmp_path / "control.sqlite3",
        api_token=API_TOKEN,
        ui_token=UI_TOKEN,
        demo_runner_fn=blocked_runner,
    )
    client = TestClient(app, client=("127.0.0.1", 50000))

    first = client.post("/demo/runs")
    assert first.status_code == 201, first.text
    body = first.json()
    assert set(body) == {"run_id", "token", "expires_at"}
    assert body["token"].startswith(f"{READ_TOKEN_PREFIX}.")
    assert API_TOKEN not in body["token"] and UI_TOKEN not in body["token"]
    assert entered.wait(timeout=5.0)

    # Second concurrent request is refused with 409.
    second = client.post("/demo/runs")
    assert second.status_code == 409

    # Returned token reads this run's snapshot, but cannot mutate or access admin endpoints.
    read_headers = {"Authorization": f"Bearer {body['token']}"}
    snap = client.get(f"/runs/{body['run_id']}", headers=read_headers)
    assert snap.status_code == 200 and snap.json()["run_id"] == body["run_id"]
    assert (
        client.post(
            "/runs", headers=read_headers, json={"scenario_id": "flex-swap-v1", "idempotency_key": "x"}
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/runs/{body['run_id']}/evidence", headers=read_headers, json={"type": "slot.future_locked"}
        ).status_code
        == 403
    )

    release.set()
    app.state.demo_runner.wait(timeout=5.0)

    # Once finished, a new demo run is permitted again.
    third = client.post("/demo/runs")
    assert third.status_code == 201
    app.state.demo_runner.wait(timeout=5.0)


def test_demo_route_runs_real_autonomous_lifecycle_in_offline_mode(tmp_path, monkeypatch):
    monkeypatch.setenv("LIFEBOAT_DEMO_OPERATOR", "1")
    monkeypatch.setenv("LIFEBOAT_CHAIN_MODE", "offline")
    app = create_app(tmp_path / "control.sqlite3", api_token=API_TOKEN, ui_token=UI_TOKEN)
    client = TestClient(app, client=("127.0.0.1", 50000))

    assert client.get("/health").json()["settlement_mode"] == "simulated"
    res = client.post("/demo/runs")
    assert res.status_code == 201, res.text
    body = res.json()
    app.state.demo_runner.wait(timeout=60.0)
    assert app.state.demo_runner.last_error is None

    snap = client.get(f"/runs/{body['run_id']}", headers={"Authorization": f"Bearer {body['token']}"}).json()
    assert snap["state"] == "CLOSED"
    assert snap["interrupted"] is True
    assert snap["resumed"] is True
    assert snap["ledger"]["settlement_mode"] == "simulated"
    assert snap["ledger"]["chain_status"] == "none"
    assert snap["ledger"]["provider_payable_base_units"] == "12000000"
    assert snap["ledger"]["seller_payable_base_units"] == "15000000"
    assert snap["ledger"]["fee_payable_base_units"] == "3000000"
    assert snap["ledger"]["refund_base_units"] == "20000000"
    quoted = [e for e in app.state.store.events_after(body["run_id"], 0) if e["type"] == "offer.quoted"]
    assert len(quoted) == 1
    market_meta = quoted[0]["payload"].get("market")
    assert market_meta and market_meta["route"] == "flex"
    assert market_meta["current_offer_id"] and market_meta["future_offer_id"]
    assert "negotiation_mode" in market_meta


def test_failed_demo_run_records_run_failed_event(tmp_path, monkeypatch):
    """ASR37-04: a background demo failure must be visible as a sanitized run event."""
    monkeypatch.setenv("LIFEBOAT_DEMO_OPERATOR", "1")

    def boom(store, run_id, adapter):
        raise RuntimeError("simulated chain failure at /home/ubuntu/secret/key.json\nstack")

    app = create_app(tmp_path / "fail.sqlite3", api_token=API_TOKEN, ui_token=UI_TOKEN, demo_runner_fn=boom)
    client = TestClient(app, client=("127.0.0.1", 50000))
    res = client.post("/demo/runs")
    assert res.status_code == 201
    run_id = res.json()["run_id"]
    app.state.demo_runner.wait(timeout=5.0)
    assert "simulated chain failure" in (app.state.demo_runner.last_error or "")

    events = app.state.store.events_after(run_id, 0)
    failed = [e for e in events if e["type"] in ("run.rejected", "run.aborting", "run.disputed")]
    assert len(failed) == 1
    assert "/home/ubuntu" not in failed[0]["payload"]["error"]
    assert "<path>" in failed[0]["payload"]["error"]
    assert failed[0]["payload"]["reason"] == failed[0]["payload"]["error"]
    snap = client.get(f"/runs/{run_id}", headers={"Authorization": f"Bearer {res.json()['token']}"}).json()
    assert snap["state"] == "REJECTED"
