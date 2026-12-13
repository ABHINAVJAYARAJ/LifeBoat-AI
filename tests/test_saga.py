import pytest
from hypothesis import given
from hypothesis import strategies as st
from lifeboat_schema.saga import (
    ENTERED_ON,
    EVENT_TYPES,
    HAPPY_PATH,
    TERMINAL,
    TRANSITIONS,
    RunState,
    State,
    TransitionError,
    reduce,
)


def run(events):
    state = RunState()
    for event in events:
        state = reduce(state, event)
    return state


HAPPY = [event for _, event in HAPPY_PATH]


def test_happy_path_visits_every_canonical_state_in_order():
    state = RunState()
    for expected, event in HAPPY_PATH:
        state = reduce(state, event)
        assert state.state == expected
    assert state.seq == 14 and state.interrupted and state.resumed


def test_every_state_has_exactly_one_entry_event():
    assert set(ENTERED_ON) == set(State)
    assert len(set(ENTERED_ON.values())) == len(State)


def test_abort_before_interruption_is_abort_not_recovery():
    state = run(HAPPY[:6])  # CHECKPOINT_VERIFIED
    with pytest.raises(TransitionError):
        reduce(state, "run.recovering")
    assert run(HAPPY[:6] + ["run.aborting", "settlement.confirmed", "run.closed"]).state == State.CLOSED


def test_interrupted_seller_cannot_be_aborted_even_if_handover_never_happens():
    state = run(HAPPY[:6] + ["workload.interrupted"])
    assert state.state == State.CHECKPOINT_VERIFIED and state.interrupted
    with pytest.raises(TransitionError):
        reduce(state, "run.aborting")
    end = run(
        HAPPY[:6] + ["workload.interrupted", "run.recovering", "workload.resumed", "settlement.confirmed", "run.closed"]
    )
    assert end.state == State.CLOSED and end.interrupted and end.resumed


def test_interruption_only_after_verified_checkpoint():
    with pytest.raises(TransitionError):
        reduce(run(HAPPY[:5]), "workload.interrupted")
    with pytest.raises(TransitionError):
        reduce(run(HAPPY[:5]), "lease.revoked")


def test_no_abort_after_lease_revoked():
    for cut in range(7, 12):
        with pytest.raises(TransitionError):
            reduce(run(HAPPY[:cut]), "run.aborting")
        assert reduce(run(HAPPY[:cut]), "run.recovering").state == State.RECOVERING


def test_recovery_paths():
    base = HAPPY[:10] + ["run.recovering"]
    assert run(base + ["workload.started"]).state == State.BUYER_RUNNING
    assert run(base + ["workload.resumed"]).resumed
    unresumed = run(base + ["settlement.confirmed"])
    assert unresumed.state == State.SETTLED and not unresumed.resumed


def test_pre_funding_rejection_and_terminal_states():
    for cut in range(1, 5):
        state = run(HAPPY[:cut] + ["run.rejected"])
        assert state.state == State.REJECTED
        for event in EVENT_TYPES:
            with pytest.raises(TransitionError):
                reduce(state, event)
    with pytest.raises(TransitionError):
        reduce(run(HAPPY[:5]), "run.rejected")


def test_settlement_requires_a_settleable_state():
    for cut in range(1, 12):
        with pytest.raises(TransitionError):
            reduce(run(HAPPY[:cut]), "settlement.confirmed")
    with pytest.raises(TransitionError):
        reduce(run(HAPPY[:13]), "settlement.confirmed")


def test_unknown_and_out_of_order_events():
    with pytest.raises(TransitionError):
        reduce(RunState(), "offer.quoted")
    with pytest.raises(TransitionError):
        reduce(run(HAPPY[:1]), "run.created")
    with pytest.raises(TransitionError):
        reduce(run(HAPPY[:1]), "made.up")
    with pytest.raises(TransitionError):
        reduce(run(HAPPY[:2]), "escrow.funded")


@given(st.lists(st.sampled_from(sorted(EVENT_TYPES)), max_size=40))
def test_random_event_streams_keep_invariants(events):
    state = RunState()
    for event in events:
        try:
            nxt = reduce(state, event)
        except TransitionError:
            continue
        assert nxt.seq == state.seq + 1
        assert not (state.interrupted and not nxt.interrupted)
        assert not (state.resumed and not nxt.resumed)
        assert not nxt.resumed or nxt.interrupted
        if nxt.state == State.ABORTING:
            assert not nxt.interrupted
        if nxt.state == State.RECOVERING:
            assert nxt.interrupted
        assert not nxt.interrupted or nxt.checkpointed
        if state.state in TERMINAL:
            raise AssertionError("event accepted after terminal state")
        state = nxt


def test_all_states_reachable():
    reached, frontier = {State.OBSERVE}, [State.OBSERVE]
    while frontier:
        src = frontier.pop()
        for (s, _), dst in TRANSITIONS.items():
            if s == src and dst not in reached:
                reached.add(dst)
                frontier.append(dst)
    assert reached == set(State)


def test_dispute_cannot_turn_uninterrupted_run_into_recovery():
    for cut in (5, 6):
        disputed = run(HAPPY[:cut] + ["run.disputed"])
        with pytest.raises(TransitionError):
            reduce(disputed, "run.recovering")
        assert reduce(disputed, "settlement.confirmed").state == State.SETTLED


def test_stop_proof_accepted_during_disputed_abort_only_after_checkpoint():
    disputed = run(HAPPY[:6] + ["run.aborting", "run.disputed"])
    proven = reduce(disputed, "workload.interrupted")
    assert proven.interrupted and proven.state == State.DISPUTED
    assert reduce(proven, "run.recovering").state == State.RECOVERING
    with pytest.raises(TransitionError):
        reduce(run(HAPPY[:5] + ["run.disputed"]), "workload.interrupted")
