"""Wire market discovery/quote and bounded negotiation into the control-plane saga.

This module bridges ``Market`` inventory, deterministic route ranking, and bounded
negotiation (config-only Featherless via ``FEATHERLESS_API_KEY`` with explicit
``NOT LIVE`` deterministic fallback) into ``models.Evidence(type="offer.quoted", ...)``
for the control-plane saga. It never signs on behalf of a party, never bypasses
``Market.validate_flex`` or ``orchestrator.decide``, and never mutates frozen schemas.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from lifeboat_schema import models

from .. import orchestrator
from ..store import Store
from .featherless import FallbackLatch, FeatherlessConfig, FeatherlessNegotiator, Transport
from .inventory import Market
from .negotiation import NegotiationResult, Negotiator, SignedTier, negotiate
from .policy import MarketError, utc
from .routing import Plan, best_route, candidates


@dataclass(frozen=True)
class MarketQuoteResult:
    """Auditable output of market discovery + bounded negotiation for one saga run."""

    negotiation: NegotiationResult
    plan: Plan | None
    evidence: models.Evidence | None
    consents: tuple[models.Consent, ...] = ()

    @property
    def accepted(self) -> bool:
        return self.evidence is not None and self.negotiation.signed_tier is not None

    @property
    def live(self) -> bool:
        return self.negotiation.mode.startswith("LIVE /")


def quote_and_negotiate(
    market: Market,
    tiers: Sequence[SignedTier],
    *,
    buyer: models.Workload,
    seller: models.Workload,
    current_offer_id: UUID,
    future_offer_id: UUID,
    clock: Callable[[], datetime],
    featherless_config: FeatherlessConfig | None = None,
    buyer_reservation_price_base_units: int | None = None,
    buyer_agent: Negotiator | None = None,
    seller_agent: Negotiator | None = None,
    transport: Transport | None = None,
    eligible_providers: frozenset[UUID] | None = None,
) -> MarketQuoteResult:
    """Discover the best admissible flex route, negotiate over signed tiers, and build ``offer.quoted`` evidence.

    When ``buyer_agent`` and ``seller_agent`` are omitted, config-only
    ``FeatherlessNegotiator`` instances are constructed from ``featherless_config``
    (or ``FEATHERLESS_API_KEY`` in the environment), falling back deterministically
    with an explicit ``NOT LIVE`` label when the key is unset or the endpoint is
    unreachable or returns a policy-invalid reply.
    """
    cfg = FeatherlessConfig.from_env() if featherless_config is None else featherless_config
    if buyer_agent is None and seller_agent is None:
        latch = FallbackLatch()
        buyer_agent = FeatherlessNegotiator(
            role="buyer",
            config=cfg,
            reservation_price_base_units=buyer_reservation_price_base_units,
            transport=transport,
            fallback_latch=latch,
        )
        seller_agent = FeatherlessNegotiator(
            role="seller",
            config=cfg,
            transport=transport,
            fallback_latch=latch,
        )

    result = negotiate(
        market,
        tiers,
        buyer=buyer,
        seller=seller,
        current_offer_id=current_offer_id,
        future_offer_id=future_offer_id,
        clock=clock,
        buyer_agent=buyer_agent,
        seller_agent=seller_agent,
    )
    if result.signed_tier is None or result.proposal is None:
        return MarketQuoteResult(negotiation=result, plan=None, evidence=None)

    agreement = result.signed_tier.agreement
    terms = agreement.terms
    mandate = result.signed_tier.buyer_mandate
    mandate_providers = frozenset(mandate.eligible_providers)
    allowed_providers = mandate_providers if eligible_providers is None else mandate_providers & eligible_providers
    now = utc(clock())
    fee = min(int(terms.fee_cap_base_units), terms.max_units * int(terms.fee_rate_base_units))
    admissible = list(
        candidates(
            (q for q in market.inventory(now) if int(q.offer.rate_base_units) <= mandate.maximum_rate),
            buyer,
            now=now,
            units=terms.max_units,
            seller=seller,
            compensation=int(terms.seller_comp_base_units),
            fee=fee,
            handover_at=terms.handover_deadline,
            resume_deadline=terms.resume_deadline,
            eligible_providers=allowed_providers,
        )
    )
    matching_plan = next(
        (
            p
            for p in admissible
            if p.current.offer.offer_id == current_offer_id
            and p.future is not None
            and p.future.offer.offer_id == future_offer_id
        ),
        None,
    )
    if matching_plan is None:
        raise MarketError("negotiated flex offers are no longer admissible in market inventory")

    best = best_route(admissible)
    detail = {
        "negotiation_mode": result.mode,
        "negotiation_live": result.mode.startswith("LIVE /"),
        "route": "flex",
        "best_route_selected": best == matching_plan,
        "current_offer_id": str(current_offer_id),
        "future_offer_id": str(future_offer_id),
        "cash_base_units": str(matching_plan.cash),
        "economic_base_units": str(matching_plan.economic),
        "seller_net_base_units": str(matching_plan.seller_net),
        "seller_comp_base_units": str(terms.seller_comp_base_units),
        "tiers_considered": len(tiers),
        "tiers_rejected": len(result.rejections),
    }
    evidence = models.Evidence(type="offer.quoted", terms=terms, detail=detail)
    return MarketQuoteResult(
        negotiation=result,
        plan=matching_plan,
        evidence=evidence,
        consents=tuple(agreement.consents),
    )


def submit_quoted_offer(
    store: Store,
    run_id: str,
    quote_result: MarketQuoteResult,
    *,
    received_at: int | None = None,
) -> tuple[int, str]:
    """Advance a saga run from ``OBSERVE`` to ``QUOTED`` using a ``MarketQuoteResult``."""
    if quote_result.evidence is None or quote_result.negotiation.signed_tier is None:
        raise MarketError("cannot submit offer.quoted: negotiation produced no accepted tier")
    expected_run_id = str(quote_result.negotiation.signed_tier.agreement.run_id)
    if str(run_id) != expected_run_id:
        raise MarketError("run_id does not match negotiated agreement run_id")
    ts = int(time.time()) if received_at is None else received_at
    return store.advance(run_id, lambda db, run: orchestrator.decide(db, run, quote_result.evidence, ts))
