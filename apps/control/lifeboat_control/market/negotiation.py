"""NOT LIVE: bounded bilateral negotiation over independently signed terms."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal, NamedTuple, Protocol
from uuid import UUID

from lifeboat_schema.models import Agreement, Workload
from lifeboat_schema.settlement import TermsError

from .inventory import Market
from .policy import MarketError, Policy, utc

FALLBACK_LABEL = "NOT LIVE / deterministic fallback"
MAX_TIERS = 32


@dataclass(frozen=True)
class SignedTier:
    agreement: Agreement
    buyer_mandate: Policy
    seller_policy: Policy

    @property
    def package_key(self) -> tuple[str, str, str]:
        return (
            self.agreement.model_dump_json(),
            self.buyer_mandate.model_dump_json(),
            self.seller_policy.model_dump_json(),
        )


class Proposal(NamedTuple):
    terms_hash: str
    seller_compensation: int
    current_offer_id: str
    future_offer_id: str


@dataclass(frozen=True)
class Round:
    stage: Literal["buyer_open", "seller_reply", "buyer_reply"]
    choices: tuple[Proposal, ...]
    previous: Proposal | None = None


class Negotiator(Protocol):
    def propose(self, round_: Round) -> Proposal | None: ...


class DeterministicFallback:
    """NOT LIVE: opening at the low tier, countering at the nearest signed midpoint."""

    def __init__(self, *, reservation_price_base_units: int | None = None):
        if reservation_price_base_units is not None and (
            type(reservation_price_base_units) is not int or reservation_price_base_units < 0
        ):
            raise MarketError("buyer reservation price must be a nonnegative integer")
        self.reservation_price_base_units = reservation_price_base_units

    def propose(self, round_: Round) -> Proposal | None:
        low, high = round_.choices[0], round_.choices[-1]
        if round_.stage == "buyer_open":
            if (
                self.reservation_price_base_units is not None
                and low.seller_compensation > self.reservation_price_base_units
            ):
                return None
            return low
        midpoint_twice = low.seller_compensation + high.seller_compensation
        midpoint = min(
            round_.choices,
            key=lambda p: (abs(2 * p.seller_compensation - midpoint_twice), p.seller_compensation),
        )
        if round_.stage == "buyer_reply":
            counter = round_.previous
            if counter is None or counter not in round_.choices:
                raise MarketError("buyer fallback received an unapproved counter")
            limit = self.reservation_price_base_units
            if limit is None:
                limit = midpoint.seller_compensation
            return counter if counter.seller_compensation <= limit else None
        return midpoint


@dataclass(frozen=True)
class NegotiationResult:
    mode: str
    proposal: Proposal | None
    signed_tier: SignedTier | None = None
    rejections: tuple[tuple[str, str], ...] = field(default=(), compare=False)


def negotiate(
    market: Market,
    tiers: Sequence[SignedTier],
    *,
    buyer: Workload,
    seller: Workload,
    current_offer_id: UUID,
    future_offer_id: UUID,
    clock: Callable[[], datetime],
    buyer_agent: Negotiator | None = None,
    seller_agent: Negotiator | None = None,
) -> NegotiationResult:
    """Allow one counter; no agent signs, reserves capacity or changes an approved term."""
    default_agents = buyer_agent is None and seller_agent is None
    buyer_agent = DeterministicFallback() if buyer_agent is None else buyer_agent
    seller_agent = DeterministicFallback() if seller_agent is None else seller_agent

    def current_label() -> str:
        if default_agents:
            return FALLBACK_LABEL
        labels = [getattr(agent, "mode_label", None) for agent in (buyer_agent, seller_agent)]
        for item in labels:
            if isinstance(item, str) and item.startswith("NOT LIVE"):
                return item
        if all(isinstance(item, str) and item.startswith("LIVE /") for item in labels):
            return labels[0]
        return "NOT LIVE / custom negotiator"

    if len(tiers) > MAX_TIERS:
        raise MarketError("too many negotiation tiers")
    if not tiers:
        return NegotiationResult(current_label(), None)
    buyer, seller = buyer.model_copy(deep=True), seller.model_copy(deep=True)
    nonprice_terms = tiers[0].agreement.terms.model_dump(exclude={"seller_comp_base_units"})
    run = tiers[0].agreement.run_id
    approved: dict[str, tuple[Proposal, SignedTier]] = {}
    rejections: list[tuple[str, str]] = []

    def verify(tier: SignedTier, now: datetime) -> None:
        market.validate_flex(
            tier.agreement,
            buyer=buyer,
            seller=seller,
            mandate=tier.buyer_mandate,
            seller_policy=tier.seller_policy,
            current_offer_id=current_offer_id,
            future_offer_id=future_offer_id,
            now=now,
        )

    for tier in tiers:
        agreement = tier.agreement.model_copy(deep=True)
        tier = SignedTier(agreement, tier.buyer_mandate, tier.seller_policy)
        if agreement.run_id != run or agreement.terms.model_dump(exclude={"seller_comp_base_units"}) != nonprice_terms:
            raise MarketError("negotiation tiers may differ only in seller compensation")
        now = utc(clock())
        try:
            verify(tier, now)
        except (MarketError, TermsError) as exc:
            rejections.append((agreement.terms_hash, str(exc)))
            continue
        proposal = Proposal(
            agreement.terms_hash,
            int(agreement.terms.seller_comp_base_units),
            str(current_offer_id),
            str(future_offer_id),
        )
        previous = approved.get(proposal.terms_hash)
        if previous is None or tier.package_key < previous[1].package_key:
            approved[proposal.terms_hash] = proposal, tier
    choices = tuple(sorted((p for p, _ in approved.values()), key=lambda p: (p.seller_compensation, p.terms_hash)))
    if not choices:
        return NegotiationResult(current_label(), None, rejections=tuple(sorted(rejections)))

    def reply(agent: Negotiator, round_: Round) -> Proposal | None:
        proposal = agent.propose(round_)
        if proposal is None:
            return None
        if (
            type(proposal) is not Proposal
            or type(proposal.terms_hash) is not str
            or type(proposal.seller_compensation) is not int
            or type(proposal.current_offer_id) is not str
            or type(proposal.future_offer_id) is not str
        ):
            raise MarketError("invalid negotiator response")
        approved_response = approved.get(proposal.terms_hash)
        if approved_response is None or approved_response[0] != proposal:
            raise MarketError("negotiator returned an unapproved proposal")
        selected, tier = approved_response
        verify(tier, utc(clock()))
        return selected

    def finish(proposal: Proposal | None) -> NegotiationResult:
        tier = approved[proposal.terms_hash][1] if proposal is not None else None
        if tier is not None:
            market._bind_negotiated_flex(
                tier.agreement,
                buyer=buyer,
                seller=seller,
                mandate=tier.buyer_mandate,
                seller_policy=tier.seller_policy,
                current_offer_id=current_offer_id,
                future_offer_id=future_offer_id,
                clock=clock,
            )
        return NegotiationResult(current_label(), proposal, tier, tuple(sorted(rejections)))

    opening = reply(buyer_agent, Round("buyer_open", choices))
    if opening is None:
        return finish(None)
    counter = reply(seller_agent, Round("seller_reply", choices, opening))
    if counter is None or counter == opening:
        return finish(counter)
    final = reply(buyer_agent, Round("buyer_reply", choices, counter))
    return finish(final if final == counter else None)
