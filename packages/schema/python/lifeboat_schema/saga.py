"""Canonical saga: states, the event that enters each state, and allowed transitions.

State names follow ARCHITECTURE.md. `reduce` is the single place that decides
whether an event may be appended to a run.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum


class State(str, Enum):
    OBSERVE = "OBSERVE"
    QUOTED = "QUOTED"
    CONSENTED = "CONSENTED"
    FUTURE_LOCKED = "FUTURE_LOCKED"
    FUNDED = "FUNDED"
    CHECKPOINT_VERIFIED = "CHECKPOINT_VERIFIED"
    LEASE_REVOKED = "LEASE_REVOKED"
    ISOLATION_CONFIRMED = "ISOLATION_CONFIRMED"
    SWAP_COMMITTED = "SWAP_COMMITTED"
    BUYER_RUNNING = "BUYER_RUNNING"
    DELIVERY_ACCEPTED = "DELIVERY_ACCEPTED"
    SELLER_RESUMED = "SELLER_RESUMED"
    SETTLED = "SETTLED"
    CLOSED = "CLOSED"
    REJECTED = "REJECTED"
    ABORTING = "ABORTING"
    RECOVERING = "RECOVERING"
    DISPUTED = "DISPUTED"


S = State

HAPPY_PATH: tuple[tuple[State, str], ...] = (
    (S.OBSERVE, "run.created"),
    (S.QUOTED, "offer.quoted"),
    (S.CONSENTED, "consent.accepted"),
    (S.FUTURE_LOCKED, "slot.future_locked"),
    (S.FUNDED, "escrow.funded"),
    (S.CHECKPOINT_VERIFIED, "checkpoint.verified"),
    (S.LEASE_REVOKED, "lease.revoked"),
    (S.ISOLATION_CONFIRMED, "isolation.confirmed"),
    (S.SWAP_COMMITTED, "swap.committed"),
    (S.BUYER_RUNNING, "workload.started"),
    (S.DELIVERY_ACCEPTED, "delivery.accepted"),
    (S.SELLER_RESUMED, "workload.resumed"),
    (S.SETTLED, "settlement.confirmed"),
    (S.CLOSED, "run.closed"),
)

ENTERED_ON: dict[State, str] = {
    **dict(HAPPY_PATH),
    S.REJECTED: "run.rejected",
    S.ABORTING: "run.aborting",
    S.RECOVERING: "run.recovering",
    S.DISPUTED: "run.disputed",
}

# Events that never change saga state.
NON_STATE_EVENTS = frozenset(
    {
        "consent.rejected",
        "workload.interrupted",
        "receipt.accepted",
        "receipt.rejected",
        "settlement.pending",
        "telemetry.sample",
    }
)
EVENT_TYPES = frozenset(ENTERED_ON.values()) | NON_STATE_EVENTS

TERMINAL = frozenset({S.CLOSED, S.REJECTED})
PRE_FUNDING = (S.OBSERVE, S.QUOTED, S.CONSENTED, S.FUTURE_LOCKED)
# Funded states before the lease is revoked. The seller can already be
# interrupted in CHECKPOINT_VERIFIED (signed stop acknowledgement).
ABORTABLE = (S.FUNDED, S.CHECKPOINT_VERIFIED)
POST_INTERRUPTION = (
    S.LEASE_REVOKED,
    S.ISOLATION_CONFIRMED,
    S.SWAP_COMMITTED,
    S.BUYER_RUNNING,
    S.DELIVERY_ACCEPTED,
)


def _transitions() -> dict[tuple[State, str], State]:
    table: dict[tuple[State, str], State] = {}
    for (src, _), (dst, event) in zip(HAPPY_PATH, HAPPY_PATH[1:], strict=False):
        table[(src, event)] = dst
    # No funds have moved: reject and release holds.
    for src in PRE_FUNDING:
        table[(src, "run.rejected")] = S.REJECTED
    # Funded: abort is a full refund only while the seller is not interrupted.
    for src in ABORTABLE:
        table[(src, "run.aborting")] = S.ABORTING
    table[(S.CHECKPOINT_VERIFIED, "run.recovering")] = S.RECOVERING
    for src in POST_INTERRUPTION:
        table[(src, "run.recovering")] = S.RECOVERING
    # Recovery: restore the seller, resume the buyer on fenced capacity, or
    # settle what is verified when the resume deadline passes.
    table[(S.RECOVERING, "workload.started")] = S.BUYER_RUNNING
    table[(S.RECOVERING, "workload.resumed")] = S.SELLER_RESUMED
    table[(S.RECOVERING, "settlement.confirmed")] = S.SETTLED
    # Abort ends with the confirmed refund.
    table[(S.ABORTING, "settlement.confirmed")] = S.SETTLED
    # Disputes can open once funds are locked and before the run closes.
    for src in (*ABORTABLE, *POST_INTERRUPTION, S.SELLER_RESUMED, S.RECOVERING, S.ABORTING):
        table[(src, "run.disputed")] = S.DISPUTED
    table[(S.DISPUTED, "run.recovering")] = S.RECOVERING
    table[(S.DISPUTED, "settlement.confirmed")] = S.SETTLED
    return table


TRANSITIONS = _transitions()


class TransitionError(ValueError):
    pass


@dataclass(frozen=True)
class RunState:
    state: State | None = None
    seq: int = 0
    interrupted: bool = False
    resumed: bool = False
    checkpointed: bool = False
    isolated: bool = False


def reduce(run: RunState, event_type: str) -> RunState:
    """Apply one event. Raises TransitionError if it is not allowed here."""
    if event_type not in EVENT_TYPES:
        raise TransitionError(f"unknown event type {event_type}")
    nxt = replace(run, seq=run.seq + 1)
    if run.state is None:
        if event_type != "run.created":
            raise TransitionError("first event must be run.created")
        return replace(nxt, state=S.OBSERVE)
    if event_type == "run.created":
        raise TransitionError("run already created")
    if run.state in TERMINAL:
        raise TransitionError(f"run is {run.state.value}")
    if event_type in NON_STATE_EVENTS:
        if event_type == "workload.interrupted":
            # Stop proof may also arrive while an abort is disputed.
            if not (run.state == S.CHECKPOINT_VERIFIED or (run.state == S.DISPUTED and run.checkpointed)):
                raise TransitionError("workload.interrupted requires a verified checkpoint")
            return replace(nxt, interrupted=True)
        return nxt
    target = TRANSITIONS.get((run.state, event_type))
    if target is None:
        raise TransitionError(f"{event_type} not allowed in {run.state.value}")
    if event_type == "run.aborting" and run.interrupted:
        raise TransitionError("seller already interrupted: use run.recovering, not run.aborting")
    if event_type == "run.recovering" and not run.interrupted:
        raise TransitionError("seller not interrupted: use run.aborting, not run.recovering")
    if run.state == S.RECOVERING and event_type == "workload.started":
        # The buyer may only (re)start on capacity that was isolated, and never once the seller is back on it.
        if not run.isolated:
            raise TransitionError("buyer cannot start: isolation was never confirmed")
        if run.resumed:
            raise TransitionError("buyer cannot start: the seller has resumed on the slot")
    if target == S.CHECKPOINT_VERIFIED:
        nxt = replace(nxt, checkpointed=True)
    if target == S.LEASE_REVOKED:
        nxt = replace(nxt, interrupted=True)
    if target == S.ISOLATION_CONFIRMED:
        nxt = replace(nxt, isolated=True)
    if target == S.SELLER_RESUMED:
        nxt = replace(nxt, resumed=True)
    return replace(nxt, state=target)


def transitions_markdown() -> str:
    lines = [
        "| From | Event | To | Guard |",
        "|---|---|---|---|",
        "| (none) | run.created | OBSERVE | first event of a run |",
    ]
    order = list(State)
    for (src, event), dst in sorted(TRANSITIONS.items(), key=lambda kv: (order.index(kv[0][0]), order.index(kv[1]))):
        guard = ""
        if event == "run.aborting":
            guard = "seller not interrupted"
        elif event == "run.recovering" and src in (*ABORTABLE, S.DISPUTED):
            guard = "seller interrupted (workload.interrupted persisted)"
        elif event == "workload.started" and src == S.RECOVERING:
            guard = "isolation confirmed earlier and seller not resumed"
        lines.append(f"| {src.value} | {event} | {dst.value} | {guard} |")
    return "\n".join(lines) + "\n"
