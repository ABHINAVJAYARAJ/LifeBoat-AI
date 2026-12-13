"""Exhaustive exploration of the saga reducer.

The reducer's state is finite once `seq` is ignored: (state, interrupted, resumed,
checkpointed) plus the two history facts tracked here. Every reachable
configuration is visited, so each property below holds for every event sequence
of any length, not for a random sample.
"""

from __future__ import annotations

from collections import deque
from dataclasses import replace

from lifeboat_schema.saga import EVENT_TYPES, TERMINAL, RunState, State, TransitionError, reduce

from .conftest import finding

S = State
Node = tuple[RunState, bool, bool]  # reducer state, isolation confirmed since last revocation, settled


def step(node: Node, event: str) -> Node | None:
    run, isolated, settled = node
    try:
        after = replace(reduce(run, event), seq=0)
    except TransitionError:
        return None
    if event == "isolation.confirmed":
        isolated = True
    return after, isolated, settled or event == "settlement.confirmed"


def explore() -> dict[Node, tuple[Node, str] | None]:
    start: Node = (RunState(), False, False)
    parents: dict[Node, tuple[Node, str] | None] = {start: None}
    queue = deque([start])
    while queue:
        node = queue.popleft()
        for event in sorted(EVENT_TYPES):
            nxt = step(node, event)
            if nxt is not None and nxt not in parents:
                parents[nxt] = (node, event)
                queue.append(nxt)
    return parents


REACHABLE = explore()


def trace(node: Node) -> list[str]:
    events = []
    while REACHABLE[node] is not None:
        node, event = REACHABLE[node]
        events.append(event)
    return events[::-1]


def violations(predicate) -> list[list[str]]:
    return [trace(n) for n in REACHABLE if predicate(n)]


def test_state_space_is_fully_explored():
    states = {n[0].state for n in REACHABLE}
    assert states == set(State) | {None}
    # 40 configurations since the reducer refuses a buyer start without isolation or after resumption.
    assert 30 < len(REACHABLE) < 400


def test_flags_are_monotonic():
    for node in REACHABLE:
        for event in EVENT_TYPES:
            nxt = step(node, event)
            if nxt:
                for flag in ("interrupted", "resumed", "checkpointed"):
                    assert getattr(nxt[0], flag) >= getattr(node[0], flag), (trace(node), event, flag)


def test_interruption_requires_a_verified_checkpoint():
    assert violations(lambda n: n[0].interrupted and not n[0].checkpointed) == []


def test_resumption_requires_interruption():
    assert violations(lambda n: n[0].resumed and not n[0].interrupted) == []


def test_abort_is_unreachable_after_interruption():
    """Seller compensation is owed once interrupted, so the full-refund path must be closed."""
    assert violations(lambda n: n[0].state == S.ABORTING and n[0].interrupted) == []


def test_no_funds_move_before_funding():
    assert violations(lambda n: n[0].state == S.REJECTED and (n[0].checkpointed or n[2])) == []


def test_settlement_is_confirmed_at_most_once_and_precedes_close():
    for node in REACHABLE:
        if node[2]:
            assert step(node, "settlement.confirmed") is None, trace(node)
    assert violations(lambda n: n[0].state == S.CLOSED and not n[2]) == []


def test_terminal_states_accept_nothing():
    for node in REACHABLE:
        if node[0].state in TERMINAL:
            assert all(step(node, e) is None for e in EVENT_TYPES)


def test_every_run_can_still_terminate():
    """No reachable configuration is a dead end: funds are never stranded by the reducer."""
    can_finish = {n for n in REACHABLE if n[0].state in TERMINAL}
    changed = True
    while changed:
        changed = False
        for node in REACHABLE:
            if node not in can_finish and any(step(node, e) in can_finish for e in EVENT_TYPES):
                can_finish.add(node)
                changed = True
    assert [trace(n) for n in REACHABLE if n not in can_finish] == []


@finding("ASR-05", "RECOVERING lets the buyer start without isolation.confirmed")
def test_buyer_never_runs_without_isolation_confirmed():
    """Decision 8 (tenant isolation): the buyer's workload must not start on capacity whose isolation is unconfirmed."""
    assert violations(lambda n: n[0].state == S.BUYER_RUNNING and not n[1]) == []


@finding("ASR-06", "the buyer can be started again after the seller has resumed on the slot")
def test_buyer_never_runs_after_seller_resumed():
    assert violations(lambda n: n[0].state == S.BUYER_RUNNING and n[0].resumed) == []
