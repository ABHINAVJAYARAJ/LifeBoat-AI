"""Reference model of Option A: a provider bond is slashed only on proven silence.

This is an assurance oracle, not product code. It states, in executable form, the rule
Abhinav approved on 2026-12-13: a claim on the bond needs an authenticated command from
the controller key bound in the signed terms, verifiable publication of that command,
sufficient response time, and an expired dispute window with no acknowledgement on-chain.
Where fault cannot be established the step is DISPUTED and the bond stays locked.

Assurance readings that the contracts PR must confirm or correct:
- Chain time is the only clock. Times a signer writes about itself (`issued_at`,
  `occurred_at`) are bounds to check, never evidence in the signer's favour.
- An acknowledgement that lands after `respond_by` but inside the dispute window is not
  silence and is not proof of timely action: DISPUTED, whatever `occurred_at` says.
- Chain unavailability inside the response period or the dispute window is evidence the
  provider may have been unable to answer: DISPUTED. How an outage is attested is open.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum

from lifeboat_schema import wire

CLOCK_SKEW_SECS = 0
PROVIDER_ROLE = "2"
BOUND_TO_TERMS = ("network_id", "agreement_id")


class Verdict(str, Enum):
    CLEARED = "CLEARED"  # the provider is demonstrably not at fault; the bond may be returned
    PENDING = "PENDING"  # dispute window still open; nothing is established
    SLASHABLE = "SLASHABLE"  # proven silence; one capped claim may be paid
    DISPUTED = "DISPUTED"  # fault cannot be established; the bond stays locked


class Rejected(Exception):
    pass


def overlap(intervals: list[tuple[int, int]], start: int, end: int) -> int:
    """Seconds of [start, end) covered by the union of half-open `intervals`."""
    covered, cursor = 0, start
    for a, b in sorted(intervals):
        a, b = max(a, cursor), min(b, end)
        if b > a:
            covered += b - a
            cursor = b
    return covered


@dataclass
class BondStep:
    """One provider-owned step of one agreement and the bond behind it."""

    terms: dict[str, str]
    controller_id: str  # the key the signed terms bind; hex public key
    provider_key_id: str  # the provider's registered key; hex public key
    slot_id: str
    lease_epoch: int
    kind: str
    claim_cap: int
    command: dict[str, str] | None = None
    command_anchored_at: int | None = None
    ack: dict[str, str] | None = None
    ack_submitted_at: int | None = None
    outages: list[tuple[int, int]] = field(default_factory=list)
    paid: int = 0
    returned: int = 0
    claimed: bool = False
    released: bool = False

    def __post_init__(self) -> None:
        self.terms_hash = wire.digest("terms", self.terms)
        self.bond = int(self.terms["bond_base_units"])
        self.window = int(self.terms["dispute_window_secs"])
        self.min_response = int(self.terms["min_response_secs"])

    @property
    def locked(self) -> int:
        return self.bond - self.paid - self.returned

    def _bound(self, message: dict[str, str]) -> None:
        for name in BOUND_TO_TERMS:
            if message[name] != self.terms[name]:
                raise Rejected(f"{name} does not match the terms")
        if message["terms_hash"] != self.terms_hash:
            raise Rejected("terms_hash does not match")
        if message["slot_id"] != self.slot_id or int(message["lease_epoch"]) != self.lease_epoch:
            raise Rejected("wrong slot or lease epoch")
        if message["kind"] != self.kind:
            raise Rejected("wrong step")

    def publish_command(self, command: dict[str, str], signature_hex: str, chain_time: int) -> None:
        """Anchor a controller command at `chain_time`. State changes only on success."""
        if not wire.verify("command", command, signature_hex):
            raise Rejected("signature invalid")
        if command["signer_id"] != self.controller_id:
            raise Rejected("not signed by the controller key bound in the terms")
        self._bound(command)
        if self.command is not None:
            raise Rejected("a command is already published for this step")
        issued, respond_by = int(command["issued_at"]), int(command["respond_by"])
        if issued > chain_time + CLOCK_SKEW_SECS or respond_by <= issued:
            raise Rejected("issued_at is in the future or not before respond_by")
        self.command, self.command_anchored_at = dict(command), chain_time

    def submit_ack(self, ack: dict[str, str], signature_hex: str, chain_time: int) -> None:
        """Land a provider acknowledgement at `chain_time`. State changes only on success."""
        if not wire.verify("ack", ack, signature_hex):
            raise Rejected("signature invalid")
        if ack["signer_id"] != self.provider_key_id or ack["role"] != PROVIDER_ROLE:
            raise Rejected("not signed by the provider's registered key")
        self._bound(ack)
        if self.command is None or ack["command_id"] != self.command["command_id"]:
            raise Rejected("acknowledges no published command")
        if self.ack is not None:
            raise Rejected("this command is already acknowledged")
        if self.claimed or self.released:
            raise Rejected("the bond is already settled")
        occurred = int(ack["occurred_at"])
        if occurred > chain_time + CLOCK_SKEW_SECS or occurred < int(self.command["issued_at"]):
            raise Rejected("occurred_at is after submission or before the command existed")
        self.ack, self.ack_submitted_at = dict(ack), chain_time

    def record_outage(self, start: int, end: int) -> None:
        if end <= start:
            raise Rejected("empty outage")
        self.outages.append((start, end))

    def verdict(self, now: int) -> Verdict:
        if self.command is None:
            return Verdict.CLEARED  # nothing was asked on-chain: controller failure, not the provider's
        respond_by, anchored = int(self.command["respond_by"]), self.command_anchored_at
        closes = respond_by + self.window
        if respond_by - anchored < self.min_response:
            return Verdict.CLEARED  # published too late to act on
        if self.ack is not None and self.ack_submitted_at <= respond_by:
            return Verdict.CLEARED
        if self.ack is not None and self.ack_submitted_at <= closes:
            return Verdict.DISPUTED  # answered late: neither silence nor proof of timely action
        if now <= closes:
            return Verdict.PENDING
        usable = respond_by - anchored - overlap(self.outages, anchored, respond_by)
        if usable < self.min_response or overlap(self.outages, respond_by, closes + 1) > 0:
            return Verdict.DISPUTED
        return Verdict.SLASHABLE

    def claim(self, amount: int, now: int) -> int:
        """Pay one claim from the bond, capped. Returns the amount paid."""
        if self.claimed or self.released:
            raise Rejected("the bond is already claimed or returned")
        if self.verdict(now) is not Verdict.SLASHABLE:
            raise Rejected("no proven default")
        if amount <= 0:
            raise Rejected("claim must be positive")
        self.claimed = True
        self.paid = min(amount, self.claim_cap, self.bond)
        return self.paid

    def release(self, now: int) -> int:
        """Return what is left of the bond to the provider. Never while PENDING or DISPUTED."""
        if self.released:
            raise Rejected("the bond is already returned")
        verdict = self.verdict(now)
        if verdict not in (Verdict.CLEARED, Verdict.SLASHABLE):
            raise Rejected("attribution is not established")
        if verdict is Verdict.SLASHABLE and not self.claimed:
            raise Rejected("a claim on this bond is still open")
        self.released = True
        self.returned = self.bond - self.paid
        return self.returned
