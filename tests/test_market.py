from base64 import b64encode
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from itertools import product
from threading import Barrier, Event
from uuid import UUID

import pytest
from lifeboat_control.market.finance import CollateralPolicy, project_settlement, verified_step_evidence
from lifeboat_control.market.inventory import Market
from lifeboat_control.market.negotiation import (
    FALLBACK_LABEL,
    DeterministicFallback,
    Proposal,
    Round,
    SignedTier,
    negotiate,
)
from lifeboat_control.market.policy import (
    MarketError,
    Policy,
    Quote,
    Route,
    policy_bytes,
    quote_bytes,
    seconds,
    terms_fields,
    terms_hash,
    workload_hash,
)
from lifeboat_control.market.routing import best_route, candidates
from lifeboat_schema.collateral import Answer, StepEvidence, claim_id
from lifeboat_schema.models import Agreement, Consent, Offer, Terms, Workload
from lifeboat_schema.wire import base58_encode, encode, private_key_from_seed, public_key_hex, sign

NOW = datetime(2030, 1, 1, tzinfo=timezone.utc)
BUYER, SELLER, PROVIDER = (UUID(int=i) for i in range(1, 4))
ROLES = {"buyer": BUYER, "seller": SELLER, "provider": PROVIDER}
SEEDS = {role: private_key_from_seed(bytes([i]) * 32) for i, role in enumerate(ROLES, 1)}
KEYS = {(role, party): base58_encode(bytes.fromhex(public_key_hex(SEEDS[role]))) for role, party in ROLES.items()}
KEY = KEYS["provider", PROVIDER]
CONTROLLER_SEED = private_key_from_seed(bytes([4]) * 32)
CONTROLLER_KEY = base58_encode(bytes.fromhex(public_key_hex(CONTROLLER_SEED)))
ATTACKER_SEED = private_key_from_seed(bytes([5]) * 32)
ATTACKER_KEY = base58_encode(bytes.fromhex(public_key_hex(ATTACKER_SEED)))
ZERO = b64encode(bytes(64)).decode()


def quote(
    i,
    route,
    *,
    rate=0,
    start=0,
    end=600,
    opportunity=0,
    seller_cost=0,
    signer="provider",
    epoch=1,
    qty=1,
    quote_offset=0,
):
    owner = {Route.FLEX: SELLER, Route.SPOT: PROVIDER}.get(route, BUYER)
    offer = Offer(
        offer_id=UUID(int=i + 10_000 + quote_offset),
        provider_id=PROVIDER,
        slot_id=UUID(int=i),
        resource_class="cpu",
        quantity=qty,
        start_at=NOW + timedelta(seconds=start),
        end_at=NOW + timedelta(seconds=end),
        owner_id=owner,
        lease_epoch=epoch,
        transfer_allowed=route in {Route.FLEX, Route.FUTURE},
        expires_at=NOW + timedelta(seconds=min(end, 300)),
        rate_base_units=str(rate),
        billing_unit="accepted_unit",
        signature=ZERO,
    )
    q = Quote(offer=offer, route=route, opportunity=opportunity, seller_cost=seller_cost)
    offer.signature = b64encode(SEEDS[signer].sign(quote_bytes(q))).decode()
    return q


def work(party):
    return Workload(
        workload_id=UUID(int=party.int + 10),
        tenant_id=party,
        resource_class="cpu",
        quantity=1,
        max_delay_ms=200_000,
        deadline_at=NOW + timedelta(minutes=10),
        estimated_remaining_ms=60_000,
        input_sha256="aa" * 32,
        checkpoint_sha256="bb" * 32 if party == SELLER else None,
        verification_policy="recompute_all",
        max_spend_base_units="50000000",
    )


def draft(
    i,
    current,
    future,
    *,
    bonded=False,
    max_escrow=50_000_000,
    min_net=0,
    limit_ms=200_000,
    late_rate=1_000_000,
    min_response_secs=3,
    controller_id=CONTROLLER_KEY,
    seller_compensation=15_000_000,
    funding_after=5,
):
    buyer, seller = work(BUYER), work(SELLER)
    t = Terms(
        version=1,
        network_id=0,
        program_id=KEY,
        agreement_id=UUID(int=i),
        buyer_id=BUYER,
        seller_id=SELLER,
        provider_id=PROVIDER,
        current_slot_id=current.offer.slot_id,
        current_slot_epoch=current.offer.lease_epoch,
        future_slot_id=future.offer.slot_id,
        future_slot_epoch=future.offer.lease_epoch,
        mint=KEY,
        verifier_id=KEY,
        controller_id=controller_id,
        buyer_workload_sha256=workload_hash(buyer),
        seller_workload_sha256=workload_hash(seller),
        escrow_base_units="50000000",
        rate_base_units="12000",
        max_units=1000,
        seller_comp_base_units=str(seller_compensation),
        fee_rate_base_units="3000",
        fee_cap_base_units="3000000",
        bond_base_units=str(25_000_000 if bonded else 0),
        buyer_claim_cap_base_units=str(20_000_000 if bonded else 0),
        seller_claim_cap_base_units=str(5_000_000 if bonded else 0),
        late_rate_base_units=str(late_rate if bonded else 0),
        funding_deadline=NOW + timedelta(seconds=funding_after),
        handover_deadline=NOW + timedelta(seconds=10),
        resume_deadline=NOW + timedelta(seconds=100),
        expires_at=NOW + timedelta(minutes=10),
        dispute_window_secs=60,
        min_response_secs=min_response_secs,
    )
    h = terms_hash(t)
    consents = []
    for index, (role, party) in enumerate(ROLES.items(), 1):
        fields = {
            "version": "1",
            "network_id": "0",
            "role": str(index),
            "party_id": str(party),
            "agreement_id": str(t.agreement_id),
            "terms_hash": h,
            "expires_at": seconds(t.expires_at),
            "signer_id": public_key_hex(SEEDS[role]),
        }
        sig = b64encode(bytes.fromhex(sign("consent", fields, SEEDS[role]))).decode()
        consents.append(
            Consent(
                role=role,
                party_id=party,
                agreement_id=t.agreement_id,
                terms_hash=h,
                expires_at=t.expires_at,
                signer_id=KEYS[role, party],
                signature=sig,
            )
        )
    agreement = Agreement(
        agreement_id=t.agreement_id, run_id=t.agreement_id, terms=t, terms_hash=h, consents=consents, state="draft"
    )
    policies = []
    for role in ("buyer", "seller"):
        policy = Policy(
            role=role,
            party_id=ROLES[role],
            agreement_id=t.agreement_id,
            terms_hash=h,
            expires_at=t.expires_at,
            eligible_providers=(PROVIDER,),
            maximum_escrow=max_escrow,
            maximum_rate=12_000,
            minimum_net_compensation=min_net,
            maximum_interruption_ms=limit_ms,
            signature=ZERO,
        )
        policies.append(
            policy.model_copy(update={"signature": b64encode(SEEDS[role].sign(policy_bytes(policy))).decode()})
        )
    params = dict(
        buyer=buyer,
        seller=seller,
        mandate=policies[0],
        seller_policy=policies[1],
        current_offer_id=current.offer.offer_id,
        future_offer_id=future.offer.offer_id,
        clock=lambda: NOW,
    )
    return agreement, params


@pytest.fixture
def book(tmp_path):
    current = quote(20, Route.FLEX, rate=12_000, seller_cost=2_000_000)
    future = quote(21, Route.FUTURE, start=70, opportunity=8_000_000)
    spot = quote(22, Route.SPOT, rate=40_000, opportunity=20_000_000)
    path = tmp_path / "market.db"
    config = dict(
        keys=KEYS,
        slots={q.offer.slot_id: PROVIDER for q in (current, future, spot)},
        program_id=KEY,
        mint=KEY,
        verifier_id=KEY,
        controller_id=CONTROLLER_KEY,
    )
    market = Market(path, **config)
    for q in (current, future, spot):
        market.publish(q, NOW)
    return market, current, future, path, config


def test_route_comparison_and_determinism(book):
    market, current, future, *_ = book
    args = dict(now=NOW, units=1000, seller=work(SELLER), compensation=15_000_000, fee=3_000_000)
    offers = (
        *market.inventory(NOW),
        quote(23, Route.RESERVE, rate=31_000, opportunity=15_000_000),
        quote(24, Route.EXISTING, rate=32_000, opportunity=10_000_000),
    )
    p = best_route(candidates(offers, work(BUYER), **args))
    assert p == best_route(candidates(reversed(offers), work(BUYER), **args))
    assert (p.current, p.future, p.cash, p.economic, p.seller_net) == (
        current,
        future,
        30_000_000,
        38_000_000,
        13_000_000,
    )
    assert best_route(candidates((*offers, quote(25, Route.SPOT, rate=20_000)), work(BUYER), **args)).future is None
    assert best_route(candidates((current, future), work(BUYER), **(args | {"seller": None}))) is None
    assert (
        best_route(
            candidates((current, future), work(BUYER), **(args | {"resume_deadline": NOW + timedelta(seconds=65)}))
        )
        is None
    )
    assert (
        best_route(
            candidates(
                (current, future), work(BUYER), **(args | {"seller": work(SELLER).model_copy(update={"quantity": 2})})
            )
        )
        is None
    )


def test_forged_quotes_and_stale_epochs(book):
    market, current, *_ = book
    with pytest.raises(MarketError, match="signature"):
        market.publish(quote(20, Route.FLEX, rate=12_000, signer="seller"), NOW)
    with pytest.raises(MarketError, match="signature"):
        market.publish(current.model_copy(update={"risk": 100}), NOW)
    with pytest.raises(MarketError, match="unauthorised"):
        market.publish(quote(99, Route.SPOT), NOW)
    with pytest.raises(MarketError, match="epoch"):
        market.publish(quote(20, Route.FLEX, epoch=0, quote_offset=200), NOW)
    assert market.inventory(NOW + timedelta(seconds=300)) == ()


def test_direct_outside_option_does_not_wait_for_flex_handover(book):
    _, current, future, *_ = book
    short_spot = quote(27, Route.SPOT, rate=20_000, end=61)
    plans = tuple(
        candidates(
            (current, future, short_spot),
            work(BUYER),
            now=NOW,
            units=1000,
            seller=work(SELLER),
            compensation=15_000_000,
            fee=3_000_000,
            handover_at=NOW + timedelta(seconds=10),
        )
    )
    assert len(plans) == 1
    assert plans[0].current == short_spot and plans[0].buyer_start == NOW


@pytest.mark.parametrize(
    "variant", ["escrow", "minimum", "interruption", "consent", "workload", "stale", "forged", "controller"]
)
def test_denials_leave_slots_available(book, variant):
    market, current, future, *_ = book
    flags = {
        "escrow": {"max_escrow": 49_999_999},
        "minimum": {"min_net": 13_000_001},
        "interruption": {"limit_ms": 99_999},
        "controller": {"controller_id": ATTACKER_KEY},
    }
    agreement, args = draft(100, current, future, **flags.get(variant, {}))
    if variant == "consent":
        agreement.consents.pop()
    if variant == "workload":
        args["buyer"].quantity = 2
    if variant == "stale":
        args["clock"] = lambda: NOW + timedelta(seconds=5)
    if variant == "forged":
        args["mandate"] = args["mandate"].model_copy(update={"maximum_rate": 1_000_000})
    with pytest.raises(MarketError):
        market.reserve_flex(agreement, **args)
    assert len(market.inventory(NOW)) == 3


def test_exclusive_durable_hold_and_idempotency(book):
    market, current, future, path, config = book
    contenders = [draft(i, current, future) for i in (100, 101)]

    def reserve(pair):
        agreement, args = pair
        try:
            return market.reserve_flex(agreement, **args)
        except MarketError as exc:
            assert "unavailable" in str(exc)
            return None

    with ThreadPoolExecutor(2) as executor:
        outcomes = list(executor.map(reserve, contenders))
    assert sorted(outcome is True for outcome in outcomes) == [False, True]
    agreement, args = contenders[outcomes.index(True)]
    restarted = Market(path, **config)
    assert restarted.reserve_flex(agreement, **args) is False
    with pytest.raises(MarketError, match="already used"):
        restarted.reserve_flex(agreement, **(args | {"future_offer_id": UUID(int=999)}))
    assert len(restarted.inventory(NOW)) == 1
    assert restarted.release_reconciled(agreement.agreement_id)
    assert not restarted.release_reconciled(agreement.agreement_id)
    assert len(restarted.inventory(NOW)) == 1
    with pytest.raises(MarketError, match="released"):
        restarted.reserve_flex(agreement, **args)
    with pytest.raises(MarketError, match="epoch"):
        restarted.publish(quote(20, Route.FLEX, quote_offset=200), NOW)
    restarted.publish(quote(20, Route.FLEX, epoch=2, quote_offset=200), NOW)
    assert len(restarted.inventory(NOW)) == 2


@pytest.mark.parametrize("with_direct_alternative", [False, True])
def test_affordable_flex_with_economic_score_above_cash_limit(book, with_direct_alternative):
    _, current, _, path, config = book
    market = Market(path.with_name("flex.db"), **config)
    future = quote(21, Route.FUTURE, start=70, opportunity=25_000_000)
    market.publish(current, NOW)
    market.publish(future, NOW)
    if with_direct_alternative:
        market.publish(quote(22, Route.SPOT, rate=12_000, opportunity=48_000_000), NOW)
    agreement, args = draft(101, current, future)
    plan = best_route(
        candidates(
            market.inventory(NOW),
            args["buyer"],
            seller=args["seller"],
            now=NOW,
            units=1000,
            compensation=15_000_000,
            fee=3_000_000,
        )
    )
    assert (plan.current, plan.future, plan.cash, plan.economic) == (current, future, 30_000_000, 55_000_000)
    assert market.reserve_flex(agreement, **args)


def test_financial_grid_with_and_without_verified_funding(book):
    _, current, future, *_ = book
    t = draft(120, current, future, bonded=True)[0].terms
    timely = project_settlement(t, accepted=1000, interrupted=True, verified_resumed_at=t.resume_deadline)
    assert (timely.buyer.provider, timely.buyer.seller, timely.buyer.fee, timely.buyer.refund) == (
        12_000_000,
        15_000_000,
        3_000_000,
        20_000_000,
    )
    assert timely.collateral_status == "no collateral"
    unbonded = draft(121, current, future)[0].terms
    assert (
        project_settlement(unbonded, accepted=700, interrupted=True, verified_resumed_at=t.resume_deadline).buyer.refund
        == 24_500_000
    )
    funded = dict(funded_bond=25_000_000, verified_funding_terms_hash=terms_hash(t))
    handover, resume = (int(seconds(deadline)) for deadline in (t.handover_deadline, t.resume_deadline))
    cases = (
        (None, None, False, False),
        (StepEvidence(handover), StepEvidence(resume), False, False),
        (StepEvidence(handover, command_signed_at=handover - 5), None, False, False),
        (StepEvidence(handover, ack_occurred_at=handover, ack_submitted_at=handover + 1), None, False, False),
        # A late answer is a default only when the command was readable in time (Assurance F2).
        (StepEvidence(handover, ack_occurred_at=handover + 1, ack_submitted_at=handover + 1), None, False, False),
        (
            StepEvidence(
                handover, handover - 5, handover - 5, ack_occurred_at=handover + 1, ack_submitted_at=handover + 1
            ),
            None,
            True,
            False,
        ),
        (None, StepEvidence(resume, resume - 5, resume - 5, provider_seen_at=resume), False, True),
    )
    for count, delay, (handover_evidence, resume_evidence, handover_default, resume_default) in product(
        (0, 700, 1000),
        (0, 1, 60, 61, 901),
        cases,
    ):
        result = project_settlement(
            t,
            accepted=count,
            interrupted=True,
            verified_resumed_at=t.resume_deadline + timedelta(seconds=delay),
            handover_evidence=handover_evidence,
            resume_evidence=resume_evidence,
            now=resume + max(delay, t.dispute_window_secs + 1),
            replacement_rate=20_000,
            **funded,
        )
        assert result.collateral_status == "funded"
        assert result.buyer.total == 50_000_000
        assert result.buyer.fee == (count * 3000 if not delay else 0)
        claims = result.buyer_claim + result.seller_claim
        rest = 25_000_000 - claims
        assert claims + result.provider_bond_return + result.provider_bond_held == 25_000_000
        # A step with no evidence yet is pending: the full bond is held and nothing is claimed or returned.
        if handover_evidence is None or resume_evidence is None:
            assert (claims, result.provider_bond_return, result.provider_bond_held) == (0, 0, 25_000_000)
            assert result.bond_pending
            continue
        assert (result.provider_bond_return, result.provider_bond_held, result.bond_pending) == (rest, 0, False)
        assert result.seller_claim == (min(5, (delay + 59) // 60) * 1_000_000 if resume_default else 0)
        assert result.buyer_claim == (min(20_000_000, 15_000_000 + (1000 - count) * 8000) if handover_default else 0)
    assert project_settlement(t, accepted=0, interrupted=False).buyer.refund == 50_000_000
    with pytest.raises(MarketError, match="signed terms"):
        project_settlement(t, accepted=0, interrupted=False, funded_bond=25_000_000)
    with pytest.raises(MarketError, match="collateral terms"):
        project_settlement(t, accepted=0, interrupted=False, collateral=CollateralPolicy(500, 400, 100))


@pytest.mark.parametrize(
    ("replacement_rate", "late_secs", "expected"),
    [
        (None, 120, (15_000_000, 2_000_000, 8_000_000)),
        (14_000, 301, (17_000_000, 5_000_000, 3_000_000)),
        (20_000, 301, (20_000_000, 5_000_000, 0)),
    ],
)
def test_financial_grid_pays_both_defaults_without_double_charging_replacement(
    book,
    replacement_rate,
    late_secs,
    expected,
):
    _, current, future, *_ = book
    t = draft(122, current, future, bonded=True)[0].terms
    handover, resume = (int(seconds(deadline)) for deadline in (t.handover_deadline, t.resume_deadline))
    result = project_settlement(
        t,
        accepted=0,
        interrupted=True,
        verified_resumed_at=t.resume_deadline + timedelta(seconds=late_secs),
        funded_bond=25_000_000,
        verified_funding_terms_hash=terms_hash(t),
        replacement_rate=replacement_rate,
        handover_evidence=StepEvidence(handover, handover - 5, handover - 5, provider_seen_at=handover),
        resume_evidence=StepEvidence(
            resume, resume - 5, resume - 5, ack_occurred_at=resume + late_secs, ack_submitted_at=resume + late_secs
        ),
        now=resume + late_secs,
    )
    assert (result.buyer_claim, result.seller_claim, result.provider_bond_return) == expected


@pytest.mark.parametrize(("min_response_secs", "claim"), [(5, 1_500_000), (6, 0)])
def test_claims_use_signed_late_rate_and_minimum_response_window(book, min_response_secs, claim):
    _, current, future, *_ = book
    t = draft(123, current, future, bonded=True, late_rate=750_000, min_response_secs=min_response_secs)[0].terms
    handover, resume = (int(seconds(deadline)) for deadline in (t.handover_deadline, t.resume_deadline))
    result = project_settlement(
        t,
        accepted=0,
        interrupted=True,
        verified_resumed_at=t.resume_deadline + timedelta(seconds=61),
        funded_bond=25_000_000,
        verified_funding_terms_hash=terms_hash(t),
        handover_evidence=StepEvidence(handover, handover - 5, handover - 5, handover, handover),
        resume_evidence=StepEvidence(resume, resume - 5, resume - 5, provider_seen_at=resume),
        now=resume + 61,
    )
    assert result.seller_claim == claim
    assert (result.provider_bond_return, result.provider_bond_held, result.bond_pending) == (
        25_000_000 - claim,
        0,
        False,
    )


def test_terms_444_bytes_and_controller_id_binding(book):
    _, current, future, *_ = book
    t = draft(124, current, future, bonded=True)[0].terms
    assert len(encode("terms", terms_fields(t))) == 444
    other = t.model_copy(update={"controller_id": ATTACKER_KEY})
    assert terms_hash(t) != terms_hash(other)


def test_financial_grid_happy_path_holds_the_bond_only_while_pending(book):
    _, current, future, *_ = book
    t = draft(125, current, future, bonded=True)[0].terms
    funded = dict(funded_bond=25_000_000, verified_funding_terms_hash=terms_hash(t))
    handover, resume = (int(seconds(deadline)) for deadline in (t.handover_deadline, t.resume_deadline))
    in_time = dict(
        handover_evidence=StepEvidence(handover, handover - 5, handover - 5, handover, handover),
        resume_evidence=StepEvidence(resume, resume - 5, resume - 5, resume, resume),
    )
    stages = (
        ({}, None, (0, 25_000_000, True)),
        ({"handover_evidence": in_time["handover_evidence"]}, handover, (0, 25_000_000, True)),
        (in_time, resume, (25_000_000, 0, False)),
    )
    for evidence, now, expected in stages:
        result = project_settlement(
            t, accepted=1000, interrupted=True, verified_resumed_at=t.resume_deadline, now=now, **evidence, **funded
        )
        assert (result.buyer_claim, result.seller_claim) == (0, 0)
        assert (result.provider_bond_return, result.provider_bond_held, result.bond_pending) == expected
        assert result.buyer.total == 50_000_000
    unfunded = project_settlement(t, accepted=1000, interrupted=True, verified_resumed_at=t.resume_deadline)
    assert (unfunded.provider_bond_return, unfunded.provider_bond_held, unfunded.bond_pending) == (0, 0, False)


@pytest.mark.parametrize(
    "handover_evidence",
    [
        # An authentic command whose publication cannot be verified.
        lambda h: StepEvidence(h, command_signed_at=h - 5),
        # Signed in time, received late: a slow submission and a backdated answer look the same.
        lambda h: StepEvidence(h, h - 5, h - 5, ack_occurred_at=h, ack_submitted_at=h + 1),
        # Silence through the window with no proof the provider was reachable.
        lambda h: StepEvidence(h, h - 5, h - 5),
    ],
)
def test_undetermined_fault_is_pending_until_the_evidence_window_closes_then_held(book, handover_evidence):
    _, current, future, *_ = book
    t = draft(126, current, future, bonded=True)[0].terms
    handover, resume = (int(seconds(deadline)) for deadline in (t.handover_deadline, t.resume_deadline))
    closes = handover + t.dispute_window_secs
    for now, expected in (
        (handover + 1, (0, 25_000_000, True)),
        (closes, (0, 25_000_000, True)),
        (closes + 1, (0, 25_000_000, False)),
    ):
        result = project_settlement(
            t,
            accepted=1000,
            interrupted=True,
            verified_resumed_at=t.resume_deadline,
            funded_bond=25_000_000,
            verified_funding_terms_hash=terms_hash(t),
            handover_evidence=handover_evidence(handover),
            resume_evidence=StepEvidence(resume, resume - 5, resume - 5, resume, resume),
            now=now,
        )
        assert (result.buyer_claim, result.seller_claim) == (0, 0)
        assert (result.provider_bond_return, result.provider_bond_held, result.bond_pending) == expected


@pytest.mark.parametrize("case", ["unanchored", "late_received_ack", "silent"])
def test_handover_closed_as_disputed_is_held_while_resume_is_still_open(book, case):
    _, current, future, *_ = book
    t = draft(128, current, future, bonded=True)[0].terms
    funded = dict(funded_bond=25_000_000, verified_funding_terms_hash=terms_hash(t))
    handover, resume = (int(seconds(deadline)) for deadline in (t.handover_deadline, t.resume_deadline))
    now = handover + t.dispute_window_secs + 1
    assert now <= resume + t.dispute_window_secs
    handover_ev = {
        "unanchored": StepEvidence(handover, command_signed_at=handover - 5),
        "late_received_ack": StepEvidence(handover, handover - 5, handover - 5, handover, handover + 1),
        "silent": StepEvidence(handover, handover - 5, handover - 5),
    }[case]
    # Handover window has closed as DISPUTED while resume has no evidence yet (or its window is still open).
    for resume_ev in (None, StepEvidence(resume, resume - 5, resume - 5)):
        result = project_settlement(
            t,
            accepted=1000,
            interrupted=True,
            verified_resumed_at=t.resume_deadline,
            handover_evidence=handover_ev,
            resume_evidence=resume_ev,
            now=now,
            **funded,
        )
        assert (result.buyer_claim, result.seller_claim, result.provider_bond_return) == (0, 0, 0)
        assert (result.provider_bond_held, result.bond_pending) == (25_000_000, True)


def _signed_command(
    t: Terms,
    *,
    step: str,
    kind: str,
    command_id: UUID,
    issued_at: int,
    respond_by: int,
    signer_seed=CONTROLLER_SEED,
) -> tuple[dict[str, str], str]:
    slot_id = t.current_slot_id if step == "handover" else t.future_slot_id
    lease_epoch = t.current_slot_epoch if step == "handover" else t.future_slot_epoch
    fields = {
        "version": "1",
        "network_id": str(t.network_id),
        "kind": kind,
        "agreement_id": str(t.agreement_id),
        "terms_hash": terms_hash(t),
        "slot_id": str(slot_id),
        "lease_epoch": str(lease_epoch),
        "command_id": str(command_id),
        "issued_at": str(issued_at),
        "respond_by": str(respond_by),
        "signer_id": public_key_hex(signer_seed),
    }
    return fields, sign("command", fields, signer_seed)


def _signed_ack(
    cmd: dict[str, str],
    *,
    occurred_at: int,
    received_at: int,
    signer_seed=SEEDS["provider"],
) -> Answer:
    fields = {
        "version": "1",
        "network_id": cmd["network_id"],
        "kind": cmd["kind"],
        "role": "2",
        "agreement_id": cmd["agreement_id"],
        "terms_hash": cmd["terms_hash"],
        "slot_id": cmd["slot_id"],
        "lease_epoch": cmd["lease_epoch"],
        "command_id": cmd["command_id"],
        "subject_sha256": "cc" * 32,
        "occurred_at": str(occurred_at),
        "signer_id": public_key_hex(signer_seed),
    }
    return Answer(fields, sign("ack", fields, signer_seed), received_at)


def test_signed_option_a_commands_slashing_disputed_and_duplicate_claims(book):
    _, current, future, *_ = book
    t = draft(127, current, future, bonded=True)[0].terms
    h = terms_hash(t)
    funded = dict(funded_bond=25_000_000, verified_funding_terms_hash=h)
    handover, resume = (int(seconds(deadline)) for deadline in (t.handover_deadline, t.resume_deadline))
    closes = handover + t.dispute_window_secs
    h_cmd_id, r_cmd_id = UUID(int=5001), UUID(int=5002)

    h_cmd, h_sig = _signed_command(
        t, step="handover", kind="3", command_id=h_cmd_id, issued_at=handover - 5, respond_by=handover
    )
    r_cmd, r_sig = _signed_command(
        t, step="resume", kind="5", command_id=r_cmd_id, issued_at=resume - 5, respond_by=resume
    )
    with pytest.raises(MarketError, match="invalid command kind"):
        verified_step_evidence(
            t,
            step="resume",
            kind="4",
            command=r_cmd,
            command_signature_hex=r_sig,
            published_at=resume - 5,
            provider_key=KEY,
        )
    with pytest.raises(MarketError, match="invalid command kind"):
        verified_step_evidence(
            t,
            step="handover",
            kind="2",
            command=h_cmd,
            command_signature_hex=h_sig,
            published_at=handover - 5,
            provider_key=KEY,
        )
    r_ok = verified_step_evidence(
        t,
        step="resume",
        kind="5",
        command=r_cmd,
        command_signature_hex=r_sig,
        published_at=resume - 5,
        answer=_signed_ack(r_cmd, occurred_at=resume, received_at=resume),
        provider_key=KEY,
    )

    # Timely authentic command + provider ack releases the bond.
    h_ok = verified_step_evidence(
        t,
        step="handover",
        kind="3",
        command=h_cmd,
        command_signature_hex=h_sig,
        published_at=handover - 5,
        answer=_signed_ack(h_cmd, occurred_at=handover, received_at=handover),
        provider_key=KEY,
    )
    released = project_settlement(
        t,
        accepted=1000,
        interrupted=True,
        verified_resumed_at=t.resume_deadline,
        handover_evidence=h_ok,
        resume_evidence=r_ok,
        now=closes + 1,
        **funded,
    )
    assert (released.buyer_claim, released.provider_bond_return, released.provider_bond_held) == (0, 25_000_000, 0)

    reachable_ack = _signed_ack(r_cmd, occurred_at=handover, received_at=handover)

    # Forged command (signed by attacker instead of controller_id) never slashes even with reachable silent provider.
    forged_cmd, forged_sig = _signed_command(
        t,
        step="handover",
        kind="3",
        command_id=h_cmd_id,
        issued_at=handover - 5,
        respond_by=handover,
        signer_seed=ATTACKER_SEED,
    )
    h_forged = verified_step_evidence(
        t,
        step="handover",
        kind="3",
        command=forged_cmd,
        command_signature_hex=forged_sig,
        published_at=handover - 5,
        provider_key=KEY,
        provider_messages=(reachable_ack,),
    )
    forged_out = project_settlement(
        t,
        accepted=0,
        interrupted=True,
        verified_resumed_at=t.resume_deadline,
        handover_evidence=h_forged,
        resume_evidence=r_ok,
        now=closes + 1,
        **funded,
    )
    assert (forged_out.buyer_claim, forged_out.provider_bond_return, forged_out.provider_bond_held) == (
        0,
        25_000_000,
        0,
    )

    # Backdated ack, unverifiable publication, replayed old message, or own answer in provider_messages hold the bond.
    h_backdated_ack = _signed_ack(h_cmd, occurred_at=handover, received_at=handover + 1)
    h_backdated = verified_step_evidence(
        t,
        step="handover",
        kind="3",
        command=h_cmd,
        command_signature_hex=h_sig,
        published_at=handover - 5,
        answer=h_backdated_ack,
        provider_key=KEY,
    )
    h_unpub = verified_step_evidence(
        t,
        step="handover",
        kind="3",
        command=h_cmd,
        command_signature_hex=h_sig,
        published_at=None,
        provider_key=KEY,
        provider_messages=(reachable_ack,),
    )
    h_replayed_old = verified_step_evidence(
        t,
        step="handover",
        kind="3",
        command=h_cmd,
        command_signature_hex=h_sig,
        published_at=handover - 5,
        provider_key=KEY,
        provider_messages=(_signed_ack(r_cmd, occurred_at=handover - 6, received_at=handover),),
    )
    h_own_answer_in_messages = verified_step_evidence(
        t,
        step="handover",
        kind="3",
        command=h_cmd,
        command_signature_hex=h_sig,
        published_at=handover - 5,
        provider_key=KEY,
        provider_messages=(h_backdated_ack,),
    )
    for ev in (h_backdated, h_unpub, h_replayed_old, h_own_answer_in_messages):
        held = project_settlement(
            t,
            accepted=0,
            interrupted=True,
            verified_resumed_at=t.resume_deadline,
            handover_evidence=ev,
            resume_evidence=r_ok,
            now=closes + 1,
            **funded,
        )
        assert (held.buyer_claim, held.provider_bond_return, held.provider_bond_held, held.bond_pending) == (
            0,
            0,
            25_000_000,
            False,
        )

    # Proven silence after window slashes once; duplicate claim for the same step is refused (even with a new command).
    h_silent_reachable = verified_step_evidence(
        t,
        step="handover",
        kind="3",
        command=h_cmd,
        command_signature_hex=h_sig,
        published_at=handover - 5,
        provider_key=KEY,
        provider_messages=(reachable_ack,),
    )
    slashed = project_settlement(
        t,
        accepted=0,
        interrupted=True,
        verified_resumed_at=t.resume_deadline,
        handover_evidence=h_silent_reachable,
        resume_evidence=r_ok,
        now=closes + 1,
        **funded,
    )
    assert (slashed.buyer_claim, slashed.provider_bond_return, slashed.provider_bond_held) == (
        15_000_000,
        10_000_000,
        0,
    )
    step_claim = claim_id(h, str(t.current_slot_id), t.current_slot_epoch, "3")
    assert slashed.claimed == frozenset({step_claim})
    h_cmd_retry, h_sig_retry = _signed_command(
        t, step="handover", kind="3", command_id=UUID(int=5003), issued_at=handover - 5, respond_by=handover
    )
    h_retry = verified_step_evidence(
        t,
        step="handover",
        kind="3",
        command=h_cmd_retry,
        command_signature_hex=h_sig_retry,
        published_at=handover - 5,
        provider_key=KEY,
        provider_messages=(reachable_ack,),
    )
    # ASR20-01: handover claim deduplication must hold across both handover kinds (3 = revoke, 4 = isolate).
    h_cmd_iso, h_sig_iso = _signed_command(
        t, step="handover", kind="4", command_id=UUID(int=5004), issued_at=handover - 5, respond_by=handover
    )
    h_iso = verified_step_evidence(
        t,
        step="handover",
        kind="4",
        command=h_cmd_iso,
        command_signature_hex=h_sig_iso,
        published_at=handover - 5,
        provider_key=KEY,
        provider_messages=(reachable_ack,),
    )
    iso_claim = claim_id(h, str(t.current_slot_id), t.current_slot_epoch, "4")
    for ev, prior in (
        (h_silent_reachable, slashed.claimed),
        (h_retry, slashed.claimed),
        (h_iso, slashed.claimed),
        (h_silent_reachable, frozenset({iso_claim})),
    ):
        for resume_ev in (r_ok, None):
            # ASR20-02: duplicate claims are refused even while the other step is still pending.
            with pytest.raises(MarketError, match="duplicate"):
                project_settlement(
                    t,
                    accepted=0,
                    interrupted=True,
                    verified_resumed_at=t.resume_deadline,
                    handover_evidence=ev,
                    resume_evidence=resume_ev,
                    now=closes + 1,
                    claimed=prior,
                    **funded,
                )
    # While a step is pending and not yet claimed, no claim is opened or added to grid.claimed.
    pending_grid = project_settlement(
        t,
        accepted=0,
        interrupted=True,
        handover_evidence=h_silent_reachable,
        resume_evidence=None,
        now=closes + 1,
        claimed=frozenset(),
        **funded,
    )
    assert pending_grid.bond_pending and pending_grid.buyer_claim == 0 and pending_grid.claimed == frozenset()
    with pytest.raises(MarketError, match="authenticated command"):
        project_settlement(
            t,
            accepted=0,
            interrupted=True,
            verified_resumed_at=t.resume_deadline,
            handover_evidence=h_silent_reachable.evidence,
            resume_evidence=r_ok,
            now=closes + 1,
            claimed=frozenset({step_claim}),
            **funded,
        )


def test_project_settlement_rejects_misplaced_verified_step_evidence(book):
    """ASR20-03: VerifiedStep kind, slot, epoch, and terms_hash must match its parameter position."""
    _, current, future, *_ = book
    t = draft(132, current, future, bonded=True)[0].terms
    other = draft(133, current, future, bonded=True)[0].terms
    funded = dict(funded_bond=25_000_000, verified_funding_terms_hash=terms_hash(t))
    handover, resume = (int(seconds(deadline)) for deadline in (t.handover_deadline, t.resume_deadline))
    closes = resume + t.dispute_window_secs
    h_cmd3, h_sig3 = _signed_command(
        t, step="handover", kind="3", command_id=UUID(int=5101), issued_at=handover - 5, respond_by=handover
    )
    h_cmd4, h_sig4 = _signed_command(
        t, step="handover", kind="4", command_id=UUID(int=5102), issued_at=handover - 5, respond_by=handover
    )
    r_cmd, r_sig = _signed_command(
        t, step="resume", kind="5", command_id=UUID(int=5103), issued_at=resume - 5, respond_by=resume
    )
    other_h_cmd, other_h_sig = _signed_command(
        other,
        step="handover",
        kind="3",
        command_id=UUID(int=5104),
        issued_at=handover - 5,
        respond_by=handover,
    )
    reach_h = (_signed_ack(r_cmd, occurred_at=handover, received_at=handover),)
    h3 = verified_step_evidence(
        t,
        step="handover",
        kind="3",
        command=h_cmd3,
        command_signature_hex=h_sig3,
        published_at=handover - 5,
        provider_key=KEY,
        provider_messages=reach_h,
    )
    h4 = verified_step_evidence(
        t,
        step="handover",
        kind="4",
        command=h_cmd4,
        command_signature_hex=h_sig4,
        published_at=handover - 5,
        provider_key=KEY,
        provider_messages=reach_h,
    )
    r5 = verified_step_evidence(
        t,
        step="resume",
        kind="5",
        command=r_cmd,
        command_signature_hex=r_sig,
        published_at=resume - 5,
        answer=_signed_ack(r_cmd, occurred_at=resume, received_at=resume),
        provider_key=KEY,
    )
    other_h = verified_step_evidence(
        other,
        step="handover",
        kind="3",
        command=other_h_cmd,
        command_signature_hex=other_h_sig,
        published_at=handover - 5,
        provider_key=KEY,
    )
    bad_pairs = (
        (h3, h4, "resume evidence command does not match signed resume step"),
        (None, h4, "resume evidence command does not match signed resume step"),
        (h3, h3, "resume evidence command does not match signed resume step"),
        (r5, None, "handover evidence command does not match signed handover step"),
        (r5, r5, "handover evidence command does not match signed handover step"),
        (other_h, r5, "handover evidence command does not match signed handover step"),
    )
    for handover_ev, resume_ev, msg in bad_pairs:
        with pytest.raises(MarketError, match=msg):
            project_settlement(
                t,
                accepted=0,
                interrupted=True,
                verified_resumed_at=t.resume_deadline + timedelta(hours=3),
                handover_evidence=handover_ev,
                resume_evidence=resume_ev,
                now=closes + 1,
                claimed=frozenset(),
                **funded,
            )


def negotiation_tiers(book, **limits):
    market, current, future, *_ = book
    drafts = [
        draft(150, current, future, seller_compensation=price, **limits)
        for price in (20_000_000, 10_000_000, 15_000_000)
    ]
    tiers = [SignedTier(agreement, args["mandate"], args["seller_policy"]) for agreement, args in drafts]
    fields = ("buyer", "seller", "current_offer_id", "future_offer_id")
    return market, tiers, {field: drafts[0][1][field] for field in fields}, drafts[2]


def test_fallback_splits_signed_bargaining_interval_without_reserving(book):
    market, tiers, args, (selected, reserve_args) = negotiation_tiers(book)
    result = negotiate(market, tiers, **args, clock=lambda: NOW)
    assert result.mode == FALLBACK_LABEL
    assert result.proposal.terms_hash == selected.terms_hash
    assert result.proposal.seller_compensation == 15_000_000
    assert negotiate(market, tiers[::-1], **args, clock=lambda: NOW) == result
    assert len(market.inventory(NOW)) == 3
    assert market.reserve_flex(selected, **reserve_args)


def test_negotiation_returns_approved_package_when_terms_hash_is_shared(book):
    market, tiers, args, _ = negotiation_tiers(book)
    _, current, future, *_ = book
    rejected, rejected_args = draft(150, current, future, max_escrow=49_999_999)
    rejected_tier = SignedTier(rejected, rejected_args["mandate"], rejected_args["seller_policy"])
    assert rejected.terms_hash == tiers[2].agreement.terms_hash
    packages = [rejected_tier, *tiers]
    result = negotiate(market, packages, **args, clock=lambda: NOW)
    assert result.proposal.terms_hash == rejected.terms_hash
    assert result.rejections == ((rejected.terms_hash, "buyer mandate limit exceeded"),)
    package = result.signed_tier
    assert package == tiers[2]
    assert market.reserve_flex(
        package.agreement,
        **args,
        mandate=package.buyer_mandate,
        seller_policy=package.seller_policy,
        clock=lambda: NOW,
    )


def test_negotiated_package_binding_survives_restart_and_blocks_other_tiers(book):
    market, tiers, args, (selected, reserve_args) = negotiation_tiers(book)
    _, current, future, path, config = book
    result = negotiate(market, tiers, **args, clock=lambda: NOW)
    assert result.signed_tier == tiers[2]
    restarted = Market(path, **config)
    assert len(restarted.inventory(NOW)) == 3
    different_price, price_args = draft(150, current, future, seller_compensation=10_000_000)
    different_policy, policy_args = draft(150, current, future, min_net=1)
    assert different_policy.terms_hash == selected.terms_hash
    for alternative, alternative_args in ((different_price, price_args), (different_policy, policy_args)):
        with pytest.raises(MarketError, match="bound to a different negotiated tier"):
            restarted.reserve_flex(alternative, **alternative_args)
    assert restarted.reserve_flex(selected, **reserve_args)
    assert restarted.reserve_flex(selected, **reserve_args) is False


def test_public_flex_validation_cannot_bind_an_agreement(book):
    market, tiers, args, _ = negotiation_tiers(book)
    target = tiers[-1]
    params = dict(args, mandate=target.buyer_mandate, seller_policy=target.seller_policy, now=NOW)
    market.validate_flex(target.agreement, **params)
    with pytest.raises(TypeError, match="unexpected keyword argument 'bind'"):
        market.validate_flex(target.agreement, **params, bind=True)
    with closing(market._connect()) as db:
        assert db.execute("SELECT 1 FROM market_negotiations").fetchone() is None


def negotiate_one(market, agreement, params):
    return negotiate(
        market,
        [SignedTier(agreement, params["mandate"], params["seller_policy"])],
        buyer=params["buyer"],
        seller=params["seller"],
        current_offer_id=params["current_offer_id"],
        future_offer_id=params["future_offer_id"],
        clock=params["clock"],
    )


@pytest.mark.parametrize("renegotiate", [False, True])
def test_expired_unreserved_binding_allows_new_tier_at_funding_deadline(book, renegotiate):
    market, tiers, args, (original, _) = negotiation_tiers(book)
    assert negotiate(market, tiers, **args, clock=lambda: NOW).proposal
    _, current, future, path, config = book
    restarted = Market(path, **config)
    replacement, params = draft(150, current, future, funding_after=8, seller_compensation=10_000_000)
    params["clock"] = lambda: original.terms.funding_deadline - timedelta(microseconds=1)
    with pytest.raises(MarketError, match="bound to a different negotiated tier"):
        restarted.reserve_flex(replacement, **params)

    params["clock"] = lambda: original.terms.funding_deadline
    validation_params = {key: value for key, value in params.items() if key != "clock"}
    restarted.validate_flex(replacement, **validation_params, now=original.terms.funding_deadline)
    if renegotiate:
        assert negotiate_one(restarted, replacement, params).proposal.terms_hash == replacement.terms_hash
    assert restarted.reserve_flex(replacement, **params)
    assert restarted.reserve_flex(replacement, **params) is False
    with closing(restarted._connect()) as db:
        assert db.execute("SELECT COUNT(*) FROM market_negotiations").fetchone() == (int(renegotiate),)


def test_reservation_rechecks_deadline_when_prune_wins_write_lock(book, monkeypatch):
    market, tiers, args, (original, _) = negotiation_tiers(book)
    assert negotiate(market, tiers, **args, clock=lambda: NOW).proposal
    _, current, future, path, config = book
    alternate, params = draft(150, current, future, seller_compensation=10_000_000)
    with pytest.raises(MarketError, match="bound to a different negotiated tier"):
        market.reserve_flex(alternate, **params)
    pruner = Market(path, **config)
    write = market._write
    now = NOW
    params["clock"] = lambda: now

    @contextmanager
    def write_after_pruning():
        nonlocal now
        now = original.terms.funding_deadline
        assert pruner.prune_expired_negotiations(now) == 1
        with write() as db:
            yield db

    monkeypatch.setattr(market, "_write", write_after_pruning)
    with pytest.raises(MarketError, match="inconsistent draft"):
        market.reserve_flex(alternate, **params)
    assert len(market.inventory(original.terms.funding_deadline)) == 3


def test_pruning_preserves_live_and_ever_reserved_bindings_across_restart(book):
    market, current, future, path, config = book
    expired, expired_params = draft(151, current, future)
    live, live_params = draft(152, current, future, funding_after=8)
    reserved, reserved_params = draft(153, current, future)
    for agreement, params in ((expired, expired_params), (live, live_params), (reserved, reserved_params)):
        assert negotiate_one(market, agreement, params).proposal
    assert market.reserve_flex(reserved, **reserved_params)
    now = expired.terms.funding_deadline
    assert market.prune_expired_negotiations(now - timedelta(microseconds=1)) == 0
    assert market.prune_expired_negotiations(now) == 1

    restarted = Market(path, **config)
    assert restarted.prune_expired_negotiations(now) == 0
    reserved_params["clock"] = lambda: now
    assert restarted.reserve_flex(reserved, **reserved_params) is False
    alternative, alternative_params = draft(153, current, future, funding_after=8)
    alternative_params["clock"] = lambda: now
    with pytest.raises(MarketError, match="bound to a different negotiated tier"):
        restarted.reserve_flex(alternative, **alternative_params)
    assert restarted.release_reconciled(reserved.agreement_id)
    assert restarted.prune_expired_negotiations(now) == 0
    result = negotiate_one(restarted, alternative, alternative_params)
    assert result.proposal is None
    assert result.rejections == ((alternative.terms_hash, "agreement id already used or released"),)
    with closing(restarted._connect()) as db:
        assert db.execute("SELECT agreement FROM market_negotiations ORDER BY agreement").fetchall() == [
            (str(live.agreement_id),),
            (str(reserved.agreement_id),),
        ]


def test_legacy_binding_migration_preserves_digest_and_backfills_on_exact_retry(book):
    market, current, future, path, config = book
    for key in (151, 152):
        agreement, params = draft(key, current, future)
        assert negotiate_one(market, agreement, params).proposal
    with market._write() as db:
        db.execute("CREATE TABLE legacy_bindings (agreement TEXT PRIMARY KEY, request TEXT NOT NULL)")
        db.execute("INSERT INTO legacy_bindings SELECT agreement, request FROM market_negotiations")
        db.execute("DROP TABLE market_negotiations")
        db.execute("ALTER TABLE legacy_bindings RENAME TO market_negotiations")

    restarted = Market(path, **config)
    assert negotiate_one(restarted, agreement, params).proposal
    assert restarted.prune_expired_negotiations(agreement.terms.funding_deadline) == 1
    replacement, params = draft(151, current, future, funding_after=8, seller_compensation=10_000_000)
    params["clock"] = lambda: agreement.terms.funding_deadline
    with pytest.raises(MarketError, match="bound to a different negotiated tier"):
        restarted.reserve_flex(replacement, **params)
    with closing(restarted._connect()) as db:
        assert db.execute("SELECT agreement, expires_at FROM market_negotiations").fetchall() == [
            (str(replacement.agreement_id), None)
        ]


def test_concurrent_renegotiation_replaces_expired_binding_once(book, monkeypatch):
    market, current, future, *_ = book
    original, params = draft(150, current, future)
    assert negotiate_one(market, original, params).proposal
    contenders = [
        draft(150, current, future, funding_after=8, seller_compensation=price) for price in (10_000_000, 20_000_000)
    ]
    write = market._write
    at_binding = Barrier(2)

    @contextmanager
    def synchronized_write():
        at_binding.wait(timeout=5)
        with write() as db:
            yield db

    monkeypatch.setattr(market, "_write", synchronized_write)
    with ThreadPoolExecutor(max_workers=2) as executor:
        attempts = [
            executor.submit(
                negotiate_one, market, agreement, dict(params, clock=lambda: original.terms.funding_deadline)
            )
            for agreement, params in contenders
        ]
        winners = []
        for attempt in attempts:
            try:
                winners.append(attempt.result(timeout=10).signed_tier)
            except MarketError as exc:
                assert str(exc) == "agreement is bound to a different negotiated tier"
    assert len(winners) == 1
    monkeypatch.setattr(market, "_write", write)
    winner = winners[0].agreement
    with closing(market._connect()) as db:
        assert db.execute("SELECT COUNT(*) FROM market_negotiations").fetchone() == (1,)
    for agreement, params in contenders:
        params["clock"] = lambda: original.terms.funding_deadline
        if agreement == winner:
            assert market.reserve_flex(agreement, **params)
        else:
            with pytest.raises(MarketError, match="bound to a different negotiated tier"):
                market.reserve_flex(agreement, **params)


def test_valid_packages_with_same_terms_are_chosen_independently_of_input_order(book):
    market, tiers, args, _ = negotiation_tiers(book)
    _, current, future, path, config = book
    reversed_book = Market(path.with_name("reversed.sqlite"), **config)
    for quote_ in market.inventory(NOW):
        reversed_book.publish(quote_, NOW)
    alternative, alternative_args = draft(150, current, future, min_net=1)
    extra = SignedTier(alternative, alternative_args["mandate"], alternative_args["seller_policy"])
    assert extra != tiers[2] and extra.agreement.terms_hash == tiers[2].agreement.terms_hash
    packages = [*tiers, extra]
    first = negotiate(market, packages, **args, clock=lambda: NOW)
    second = negotiate(reversed_book, packages[::-1], **args, clock=lambda: NOW)
    assert first.signed_tier is not None and first.signed_tier == second.signed_tier


def test_buyer_fallback_does_not_echo_unapproved_counter():
    approved = Proposal("a" * 64, 10_000_000, "current", "future")
    counter = approved._replace(seller_compensation=15_000_000)
    with pytest.raises(MarketError, match="unapproved counter"):
        DeterministicFallback().propose(Round("buyer_reply", (approved,), counter))


@pytest.mark.parametrize(
    ("counter_tier", "reservation_price", "agreed"),
    [(-1, None, False), (-1, 20_000_000, True), (-1, 19_999_999, False), (1, 14_999_999, False), (0, 9_999_999, False)],
)
def test_negotiated_counter_respects_buyer_fallback_reservation_price(book, counter_tier, reservation_price, agreed):
    market, tiers, args, _ = negotiation_tiers(book)

    class SellerCounter:
        def propose(self, round_):
            return round_.choices[counter_tier]

    buyer = None if reservation_price is None else DeterministicFallback(reservation_price_base_units=reservation_price)
    result = negotiate(market, tiers, **args, clock=lambda: NOW, buyer_agent=buyer, seller_agent=SellerCounter())
    assert (result.proposal is not None) is agreed
    if agreed:
        assert result.proposal.seller_compensation == 20_000_000
    with closing(market._connect()) as db:
        assert (db.execute("SELECT 1 FROM market_negotiations").fetchone() is not None) is agreed


@pytest.mark.parametrize("source", ["clock", "validator", "buyer"])
def test_negotiation_surfaces_unexpected_errors(book, monkeypatch, source):
    market, tiers, args, _ = negotiation_tiers(book)

    def broken(*_args, **_kwargs):
        raise ValueError(f"{source} failed")

    class BrokenBuyer:
        propose = broken

    if source == "validator":
        monkeypatch.setattr(market, "validate_flex", broken)
    with pytest.raises(ValueError, match=f"{source} failed"):
        negotiate(
            market,
            tiers,
            **args,
            clock=broken if source == "clock" else lambda: NOW,
            buyer_agent=BrokenBuyer() if source == "buyer" else None,
        )


@pytest.mark.parametrize("limits", [{"min_net": 18_000_001}, {"max_escrow": 49_999_999}])
def test_fallback_declines_without_feasible_signed_surplus(book, limits):
    market, tiers, args, _ = negotiation_tiers(book, **limits)
    assert negotiate(market, tiers, **args, clock=lambda: NOW).proposal is None


@pytest.mark.parametrize(
    "changes",
    [
        {"seller_compensation": 50_000_001},
        {"current_offer_id": str(UUID(int=987))},
        {"terms_hash": "f" * 64},
    ],
)
def test_negotiation_rejects_over_limit_or_fabricated_counter(book, changes):
    market, tiers, args, _ = negotiation_tiers(book)

    class Manipulator:
        def propose(self, round_):
            return round_.previous._replace(**changes)

    with pytest.raises(MarketError, match="unapproved proposal"):
        negotiate(market, tiers, **args, clock=lambda: NOW, seller_agent=Manipulator())
    assert len(market.inventory(NOW)) == 3


def test_negotiation_revalidates_reply_against_fresh_clock(book):
    market, tiers, args, _ = negotiation_tiers(book)
    times = iter([NOW] * len(tiers) + [NOW + timedelta(seconds=5)])
    with pytest.raises(MarketError, match="inconsistent draft"):
        negotiate(market, tiers, **args, clock=lambda: next(times))
    assert len(market.inventory(NOW)) == 3


def test_a_late_answer_projects_no_claim_before_the_dispute_window_expires(book):
    """Assurance ASR16-03."""
    _, current, future, *_ = book
    t = draft(124, current, future, bonded=True)[0].terms
    handover = int(seconds(t.handover_deadline))
    late = StepEvidence(
        handover, handover - 60, handover - 60, ack_occurred_at=handover + 1, ack_submitted_at=handover + 1
    )

    def project(now):
        return project_settlement(
            t,
            accepted=0,
            interrupted=True,
            funded_bond=25_000_000,
            verified_funding_terms_hash=terms_hash(t),
            handover_evidence=late,
            now=now,
        )

    for now in (handover + 1, handover + t.dispute_window_secs):
        grid = project(now)
        assert grid.bond_pending
        assert (grid.buyer_claim, grid.seller_claim, grid.provider_bond_return) == (0, 0, 0)
        assert grid.provider_bond_held == 25_000_000
    after = project(handover + t.dispute_window_secs + 1)
    # The default is established, but the resume step has no evidence yet, so nothing is claimed.
    assert after.bond_pending and after.buyer_claim == 0
    resume = int(seconds(t.resume_deadline))
    closed = project_settlement(
        t,
        accepted=0,
        interrupted=True,
        funded_bond=25_000_000,
        verified_funding_terms_hash=terms_hash(t),
        handover_evidence=late,
        resume_evidence=StepEvidence(resume, resume - 5, resume - 5, resume, resume),
        now=max(handover + t.dispute_window_secs + 1, resume),
    )
    assert closed.buyer_claim > 0 and not closed.bond_pending


def test_negotiation_rechecks_expiry_after_waiting_for_binding_lock(book, monkeypatch):
    market, tiers, args, (agreement, _) = negotiation_tiers(book)
    write = market._write
    binding_started = Event()
    now = NOW

    @contextmanager
    def observed_write():
        binding_started.set()
        with write() as db:
            yield db

    monkeypatch.setattr(market, "_write", observed_write)
    with ThreadPoolExecutor(max_workers=1) as executor:
        with write():
            future = executor.submit(negotiate, market, tiers, **args, clock=lambda: now)
            assert binding_started.wait(timeout=5)
            now = agreement.terms.funding_deadline + timedelta(seconds=1)
        with pytest.raises(MarketError, match="inconsistent draft"):
            future.result(timeout=5)
    with closing(market._connect()) as db:
        assert db.execute("SELECT 1 FROM market_negotiations").fetchone() is None
