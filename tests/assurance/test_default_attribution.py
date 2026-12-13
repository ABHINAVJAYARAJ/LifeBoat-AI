"""Decision 6: a provider is charged with default only when the evidence excludes every other cause.

Exhaustive over a small time grid: every combination of command, anchoring,
acknowledgement and provider-liveness times around one deadline is attributed by
`collateral.attribute` and checked against rules stated here independently.
"""

from __future__ import annotations

from itertools import product

import pytest
from lifeboat_schema.collateral import BondTerms, Cause, StepEvidence, attribute, settle_bond
from lifeboat_schema.settlement import TermsError

RESPOND_BY, WINDOW, MIN_RESPONSE = 100, 20, 10
CLOSES = RESPOND_BY + WINDOW
TIMES = [None, 60, 89, 90, 91, 99, 100, 101, 119, 120, 121, 150]
NOWS = [100, 120, 121, 200]


def grid():
    for signed, anchored, ack, submitted, seen, now in product(TIMES, TIMES, TIMES, TIMES, [None, 95, 110, 130], NOWS):
        if (ack is None) != (submitted is None):
            continue
        if anchored is not None and (signed is None or anchored < signed):
            continue  # a command cannot be on-chain before it is signed
        if ack is not None and submitted < ack:
            continue  # nor an acknowledgement before it is signed
        yield StepEvidence(RESPOND_BY, signed, anchored, ack, submitted, seen), now


def cause(evidence, now):
    return attribute(evidence, now=now, dispute_window_secs=WINDOW, min_response_secs=MIN_RESPONSE)


def deliverable(e: StepEvidence) -> bool:
    """The provider demonstrably had at least MIN_RESPONSE seconds to act on a command it could read on-chain."""
    latest = RESPOND_BY - MIN_RESPONSE
    return (
        e.command_signed_at is not None
        and e.command_signed_at <= latest
        and (e.command_anchored_at is not None and e.command_anchored_at <= latest)
    )


CASES = list(grid())


def test_grid_is_large_and_covers_every_cause():
    assert len(CASES) > 20_000
    # DELAYED_SUBMISSION is no longer returned: a signed time alone clears nobody (ASR-14).
    assert {cause(e, now) for e, now in CASES} == set(Cause) - {Cause.DELAYED_SUBMISSION}


def test_a_missing_acknowledgement_is_never_enough():
    for e, now in CASES:
        if e.ack_occurred_at is None and cause(e, now) is Cause.PROVIDER_DEFAULT:
            assert deliverable(e) and now > CLOSES, e
            assert e.provider_seen_at is not None and e.command_anchored_at <= e.provider_seen_at <= CLOSES, e


def test_nothing_is_decided_while_the_dispute_window_is_open():
    for e, now in CASES:
        if e.ack_occurred_at is None and deliverable(e) and now <= CLOSES:
            assert cause(e, now) is Cause.PENDING, e


def test_an_acknowledgement_signed_and_landed_in_time_always_clears_the_provider():
    for e, now in CASES:
        if e.ack_occurred_at is not None and e.ack_submitted_at <= RESPOND_BY:
            assert cause(e, now) is Cause.NONE, e


def test_a_provider_is_never_in_default_for_a_command_it_could_not_act_on():
    """Controller failure and partition must be ruled out before the provider's own timing is judged."""
    wrong = [(e, now) for e, now in CASES if not deliverable(e) and cause(e, now) is Cause.PROVIDER_DEFAULT]
    assert wrong == []


def test_command_issued_one_second_before_the_deadline():
    """The concrete case: the controller asks at t=99 for t=100, the provider answers at t=101."""
    late_command = StepEvidence(
        RESPOND_BY, command_signed_at=99, command_anchored_at=99, ack_occurred_at=101, ack_submitted_at=101
    )
    assert cause(late_command, 200) is Cause.CONTROLLER_FAILURE
    terms = BondTerms(bond=25_000_000, buyer_cap=20_000_000, seller_cap=5_000_000, late_rate=1_000_000)
    paid = settle_bond(
        terms, funded=True, handover=cause(late_command, 200), resume=Cause.NONE, seller_comp_paid=15_000_000
    )
    assert paid.buyer == 0


TERMS = BondTerms(bond=25_000_000, buyer_cap=20_000_000, seller_cap=5_000_000, late_rate=1_000_000)


def test_a_backdated_acknowledgement_does_not_clear_a_late_provider():
    """ASR-14. The provider acts at the last second of the dispute window and signs `occurred_at` = the deadline.

    Only the receipt time is independent evidence; the signed time is the provider's own claim.
    The bond is held or claimed, never handed back.
    """
    delivered = {"command_signed_at": 60, "command_anchored_at": 60}
    backdated = StepEvidence(RESPOND_BY, ack_occurred_at=RESPOND_BY, ack_submitted_at=CLOSES, **delivered)
    got = cause(backdated, 200)
    assert got not in (Cause.NONE, Cause.DELAYED_SUBMISSION, Cause.CONTROLLER_FAILURE)
    out = settle_bond(TERMS, funded=True, handover=got, resume=Cause.NONE, seller_comp_paid=15_000_000)
    assert (out.buyer, out.seller, out.returned, out.held) == (0, 0, 0, TERMS.bond)


def test_no_signed_time_gets_the_bond_back_for_an_answer_received_late():
    """ASR-14 over the grid: with a deliverable command, an answer received after the deadline never
    releases the bond, whatever time the provider wrote into it, and writing an earlier time never
    returns more than the honest late answer does."""
    late = [(e, now) for e, now in CASES if deliverable(e) and e.ack_submitted_at is not None
            and e.ack_submitted_at > RESPOND_BY and now > CLOSES]  # fmt: skip
    assert len(late) > 500

    def settled(e, now):
        return settle_bond(TERMS, funded=True, handover=cause(e, now), resume=Cause.NONE, seller_comp_paid=15_000_000)

    for e, now in late:
        got, out = cause(e, now), settled(e, now)
        assert got in (Cause.PROVIDER_DEFAULT, Cause.UNATTRIBUTED), e
        assert out.total == TERMS.bond, e
        if got is Cause.PROVIDER_DEFAULT:
            assert out.buyer > 0 and out.held == 0, e
        else:
            assert (out.buyer, out.returned, out.held) == (0, 0, TERMS.bond), e
        honest = StepEvidence(
            e.respond_by, e.command_signed_at, e.command_anchored_at,
            e.ack_submitted_at, e.ack_submitted_at, e.provider_seen_at,
        )  # fmt: skip
        assert out.returned <= settled(honest, now).returned, e


def test_the_bond_is_not_released_while_a_step_is_still_pending():
    """Once returned, the bond cannot pay the claim that the closing window may establish."""
    terms = BondTerms(bond=25_000_000, buyer_cap=20_000_000, seller_cap=5_000_000, late_rate=1_000_000)
    with pytest.raises(TermsError):
        settle_bond(terms, funded=True, handover=Cause.PENDING, resume=Cause.NONE, seller_comp_paid=15_000_000)


def test_bond_is_conserved_and_only_default_pays():
    terms = BondTerms(bond=25_000_000, buyer_cap=20_000_000, seller_cap=5_000_000, late_rate=1_000_000)
    for handover, resume in product(Cause, Cause):
        for late in (0, 1, 60, 61, 10_000):
            facts = dict(
                funded=True,
                handover=handover,
                resume=resume,
                seller_comp_paid=15_000_000,
                rate=12_000,
                replacement_rate=40_000,
                undelivered_units=1_000,
                late_secs=late,
            )
            if Cause.PENDING in (handover, resume):  # ASR-15: nothing settles while a window is open
                with pytest.raises(TermsError):
                    settle_bond(terms, **facts)
                continue
            s = settle_bond(terms, **facts)
            assert s.total == terms.bond and min(s.buyer, s.seller, s.returned, s.held) >= 0
            assert s.returned == 0 or s.held == 0
            assert s.buyer <= terms.buyer_cap and s.seller <= terms.seller_cap
            assert (s.buyer > 0) == (handover is Cause.PROVIDER_DEFAULT)
            assert (s.seller > 0) == (resume is Cause.PROVIDER_DEFAULT and late > 0)
            unfunded = settle_bond(terms, funded=False, handover=handover, resume=resume, seller_comp_paid=15_000_000)
            assert unfunded.total == 0
