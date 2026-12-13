from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum

from lifeboat_schema.models import Terms
from lifeboat_schema.settlement import MAX_BASE_UNITS, MAX_RATE, Settlement, SettlementTerms, settle

from .policy import MarketError, terms_hash, utc


class Attribution(str, Enum):
    UNKNOWN = "unknown"
    PROVIDER_HANDOVER = "provider_handover"
    PROVIDER_RESUME = "provider_resume"
    CONTROLLER = "controller"
    NETWORK = "network"
    DELAYED_SUBMISSION = "delayed_submission"


@dataclass(frozen=True)
class CollateralPolicy:
    bond: int = 25_000_000
    buyer_cap: int = 20_000_000
    seller_cap: int = 5_000_000
    per_started_minute: int = 1_000_000

    def __post_init__(self) -> None:
        values = (self.bond, self.buyer_cap, self.seller_cap, self.per_started_minute)
        if any(type(v) is not int or not 0 <= v <= MAX_BASE_UNITS for v in values):
            raise MarketError("invalid collateral parameters")
        if self.buyer_cap + self.seller_cap > self.bond:
            raise MarketError("bond does not cover both claim caps")

    def validate_terms(self, t: Terms) -> None:
        agreed = (int(t.bond_base_units), int(t.buyer_claim_cap_base_units), int(t.seller_claim_cap_base_units))
        if agreed not in {(0, 0, 0), (self.bond, self.buyer_cap, self.seller_cap)}:
            raise MarketError("collateral terms do not match configured policy")


@dataclass(frozen=True)
class FinancialGrid:
    buyer: Settlement
    bond_deposit: int
    buyer_claim: int
    seller_claim: int
    provider_bond_return: int

    @property
    def collateral_status(self) -> str:
        return "funded" if self.bond_deposit else "no collateral"


DEFAULT_COLLATERAL = CollateralPolicy()


def project_settlement(
    t: Terms,
    *,
    accepted: int,
    interrupted: bool,
    verified_resumed_at: datetime | None = None,
    funded_bond: int = 0,
    attribution: Attribution = Attribution.UNKNOWN,
    replacement_rate: int | None = None,
    collateral: CollateralPolicy = DEFAULT_COLLATERAL,
    verified_funding_terms_hash: str | None = None,
) -> FinancialGrid:
    """Project final cash flows from already verified facts; this does not verify or submit claims."""
    collateral.validate_terms(t)
    if type(funded_bond) is not int or funded_bond < 0:
        raise MarketError("invalid funded bond")
    if funded_bond and (funded_bond != int(t.bond_base_units) or verified_funding_terms_hash != terms_hash(t)):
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
    buyer_claim = seller_claim = 0
    provider_default = attribution in {Attribution.PROVIDER_HANDOVER, Attribution.PROVIDER_RESUME}
    if funded_bond and provider_default:
        replacement_delta = max(0, replacement_rate - funds.rate) if replacement_rate is not None else 0
        reimbursement = split.seller if attribution == Attribution.PROVIDER_HANDOVER else 0
        buyer_claim = min(
            int(t.buyer_claim_cap_base_units), reimbursement + (funds.max_units - accepted) * replacement_delta
        )
    if funded_bond and attribution == Attribution.PROVIDER_RESUME and resumed_at is not None and resumed_at > deadline:
        minutes, remainder = divmod(resumed_at - deadline, timedelta(minutes=1))
        seller_claim = min(
            int(t.seller_claim_cap_base_units), (minutes + bool(remainder)) * collateral.per_started_minute
        )
    return FinancialGrid(split, funded_bond, buyer_claim, seller_claim, funded_bond - buyer_claim - seller_claim)
