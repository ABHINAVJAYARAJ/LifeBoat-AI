"""Reference model of receipt acceptance: the rules a metering verifier must enforce.

This is an assurance oracle, not product code. No receipt verifier exists in the
repository yet (Compute and Blockchain, G1). The model states the acceptance rules
of CONTRACTS.md, docs/worker-protocol.md and docs/settlement-terms.md in executable
form, including the lease-epoch rule those documents leave open (ASR-10), so that
the real verifier and the escrow program can be compared against it case by case.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from lifeboat_schema import wire

CLOCK_SKEW_SECS = 30
BOUND_TO_TERMS = ("version", "network_id", "program_id", "agreement_id", "provider_id", "buyer_id", "verifier_id")


class Rejected(Exception):
    pass


@dataclass
class ReceiptLedger:
    terms: dict[str, str]
    slot_id: str
    lease_epoch: int
    accepted: int = 0
    sequence: int = 0
    jobs: set[str] = field(default_factory=set)
    settled: bool = False

    def __post_init__(self) -> None:
        self.terms_hash = wire.digest("terms", self.terms)

    def advance_epoch(self, new_epoch: int) -> None:
        """Failover or revocation. Accepted units and the sequence carry over; the old epoch is fenced."""
        if new_epoch <= self.lease_epoch:
            raise Rejected("lease epoch must increase")
        self.lease_epoch = new_epoch

    def accept(self, receipt: dict[str, str], signature_hex: str, now: int) -> int:
        """Return the new cumulative accepted count, or raise Rejected. State changes only on success."""
        if self.settled:
            raise Rejected("agreement already settled")
        if not wire.verify("receipt", receipt, signature_hex):
            raise Rejected("signature invalid")
        for name in BOUND_TO_TERMS:
            if receipt[name] != self.terms[name]:
                raise Rejected(f"{name} does not match the terms")
        if receipt["terms_hash"] != self.terms_hash:
            raise Rejected("terms_hash does not match")
        if receipt["slot_id"] != self.slot_id:
            raise Rejected("wrong slot")
        if int(receipt["lease_epoch"]) != self.lease_epoch:
            raise Rejected("stale or future lease epoch")
        issued, expires = int(receipt["issued_at"]), int(receipt["expires_at"])
        if issued > now + CLOCK_SKEW_SECS or expires <= issued:
            raise Rejected("issued_at is in the future or after expires_at")
        if now >= expires or expires > int(self.terms["expires_at"]):
            raise Rejected("receipt expired or outlives the agreement")
        if receipt["job_id"] in self.jobs:
            raise Rejected("job already accepted")
        if int(receipt["sequence"]) != self.sequence + 1:
            raise Rejected("sequence is not the next one")
        if int(receipt["cumulative_accepted_units"]) != self.accepted + 1:
            raise Rejected("cumulative count must grow by exactly one unit per job")
        if self.accepted + 1 > int(self.terms["max_units"]):
            raise Rejected("over the unit cap")
        self.jobs.add(receipt["job_id"])
        self.sequence += 1
        self.accepted += 1
        return self.accepted

    def settle(self) -> int:
        if self.settled:
            raise Rejected("already settled")
        self.settled = True
        return self.accepted
