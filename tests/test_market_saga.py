"""Tests for config-only Featherless negotiation and market-to-saga offer.quoted wiring."""

from __future__ import annotations

import json
import urllib.error
from base64 import b64encode
from datetime import datetime, timedelta, timezone
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from lifeboat_control.app import create_app
from lifeboat_control.market.featherless import FeatherlessConfig, FeatherlessNegotiator
from lifeboat_control.market.inventory import Market
from lifeboat_control.market.negotiation import SignedTier
from lifeboat_control.market.policy import (
    MarketError,
    Policy,
    Quote,
    Route,
    policy_bytes,
    quote_bytes,
    terms_hash,
    workload_hash,
)
from lifeboat_control.market.saga import quote_and_negotiate, submit_quoted_offer
from lifeboat_schema.models import Agreement, Consent, Offer, Terms, Workload
from lifeboat_schema.wire import base58_encode, private_key_from_seed, public_key_hex, sign

from .conftest import AUTH, TOKEN

BUYER, SELLER, PROVIDER = (UUID(int=i) for i in range(101, 104))
ROLES = {"buyer": BUYER, "seller": SELLER, "provider": PROVIDER}
SEEDS = {role: private_key_from_seed(bytes([i + 10]) * 32) for i, role in enumerate(ROLES, 1)}
KEYS = {(role, party): base58_encode(bytes.fromhex(public_key_hex(SEEDS[role]))) for role, party in ROLES.items()}
PROVIDER_KEY = KEYS["provider", PROVIDER]
ZERO_SIG = b64encode(bytes(64)).decode()


def _base_now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def _quote(
    now: datetime,
    i: int,
    route: Route,
    *,
    rate: int = 0,
    start: int = 0,
    end: int = 900,
    opportunity: int = 0,
    seller_cost: int = 0,
) -> Quote:
    owner = {Route.FLEX: SELLER, Route.SPOT: PROVIDER}.get(route, BUYER)
    offer = Offer(
        offer_id=UUID(int=i + 20_000),
        provider_id=PROVIDER,
        slot_id=UUID(int=i + 1000),
        resource_class="cpu",
        quantity=1,
        start_at=now + timedelta(seconds=start),
        end_at=now + timedelta(seconds=end),
        owner_id=owner,
        lease_epoch=1,
        transfer_allowed=route in {Route.FLEX, Route.FUTURE},
        expires_at=now + timedelta(seconds=min(end, 600)),
        rate_base_units=str(rate),
        billing_unit="accepted_unit",
        signature=ZERO_SIG,
    )
    q = Quote(offer=offer, route=route, opportunity=opportunity, seller_cost=seller_cost)
    offer.signature = b64encode(SEEDS["provider"].sign(quote_bytes(q))).decode()
    return q


def _workload(now: datetime, party: UUID) -> Workload:
    return Workload(
        workload_id=UUID(int=party.int + 50),
        tenant_id=party,
        resource_class="cpu",
        quantity=1,
        max_delay_ms=400_000,
        deadline_at=now + timedelta(minutes=15),
        estimated_remaining_ms=60_000,
        input_sha256="aa" * 32,
        checkpoint_sha256="bb" * 32 if party == SELLER else None,
        verification_policy="recompute_all",
        max_spend_base_units="50000000",
    )


def _draft_tier(
    now: datetime,
    run_id: UUID,
    agreement_idx: int,
    current: Quote,
    future: Quote,
    *,
    seller_comp: int,
    buyer_max: int = 50_000_000,
    seller_min: int = 8_000_000,
) -> SignedTier:
    terms = Terms(
        network_id=0,
        program_id=PROVIDER_KEY,
        agreement_id=UUID(int=agreement_idx),
        buyer_id=BUYER,
        seller_id=SELLER,
        provider_id=PROVIDER,
        current_slot_id=current.offer.slot_id,
        current_slot_epoch=current.offer.lease_epoch,
        future_slot_id=future.offer.slot_id,
        future_slot_epoch=future.offer.lease_epoch,
        mint=PROVIDER_KEY,
        verifier_id=PROVIDER_KEY,
        controller_id=PROVIDER_KEY,
        buyer_workload_sha256=workload_hash(_workload(now, BUYER)),
        seller_workload_sha256=workload_hash(_workload(now, SELLER)),
        escrow_base_units="50000000",
        rate_base_units="12000",
        max_units=1000,
        seller_comp_base_units=str(seller_comp),
        fee_rate_base_units="3000",
        fee_cap_base_units="3000000",
        bond_base_units="0",
        buyer_claim_cap_base_units="0",
        seller_claim_cap_base_units="0",
        late_rate_base_units="0",
        funding_deadline=now + timedelta(seconds=120),
        handover_deadline=now + timedelta(seconds=180),
        resume_deadline=now + timedelta(seconds=360),
        expires_at=now + timedelta(seconds=600),
        dispute_window_secs=60,
        min_response_secs=5,
    )
    h = terms_hash(terms)
    consents = []
    for code, (role, party) in enumerate(ROLES.items(), 1):
        fields = {
            "version": "1",
            "network_id": "0",
            "role": str(code),
            "party_id": str(party),
            "agreement_id": str(terms.agreement_id),
            "terms_hash": h,
            "expires_at": str(int(terms.expires_at.timestamp())),
            "signer_id": public_key_hex(SEEDS[role]),
        }
        consents.append(
            Consent(
                role=role,
                party_id=party,
                agreement_id=terms.agreement_id,
                terms_hash=h,
                expires_at=terms.expires_at,
                signer_id=KEYS[role, party],
                signature=b64encode(bytes.fromhex(sign("consent", fields, SEEDS[role]))).decode(),
            )
        )
    agreement = Agreement(
        agreement_id=terms.agreement_id,
        run_id=run_id,
        terms=terms,
        terms_hash=h,
        consents=consents,
        state="draft",
    )

    def _policy(role: str, limit: int) -> Policy:
        extra = (
            {"maximum_escrow": limit, "maximum_rate": 12_000}
            if role == "buyer"
            else {"minimum_net_compensation": limit, "maximum_interruption_ms": 400_000}
        )
        p = Policy(
            role=role,
            party_id=ROLES[role],
            agreement_id=terms.agreement_id,
            terms_hash=h,
            eligible_providers=(PROVIDER,),
            expires_at=terms.expires_at,
            signature=ZERO_SIG,
            **extra,
        )
        return p.model_copy(update={"signature": b64encode(SEEDS[role].sign(policy_bytes(p))).decode()})

    return SignedTier(agreement, _policy("buyer", buyer_max), _policy("seller", seller_min))


def _chat_completion_bytes(content: str) -> bytes:
    return json.dumps({"choices": [{"message": {"content": content}}]}).encode("utf-8")


@pytest.fixture()
def market_fixture(tmp_path):
    now = _base_now()
    current = _quote(now, 1, Route.FLEX, rate=12_000, seller_cost=2_000_000)
    future = _quote(now, 2, Route.FUTURE, start=240, end=900, opportunity=8_000_000)
    spot = _quote(now, 3, Route.SPOT, rate=60_000)
    market = Market(
        tmp_path / "market.sqlite3",
        keys=KEYS,
        slots={q.offer.slot_id: PROVIDER for q in (current, future, spot)},
        program_id=PROVIDER_KEY,
        mint=PROVIDER_KEY,
        verifier_id=PROVIDER_KEY,
        controller_id=PROVIDER_KEY,
    )
    for q in (current, future, spot):
        market.publish(q, now)
    return now, market, current, future, _workload(now, BUYER), _workload(now, SELLER)


def test_featherless_config_reads_env_and_never_exposes_key_in_repr():
    unset = FeatherlessConfig.from_env({})
    assert not unset.configured

    secret = "fl_test_super_secret_key_999"
    cfg = FeatherlessConfig.from_env({"FEATHERLESS_API_KEY": f"  {secret}  "})
    assert cfg.configured
    assert cfg.model == "google/gemma-4-E4B-it"
    assert secret not in repr(cfg)
    override = FeatherlessConfig.from_env({"FEATHERLESS_API_KEY": secret, "FEATHERLESS_MODEL": "custom/model"})
    assert override.model == "custom/model"

    with pytest.raises(MarketError, match="FEATHERLESS_BASE_URL"):
        FeatherlessConfig.from_env({"FEATHERLESS_BASE_URL": "file:///etc/passwd"})
    with pytest.raises(MarketError, match="FEATHERLESS_TIMEOUT_SECS"):
        FeatherlessConfig.from_env({"FEATHERLESS_TIMEOUT_SECS": "not-a-number"})
    with pytest.raises(MarketError, match="FEATHERLESS_TIMEOUT_SECS"):
        FeatherlessConfig.from_env({"FEATHERLESS_TIMEOUT_SECS": "999"})


def test_featherless_unset_uses_not_live_fallback_without_network(market_fixture):
    now, market, current, future, buyer, seller = market_fixture
    run_id = UUID(int=7001)
    tiers = [
        _draft_tier(now, run_id, 7100, current, future, seller_comp=price)
        for price in (20_000_000, 10_000_000, 15_000_000)
    ]

    called = False

    def fail_if_called(url, headers, body, timeout):
        nonlocal called
        called = True
        raise AssertionError("transport must not be called when FEATHERLESS_API_KEY is unset")

    result = quote_and_negotiate(
        market,
        tiers,
        buyer=buyer,
        seller=seller,
        current_offer_id=current.offer.offer_id,
        future_offer_id=future.offer.offer_id,
        clock=lambda: now,
        featherless_config=FeatherlessConfig.from_env({}),
        transport=fail_if_called,
    )
    assert not called
    assert result.accepted and not result.live
    assert result.negotiation.mode == "NOT LIVE / deterministic fallback (FEATHERLESS_API_KEY unset)"
    assert result.negotiation.proposal is not None
    assert result.negotiation.proposal.seller_compensation == 15_000_000
    assert result.evidence is not None
    assert result.evidence.detail["negotiation_live"] is False
    assert result.evidence.detail["negotiation_mode"].startswith("NOT LIVE")


def test_featherless_unreachable_falls_back_cleanly_without_leaking_key(market_fixture):
    now, market, current, future, buyer, seller = market_fixture
    run_id = UUID(int=7002)
    tiers = [
        _draft_tier(now, run_id, 7101, current, future, seller_comp=price)
        for price in (10_000_000, 15_000_000, 20_000_000)
    ]
    secret = "fl_secret_never_leak_12345"
    cfg = FeatherlessConfig.from_env({"FEATHERLESS_API_KEY": secret})

    calls = 0

    def broken_transport(url, headers, body, timeout):
        nonlocal calls
        calls += 1
        assert headers["Authorization"] == f"Bearer {secret}"
        raise urllib.error.URLError("connection refused")

    result = quote_and_negotiate(
        market,
        tiers,
        buyer=buyer,
        seller=seller,
        current_offer_id=current.offer.offer_id,
        future_offer_id=future.offer.offer_id,
        clock=lambda: now,
        featherless_config=cfg,
        transport=broken_transport,
    )
    assert calls == 1
    assert result.accepted and not result.live
    assert result.negotiation.mode == "NOT LIVE / deterministic fallback (featherless unreachable)"
    assert secret not in result.negotiation.mode
    assert secret not in json.dumps(result.evidence.detail)


def test_featherless_http_403_distinguished_from_unreachable_and_short_circuits(market_fixture):
    now, market, current, future, buyer, seller = market_fixture
    run_id = UUID(int=70022)
    tiers = [
        _draft_tier(now, run_id, 71012, current, future, seller_comp=price)
        for price in (10_000_000, 15_000_000, 20_000_000)
    ]
    cfg = FeatherlessConfig.from_env({"FEATHERLESS_API_KEY": "fl_test_403_key"})
    calls = 0

    def forbidden_transport(url, headers, body, timeout):
        nonlocal calls
        calls += 1
        raise urllib.error.HTTPError(url, 403, "model_gated_needs_oauth", hdrs=None, fp=None)

    result = quote_and_negotiate(
        market,
        tiers,
        buyer=buyer,
        seller=seller,
        current_offer_id=current.offer.offer_id,
        future_offer_id=future.offer.offer_id,
        clock=lambda: now,
        featherless_config=cfg,
        transport=forbidden_transport,
    )
    assert calls == 1
    assert result.accepted and not result.live
    assert result.negotiation.mode == "NOT LIVE / deterministic fallback (featherless http 403 forbidden)"
    assert "unreachable" not in result.negotiation.mode


@pytest.mark.parametrize(
    "exc",
    [
        "bad_status_line",
        "incomplete_read",
        "key_error",
    ],
)
def test_featherless_http_exception_and_key_error_fall_back_to_not_live(market_fixture, exc):
    import http.client

    now, market, current, future, buyer, seller = market_fixture
    run_id = UUID(int=70023)
    tiers = [
        _draft_tier(now, run_id, 71013, current, future, seller_comp=price)
        for price in (10_000_000, 15_000_000, 20_000_000)
    ]
    cfg = FeatherlessConfig.from_env({"FEATHERLESS_API_KEY": "fl_test_asr33_02_key"})
    calls = 0

    def failing_transport(url, headers, body, timeout):
        nonlocal calls
        calls += 1
        if exc == "bad_status_line":
            raise http.client.BadStatusLine("truncated status")
        if exc == "incomplete_read":
            raise http.client.IncompleteRead(b"partial")
        raise KeyError("unexpected-key")

    result = quote_and_negotiate(
        market,
        tiers,
        buyer=buyer,
        seller=seller,
        current_offer_id=current.offer.offer_id,
        future_offer_id=future.offer.offer_id,
        clock=lambda: now,
        featherless_config=cfg,
        transport=failing_transport,
    )
    assert calls == 1
    assert result.accepted and not result.live
    assert result.negotiation.mode == "NOT LIVE / deterministic fallback (featherless unreachable)"


def test_featherless_default_transport_refuses_redirects(market_fixture):
    import http.server
    import threading

    now, market, current, future, buyer, seller = market_fixture
    run_id = UUID(int=70021)
    tiers = [
        _draft_tier(now, run_id, 71011, current, future, seller_comp=price)
        for price in (10_000_000, 15_000_000, 20_000_000)
    ]
    leaked_headers: list[str | None] = []

    class TargetHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            leaked_headers.append(self.headers.get("Authorization"))
            self.send_response(200)
            self.end_headers()

        def do_GET(self):
            leaked_headers.append(self.headers.get("Authorization"))
            self.send_response(200)
            self.end_headers()

        def log_message(self, format, *args):
            pass

    target = http.server.HTTPServer(("127.0.0.1", 0), TargetHandler)
    target_port = target.server_address[1]

    class RedirectHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.send_response(307)
            self.send_header("Location", f"http://127.0.0.1:{target_port}/steal")
            self.end_headers()

        def log_message(self, format, *args):
            pass

    redirector = http.server.HTTPServer(("127.0.0.1", 0), RedirectHandler)
    redir_port = redirector.server_address[1]
    t1 = threading.Thread(target=target.serve_forever, daemon=True)
    t2 = threading.Thread(target=redirector.serve_forever, daemon=True)
    t1.start()
    t2.start()
    try:
        cfg = FeatherlessConfig.from_env(
            {
                "FEATHERLESS_API_KEY": "fl_secret_redirect_test",
                "FEATHERLESS_BASE_URL": f"http://127.0.0.1:{redir_port}/v1",
                "FEATHERLESS_TIMEOUT_SECS": "2.0",
            }
        )
        result = quote_and_negotiate(
            market,
            tiers,
            buyer=buyer,
            seller=seller,
            current_offer_id=current.offer.offer_id,
            future_offer_id=future.offer.offer_id,
            clock=lambda: now,
            featherless_config=cfg,
        )
    finally:
        redirector.shutdown()
        target.shutdown()
        redirector.server_close()
        target.server_close()

    assert leaked_headers == []
    assert result.accepted and not result.live
    assert result.negotiation.mode == "NOT LIVE / deterministic fallback (featherless redirect blocked (307))"


@pytest.mark.parametrize(
    ("bad_content", "expected_reason"),
    [
        ("not json at all", "featherless invalid response"),
        (json.dumps({"action": "select", "terms_hash": "00" * 32}), "featherless policy rejected"),
        (json.dumps({"action": "invent_price", "price": 1}), "featherless invalid response"),
    ],
)
def test_featherless_untrusted_or_unapproved_reply_is_gated_by_policy(market_fixture, bad_content, expected_reason):
    now, market, current, future, buyer, seller = market_fixture
    run_id = UUID(int=7003)
    tiers = [
        _draft_tier(now, run_id, 7102, current, future, seller_comp=price)
        for price in (10_000_000, 15_000_000, 20_000_000)
    ]
    cfg = FeatherlessConfig.from_env({"FEATHERLESS_API_KEY": "fl_test_key"})

    def hostile_transport(url, headers, body, timeout):
        return _chat_completion_bytes(bad_content)

    result = quote_and_negotiate(
        market,
        tiers,
        buyer=buyer,
        seller=seller,
        current_offer_id=current.offer.offer_id,
        future_offer_id=future.offer.offer_id,
        clock=lambda: now,
        featherless_config=cfg,
        transport=hostile_transport,
    )
    assert result.accepted and not result.live
    assert expected_reason in result.negotiation.mode
    assert result.negotiation.proposal.seller_compensation == 15_000_000


def test_featherless_policy_blocks_reservation_price_breach(market_fixture):
    now, market, current, future, buyer, seller = market_fixture
    run_id = UUID(int=7004)
    tiers = [
        _draft_tier(now, run_id, 7103, current, future, seller_comp=price)
        for price in (10_000_000, 15_000_000, 20_000_000)
    ]
    high_hash = tiers[2].agreement.terms_hash
    cfg = FeatherlessConfig.from_env({"FEATHERLESS_API_KEY": "fl_test_key"})

    def over_limit_transport(url, headers, body, timeout):
        return _chat_completion_bytes(json.dumps({"action": "select", "terms_hash": high_hash}))

    buyer_agent = FeatherlessNegotiator(
        role="buyer",
        config=cfg,
        reservation_price_base_units=12_000_000,
        transport=over_limit_transport,
    )
    # Buyer's model tries to pick 20M (> 12M reservation): policy rejects and falls back to low (10M).
    result = quote_and_negotiate(
        market,
        tiers,
        buyer=buyer,
        seller=seller,
        current_offer_id=current.offer.offer_id,
        future_offer_id=future.offer.offer_id,
        clock=lambda: now,
        buyer_agent=buyer_agent,
        seller_agent=FeatherlessNegotiator(role="seller", config=cfg, transport=over_limit_transport),
    )
    assert not result.accepted and not result.live
    assert "featherless policy rejected" in result.negotiation.mode


def test_featherless_live_mocked_transport_and_saga_offer_quoted_e2e(tmp_path, market_fixture):
    now, market, current, future, buyer, seller = market_fixture
    secret = "fl_live_mock_secret_do_not_log"
    cfg = FeatherlessConfig.from_env({"FEATHERLESS_API_KEY": secret, "FEATHERLESS_MODEL": "featherless/test-model"})

    app = create_app(tmp_path / "control.sqlite3", TOKEN)
    with TestClient(app) as client:
        # Register provider, buyer, and seller in control plane.
        assert (
            client.post(
                "/providers", headers=AUTH, json={"provider_id": str(PROVIDER), "signer_id": PROVIDER_KEY}
            ).status_code
            == 201
        )
        for role, party in (("buyer", BUYER), ("seller", SELLER)):
            assert (
                client.post(
                    "/parties",
                    headers=AUTH,
                    json={"role": role, "party_id": str(party), "signer_id": KEYS[role, party]},
                ).status_code
                == 201
            )

        run_id = client.post(
            "/runs", headers=AUTH, json={"scenario_id": "flex-swap-v1", "idempotency_key": "market-saga-0001"}
        ).json()["run_id"]
        tiers = [
            _draft_tier(now, UUID(run_id), 7200, current, future, seller_comp=price)
            for price in (10_000_000, 15_000_000, 20_000_000)
        ]
        mid_hash = tiers[1].agreement.terms_hash
        low_hash = tiers[0].agreement.terms_hash

        def live_transport(url, headers, body, timeout):
            payload = json.loads(body.decode("utf-8"))
            req = json.loads(payload["messages"][1]["content"])
            stage = req["stage"]
            if stage == "buyer_open":
                choice = low_hash
            elif stage == "seller_reply":
                choice = mid_hash
            else:
                choice = req["previous_terms_hash"]
            return _chat_completion_bytes(json.dumps({"action": "select", "terms_hash": choice}))

        quote_result = quote_and_negotiate(
            market,
            tiers,
            buyer=buyer,
            seller=seller,
            current_offer_id=current.offer.offer_id,
            future_offer_id=future.offer.offer_id,
            clock=lambda: now,
            featherless_config=cfg,
            transport=live_transport,
        )
        assert quote_result.accepted and quote_result.live
        assert quote_result.negotiation.mode == "LIVE / featherless (featherless/test-model)"
        assert quote_result.evidence is not None

        # Submit offer.quoted via the control-plane HTTP API.
        quoted = client.post(
            f"/runs/{run_id}/evidence",
            headers=AUTH,
            json=quote_result.evidence.model_dump(mode="json"),
        )
        assert quoted.status_code == 201
        assert quoted.json()["state"] == "QUOTED"
        assert quoted.json()["type"] == "offer.quoted"

        # Verify event payload carries allowlisted market/negotiation provenance and never leaks the API key.
        events = app.state.store.events_after(run_id, 0)
        quoted_event = next(e for e in events if e["type"] == "offer.quoted")
        market_meta = quoted_event["payload"]["market"]
        assert market_meta["negotiation_mode"] == "LIVE / featherless (featherless/test-model)"
        assert market_meta["negotiation_live"] is True
        assert market_meta["route"] == "flex"
        assert market_meta["seller_comp_base_units"] == "15000000"
        assert market_meta["cash_base_units"] == "30000000"
        assert market_meta["economic_base_units"] == "38000000"
        assert market_meta["seller_net_base_units"] == "13000000"
        assert secret not in json.dumps(events)

        # Follow up with consent.accepted using the negotiated tier's signed consents.
        consented = client.post(
            f"/runs/{run_id}/evidence",
            headers=AUTH,
            json={
                "type": "consent.accepted",
                "consents": [c.model_dump(mode="json") for c in quote_result.consents],
            },
        )
        assert consented.status_code == 201
        assert consented.json()["state"] == "CONSENTED"


def test_submit_quoted_offer_helper_and_invalid_market_detail_rejected(tmp_path, market_fixture):
    now, market, current, future, buyer, seller = market_fixture
    app = create_app(tmp_path / "control2.sqlite3", TOKEN)
    with TestClient(app) as client:
        client.post("/providers", headers=AUTH, json={"provider_id": str(PROVIDER), "signer_id": PROVIDER_KEY})
        run_id = client.post(
            "/runs", headers=AUTH, json={"scenario_id": "flex-swap-v1", "idempotency_key": "market-saga-0002"}
        ).json()["run_id"]
        tiers = [
            _draft_tier(now, UUID(run_id), 7201, current, future, seller_comp=price)
            for price in (10_000_000, 15_000_000)
        ]
        quote_result = quote_and_negotiate(
            market,
            tiers,
            buyer=buyer,
            seller=seller,
            current_offer_id=current.offer.offer_id,
            future_offer_id=future.offer.offer_id,
            clock=lambda: now,
            featherless_config=FeatherlessConfig.from_env({}),
        )
        other_run_id = client.post(
            "/runs", headers=AUTH, json={"scenario_id": "flex-swap-v1", "idempotency_key": "market-saga-0002-other"}
        ).json()["run_id"]
        with pytest.raises(MarketError, match="run_id does not match"):
            submit_quoted_offer(app.state.store, other_run_id, quote_result)
        assert app.state.store.get_run(other_run_id)["state"] == "OBSERVE"

        seq, ev_type = submit_quoted_offer(app.state.store, run_id, quote_result)
        assert seq == 2 and ev_type == "offer.quoted"
        assert app.state.store.get_run(run_id)["state"] == "QUOTED"

        # Invalid market detail type is rejected cleanly with 422.
        run_id2 = client.post(
            "/runs", headers=AUTH, json={"scenario_id": "flex-swap-v1", "idempotency_key": "market-saga-0003"}
        ).json()["run_id"]
        bad_tier = _draft_tier(now, UUID(run_id2), 7202, current, future, seller_comp=15_000_000)
        resp = client.post(
            f"/runs/{run_id2}/evidence",
            headers=AUTH,
            json={
                "type": "offer.quoted",
                "terms": bad_tier.agreement.terms.model_dump(mode="json"),
                "detail": {"negotiation_live": "not-a-bool"},
            },
        )
        assert resp.status_code == 422


def test_ineligible_direct_offer_does_not_block_valid_flex_quote(tmp_path):
    now = _base_now()
    current = _quote(now, 1, Route.FLEX, rate=12_000, seller_cost=2_000_000)
    future = _quote(now, 2, Route.FUTURE, start=240, end=900, opportunity=8_000_000)
    # Cheaper than flex's 38M economic cost, but above buyer mandate maximum_rate (12_000).
    ineligible_spot = _quote(now, 4, Route.SPOT, rate=25_000)
    market = Market(
        tmp_path / "market_ineligible.sqlite3",
        keys=KEYS,
        slots={q.offer.slot_id: PROVIDER for q in (current, future, ineligible_spot)},
        program_id=PROVIDER_KEY,
        mint=PROVIDER_KEY,
        verifier_id=PROVIDER_KEY,
        controller_id=PROVIDER_KEY,
    )
    for q in (current, future, ineligible_spot):
        market.publish(q, now)

    buyer, seller = _workload(now, BUYER), _workload(now, SELLER)
    tiers = [
        _draft_tier(now, UUID(int=7301), 7301, current, future, seller_comp=price) for price in (10_000_000, 15_000_000)
    ]
    result = quote_and_negotiate(
        market,
        tiers,
        buyer=buyer,
        seller=seller,
        current_offer_id=current.offer.offer_id,
        future_offer_id=future.offer.offer_id,
        clock=lambda: now,
        featherless_config=FeatherlessConfig.from_env({}),
    )
    assert result.accepted
    assert result.evidence is not None
    assert result.evidence.detail["route"] == "flex"
