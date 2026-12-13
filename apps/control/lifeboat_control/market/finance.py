from dataclasses import dataclass
from datetime import datetime, timedelta

from lifeboat_schema.collateral import VERDICT, BondTerms, Cause, StepEvidence, Verdict, attribute, settle_bond
from lifeboat_schema.models import Terms
from lifeboat_schema.settlement import MAX_BASE_UNITS, MAX_RATE, Settlement, SettlementTerms, TermsError, settle

from .policy import MarketError, seconds, terms_hash, utc


@dataclass(frozen=True)
class CollateralPolicy:
    bond: int = 25_000_000
    buyer_cap: int = 20_000_000
    seller_cap: int = 5_000_000

    def __post_init__(self) -> None:
        values = (self.bond, self.buyer_cap, self.seller_cap)
        if any(type(v) is not int or not 0 <= v <= MAX_BASE_UNITS for v in values):
            raise MarketError("invalid collateral parameters")
        if self.buyer_cap + self.seller_cap > self.bond:
            raise MarketError("bond does not cover both claim caps")

    def validate_terms(self, t: Terms) -> BondTerms:
        terms = BondTerms(
            int(t.bond_base_units),
            int(t.buyer_claim_cap_base_units),
            int(t.seller_claim_cap_base_units),
            int(t.late_rate_base_units),
        )
        if (terms.bond, terms.buyer_cap, terms.seller_cap) not in {
            (0, 0, 0),
            (self.bond, self.buyer_cap, self.seller_cap),
        }:
            raise MarketError("collateral terms do not match configured policy")
        try:
            terms.validate()
        except TermsError as exc:
            raise MarketError("invalid signed bond terms") from exc
        return terms


@dataclass(frozen=True)
class FinancialGrid:
    buyer: Settlement
    bond_deposit: int
    buyer_claim: int
    seller_claim: int
    provider_bond_return: int
    provider_bond_held: int = 0  # a step's evidence window closed without establishing fault
    provider_bond_pending: int = 0  # a step has no evidence yet or its evidence window is still open

    @property
    def bond_pending(self) -> bool:
        return self.provider_bond_pending > 0

    @property
    def collateral_status(self) -> str:
        return "funded" if self.bond_deposit else "no collateral"


DEFAULT_COLLATERAL = CollateralPolicy()


def _step_cause(evidence: StepEvidence | None, deadline: datetime, t: Terms, now: int | None) -> Cause:
    if evidence is None:
        return Cause.PENDING
    if type(now) is not int or evidence.respond_by > int(seconds(deadline)):
        raise MarketError("step evidence requires chain time and a response deadline within the signed terms")
    cause = attribute(
        evidence,
        now=now,
        dispute_window_secs=t.dispute_window_secs,
        min_response_secs=t.min_response_secs,
    )
    # Undetermined fault holds the bond only once the step's evidence window has closed.
    if VERDICT[cause] is Verdict.DISPUTED and now <= evidence.respond_by + t.dispute_window_secs:
        return Cause.PENDING
    return cause


def project_settlement(
    t: Terms,
    *,
    accepted: int,
    interrupted: bool,
    verified_resumed_at: datetime | None = None,
    funded_bond: int = 0,
    handover_evidence: StepEvidence | None = None,
    resume_evidence: StepEvidence | None = None,
    now: int | None = None,
    replacement_rate: int | None = None,
    collateral: CollateralPolicy = DEFAULT_COLLATERAL,
    verified_funding_terms_hash: str | None = None,
) -> FinancialGrid:
    """Project cash flows from verified step evidence and chain time; does not verify signatures or submit claims."""
    bond_terms = collateral.validate_terms(t)
    if type(funded_bond) is not int or funded_bond < 0:
        raise MarketError("invalid funded bond")
    if funded_bond and (funded_bond != bond_terms.bond or verified_funding_terms_hash != terms_hash(t)):
        raise MarketError("funded bond is not bound to the signed terms")
    if replacement_rate is not None and (type(replacement_rate) is not int or not 0 <= replacement_rate <= MAX_RATE):
        raise MarketError("invalid replacement rate")
    deadline = utc(t.resume_deadline)
    resumed_at = utc(verified_resumed_at) if verified_resumed_at is not None else None
    if resumed_at is not None and not interrupted:
        raise MarketError("resumption requires verified interruption")
    funds = SettlementTerms(
        int(t.escrow_base_units),
        int(t.rate_base_units),
        t.max_units,
        int(t.seller_comp_base_units),
        int(t.fee_rate_base_units),
        int(t.fee_cap_base_units),
    )
    split = settle(
        funds, accepted=accepted, interrupted=interrupted, resumed=resumed_at is not None and resumed_at <= deadline
    )
    delay = max(timedelta(), resumed_at - deadline) if resumed_at is not None else timedelta()
    handover = _step_cause(handover_evidence, t.handover_deadline, t, now)
    resume = _step_cause(resume_evidence, deadline, t, now)
    pending = Cause.PENDING in (handover, resume)
    # A pending step cannot be settled yet: project only claims already established on the other step.
    bond = settle_bond(
        bond_terms,
        funded=bool(funded_bond),
        handover=Cause.NONE if handover is Cause.PENDING else handover,
        resume=Cause.NONE if resume is Cause.PENDING else resume,
        seller_comp_paid=split.seller,
        rate=funds.rate,
        replacement_rate=replacement_rate if replacement_rate is not None else funds.rate,
        undelivered_units=funds.max_units - accepted,
        late_secs=delay.days * 86400 + delay.seconds + bool(delay.microseconds),
    )
    if pending and not bond.held:
        # A step already closed as DISPUTED keeps the bond held even while the other step is open.
        return FinancialGrid(split, funded_bond, bond.buyer, bond.seller, 0, 0, bond.returned)
    return FinancialGrid(split, funded_bond, bond.buyer, bond.seller, bond.returned, bond.held)
