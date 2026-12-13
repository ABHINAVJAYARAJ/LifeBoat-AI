"""The repository's slashing rule run against Assurance's Option A attack lists.

`tests/assurance/test_slashing_adversarial.py` checks an oracle. These tests run the same forged
commands, forged acknowledgements and timings through `lifeboat_schema.collateral`, the reference
the control plane and the escrow program follow.
"""

from __future__ import annotations

import pytest
from lifeboat_schema import vectors, wire
from lifeboat_schema.collateral import (
    Answer,
    BondTerms,
    Cause,
    Verdict,
    answer_reject_reason,
    attribute,
    command_reject_reason,
    open_claim,
    settle_bond,
    step_evidence,
    verdict,
)
from lifeboat_schema.settlement import TermsError

from .assurance.test_slashing_adversarial import (
    ACK,
    BOND,
    CAP,
    CLOSES,
    COMMAND,
    FORGED_ACKS,
    FORGED_COMMANDS,
    ISSUED,
    KIND,
    LATER,
    MIN_RESPONSE,
    PROVIDER,
    RESPOND_BY,
    TERMS,
    TERMS_HASH,
    WINDOW,
    ack,
    command,
)

STEP = dict(slot_id=COMMAND["slot_id"], lease_epoch=int(COMMAND["lease_epoch"]), kind=KIND)
PROVIDER_KEY = wire.public_key_hex(PROVIDER)
RULE = dict(dispute_window_secs=WINDOW, min_response_secs=MIN_RESPONSE)
BOND_TERMS = BondTerms(BOND, CAP, int(TERMS["seller_claim_cap_base_units"]), int(TERMS["late_rate_base_units"]))


def evidence(cmd=None, *, published_at=ISSUED, answer=None, seen=None, terms=TERMS):
    fields, signature = cmd or command()
    return step_evidence(
        fields,
        signature,
        terms=terms,
        **STEP,
        respond_by=RESPOND_BY,
        published_at=published_at,
        answer=answer,
        provider_key_id=PROVIDER_KEY,
        provider_seen_at=seen,
    )


def answered(received_at, **changes):
    return Answer(*ack(**changes), received_at)


def bond(handover: Cause):
    return settle_bond(BOND_TERMS, funded=True, handover=handover, resume=Cause.NONE, seller_comp_paid=CAP)


def test_the_controller_key_is_bound_by_the_terms_hash():
    assert TERMS["controller_id"] == command()[0]["signer_id"]
    assert wire.digest("terms", {**TERMS, "controller_id": vectors.pub("attacker")}) != TERMS_HASH
    assert len(wire.encode("terms", TERMS)) == 444
    assert command_reject_reason(*command(), terms=TERMS, **STEP, published_at=ISSUED) is None
    stranger = {**TERMS, "controller_id": vectors.pub("attacker")}
    assert "controller key" in command_reject_reason(*command(), terms=stranger, **STEP)


@pytest.mark.parametrize("name", FORGED_COMMANDS)
def test_a_forged_command_is_refused_and_never_leads_to_a_claim(name):
    fields, signature = FORGED_COMMANDS[name]
    assert command_reject_reason(fields, signature, terms=TERMS, **STEP, published_at=ISSUED)
    # Even with a reachable, silent provider and an expired window, a forged command is no command.
    e = evidence((fields, signature), seen=RESPOND_BY)
    for now in [ISSUED, RESPOND_BY, CLOSES, *LATER]:
        assert attribute(e, now=now, **RULE) is Cause.CONTROLLER_FAILURE
    assert bond(Cause.CONTROLLER_FAILURE).returned == BOND


@pytest.mark.parametrize("name", FORGED_ACKS)
def test_a_forged_acknowledgement_is_no_answer(name):
    fields, signature = FORGED_ACKS[name]
    forged = Answer(fields, signature, RESPOND_BY)
    assert answer_reject_reason(forged, command=command()[0], provider_key_id=PROVIDER_KEY)
    e = evidence(answer=forged, seen=RESPOND_BY)
    assert e.ack_occurred_at is None
    assert verdict(e, now=CLOSES + 1, **RULE) is Verdict.SLASH


def test_proven_silence_is_slashable_only_after_the_window_and_only_once():
    e = evidence(seen=RESPOND_BY)  # authentic, published in time, provider demonstrably reachable
    for now in (ISSUED, RESPOND_BY, CLOSES):
        assert verdict(e, now=now, **RULE) is Verdict.PENDING
        with pytest.raises(TermsError):
            bond(attribute(e, now=now, **RULE))
    for now in LATER:
        assert verdict(e, now=now, **RULE) is Verdict.SLASH
    paid = bond(Cause.PROVIDER_DEFAULT)
    assert (paid.buyer, paid.returned, paid.held) == (CAP, BOND - CAP, 0)
    claimed = open_claim(frozenset(), TERMS_HASH, COMMAND["command_id"])
    with pytest.raises(TermsError):
        open_claim(claimed, TERMS_HASH, COMMAND["command_id"])


def test_an_answer_in_time_releases_and_backdating_never_helps():
    assert verdict(evidence(answer=answered(RESPOND_BY)), now=LATER[0], **RULE) is Verdict.RELEASE
    # Received after the deadline: the same outcome whatever time the provider signs.
    for received in (RESPOND_BY + 1, CLOSES):
        seen = {
            verdict(evidence(answer=answered(received, occurred_at=str(signed))), now=LATER[0], **RULE)
            for signed in (ISSUED, RESPOND_BY - 1, RESPOND_BY)
        }
        assert seen == {Verdict.DISPUTED}
    # Its own signature says it was late: a default, slashable once the window has expired.
    late = evidence(answer=answered(RESPOND_BY + 5, occurred_at=str(RESPOND_BY + 1)))
    assert verdict(late, now=LATER[0], **RULE) is Verdict.SLASH
    # An answer that only arrives after the window does not undo proven silence.
    after = evidence(answer=answered(CLOSES + 1), seen=RESPOND_BY)
    assert verdict(after, now=LATER[0], **RULE) is Verdict.SLASH


def test_undetermined_fault_is_disputed_and_the_bond_is_held():
    cases = {
        "publication unverifiable (chain outage or never submitted)": evidence(published_at=None, seen=RESPOND_BY),
        "published too late to prove delivery": evidence(published_at=RESPOND_BY - MIN_RESPONSE + 1, seen=RESPOND_BY),
        "silent with no proof the provider was reachable": evidence(),
        "signed in time, received late": evidence(answer=answered(RESPOND_BY + 1)),
    }
    for name, e in cases.items():
        for now in LATER:
            cause = attribute(e, now=now, **RULE)
            assert verdict(e, now=now, **RULE) is Verdict.DISPUTED, name
            out = bond(cause)
            assert (out.buyer, out.seller, out.returned, out.held) == (0, 0, 0, BOND), name


def test_controller_failure_is_never_provider_fault():
    no_command = step_evidence(None, None, terms=TERMS, **STEP, respond_by=RESPOND_BY, published_at=None)
    too_late = evidence(command(issued_at=str(RESPOND_BY - MIN_RESPONSE + 1)), published_at=RESPOND_BY - 1)
    for e in (no_command, too_late):
        for now in [RESPOND_BY, CLOSES, *LATER]:
            assert attribute(e, now=now, **RULE) is Cause.CONTROLLER_FAILURE
    assert bond(Cause.CONTROLLER_FAILURE).returned == BOND
    assert ACK["command_id"] == COMMAND["command_id"]
