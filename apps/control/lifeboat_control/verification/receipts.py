"""Independent receipt validation (the consumer side: settlement, escrow adapter, auditors).

Validates a stream of verifier receipts for one agreement against the immutable
terms and the current lease, and tracks the payable cumulative count. It holds
its own replay state and does not trust the verifier's ledger.
"""

from __future__ import annotations

import base64
import time
from datetime import datetime, timezone

from lifeboat_schema import wire

CLOCK_SKEW_SECS = 30


def _epoch(value) -> int:
    if type(value) is not int or not 0 <= value < 2**64:
        raise ValueError("lease epoch must be an integer in the u64 range")
    return value


class ReceiptRejected(ValueError):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class ReceiptValidator:
    """One agreement's receipt stream on the slot named in the terms. Terminal once settled."""

    def __init__(self, terms: dict, *, lease_epoch: int, slot_id: str | None = None, clock=time.time):
        self.terms, self.clock = terms, clock
        self.terms_hash = wire.digest("terms", terms)
        self.slot_id = terms["current_slot_id"]
        if slot_id is not None and slot_id != self.slot_id:
            raise ValueError("slot is bound to the terms' current_slot_id")
        self.lease_epoch = _epoch(lease_epoch)
        self.cumulative, self.sequence = 0, 0
        self.job_ids: set[str] = set()
        self.settled = False

    def advance_lease(self, slot_id: str, lease_epoch: int) -> None:
        """Failover: later receipts must carry the new, higher epoch. Accepted counts carry over."""
        if self.settled:
            raise ValueError("agreement already settled")
        if slot_id != self.slot_id:
            raise ValueError("slot is bound to the terms' current_slot_id")
        if _epoch(lease_epoch) <= self.lease_epoch:
            raise ValueError("lease epoch must increase")
        self.lease_epoch = lease_epoch

    def settle(self) -> int:
        """Close the stream: return the payable cumulative count; every later receipt is rejected."""
        if self.settled:
            raise ValueError("agreement already settled")
        self.settled = True
        return self.cumulative

    def validate(self, receipt: dict) -> int:
        """Accept the next receipt or raise ReceiptRejected. Returns the new payable cumulative count."""
        if self.settled:
            raise ReceiptRejected("settled")
        if not isinstance(receipt, dict):
            raise ReceiptRejected("malformed")
        f, sig = receipt.get("fields"), receipt.get("signature")
        if not isinstance(f, dict) or not isinstance(sig, str):
            raise ReceiptRejected("malformed")
        t = self.terms
        static = {
            "version": "1",
            "network_id": t["network_id"],
            "program_id": t["program_id"],
            "agreement_id": t["agreement_id"],
            "terms_hash": self.terms_hash,
            "provider_id": t["provider_id"],
            "buyer_id": t["buyer_id"],
            "verifier_id": t["verifier_id"],
        }
        for name, value in static.items():
            if f.get(name) != value:
                raise ReceiptRejected(f"wrong_{name}")
        try:
            ok = wire.verify("receipt", f, sig)
        except (ValueError, KeyError, TypeError):
            ok = False
        if not ok:
            raise ReceiptRejected("bad_signature")
        if f["slot_id"] != self.slot_id:
            raise ReceiptRejected("wrong_slot")
        if int(f["lease_epoch"]) != self.lease_epoch:
            raise ReceiptRejected("stale_epoch")
        now = int(self.clock())
        issued, expires = int(f["issued_at"]), int(f["expires_at"])
        if issued > now + CLOCK_SKEW_SECS or expires <= issued:
            raise ReceiptRejected("issued_in_future")
        if now >= expires or expires > int(t["expires_at"]):
            raise ReceiptRejected("expired")
        if f["job_id"] in self.job_ids:
            raise ReceiptRejected("duplicate_job")
        cum, seq = int(f["cumulative_accepted_units"]), int(f["sequence"])
        if seq <= self.sequence:
            raise ReceiptRejected("replayed_sequence")
        if seq != self.sequence + 1 or cum != self.cumulative + 1:
            raise ReceiptRejected("non_contiguous")
        if cum > int(t["max_units"]):
            raise ReceiptRejected("over_cap")
        self.job_ids.add(f["job_id"])
        self.cumulative, self.sequence = cum, seq
        return cum


def to_api(receipt: dict) -> dict:
    """Transport form (models.Receipt)."""
    f = receipt["fields"]

    def b58(h: str) -> str:
        return wire.base58_encode(bytes.fromhex(h))

    def iso(s: str) -> str:
        return datetime.fromtimestamp(int(s), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    return {
        "network_id": int(f["network_id"]),
        "program_id": b58(f["program_id"]),
        "agreement_id": f["agreement_id"],
        "terms_hash": f["terms_hash"],
        "provider_id": f["provider_id"],
        "buyer_id": f["buyer_id"],
        "slot_id": f["slot_id"],
        "lease_epoch": int(f["lease_epoch"]),
        "job_id": f["job_id"],
        "input_sha256": f["input_sha256"],
        "output_sha256": f["output_sha256"],
        "cumulative_accepted_units": int(f["cumulative_accepted_units"]),
        "sequence": int(f["sequence"]),
        "issued_at": iso(f["issued_at"]),
        "expires_at": iso(f["expires_at"]),
        "verifier_id": b58(f["verifier_id"]),
        "signature": base64.b64encode(bytes.fromhex(receipt["signature"])).decode(),
    }
