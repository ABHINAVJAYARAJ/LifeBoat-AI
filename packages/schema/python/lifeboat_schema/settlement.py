"""Reference settlement arithmetic. Integer base units only; no floats.

Illustrative terms approved by Abhinav on 2026-12-13: provider is paid per
accepted unit, the platform fee is per accepted unit up to a cap, seller
compensation is owed once the seller's interruption is verified, and all unused
escrow is refunded. See docs/settlement-terms.md for what is still open.
"""

from __future__ import annotations

from dataclasses import dataclass

U64_MAX = 2**64 - 1
# Bounds that make every product below fit in u64 without checked-math failure.
MAX_BASE_UNITS = 10**15
MAX_UNITS = 10**9
MAX_RATE = 10**9


class TermsError(ValueError):
    pass


@dataclass(frozen=True)
class SettlementTerms:
    escrow: int
    rate: int
    max_units: int
    seller_comp: int
    fee_rate: int
    fee_cap: int

    def validate(self) -> None:
        values = (self.escrow, self.rate, self.max_units, self.seller_comp, self.fee_rate, self.fee_cap)
        if any(isinstance(v, bool) or not isinstance(v, int) or v < 0 for v in values):
            raise TermsError("terms must be non-negative integers")
        if self.escrow > MAX_BASE_UNITS or self.seller_comp > MAX_BASE_UNITS or self.fee_cap > MAX_BASE_UNITS:
            raise TermsError("amount exceeds MAX_BASE_UNITS")
        if self.max_units > MAX_UNITS or self.rate > MAX_RATE or self.fee_rate > MAX_RATE:
            raise TermsError("units or rate exceed bounds")
        if self.max_units * self.rate + self.seller_comp + self.fee_cap > self.escrow:
            raise TermsError("escrow does not cover the maximum obligations")


@dataclass(frozen=True)
class Settlement:
    provider: int
    seller: int
    fee: int
    refund: int

    @property
    def total(self) -> int:
        return self.provider + self.seller + self.fee + self.refund


def settle(terms: SettlementTerms, *, accepted: int, interrupted: bool, resumed: bool) -> Settlement:
    """Split the escrow for one agreement.

    interrupted: the seller's interruption is verified (docs/settlement-terms.md).
    resumed: the seller's resumption is verified before the resume deadline.
    accepted: highest verifier-signed cumulative accepted unit count.
    """
    terms.validate()
    if isinstance(accepted, bool) or not isinstance(accepted, int) or not 0 <= accepted <= terms.max_units:
        raise TermsError("accepted units out of range")
    if not interrupted:
        if accepted or resumed:
            raise TermsError("units or resumption cannot exist without a verified interruption")
        return Settlement(0, 0, 0, terms.escrow)
    provider = accepted * terms.rate
    seller = terms.seller_comp
    fee = min(accepted * terms.fee_rate, terms.fee_cap) if resumed else 0
    refund = terms.escrow - provider - seller - fee
    assert refund >= 0
    return Settlement(provider, seller, fee, refund)
