"""The repository's slashing rule run against Assurance's Option A attack lists.

`tests/assurance/test_slashing_adversarial.py` checks an oracle. These tests run the same forged
commands, forged acknowledgements and timings through `lifeboat_schema.collateral`, the reference
the control plane and the escrow program follow.
"""

from __future__ import annotations

import inspect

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
    reachable_at,
    settle_bond,
    step_evidence,
    verdict,
)
from lifeboat_schema.settlement import MAX_BASE_UNITS, MAX_RATE, MAX_UNITS, TermsError

from .assurance.test_slashing_adversarial import (
    ACK,
    BOND,
    CAP,
    CLOSES,
    COMMAND,
    CONTROLLER,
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
EXPIRES = int(TERMS["expires_at"])


def answered(received_at, **changes):
    return Answer(*ack(**changes), received_at)


def heard(received_at, **changes):
    """A provider-signed acknowledgement of another step of this agreement, received at `received_at`."""
    fields = dict(kind="4", command_id=vectors.uid("command-isolate"), occurred_at=str(received_at))
    return Answer(*ack(**{**fields, **changes}), received_at)


def messages(cmd=None, *, published_at=ISSUED, answer=None, heard_at=None, terms=TERMS):
    fields, signature = cmd or command()
    return dict(
        command=fields,
        command_signature_hex=signature,
        terms=terms,
        **STEP,
        published_at=published_at,
        answer=answer,
        provider_key_id=PROVIDER_KEY,
        provider_messages=() if heard_at is None else (heard(heard_at),),
    )


def evidence(*args, **kwargs):
    return step_evidence(**messages(*args, **kwargs))


def decide(now, *args, **kwargs):
    return verdict(**messages(*args, **kwargs), now=now)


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
    forged = FORGED_COMMANDS[name]
    assert command_reject_reason(*forged, terms=TERMS, **STEP, published_at=ISSUED)
    # Even with a reachable, silent provider and an expired window, a forged command is no command.
    e = evidence(forged, heard_at=RESPOND_BY)
    for now in [ISSUED, RESPOND_BY, CLOSES, *LATER]:
        assert attribute(e, now=now, **RULE) is Cause.CONTROLLER_FAILURE
        assert decide(now, forged, heard_at=RESPOND_BY) is Verdict.RELEASE
    assert bond(Cause.CONTROLLER_FAILURE).returned == BOND


@pytest.mark.parametrize("name", FORGED_ACKS)
def test_a_forged_acknowledgement_is_no_answer(name):
    fields, signature = FORGED_ACKS[name]
    forged = Answer(fields, signature, RESPOND_BY)
    assert answer_reject_reason(forged, command=command()[0], provider_key_id=PROVIDER_KEY)
    assert evidence(answer=forged, heard_at=RESPOND_BY).ack_occurred_at is None
    assert decide(CLOSES + 1, answer=forged, heard_at=RESPOND_BY) is Verdict.SLASH


def test_proven_silence_is_slashable_only_after_the_window():
    e = evidence(heard_at=RESPOND_BY)  # authentic, published in time, provider demonstrably reachable
    for now in (ISSUED, RESPOND_BY, CLOSES):
        assert decide(now, heard_at=RESPOND_BY) is Verdict.PENDING
        with pytest.raises(TermsError):
            bond(attribute(e, now=now, **RULE))
    for now in LATER:
        assert decide(now, heard_at=RESPOND_BY) is Verdict.SLASH
    paid = bond(Cause.PROVIDER_DEFAULT)
    assert (paid.buyer, paid.returned, paid.held) == (CAP, BOND - CAP, 0)


def test_a_late_signed_answer_is_slashable_only_after_the_window():
    """Assurance PR17-1: its own signature says it was late, but nothing is established before the window closes."""
    late = dict(answer=answered(RESPOND_BY + 5, occurred_at=str(RESPOND_BY + 1)))
    for now in (RESPOND_BY + 5, RESPOND_BY + 6, CLOSES - 1, CLOSES):
        assert decide(now, **late) is Verdict.PENDING
        cause = attribute(evidence(**late), now=now, **RULE)
        assert cause is Cause.PENDING
        with pytest.raises(TermsError):
            bond(cause)
    for now in LATER:
        assert decide(now, **late) is Verdict.SLASH


def test_one_step_has_one_claim_however_many_commands_name_it():
    """Assurance PR17-2."""
    first, second = command()[0], command(command_id=vectors.uid("command-revoke-again"))[0]
    assert first["command_id"] != second["command_id"]
    assert command_reject_reason(*command(command_id=second["command_id"]), terms=TERMS, **STEP) is None
    claimed = open_claim(frozenset(), TERMS_HASH, first)
    for again in (first, second):
        with pytest.raises(TermsError, match="already been claimed"):
            open_claim(claimed, TERMS_HASH, again)
    # Another step, another lease epoch, another slot or other terms are different claims.
    others = (
        {**first, "kind": "5"},
        {**first, "lease_epoch": str(int(first["lease_epoch"]) + 1)},
        {**first, "slot_id": vectors.uid("another-slot")},
    )
    for other in others:
        claimed = open_claim(claimed, TERMS_HASH, other)
    assert len(open_claim(claimed, wire.digest("terms", {**TERMS, "expires_at": str(EXPIRES + 1)}), first)) == 5


def test_only_a_verified_provider_message_proves_the_provider_was_reachable():
    """Assurance PR17-3: nothing a caller merely asserts turns a held bond into a slash."""
    assert "provider_seen_at" not in inspect.signature(verdict).parameters
    assert "provider_seen_at" not in inspect.signature(step_evidence).parameters
    silent = messages()
    now = CLOSES + 1
    other_terms = wire.digest("terms", {**TERMS, "expires_at": str(EXPIRES + 1)})
    forged = {
        "signed by someone else": heard(RESPOND_BY, key=CONTROLLER),
        "another key under the provider's name": heard(RESPOND_BY, key=CONTROLLER, signer_id=PROVIDER_KEY),
        "a worker, not the provider": heard(RESPOND_BY, role="1"),
        "another agreement": heard(RESPOND_BY, agreement_id=vectors.uid("another-agreement")),
        "other terms": heard(RESPOND_BY, terms_hash=other_terms),
        "another network": heard(RESPOND_BY, network_id="1"),
        "signature of another message": Answer(
            heard(RESPOND_BY).fields, heard(RESPOND_BY - 1).signature_hex, RESPOND_BY
        ),
        "dated after it was received": heard(RESPOND_BY, occurred_at=str(RESPOND_BY + 1)),
        "received before the command was published": heard(ISSUED - 1),
        "received after the window closed": heard(CLOSES + 1),
    }
    for name, message in forged.items():
        assert verdict(**{**silent, "provider_messages": (message,)}, now=now) is Verdict.DISPUTED, name
    assert verdict(**{**silent, "provider_messages": tuple(forged.values())}, now=now) is Verdict.DISPUTED
    for received in (ISSUED, RESPOND_BY, CLOSES):
        genuine = (*forged.values(), heard(received))
        assert verdict(**{**silent, "provider_messages": genuine}, now=now) is Verdict.SLASH
    # Without the provider's registered key nothing can be verified, so nothing is proven.
    assert verdict(**{**silent, "provider_key_id": None, "provider_messages": (heard(RESPOND_BY),)}, now=now) is (
        Verdict.DISPUTED
    )


def test_a_command_cannot_ask_for_an_answer_before_the_deadline_in_the_terms():
    """Assurance PR17-4: a provider is never in default relative to anything before the agreed deadline."""
    early = command(issued_at=str(ISSUED - 60), respond_by=str(RESPOND_BY - 1))
    assert "before the step's deadline" in command_reject_reason(*early, terms=TERMS, **STEP)
    for now in [RESPOND_BY - 1, RESPOND_BY, CLOSES, *LATER]:
        assert decide(now, early, published_at=ISSUED - 60, heard_at=RESPOND_BY - 1) is Verdict.RELEASE
    # A later deadline is allowed, and then the window runs from that later deadline.
    later = command(respond_by=str(RESPOND_BY + 60))
    assert command_reject_reason(*later, terms=TERMS, **STEP) is None
    assert decide(CLOSES + 60, later, heard_at=RESPOND_BY) is Verdict.PENDING
    assert decide(CLOSES + 61, later, heard_at=RESPOND_BY) is Verdict.SLASH
    # The deadline may be the last second of the agreement, not after it.
    assert command_reject_reason(*command(respond_by=str(EXPIRES)), terms=TERMS, **STEP) is None
    assert "within the terms" in command_reject_reason(*command(respond_by=str(EXPIRES + 1)), terms=TERMS, **STEP)
    assert "within the terms" in command_reject_reason(*command(issued_at=str(RESPOND_BY)), terms=TERMS, **STEP)
    # The resume step is held to the resume deadline, not the handover deadline.
    resume = dict(STEP, kind="5")
    at_handover = command(kind="5")
    assert "before the step's deadline" in command_reject_reason(*at_handover, terms=TERMS, **resume)
    at_resume = command(kind="5", respond_by=TERMS["resume_deadline"])
    assert command_reject_reason(*at_resume, terms=TERMS, **resume) is None
    with pytest.raises(TermsError):
        step_evidence(*command(kind="1"), terms=TERMS, **dict(STEP, kind="1"), published_at=ISSUED)


def test_a_command_must_leave_the_minimum_response_time():
    for issued, published, expected in (
        (RESPOND_BY - MIN_RESPONSE, RESPOND_BY - MIN_RESPONSE, Verdict.SLASH),
        (RESPOND_BY - MIN_RESPONSE + 1, RESPOND_BY - MIN_RESPONSE + 1, Verdict.RELEASE),
        (RESPOND_BY - MIN_RESPONSE, RESPOND_BY - MIN_RESPONSE + 1, Verdict.DISPUTED),
    ):
        cmd = command(issued_at=str(issued))
        assert decide(CLOSES + 1, cmd, published_at=published, heard_at=RESPOND_BY) is expected


def test_an_answer_in_time_releases_and_backdating_never_helps():
    assert decide(LATER[0], answer=answered(RESPOND_BY)) is Verdict.RELEASE
    # Received after the deadline: the same outcome whatever time the provider signs.
    for received in (RESPOND_BY + 1, CLOSES):
        seen = {
            decide(LATER[0], answer=answered(received, occurred_at=str(signed)), heard_at=RESPOND_BY)
            for signed in (ISSUED, RESPOND_BY - 1, RESPOND_BY)
        }
        assert seen == {Verdict.DISPUTED}
    # Received one second after the window closed: silence through the window, whatever it says.
    after = answered(CLOSES + 1)
    assert decide(LATER[0], answer=after, heard_at=RESPOND_BY) is Verdict.SLASH
    assert decide(LATER[0], answer=after) is Verdict.DISPUTED


def test_an_answer_is_dated_between_the_command_and_its_own_receipt():
    """Assurance PR17-6: both ends of the range are allowed, one second outside is not."""
    cmd = command()[0]

    def reason(received, signed):
        return answer_reject_reason(
            answered(received, occurred_at=str(signed)), command=cmd, provider_key_id=PROVIDER_KEY
        )

    assert reason(RESPOND_BY, ISSUED) is None
    assert reason(RESPOND_BY, RESPOND_BY) is None
    assert reason(ISSUED, ISSUED) is None
    assert "dated before" in reason(RESPOND_BY, ISSUED - 1)
    assert "dated before" in reason(RESPOND_BY, RESPOND_BY + 1)
    assert decide(LATER[0], answer=answered(ISSUED, occurred_at=str(ISSUED))) is Verdict.RELEASE


def test_undetermined_fault_is_disputed_and_the_bond_is_held():
    cases = {
        "publication unverifiable (chain outage or never submitted)": dict(published_at=None, heard_at=RESPOND_BY),
        "published too late to prove delivery": dict(published_at=RESPOND_BY - MIN_RESPONSE + 1, heard_at=RESPOND_BY),
        "silent with no proof the provider was reachable": dict(),
        "signed in time, received late": dict(answer=answered(RESPOND_BY + 1)),
    }
    for name, case in cases.items():
        for now in LATER:
            cause = attribute(evidence(**case), now=now, **RULE)
            assert decide(now, **case) is Verdict.DISPUTED, name
            out = bond(cause)
            assert (out.buyer, out.seller, out.returned, out.held) == (0, 0, 0, BOND), name


def test_controller_failure_is_never_provider_fault():
    assert verdict(None, None, terms=TERMS, **STEP, published_at=None, now=LATER[0]) is Verdict.RELEASE
    too_late = command(issued_at=str(RESPOND_BY - MIN_RESPONSE + 1))
    for now in [RESPOND_BY, CLOSES, *LATER]:
        assert decide(now, too_late, published_at=RESPOND_BY - 1, heard_at=RESPOND_BY) is Verdict.RELEASE
    assert bond(Cause.CONTROLLER_FAILURE).returned == BOND
    assert ACK["command_id"] == COMMAND["command_id"]


def test_a_replayed_old_provider_message_does_not_prove_reachability():
    """Assurance PR17-R1: only a message the provider signed after publication shows it was reachable then."""
    silent = messages()
    now = CLOSES + 1
    assert verdict(**silent, now=now) is Verdict.DISPUTED
    replayed = {
        "another step, signed before publication, submitted at the deadline": heard(
            RESPOND_BY, occurred_at=str(ISSUED - 1000)
        ),
        "the same, naming a different lease epoch": heard(
            RESPOND_BY, occurred_at=str(ISSUED - 1000), lease_epoch=str(int(COMMAND["lease_epoch"]) - 1)
        ),
        "signed one second before publication": heard(RESPOND_BY, occurred_at=str(ISSUED - 1)),
        "signed in the window but submitted after it closed": heard(CLOSES + 1, occurred_at=str(CLOSES)),
    }
    for name, message in replayed.items():
        assert verdict(**{**silent, "provider_messages": (message,)}, now=now) is Verdict.DISPUTED, name
    assert verdict(**{**silent, "provider_messages": tuple(replayed.values())}, now=now) is Verdict.DISPUTED
    window = dict(terms=TERMS, provider_key_id=PROVIDER_KEY, since=ISSUED, until=CLOSES)
    assert reachable_at(tuple(replayed.values()), **window) is None
    assert reachable_at((heard(CLOSES), heard(RESPOND_BY)), **window) == RESPOND_BY
    # Signed at exactly the publication time, or at exactly the close, it counts.
    for signed, received in ((ISSUED, RESPOND_BY), (ISSUED, ISSUED), (CLOSES, CLOSES)):
        fresh = heard(received, occurred_at=str(signed))
        assert verdict(**{**silent, "provider_messages": (fresh,)}, now=now) is Verdict.SLASH


def test_this_step_s_own_answer_is_never_proof_of_reachability():
    """Assurance PR17-R1: an answer signed in time and received late is DISPUTED, however it is passed."""
    late = answered(RESPOND_BY + 5, occurred_at=str(RESPOND_BY))
    now = CLOSES + 1
    assert decide(now, answer=late) is Verdict.DISPUTED
    withheld = {**messages(), "provider_messages": (late,)}
    assert verdict(**withheld, now=now) is Verdict.DISPUTED
    assert verdict(**{**messages(answer=late), "provider_messages": (late,)}, now=now) is Verdict.DISPUTED
    # A message for another command of the same step still counts.
    other = answered(RESPOND_BY, occurred_at=str(RESPOND_BY), command_id=vectors.uid("command-revoke-again"))
    assert verdict(**{**messages(), "provider_messages": (other,)}, now=now) is Verdict.SLASH


@pytest.mark.parametrize("missing", ["command", "command_signature_hex"])
def test_a_command_without_its_signature_or_a_signature_without_its_command_is_no_command(missing):
    half = {**messages(heard_at=RESPOND_BY), missing: None}
    for now in (RESPOND_BY, CLOSES, CLOSES + 1):
        assert verdict(**half, now=now) is Verdict.RELEASE
    assert step_evidence(**half).command_signed_at is None


def test_bond_terms_and_claim_inputs_are_bounded_exactly():
    top = MAX_BASE_UNITS
    BondTerms(top, top, 0, top).validate()
    BondTerms(0, 0, 0, 0).validate()
    for bad in (BondTerms(top + 1, 0, 0, 0), BondTerms(top, 0, 0, top + 1), BondTerms(top, -1, 0, 0)):
        with pytest.raises(TermsError):
            bad.validate()
    with pytest.raises(TermsError):
        BondTerms(top, 0, -1, 0).validate()
    quiet = dict(funded=True, handover=Cause.NONE, resume=Cause.NONE)
    limits = dict(
        seller_comp_paid=MAX_BASE_UNITS, rate=MAX_RATE, replacement_rate=MAX_RATE, undelivered_units=MAX_UNITS
    )
    assert settle_bond(BOND_TERMS, **quiet, **limits).returned == BOND
    assert settle_bond(BOND_TERMS, **quiet, **{name: 0 for name in limits}, late_secs=0).returned == BOND
    for name, limit in limits.items():
        with pytest.raises(TermsError):
            settle_bond(BOND_TERMS, **quiet, **{**limits, name: limit + 1})
    for name in (*limits, "late_secs"):
        with pytest.raises(TermsError):
            settle_bond(BOND_TERMS, **quiet, **{name: -1})
