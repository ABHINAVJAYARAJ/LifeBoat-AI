"""ASR-04: a credential that reads one run for a limited time, issued by the operator.

The static `LIFEBOAT_UI_TOKEN` still works: it is kept until the terminal uses these tokens.
"""

import hashlib
import hmac
import uuid
from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from lifeboat_control import app as control
from lifeboat_control.app import create_app

from .conftest import AUTH, TOKEN
from .test_control_api import parse_sse

UI_TOKEN = "ui-token-0123456789"
UI = {"Authorization": f"Bearer {UI_TOKEN}"}
NOW = 1_800_000_000


@pytest.fixture
def clock(monkeypatch):
    class Clock:
        now = float(NOW)

    monkeypatch.setattr(control.time, "time", lambda: Clock.now)
    return Clock


@pytest.fixture
def api(tmp_path, clock):
    with TestClient(create_app(tmp_path / "read.sqlite3", TOKEN, UI_TOKEN)) as c:
        yield c


def new_run(api):
    made = api.post("/runs", headers=AUTH, json={"scenario_id": "flex-swap-v1", "idempotency_key": uuid.uuid4().hex})
    return made.json()["run_id"]


def mint(api, run_id, **body):
    response = api.post(f"/runs/{run_id}/read-token", headers=AUTH, json=body or None)
    assert response.status_code == 201, response.text
    return response.json()


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def end(api, run_id):
    api.app.state.store.append_event(run_id, "run.rejected", "control", "CONFIGURED", {})


def test_a_read_token_reads_its_own_run_and_no_other(api):
    mine, other = new_run(api), new_run(api)
    issued = mint(api, mine)
    assert issued["run_id"] == mine
    assert datetime.fromisoformat(issued["expires_at"].replace("Z", "+00:00")).timestamp() == NOW + 300
    auth = bearer(issued["token"])
    assert api.get(f"/runs/{mine}", headers=auth).json()["run_id"] == mine
    end(api, mine)
    end(api, other)
    assert [e[1] for e in parse_sse(api.get(f"/runs/{mine}/events", headers=auth).text)] == [
        "run.created",
        "run.rejected",
    ]
    assert api.get(f"/runs/{other}", headers=auth).status_code == 403
    assert api.get(f"/runs/{other}/events", headers=auth).status_code == 403


def test_a_read_token_can_do_nothing_but_read(api):
    run_id = new_run(api)
    auth = bearer(mint(api, run_id)["token"])
    refused = [
        ("POST", "/runs", {"scenario_id": "flex-swap-v1", "idempotency_key": "idem-key-read"}),
        ("POST", f"/runs/{run_id}/read-token", None),
        ("POST", f"/runs/{run_id}/evidence", {}),
        ("POST", f"/runs/{run_id}/inject-failure", {}),
        ("POST", "/providers", {}),
        ("POST", "/parties", {}),
        ("POST", "/mandates", {}),
        ("GET", "/market/offers", None),
        ("GET", f"/receipts/{uuid.uuid4()}", None),
    ]
    for method, path, body in refused:
        assert api.request(method, path, headers=auth, json=body).status_code == 403, (method, path)


def test_only_the_operator_can_issue_a_read_token(api):
    run_id = new_run(api)
    for headers in ({}, UI, bearer(mint(api, run_id)["token"])):
        assert api.post(f"/runs/{run_id}/read-token", headers=headers).status_code == 403
    assert api.post(f"/runs/{uuid.uuid4()}/read-token", headers=AUTH).status_code == 404
    assert api.post("/runs/not-a-uuid/read-token", headers=AUTH).status_code == 422
    for ttl in (59, 301, 3600, 0, -1, "900", 60.5, True):
        assert api.post(f"/runs/{run_id}/read-token", headers=AUTH, json={"ttl_secs": ttl}).status_code == 422, ttl
    assert api.post(f"/runs/{run_id}/read-token", headers=AUTH, json={"ttl_secs": 60, "scope": "x"}).status_code == 422
    for ttl in (60, 300):
        expires = datetime.fromisoformat(
            mint(api, run_id, ttl_secs=ttl)["expires_at"].replace("Z", "+00:00")
        ).timestamp()
        assert expires == NOW + ttl


def test_a_read_token_stops_working_when_it_expires(api, clock):
    run_id = new_run(api)
    auth = bearer(mint(api, run_id, ttl_secs=60)["token"])
    clock.now = NOW + 59.9
    assert api.get(f"/runs/{run_id}", headers=auth).status_code == 200
    clock.now = NOW + 60
    assert api.get(f"/runs/{run_id}", headers=auth).status_code == 403
    assert api.get(f"/runs/{run_id}/events", headers=auth).status_code == 403


def test_an_open_stream_ends_when_its_read_token_expires(api, clock, monkeypatch):
    """The run is not finished, so only the expiry can end this stream."""
    run_id = new_run(api)
    auth = bearer(mint(api, run_id, ttl_secs=60)["token"])
    real_sleep = control.asyncio.sleep

    async def sleep(_):
        clock.now += 30
        await real_sleep(0)

    monkeypatch.setattr(control.asyncio, "sleep", sleep)
    events = parse_sse(api.get(f"/runs/{run_id}/events", headers=auth).text)
    assert [e[1] for e in events] == ["run.created"]
    assert clock.now >= NOW + 60
    # A new token resumes after the last event seen.
    end(api, run_id)
    again = {**bearer(mint(api, run_id)["token"]), "Last-Event-ID": "1"}
    assert [e[1] for e in parse_sse(api.get(f"/runs/{run_id}/events", headers=again).text)] == ["run.rejected"]


def test_a_forged_or_altered_read_token_is_refused(api, tmp_path, clock):
    mine, other = new_run(api), new_run(api)
    token = mint(api, mine, ttl_secs=60)["token"]
    prefix, run, expires, mac = token.split(".")
    assert (prefix, run, expires) == ("lbr1", mine, str(NOW + 60))

    def signed(key, scope):
        return f"{scope}.{hmac.new(key, scope.encode(), hashlib.sha256).hexdigest()}"

    forged = {
        "expiry extended": f"{prefix}.{run}.{NOW + 300}.{mac}",
        "run swapped": f"{prefix}.{other}.{expires}.{mac}",
        "signature truncated": token[:-1],
        "signature altered": token[:-1] + ("0" if token[-1] != "0" else "1"),
        "no signature": f"{prefix}.{run}.{expires}.",
        "signed with the admin token itself": signed(TOKEN.encode(), f"{prefix}.{run}.{expires}"),
        "signed with a key derived from the admin token": signed(
            hmac.new(TOKEN.encode(), b"LIFEBOAT_READ_TOKEN_V1", hashlib.sha256).digest(), f"{prefix}.{run}.{expires}"
        ),
        "signed with the UI token": signed(UI_TOKEN.encode(), f"{prefix}.{run}.{expires}"),
        "upper case": token.upper(),
        "trailing space": token + " ",
        "extra field": token + ".x",
    }
    for name, candidate in forged.items():
        for target in (mine, other):
            status = api.get(f"/runs/{target}", headers={"Authorization": f"Bearer {candidate}"}).status_code
            assert status == 403, (name, target)
    assert api.get(f"/runs/{mine}", headers={"Authorization": f"bearer {token}"}).status_code == 403
    assert api.get(f"/runs/{mine}", headers={"Authorization": token}).status_code == 403
    assert api.get(f"/runs/{mine}?token={token}").status_code == 403
    assert api.get(f"/runs/{mine}", headers=bearer(token)).status_code == 200
    # The signing key lives only in the process that issued the token: a restarted controller
    # on the same database and the same admin token does not honour it.
    with TestClient(create_app(tmp_path / "read.sqlite3", TOKEN, UI_TOKEN)) as restarted:
        assert restarted.get(f"/runs/{mine}", headers=bearer(token)).status_code == 403
        assert restarted.get(f"/runs/{mine}", headers=UI).status_code == 200


def test_the_static_tokens_still_read_every_run(api):
    """Kept until the terminal switches to read tokens; this is the open part of ASR-04."""
    first, second = new_run(api), new_run(api)
    for headers in (AUTH, UI):
        for run_id in (first, second):
            assert api.get(f"/runs/{run_id}", headers=headers).status_code == 200
    assert api.get(f"/runs/{first}").status_code == 403


def test_the_token_does_not_contain_the_secrets_it_was_made_from(api):
    token = mint(api, new_run(api))["token"]
    assert TOKEN not in token and UI_TOKEN not in token
    assert token != mint(api, new_run(api))["token"]


def test_events_committed_after_the_token_expired_are_not_delivered(api, clock, monkeypatch):
    """The token expires while the stream is reading: what that read returned is not sent."""
    run_id = new_run(api)
    auth = bearer(mint(api, run_id, ttl_secs=60)["token"])
    store = api.app.state.store
    events_after = store.events_after

    def slow_read(run, seq):
        if seq:  # the second poll: the token expires and an event lands before the read returns
            clock.now = NOW + 60
            store.append_event(run_id, "run.rejected", "control", "CONFIGURED", {})
        return events_after(run, seq)

    monkeypatch.setattr(store, "events_after", slow_read)
    monkeypatch.setattr(control, "SSE_POLL_SECS", 0)
    events = parse_sse(api.get(f"/runs/{run_id}/events", headers=auth).text)
    assert [e[1] for e in events] == ["run.created"]
