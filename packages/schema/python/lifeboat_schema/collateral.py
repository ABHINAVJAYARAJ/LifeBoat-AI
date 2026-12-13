"""Provider-default attribution and bond claim arithmetic (reference, Python only).

Illustrative, configurable development parameters approved by Abhinav on
2026-12-13: bond 25, buyer claim cap 20, seller claim cap 5, 1 per started
minute of late resumption, no premium. Nothing here is on-chain yet; the
escrow program implements it in G3. See docs/completion-guarantee.md.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import Enum

from . import wire
from .settlement import MAX_BASE_UNITS, MAX_RATE, MAX_UNITS, TermsError

LATE_PERIOD_SECS = 60
PROVIDER_ROLE = "2"  # the `role` byte of a provider acknowledgement
# Provider-owned steps (acknowledgement `kind`) and the deadline the terms give each.
STEP_DEADLINE = {"3": "handover_deadline", "4": "handover_deadline", "5": "resume_deadline"}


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


def command_reject_reason(
    command: Mapping[str, str],
    signature_hex: str,
    *,
    terms: Mapping[str, str],
    slot_id: str,
    lease_epoch: int,
    kind: str,
    published_at: int | None = None,
) -> str | None:
    """Why a command does not count for one step of this agreement, or None if it does.

    Only the controller key bound into the immutable terms (`controller_id`) can issue a
    command a provider is answerable for; any other signer is a forged command. The command
    must name this agreement, these terms and exactly the step (slot, lease epoch, kind) it
    is evidence for. Its `respond_by` may not be earlier than the deadline the terms give that
    step, so a provider is never in default relative to anything before the agreed deadline.
    `published_at` is the chain time of publication when there is one: a command dated after
    its own publication is refused.
    """
    if command.get("signer_id") != terms["controller_id"]:
        return "not signed by the controller key bound in the terms"
    if not wire.verify("command", command, signature_hex):
        return "signature invalid"
    if command["network_id"] != terms["network_id"] or command["agreement_id"] != terms["agreement_id"]:
        return "names a different network or agreement"
    if command["terms_hash"] != wire.digest("terms", terms):
        return "names different terms"
    if command["slot_id"] != slot_id or int(command["lease_epoch"]) != lease_epoch or command["kind"] != kind:
        return "names a different slot, lease epoch or step"
    if not int(command["issued_at"]) < int(command["respond_by"]) <= int(terms["expires_at"]):
        return "response deadline is not after the issue time and within the terms"
    if kind in STEP_DEADLINE and int(command["respond_by"]) < int(terms[STEP_DEADLINE[kind]]):
        return "asks for an answer before the step's deadline in the terms"
    if published_at is not None and int(command["issued_at"]) > published_at:
        return "dated after its own publication"
    return None


@dataclass(frozen=True)
class Answer:
    """A provider acknowledgement and when the chain or the controller received it."""

    fields: Mapping[str, str]
    signature_hex: str
    received_at: int


def answer_reject_reason(answer: Answer, *, command: Mapping[str, str], provider_key_id: str) -> str | None:
    """Why an acknowledgement does not answer `command`, or None if it does."""
    a = answer.fields
    if a.get("signer_id") != provider_key_id or a.get("role") != PROVIDER_ROLE:
        return "not signed by the provider's registered key"
    if not wire.verify("ack", a, answer.signature_hex):
        return "signature invalid"
    bound = ("network_id", "agreement_id", "terms_hash", "slot_id", "lease_epoch", "kind", "command_id")
    if any(a[name] != command[name] for name in bound):
        return "does not answer this command"
    if not int(command["issued_at"]) <= int(a["occurred_at"]) <= answer.received_at:
        return "dated before the command or after it was received"
    return None


def reachable_at(
    messages: Sequence[Answer],
    *,
    terms: Mapping[str, str],
    provider_key_id: str,
    since: int,
    until: int,
    command_id: str | None = None,
) -> int | None:
    """Earliest receipt of a provider-signed message that shows the provider was reachable in `since..until`.

    Only an acknowledgement signed by the provider's registered key in the provider role, naming
    this network, agreement and terms, and both signed and received within `since..until`
    (`since <= occurred_at <= received_at <= until`) counts. A message signed before `since`
    proves nothing about that period however late it is submitted: anyone holding it can replay
    it. A message naming `command_id` is an answer to that command, judged by the answer rule,
    never proof of reachability. A worker heartbeat or an unsigned observation does not count.
    """
    terms_hash = wire.digest("terms", terms)
    times = [
        m.received_at
        for m in messages
        if m.fields.get("signer_id") == provider_key_id
        and m.fields.get("role") == PROVIDER_ROLE
        and wire.verify("ack", m.fields, m.signature_hex)
        and m.fields["network_id"] == terms["network_id"]
        and m.fields["agreement_id"] == terms["agreement_id"]
        and m.fields["terms_hash"] == terms_hash
        and (command_id is None or m.fields["command_id"] != command_id)
        and since <= int(m.fields["occurred_at"]) <= m.received_at <= until
    ]
    return min(times, default=None)


def step_evidence(
    command: Mapping[str, str] | None,
    command_signature_hex: str | None,
    *,
    terms: Mapping[str, str],
    slot_id: str,
    lease_epoch: int,
    kind: str,
    published_at: int | None,
    answer: Answer | None = None,
    provider_key_id: str | None = None,
    provider_messages: Sequence[Answer] = (),
) -> StepEvidence:
    """Build attribution evidence for one bonded step (`STEP_DEADLINE`) from signed messages only.

    A command that fails `command_reject_reason` counts as never issued, so the step can only
    come out as CONTROLLER_FAILURE: a forged command never leads to a claim. `published_at` is
    the chain time at which the command became readable; None means its publication cannot be
    verified (a chain outage or a controller that never submitted it), which is never provider
    fault. An answer that fails `answer_reject_reason` counts as no answer. `provider_messages`
    are other acknowledgements the chain or controller received; only those `reachable_at`
    accepts count as proof the provider was reachable.
    """
    if kind not in STEP_DEADLINE:
        raise TermsError("not a provider-owned step")
    reason = "no command"
    if command is not None and command_signature_hex is not None:
        reason = command_reject_reason(
            command,
            command_signature_hex,
            terms=terms,
            slot_id=slot_id,
            lease_epoch=lease_epoch,
            kind=kind,
            published_at=published_at,
        )
    if reason:
        return StepEvidence(int(terms[STEP_DEADLINE[kind]]))
    occurred = received = seen = None
    if provider_key_id is not None:
        if (
            answer is not None
            and answer_reject_reason(answer, command=command, provider_key_id=provider_key_id) is None
        ):
            occurred, received = int(answer.fields["occurred_at"]), answer.received_at
        if published_at is not None:
            seen = reachable_at(
                provider_messages,
                terms=terms,
                provider_key_id=provider_key_id,
                since=published_at,
                until=int(command["respond_by"]) + int(terms["dispute_window_secs"]),
                command_id=command["command_id"],
            )
    return StepEvidence(
        int(command["respond_by"]),
        command_signed_at=int(command["issued_at"]),
        command_anchored_at=published_at,
        ack_occurred_at=occurred,
        ack_submitted_at=received,
        provider_seen_at=seen,
    )


def verdict(
    command: Mapping[str, str] | None,
    command_signature_hex: str | None,
    *,
    terms: Mapping[str, str],
    slot_id: str,
    lease_epoch: int,
    kind: str,
    published_at: int | None,
    now: int,
    answer: Answer | None = None,
    provider_key_id: str | None = None,
    provider_messages: Sequence[Answer] = (),
) -> Verdict:
    """What one bonded step does to the bond: release, slash, hold as disputed, or wait.

    This is the slashing decision. It takes the signed messages themselves, never times a caller
    worked out: the command, the answer and the proof that the provider was reachable are each
    verified here (`step_evidence`), and the dispute window and minimum response time are the
    ones in the signed terms. `attribute` is only the timing rule underneath it.
    """
    evidence = step_evidence(
        command,
        command_signature_hex,
        terms=terms,
        slot_id=slot_id,
        lease_epoch=lease_epoch,
        kind=kind,
        published_at=published_at,
        answer=answer,
        provider_key_id=provider_key_id,
        provider_messages=provider_messages,
    )
    return VERDICT[
        attribute(
            evidence,
            now=now,
            dispute_window_secs=int(terms["dispute_window_secs"]),
            min_response_secs=int(terms["min_response_secs"]),
        )
    ]


def claim_id(terms_hash: str, slot_id: str, lease_epoch: int, kind: str) -> str:
    """One claim per step of one agreement, however many commands were issued for it."""
    return hashlib.sha256(
        f"LIFEBOAT_CLAIM_V2:{terms_hash}:{slot_id}:{int(lease_epoch)}:{int(kind)}".encode()
    ).hexdigest()


def open_claim(claimed: frozenset[str], terms_hash: str, command: Mapping[str, str]) -> frozenset[str]:
    """Record a claim on the step `command` names; a second claim on that step is refused."""
    cid = claim_id(terms_hash, command["slot_id"], int(command["lease_epoch"]), command["kind"])
    if cid in claimed:
        raise TermsError("this step has already been claimed")
    return claimed | {cid}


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
