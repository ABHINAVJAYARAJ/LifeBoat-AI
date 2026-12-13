"""Adversarial cases for Option A (controller key in the terms, slashing on proven silence).

Five attack families: forged command, backdated acknowledgement, duplicate claim, slashing
during a controller or chain outage, and undeterminable fault staying DISPUTED.

What this proves: the rule set in slashing_rules.py is consistent, refuses every listed
attack and never changes state on a refusal. What it does not prove: that the shared
contracts, the control plane or the escrow program implement it. `FORGED_COMMANDS`,
`FORGED_ACKS` and the scenario builders are the case list the contracts PR must be run
against; the tests that touch repository code say so in their names.
"""

from __future__ import annotations

import copy
import random
from itertools import product

import pytest
from lifeboat_schema import vectors, wire
from lifeboat_schema.collateral import Cause, StepEvidence, attribute

from .conftest import finding
from .slashing_rules import BondStep, Rejected, Verdict, overlap

FIELDS = vectors.base_fields()
TERMS, _ = FIELDS["terms"]
TERMS_HASH = wire.digest("terms", TERMS)
CONTROLLER, PROVIDER = vectors.key("controller"), vectors.key("provider")
KIND = "3"  # lease revocation, a provider-owned step
WINDOW, MIN_RESPONSE = int(TERMS["dispute_window_secs"]), int(TERMS["min_response_secs"])
BOND, CAP = int(TERMS["bond_base_units"]), int(TERMS["buyer_claim_cap_base_units"])
RESPOND_BY = int(TERMS["handover_deadline"])
ISSUED = RESPOND_BY - 2 * MIN_RESPONSE
CLOSES = RESPOND_BY + WINDOW
LATER = [CLOSES + 1, CLOSES + 3600, int(TERMS["expires_at"]) + 1, CLOSES + 10 * 365 * 86400]

COMMAND = {
    **FIELDS["command"][0],
    "kind": KIND,
    "command_id": vectors.uid("command-revoke"),
    "issued_at": str(ISSUED),
    "respond_by": str(RESPOND_BY),
}
ACK = {
    **FIELDS["ack"][0],
    "kind": KIND,
    "role": "2",
    "command_id": COMMAND["command_id"],
    "subject_sha256": vectors.sha("lease-revocation"),
    "occurred_at": str(RESPOND_BY - 1),
    "signer_id": wire.public_key_hex(PROVIDER),
}
OTHER_TERMS = {**TERMS, "bond_base_units": str(BOND * 10), "buyer_claim_cap_base_units": str(CAP * 10)}


def signed(message: str, base: dict, key, **changes) -> tuple[dict, str]:
    """`base` with `changes`, signed by `key` under its own public key unless `signer_id` is forced."""
    fields = {**base, "signer_id": wire.public_key_hex(key), **changes}
    return fields, key.sign(wire.encode(message, fields)).hex()


def command(key=CONTROLLER, **changes) -> tuple[dict, str]:
    return signed("command", COMMAND, key, **changes)


def ack(key=PROVIDER, **changes) -> tuple[dict, str]:
    return signed("ack", ACK, key, **changes)


def step() -> BondStep:
    return BondStep(
        dict(TERMS),
        controller_id=wire.public_key_hex(CONTROLLER),
        provider_key_id=wire.public_key_hex(PROVIDER),
        slot_id=COMMAND["slot_id"],
        lease_epoch=int(COMMAND["lease_epoch"]),
        kind=KIND,
        claim_cap=CAP,
    )


def silent(anchored_at: int = ISSUED) -> BondStep:
    """A command published in time and never answered."""
    case = step()
    case.publish_command(*command(), anchored_at)
    return case


def frozen(case: BondStep) -> BondStep:
    return copy.deepcopy(case)


def assert_conserved(case: BondStep) -> None:
    assert case.paid + case.returned + case.locked == BOND
    assert 0 <= case.paid <= CAP and case.returned >= 0 and case.locked >= 0


def assert_never_slashed(case: BondStep) -> None:
    """At no later time does the step become slashable, and no claim is ever paid."""
    for now in [ISSUED, RESPOND_BY, CLOSES, *LATER]:
        assert case.verdict(now) is not Verdict.SLASHABLE, now
        with pytest.raises(Rejected):
            case.claim(CAP, now)
    assert case.paid == 0 and case.locked + case.returned == BOND


# --- fixture and honest paths -------------------------------------------------------------------


def test_fixture_is_consistent_with_the_committed_vectors():
    assert COMMAND["terms_hash"] == ACK["terms_hash"] == TERMS_HASH
    assert wire.verify("command", *command()) and wire.verify("ack", *ack())
    assert RESPOND_BY - ISSUED >= MIN_RESPONSE and BOND >= CAP > 0


def test_acknowledged_in_time_clears_the_provider_and_returns_the_whole_bond():
    case = silent()
    case.submit_ack(*ack(), RESPOND_BY)
    for now in [RESPOND_BY, CLOSES, *LATER]:
        assert case.verdict(now) is Verdict.CLEARED
    with pytest.raises(Rejected):
        case.claim(CAP, LATER[0])
    assert case.release(LATER[0]) == BOND
    assert_conserved(case)


def test_proven_silence_is_slashable_only_after_the_window_and_pays_one_capped_claim():
    case = silent()
    for now in [ISSUED, RESPOND_BY, RESPOND_BY + 1, CLOSES]:
        assert case.verdict(now) is Verdict.PENDING
        with pytest.raises(Rejected):
            case.claim(CAP, now)
        with pytest.raises(Rejected):
            case.release(now)
    assert case.verdict(CLOSES + 1) is Verdict.SLASHABLE
    assert case.claim(BOND * 2, CLOSES + 1) == CAP
    assert case.release(CLOSES + 1) == BOND - CAP
    assert_conserved(case)


# --- 1. forged command --------------------------------------------------------------------------


def _resigned_as_controller(key) -> tuple[dict, str]:
    """Names the controller as signer but is signed by another key."""
    return signed("command", COMMAND, key, signer_id=wire.public_key_hex(CONTROLLER))


FORGED_COMMANDS: dict[str, tuple[dict, str]] = {
    **{f"signed by the {role}": command(vectors.key(role)) for role in ("provider", "buyer", "seller", "verifier")},
    "signed by an unknown key": command(vectors.key("attacker")),
    "names the controller, signed by the buyer": _resigned_as_controller(vectors.key("buyer")),
    "names the controller, signed by the provider": _resigned_as_controller(PROVIDER),
    "all-zero signature": (command()[0], "00" * 64),
    "truncated signature": (command()[0], command()[1][:-2]),
    "signature of a different command": (command()[0], command(command_id=vectors.uid("other"))[1]),
    "ack signature presented as a command": (command()[0], CONTROLLER.sign(wire.encode("ack", ACK)).hex()),
    "terms of another agreement": command(terms_hash=wire.digest("terms", OTHER_TERMS)),
    "another agreement id": command(agreement_id=vectors.uid("other-agreement")),
    "another network": command(network_id="1"),
    "another slot": command(slot_id=TERMS["future_slot_id"]),
    "stale lease epoch": command(lease_epoch=str(int(COMMAND["lease_epoch"]) - 1)),
    "future lease epoch": command(lease_epoch=str(int(COMMAND["lease_epoch"]) + 1)),
    "another step": command(kind="4"),
    "issued in the future": command(issued_at=str(ISSUED + 1)),
    "deadline not after issue": command(issued_at=str(ISSUED), respond_by=str(ISSUED)),
    **{
        f"{name} altered after signing": ({**command()[0], name: vectors._flip(kind, COMMAND[name])}, command()[1])
        for name, kind, *_ in wire.layouts()["command"]["fields"]
        if name not in ("version", "network_id", "kind", "signer_id")
    },
}


@pytest.mark.parametrize("name", FORGED_COMMANDS)
def test_a_forged_command_is_refused_and_can_never_lead_to_a_claim(name):
    case = step()
    before = frozen(case)
    with pytest.raises(Rejected):
        case.publish_command(*FORGED_COMMANDS[name], ISSUED)
    assert case == before
    assert_never_slashed(case)
    assert case.release(LATER[0]) == BOND


def test_a_published_command_cannot_be_replayed_or_replaced():
    """Replay, or a second command for the same step, would move the deadline under the provider."""
    case = silent()
    before = frozen(case)
    replacement = command(command_id=vectors.uid("second"), issued_at=str(ISSUED + 1), respond_by=str(ISSUED + 2))
    for attempt in (command(), replacement):
        with pytest.raises(Rejected):
            case.publish_command(*attempt, ISSUED + 5)
    assert case == before


def test_a_command_bound_to_one_agreement_does_not_count_for_another():
    other = BondStep(dict(OTHER_TERMS), **{k: getattr(step(), k) for k in
                     ("controller_id", "provider_key_id", "slot_id", "lease_epoch", "kind", "claim_cap")})  # fmt: skip
    with pytest.raises(Rejected, match="terms_hash"):
        other.publish_command(*command(), ISSUED)


def test_a_controller_key_that_the_terms_do_not_bind_is_a_stranger():
    """Rotating the model's bound key makes the vector controller's own valid command a forgery."""
    case = step()
    case.controller_id = vectors.pub("attacker")
    with pytest.raises(Rejected, match="controller key"):
        case.publish_command(*command(), ISSUED)
    assert_never_slashed(case)


@finding("ASR-16", "the signed terms bind no controller key, so nothing says whose signature makes a command valid")
def test_repository_terms_layout_binds_the_controller_key():
    """Repository check. Fails on main; the contracts PR must make it pass and remove the marker."""
    keys = [name for name, kind, *_ in wire.layouts()["terms"]["fields"] if kind == "pubkey" and "controller" in name]
    assert len(keys) == 1
    terms, _ = vectors.base_fields()["terms"]
    assert terms[keys[0]] == vectors.base_fields()["command"][0]["signer_id"]
    swapped = {**terms, keys[0]: vectors.pub("attacker")}
    assert wire.digest("terms", swapped) != wire.digest("terms", terms)


# --- 2. backdated acknowledgement ---------------------------------------------------------------


def test_backdating_the_signed_time_never_improves_the_providers_outcome():
    """For a fixed chain submission time the verdict is the same whatever `occurred_at` claims."""
    for submitted in [RESPOND_BY - 1, RESPOND_BY, RESPOND_BY + 1, CLOSES - 1, CLOSES, CLOSES + 1, CLOSES + 500]:
        seen = set()
        for occurred in {ISSUED, RESPOND_BY - 1, RESPOND_BY, RESPOND_BY + 1, submitted - 1, submitted}:
            if occurred > submitted:
                continue
            case = silent()
            case.submit_ack(*ack(occurred_at=str(occurred)), submitted)
            seen.add(tuple(case.verdict(now) for now in [submitted, *LATER]))
        assert len(seen) == 1, (submitted, seen)


def test_an_acknowledgement_landing_after_the_deadline_never_clears_the_provider():
    """The ASR-14 attack: act at the last second of the window, sign `occurred_at` = the deadline."""
    for submitted in [RESPOND_BY + 1, CLOSES - 1, CLOSES]:
        case = silent()
        case.submit_ack(*ack(occurred_at=str(RESPOND_BY)), submitted)
        for now in [submitted, *LATER]:
            assert case.verdict(now) is Verdict.DISPUTED
        with pytest.raises(Rejected):
            case.release(LATER[-1])
        assert case.locked == BOND


def test_an_acknowledgement_after_the_window_does_not_undo_proven_silence():
    case = silent()
    case.submit_ack(*ack(occurred_at=str(RESPOND_BY - 1)), CLOSES + 1)
    assert case.verdict(CLOSES + 1) is Verdict.SLASHABLE
    assert case.claim(CAP, CLOSES + 2) == CAP
    settled = silent()
    settled.claim(CAP, CLOSES + 1)
    with pytest.raises(Rejected):
        settled.submit_ack(*ack(), CLOSES + 2)


FORGED_ACKS: dict[str, tuple[dict, str]] = {
    "signed by the seller's worker": ack(vectors.key("worker-seller")),
    "signed by the controller": ack(CONTROLLER),
    "signed by an unknown key": ack(vectors.key("attacker")),
    "names the provider, signed by a worker": signed(
        "ack", ACK, vectors.key("worker-seller"), signer_id=wire.public_key_hex(PROVIDER)
    ),
    "provider key in the worker role": ack(role="1"),
    "another command": ack(command_id=vectors.uid("other")),
    "another step": ack(kind="4"),
    "terms of another agreement": ack(terms_hash=wire.digest("terms", OTHER_TERMS)),
    "another agreement id": ack(agreement_id=vectors.uid("other-agreement")),
    "another slot": ack(slot_id=TERMS["future_slot_id"]),
    "stale lease epoch": ack(lease_epoch=str(int(ACK["lease_epoch"]) - 1)),
    "dated before the command existed": ack(occurred_at=str(ISSUED - 1)),
    "dated after its own submission": ack(occurred_at=str(RESPOND_BY + 1)),
    "all-zero signature": (ack()[0], "00" * 64),
    "occurred_at altered after signing": ({**ack()[0], "occurred_at": str(ISSUED)}, ack()[1]),
}


@pytest.mark.parametrize("name", FORGED_ACKS)
def test_a_forged_acknowledgement_is_refused_and_does_not_stop_the_clock(name):
    case = silent()
    before = frozen(case)
    with pytest.raises(Rejected):
        case.submit_ack(*FORGED_ACKS[name], RESPOND_BY)
    assert case == before
    assert case.verdict(CLOSES + 1) is Verdict.SLASHABLE


def test_a_late_acknowledgement_cannot_be_replaced_by_an_earlier_dated_one():
    case = silent()
    case.submit_ack(*ack(occurred_at=str(RESPOND_BY + 5)), RESPOND_BY + 5)
    with pytest.raises(Rejected):
        case.submit_ack(*ack(occurred_at=str(RESPOND_BY - 1)), RESPOND_BY + 6)
    assert case.verdict(LATER[0]) is Verdict.DISPUTED


def test_an_acknowledgement_before_any_command_is_refused():
    with pytest.raises(Rejected):
        step().submit_ack(*ack(), RESPOND_BY)


# --- 3. duplicate claim -------------------------------------------------------------------------


def test_a_second_claim_is_refused_and_pays_nothing():
    case = silent()
    assert case.claim(1, CLOSES + 1) == 1
    before = frozen(case)
    for amount in (1, CAP, BOND):
        with pytest.raises(Rejected):
            case.claim(amount, CLOSES + 2)
    assert case == before and case.paid == 1


def test_no_claim_after_the_bond_is_returned_and_no_second_return():
    cleared = silent()
    cleared.submit_ack(*ack(), RESPOND_BY)
    assert cleared.release(LATER[0]) == BOND
    for attempt in (lambda: cleared.claim(CAP, LATER[1]), lambda: cleared.release(LATER[1])):
        with pytest.raises(Rejected):
            attempt()
    assert (cleared.paid, cleared.returned, cleared.locked) == (0, BOND, 0)


def test_the_provider_cannot_take_the_bond_back_ahead_of_an_open_claim():
    """Claim and return race: once silence is proven the return waits for the claim."""
    case = silent()
    with pytest.raises(Rejected):
        case.release(CLOSES + 1)
    assert case.claim(CAP, CLOSES + 1) == CAP
    assert case.release(CLOSES + 1) == BOND - CAP


@pytest.mark.parametrize("amount", [0, -1])
def test_a_claim_must_be_positive(amount):
    with pytest.raises(Rejected):
        silent().claim(amount, CLOSES + 1)


@pytest.mark.parametrize("seed", range(20))
def test_random_claim_and_return_interleavings_conserve_the_bond(seed):
    """Any order of commands, acknowledgements, outages, claims and returns: one claim at most, bond conserved."""
    rng = random.Random(seed)
    case, now, claims = step(), ISSUED, 0
    for _ in range(200):
        now += rng.choice([0, 1, MIN_RESPONSE, WINDOW // 3])
        action = rng.choice(["command", "ack", "outage", "claim", "claim", "release"])
        slashable = case.verdict(now) is Verdict.SLASHABLE
        try:
            if action == "command":
                case.publish_command(*command(), now)
            elif action == "ack":
                case.submit_ack(*ack(occurred_at=str(min(now, RESPOND_BY))), now)
            elif action == "outage":
                case.record_outage(now, now + rng.randint(1, 50))
            elif action == "claim":
                paid = case.claim(rng.randint(1, BOND * 2), now)
                claims += 1
                assert slashable and 0 < paid <= CAP
            else:
                case.release(now)
        except Rejected:
            pass
        assert_conserved(case)
        assert claims <= 1 and (case.paid > 0) == (claims == 1)


# --- 4. slashing during a controller or chain outage --------------------------------------------


def test_controller_outage_no_command_published_never_slashes():
    """The controller was down, or signed a command that never reached the chain: nothing is on-chain."""
    case = step()
    assert_never_slashed(case)
    assert case.release(LATER[0]) == BOND


@pytest.mark.parametrize("short_by", [1, 5, MIN_RESPONSE - 1, MIN_RESPONSE])
def test_a_command_published_too_late_to_act_on_never_slashes(short_by):
    """Controller recovers late. Its own `issued_at` is early; only the chain time of publication counts."""
    case = silent(anchored_at=RESPOND_BY - MIN_RESPONSE + short_by)
    assert int(case.command["issued_at"]) <= RESPOND_BY - MIN_RESPONSE
    assert_never_slashed(case)
    answered_late = frozen(case)
    answered_late.submit_ack(*ack(occurred_at=str(RESPOND_BY + 1)), RESPOND_BY + 1)
    assert_never_slashed(answered_late)


def test_chain_outage_in_the_response_period_is_disputed_not_slashed():
    """The provider had fewer than min_response_secs of reachable chain between publication and deadline."""
    usable = RESPOND_BY - ISSUED
    for lost in range(usable - MIN_RESPONSE + 1, usable + 1):
        case = silent()
        case.record_outage(ISSUED, ISSUED + lost)
        assert_never_slashed(case)
        assert case.verdict(LATER[0]) is Verdict.DISPUTED


@pytest.mark.parametrize(
    "outage",
    [(RESPOND_BY, RESPOND_BY + 1), (CLOSES - 1, CLOSES), (CLOSES, CLOSES + 1), (RESPOND_BY - 5, CLOSES + 50)],
)
def test_chain_outage_in_the_dispute_window_is_disputed_not_slashed(outage):
    case = silent()
    case.record_outage(*outage)
    assert_never_slashed(case)
    assert case.verdict(LATER[0]) is Verdict.DISPUTED


def test_an_outage_reported_after_the_window_still_blocks_the_claim():
    case = silent()
    assert case.verdict(CLOSES + 1) is Verdict.SLASHABLE
    case.record_outage(RESPOND_BY + 10, RESPOND_BY + 20)
    with pytest.raises(Rejected):
        case.claim(CAP, CLOSES + 2)


@pytest.mark.parametrize(
    "outage",
    [(ISSUED - 100, ISSUED), (CLOSES + 1, CLOSES + 100), (ISSUED, ISSUED + RESPOND_BY - ISSUED - MIN_RESPONSE)],
)
def test_an_outage_that_left_enough_time_is_no_excuse(outage):
    """Guard against the opposite error: an unrelated outage must not shield a silent provider."""
    case = silent()
    case.record_outage(*outage)
    assert case.verdict(CLOSES + 1) is Verdict.SLASHABLE


def test_overlap_counts_merged_intervals_once():
    assert overlap([(0, 10), (5, 15), (20, 30)], 0, 25) == 20
    assert overlap([(5, 6)], 6, 9) == 0 and overlap([], 0, 9) == 0


@pytest.mark.parametrize(
    "evidence",
    [
        {},
        {"command_signed_at": RESPOND_BY - 2 * MIN_RESPONSE},
        {"command_signed_at": RESPOND_BY - MIN_RESPONSE + 1, "command_anchored_at": RESPOND_BY - MIN_RESPONSE + 1},
        {"command_signed_at": RESPOND_BY - 2 * MIN_RESPONSE, "command_anchored_at": RESPOND_BY - MIN_RESPONSE + 1},
    ],
)
def test_repository_attribution_never_blames_a_silent_provider_for_a_controller_outage(evidence):
    """Repository check against `collateral.attribute`: no command, never anchored, or anchored too late."""
    for now, seen in product([RESPOND_BY, CLOSES, *LATER], [None, RESPOND_BY - 1, RESPOND_BY + 1]):
        cause = attribute(
            StepEvidence(RESPOND_BY, provider_seen_at=seen, **evidence),
            now=now,
            dispute_window_secs=WINDOW,
            min_response_secs=MIN_RESPONSE,
        )
        assert cause in (Cause.CONTROLLER_FAILURE, Cause.NETWORK_PARTITION)


# --- 5. undeterminable fault stays DISPUTED -----------------------------------------------------


def _answered_late() -> BondStep:
    case = silent()
    case.submit_ack(*ack(occurred_at=str(RESPOND_BY)), RESPOND_BY + 1)
    return case


def _outage_in_window() -> BondStep:
    case = silent()
    case.record_outage(RESPOND_BY + 1, RESPOND_BY + 2)
    return case


def _outage_before_deadline() -> BondStep:
    case = silent()
    case.record_outage(ISSUED, RESPOND_BY)
    return case


UNDETERMINABLE = {
    "answered late inside the window": _answered_late,
    "chain outage inside the window": _outage_in_window,
    "chain outage across the response period": _outage_before_deadline,
}


@pytest.mark.parametrize("name", UNDETERMINABLE)
def test_undeterminable_fault_stays_disputed_and_the_bond_stays_locked(name):
    """No passage of time, no further message and no repeated attempt turns a dispute into confiscation."""
    case = UNDETERMINABLE[name]()
    for now in LATER:
        assert case.verdict(now) is Verdict.DISPUTED
        before = frozen(case)
        for attempt in (lambda t=now: case.claim(CAP, t), lambda t=now: case.release(t)):
            with pytest.raises(Rejected):
                attempt()
        assert case == before
    try:
        case.submit_ack(*ack(occurred_at=str(RESPOND_BY - 1)), LATER[0])
    except Rejected:
        pass
    try:
        case.publish_command(*command(command_id=vectors.uid("retry")), LATER[0])
    except Rejected:
        pass
    assert case.verdict(LATER[-1]) is Verdict.DISPUTED
    assert (case.paid, case.returned, case.locked) == (0, 0, BOND)


def test_slashable_exactly_when_every_condition_of_the_approved_rule_holds():
    """Exhaustive grid, checked against the four conditions stated independently of the model's code path."""
    times = [None, ISSUED, RESPOND_BY - MIN_RESPONSE, RESPOND_BY - MIN_RESPONSE + 1, RESPOND_BY]
    acks = [None, RESPOND_BY - 1, RESPOND_BY, RESPOND_BY + 1, CLOSES, CLOSES + 1]
    outages = [None, (ISSUED - 9, ISSUED), (ISSUED, RESPOND_BY - MIN_RESPONSE + 1), (CLOSES, CLOSES + 1)]
    nows = [RESPOND_BY, CLOSES, CLOSES + 1, LATER[-1]]
    verdicts = set()
    for anchored, acked, outage, now in product(times, acks, outages, nows):
        case = step()
        if anchored is not None:
            case.publish_command(*command(), anchored)
            if acked is not None:
                case.submit_ack(*ack(occurred_at=str(min(acked, RESPOND_BY))), acked)
        if outage:
            case.record_outage(*outage)
        authenticated_and_published = anchored is not None
        sufficient_time = authenticated_and_published and RESPOND_BY - anchored >= MIN_RESPONSE
        window_expired = now > CLOSES
        silent_throughout = acked is None or acked > CLOSES
        chain_reachable = outage in (None, (ISSUED - 9, ISSUED))
        expected = sufficient_time and window_expired and silent_throughout and chain_reachable
        verdict = case.verdict(now)
        verdicts.add(verdict)
        assert (verdict is Verdict.SLASHABLE) == expected, (anchored, acked, outage, now, verdict)
        if anchored is not None and acked is not None and acked <= RESPOND_BY and sufficient_time:
            assert verdict is Verdict.CLEARED
    assert verdicts == set(Verdict)
