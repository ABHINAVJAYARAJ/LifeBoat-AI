"""Provider-default attribution and bond claim arithmetic (reference, Python only).

Illustrative, configurable development parameters approved by Abhinav on
2026-12-13: bond 25, buyer claim cap 20, seller claim cap 5, 1 per started
minute of late resumption, no premium. Nothing here is on-chain yet; the
escrow program implements it in G3. See docs/completion-guarantee.md.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from .settlement import MAX_BASE_UNITS, MAX_RATE, MAX_UNITS, TermsError

LATE_PERIOD_SECS = 60


class Cause(str, Enum):
    NONE = "NONE"  # the step was acknowledged in time
    PENDING = "PENDING"  # dispute window still open; nothing is established
    PROVIDER_DEFAULT = "PROVIDER_DEFAULT"
    CONTROLLER_FAILURE = "CONTROLLER_FAILURE"
    NETWORK_PARTITION = "NETWORK_PARTITION"
    DELAYED_SUBMISSION = "DELAYED_SUBMISSION"  # kept for compatibility; no longer returned (ASR-14)
    UNATTRIBUTED = "UNATTRIBUTED"  # silent provider with no proof it was reachable


class Verdict(str, Enum):
    """What an attributed step does to the bond."""

    RELEASE = "RELEASE"  # the provider is not at fault for this step
    SLASH = "SLASH"  # proven default: the step opens a capped claim
    DISPUTED = "DISPUTED"  # fault cannot be established: the bond is held, neither returned nor paid
    PENDING = "PENDING"  # the dispute window is still open


VERDICT = {
    Cause.NONE: Verdict.RELEASE,
    Cause.CONTROLLER_FAILURE: Verdict.RELEASE,  # no command, or one that left too little time to answer
    Cause.DELAYED_SUBMISSION: Verdict.DISPUTED,
    Cause.NETWORK_PARTITION: Verdict.DISPUTED,  # a command whose publication cannot be verified
    Cause.UNATTRIBUTED: Verdict.DISPUTED,
    Cause.PROVIDER_DEFAULT: Verdict.SLASH,
    Cause.PENDING: Verdict.PENDING,
}


@dataclass(frozen=True)
class StepEvidence:
    """What is verifiably known about one provider-owned step. Times are unix seconds.

    command_signed_at: issue time inside a controller-signed command, or None.
    command_anchored_at: chain time at which that command became readable
        on-chain, or None. This is the only delivery proof that does not depend
        on the controller-to-provider link.
    respond_by: the deadline inside the signed command.
    ack_occurred_at: time inside the provider's signed acknowledgement, or None.
        It is the provider's own claim and never clears a late answer by itself.
    ack_submitted_at: time the chain or the controller received the acknowledgement, or None.
    provider_seen_at: time the controller or chain received a message signed by
        the provider's registered key (an acknowledgement of another step) for
        this agreement, or None. A worker heartbeat does not qualify: it shows a worker reached
        the controller, not that the provider could read the chain. It counts
        as proof the provider was reachable only when it falls
        between the command becoming readable and the dispute window closing.
    """

    respond_by: int
    command_signed_at: int | None = None
    command_anchored_at: int | None = None
    ack_occurred_at: int | None = None
    ack_submitted_at: int | None = None
    provider_seen_at: int | None = None


def attribute(evidence: StepEvidence, *, now: int, dispute_window_secs: int, min_response_secs: int) -> Cause:
    """Attribute a missed step. A missing acknowledgement alone never yields PROVIDER_DEFAULT."""
    e = evidence
    if (e.ack_occurred_at is None) != (e.ack_submitted_at is None):
        raise TermsError("an acknowledgement has both a signed time and a submission time, or neither")
    closes = e.respond_by + dispute_window_secs
    # The signed time is the signer's own claim: an answer is in time only if it was also received in time.
    if e.ack_occurred_at is not None and max(e.ack_occurred_at, e.ack_submitted_at) <= e.respond_by:
        return Cause.NONE
    if e.command_signed_at is None or e.command_signed_at > e.respond_by - min_response_secs:
        return Cause.CONTROLLER_FAILURE  # no command, or one that left the provider too little time
    if e.command_anchored_at is None or e.command_anchored_at > e.respond_by - min_response_secs:
        return Cause.NETWORK_PARTITION  # issued, but no proof the provider could have read it in time
    if e.ack_occurred_at is not None and e.ack_occurred_at > e.respond_by:
        # It had the command in time and its own signature says it was late. Like every default,
        # this is established only once the dispute window has expired.
        return Cause.PROVIDER_DEFAULT if now > closes else Cause.PENDING
    if e.ack_occurred_at is not None and e.ack_submitted_at <= closes:
        # Signed in time, received late: a slow submission and a backdated answer look the same.
        return Cause.UNATTRIBUTED
    # No answer, or one that only arrived after the window closed: silence through the window.
    if now <= closes:
        return Cause.PENDING
    reachable = e.provider_seen_at is not None and e.command_anchored_at <= e.provider_seen_at <= closes
    # A provider that was silent throughout may have been cut off from controller and chain alike.
    return Cause.PROVIDER_DEFAULT if reachable else Cause.UNATTRIBUTED


@dataclass(frozen=True)
class BondTerms:
    bond: int
    buyer_cap: int
    seller_cap: int
    late_rate: int  # per started LATE_PERIOD_SECS of late resumption

    def validate(self) -> None:
        values = (self.bond, self.buyer_cap, self.seller_cap, self.late_rate)
        if any(isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= MAX_BASE_UNITS for v in values):
            raise TermsError("bond terms must be integers within MAX_BASE_UNITS")
        if self.buyer_cap + self.seller_cap > self.bond:
            raise TermsError("bond does not cover both claim caps")


@dataclass(frozen=True)
class BondSettlement:
    buyer: int
    seller: int
    returned: int
    held: int = 0  # locked while a step is DISPUTED; released or slashed only by an explicit resolution

    @property
    def total(self) -> int:
        return self.buyer + self.seller + self.returned + self.held


def settle_bond(
    terms: BondTerms,
    *,
    funded: bool,
    handover: Cause,
    resume: Cause,
    seller_comp_paid: int = 0,
    rate: int = 0,
    replacement_rate: int = 0,
    undelivered_units: int = 0,
    late_secs: int = 0,
) -> BondSettlement:
    """Split a provider bond. Only Cause.PROVIDER_DEFAULT on a step opens a claim.

    A step whose fault cannot be established (Verdict.DISPUTED) keeps the rest of the bond
    held: it is neither paid out nor returned until an explicit resolution, which does not exist yet.
    An unfunded bond pays nothing and returns nothing: the agreement has no collateral.
    """
    terms.validate()
    amounts = (seller_comp_paid, rate, replacement_rate, undelivered_units, late_secs)
    if any(isinstance(v, bool) or not isinstance(v, int) or v < 0 for v in amounts):
        raise TermsError("claim inputs must be non-negative integers")
    if seller_comp_paid > MAX_BASE_UNITS or max(rate, replacement_rate) > MAX_RATE or undelivered_units > MAX_UNITS:
        raise TermsError("claim inputs exceed bounds")
    if Cause.PENDING in (handover, resume):
        raise TermsError("the bond cannot be settled while a dispute window is open")
    if not funded:
        return BondSettlement(0, 0, 0)
    buyer = seller = 0
    if handover is Cause.PROVIDER_DEFAULT:
        replacement = max(replacement_rate - rate, 0) * undelivered_units
        buyer = min(seller_comp_paid + replacement, terms.buyer_cap)
    if resume is Cause.PROVIDER_DEFAULT:
        periods = -(-late_secs // LATE_PERIOD_SECS)
        seller = min(periods * terms.late_rate, terms.seller_cap)
    rest = terms.bond - buyer - seller
    if Verdict.DISPUTED in (VERDICT[handover], VERDICT[resume]):
        return BondSettlement(buyer, seller, 0, rest)
    return BondSettlement(buyer, seller, rest)
