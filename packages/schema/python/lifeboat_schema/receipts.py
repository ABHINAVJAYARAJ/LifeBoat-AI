"""Reference receipt-acceptance rule (docs/receipt-acceptance.md).

A receipt raises the payable amount only if every check here passes. The
lease epoch must equal the epoch that is active for the buyer on the slot
right now: an older epoch is a fenced worker, a newer one is not yet granted.
The stream is contiguous: each receipt is the previous sequence and count plus one.
After failover the active epoch rises and the cumulative count carries over.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass

from . import wire

BOUND_FIELDS = ("network_id", "program_id", "agreement_id", "provider_id", "buyer_id")


@dataclass(frozen=True)
class MeterState:
    """What the verifier's durable ledger holds for one agreement."""

    active_epoch: int
    accepted_units: int = 0
    sequence: int = 0


def reject_reason(
    receipt: Mapping[str, str],
    signature_hex: str,
    *,
    terms: Mapping[str, str],
    meter: MeterState,
    used_job_ids: Collection[str],
    now: int,
    clock_skew_secs: int = 30,
) -> str | None:
    """None if the receipt is accepted, otherwise why not. Fields are canonical wire fields."""
    r = receipt
    if r.get("verifier_id") != terms["verifier_id"] or not wire.verify("receipt", r, signature_hex):
        return "not signed by the verifier named in the terms"
    wrong = [k for k in BOUND_FIELDS if r[k] != terms[k]]
    if r["terms_hash"] != wire.digest("terms", terms):
        wrong.append("terms_hash")
    if r["slot_id"] != terms["current_slot_id"]:
        wrong.append("slot_id")
    if wrong:
        return f"does not match the agreement: {', '.join(wrong)}"
    if meter.active_epoch <= int(terms["current_slot_epoch"]):
        return "no buyer lease is active on the slot"
    if int(r["lease_epoch"]) != meter.active_epoch:
        return "lease epoch is not the active one"
    if int(r["sequence"]) <= meter.sequence:
        return "sequence is not newer than the last accepted receipt"
    # One receipt accepts one job, so the stream is contiguous: no gaps and no batches.
    if int(r["sequence"]) != meter.sequence + 1 or int(r["cumulative_accepted_units"]) != meter.accepted_units + 1:
        return "sequence and cumulative units must each be the previous value plus one"
    if int(r["cumulative_accepted_units"]) > int(terms["max_units"]):
        return "cumulative units exceed the cap"
    if int(r["issued_at"]) > now + clock_skew_secs or not int(r["issued_at"]) < int(r["expires_at"]) > now:
        return "expired or dated in the future"
    if int(r["expires_at"]) > int(terms["expires_at"]):
        return "outlives the agreement"
    if r["job_id"] in used_job_ids:
        return "job was already accepted"
    return None


def accept(meter: MeterState, receipt: Mapping[str, str]) -> MeterState:
    return MeterState(meter.active_epoch, int(receipt["cumulative_accepted_units"]), int(receipt["sequence"]))


def fail_over(meter: MeterState, new_epoch: int) -> MeterState:
    """Grant a replacement lease. Accepted units and sequence carry over; they never reset."""
    if new_epoch <= meter.active_epoch:
        raise ValueError("a failover lease needs a higher epoch")
    return MeterState(new_epoch, meter.accepted_units, meter.sequence)
