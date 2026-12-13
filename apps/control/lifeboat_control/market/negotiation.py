"""NOT LIVE: bounded bilateral negotiation over independently signed terms."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, NamedTuple, Protocol
from uuid import UUID

from lifeboat_schema.models import Agreement, Workload

from .inventory import Market
from .policy import MarketError, Policy

FALLBACK_LABEL = "NOT LIVE / deterministic fallback"
MAX_TIERS = 32


@dataclass(frozen=True)
class SignedTier:
    agreement: Agreement
    buyer_mandate: Policy
    seller_policy: Policy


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

    def propose(self, round_: Round) -> Proposal | None:
        low, high = round_.choices[0], round_.choices[-1]
        if round_.stage == "buyer_open":
            return low
        if round_.stage == "buyer_reply":
            return round_.previous
        midpoint_twice = low.seller_compensation + high.seller_compensation
        return min(
            round_.choices,
            key=lambda p: (abs(2 * p.seller_compensation - midpoint_twice), p.seller_compensation),
        )


@dataclass(frozen=True)
class NegotiationResult:
    mode: str
    proposal: Proposal | None
    signed_tier: SignedTier | None = None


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
    label = FALLBACK_LABEL if buyer_agent is None and seller_agent is None else "NOT LIVE / custom negotiator"
    buyer_agent = DeterministicFallback() if buyer_agent is None else buyer_agent
    seller_agent = DeterministicFallback() if seller_agent is None else seller_agent
    if len(tiers) > MAX_TIERS:
        raise MarketError("too many negotiation tiers")
    if not tiers:
        return NegotiationResult(label, None)
    buyer, seller = buyer.model_copy(deep=True), seller.model_copy(deep=True)
    nonprice_terms = tiers[0].agreement.terms.model_dump(exclude={"seller_comp_base_units"})
    run = tiers[0].agreement.run_id
    approved: dict[str, tuple[Proposal, SignedTier]] = {}

    def verify(tier: SignedTier) -> None:
        market.validate_flex(
            tier.agreement,
            buyer=buyer,
            seller=seller,
            mandate=tier.buyer_mandate,
            seller_policy=tier.seller_policy,
            current_offer_id=current_offer_id,
            future_offer_id=future_offer_id,
            now=clock(),
        )

    for tier in tiers:
        agreement = tier.agreement.model_copy(deep=True)
        tier = SignedTier(agreement, tier.buyer_mandate, tier.seller_policy)
        if agreement.run_id != run or agreement.terms.model_dump(exclude={"seller_comp_base_units"}) != nonprice_terms:
            raise MarketError("negotiation tiers may differ only in seller compensation")
        try:
            verify(tier)
        except ValueError:
            continue
        proposal = Proposal(
            agreement.terms_hash,
            int(agreement.terms.seller_comp_base_units),
            str(current_offer_id),
            str(future_offer_id),
        )
        approved[proposal.terms_hash] = proposal, tier
    choices = tuple(sorted((p for p, _ in approved.values()), key=lambda p: (p.seller_compensation, p.terms_hash)))
    if not choices:
        return NegotiationResult(label, None)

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
        verify(tier)
        return selected

    def finish(proposal: Proposal | None) -> NegotiationResult:
        return NegotiationResult(label, proposal, approved[proposal.terms_hash][1] if proposal is not None else None)

    opening = reply(buyer_agent, Round("buyer_open", choices))
    if opening is None:
        return NegotiationResult(label, None)
    counter = reply(seller_agent, Round("seller_reply", choices, opening))
    if counter is None or counter == opening:
        return finish(counter)
    final = reply(buyer_agent, Round("buyer_reply", choices, counter))
    return finish(final if final == counter else None)
