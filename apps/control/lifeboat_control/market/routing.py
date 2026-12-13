from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from lifeboat_schema.models import Workload
from lifeboat_schema.settlement import MAX_UNITS

from .policy import MarketError, Quote, Route, utc


@dataclass(frozen=True)
class Plan:
    current: Quote
    future: Quote | None
    buyer_start: datetime
    seller_resume: datetime | None
    cash: int
    economic: int
    seller_net: int

    @property
    def key(self) -> tuple:
        return (
            self.economic,
            self.cash,
            self.buyer_start,
            self.current.offer.offer_id,
            self.future.offer.offer_id if self.future else self.current.offer.offer_id,
        )


def _fits(quote: Quote, work: Workload, start: datetime) -> bool:
    o = quote.offer
    end = start + timedelta(milliseconds=work.estimated_remaining_ms)
    return (
        o.resource_class == work.resource_class
        and 0 < work.quantity <= o.quantity
        and work.estimated_remaining_ms > 0
        and utc(o.start_at) <= start
        and end <= min(utc(o.end_at), utc(work.deadline_at))
    )


def candidates(
    quotes: Iterable[Quote],
    buyer: Workload,
    *,
    now: datetime,
    units: int,
    seller: Workload | None = None,
    compensation: int = 0,
    fee: int = 0,
    handover_at: datetime | None = None,
    resume_deadline: datetime | None = None,
    eligible_providers: frozenset[UUID] | None = None,
) -> Iterable[Plan]:
    """Enumerate one direct slot or a bilateral pair from authenticated inventory."""
    now = utc(now)
    if type(units) is not int or not 0 < units <= MAX_UNITS:
        raise MarketError("invalid unit count")
    if any(type(x) is not int or x < 0 for x in (compensation, fee)):
        raise MarketError("invalid transfer costs")
    quotes = [
        q
        for q in quotes
        if now < utc(q.offer.expires_at) and (eligible_providers is None or q.offer.provider_id in eligible_providers)
    ]
    buyer_limit = int(buyer.max_spend_base_units)
    future_quotes = [
        q
        for q in quotes
        if q.route == Route.FUTURE and q.offer.owner_id == buyer.tenant_id and q.offer.transfer_allowed
    ]
    direct = []
    flex = []
    for q in quotes:
        o = q.offer
        start = max(now, utc(o.start_at))
        if q.route == Route.FLEX and handover_at is not None:
            start = max(start, utc(handover_at))
        if start - now > timedelta(milliseconds=buyer.max_delay_ms) or not _fits(q, buyer, start):
            continue
        usage = units * int(o.rate_base_units)
        cost = q.opportunity + q.overhead + q.risk
        if (
            q.route in {Route.EXISTING, Route.RESERVE}
            and o.owner_id == buyer.tenant_id
            or q.route == Route.SPOT
            and o.owner_id == o.provider_id
        ):
            if usage <= buyer_limit:
                direct.append(Plan(q, None, start, None, usage, usage + cost, 0))
            continue
        if (
            q.route != Route.FLEX
            or not o.transfer_allowed
            or seller is None
            or o.owner_id != seller.tenant_id
            or o.owner_id == buyer.tenant_id
            or seller.checkpoint_sha256 is None
            or not utc(o.start_at) <= now < utc(o.end_at)
            or buyer.resource_class != seller.resource_class
            or not 0 < seller.quantity <= o.quantity
        ):
            continue
        buyer_end = start + timedelta(milliseconds=buyer.estimated_remaining_ms)
        for f in future_quotes:
            fo = f.offer
            if fo.provider_id != o.provider_id or fo.slot_id == o.slot_id or int(fo.rate_base_units) != 0:
                continue
            resume = max(buyer_end, utc(fo.start_at))
            latest = utc(resume_deadline) if resume_deadline is not None else resume
            if resume > latest or latest - now > timedelta(milliseconds=seller.max_delay_ms):
                continue
            if not _fits(f, seller, latest):
                continue
            cash = usage + compensation + fee
            economic = cash + cost + f.opportunity + f.overhead + f.risk
            net = compensation - q.seller_cost - f.seller_cost
            if cash <= buyer_limit and economic <= buyer_limit and net >= 0:
                flex.append(Plan(q, f, start, resume, cash, economic, net))
    yield from direct
    outside_option = min((p.economic for p in direct), default=buyer_limit)
    yield from (p for p in flex if p.economic <= outside_option)


def best_route(plans: Iterable[Plan]) -> Plan | None:
    return min(plans, key=lambda plan: plan.key, default=None)
