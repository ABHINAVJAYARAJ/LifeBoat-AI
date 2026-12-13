import pytest
from hypothesis import given
from hypothesis import strategies as st
from lifeboat_schema.collateral import VERDICT, BondTerms, Cause, StepEvidence, Verdict, attribute, settle_bond
from lifeboat_schema.settlement import TermsError

DEMO = BondTerms(bond=25_000_000, buyer_cap=20_000_000, seller_cap=5_000_000, late_rate=1_000_000)
T, WINDOW, MIN = 1_000, 300, 30


def cause(now=T + WINDOW + 1, **evidence):
    return attribute(StepEvidence(respond_by=T, **evidence), now=now, dispute_window_secs=WINDOW, min_response_secs=MIN)


def test_missing_acknowledgement_alone_is_never_provider_default():
    assert cause() is Cause.CONTROLLER_FAILURE  # no signed command at all
    assert cause(command_signed_at=T - 10) is Cause.CONTROLLER_FAILURE  # issued too late to act on
    assert cause(command_signed_at=T - 60) is Cause.NETWORK_PARTITION  # issued, never provably delivered
    assert cause(command_signed_at=T - 60, command_anchored_at=T - 5) is Cause.NETWORK_PARTITION


def test_provider_default_needs_a_deliverable_command_a_closed_window_and_a_reachable_provider():
    delivered = {"command_signed_at": T - 60, "command_anchored_at": T - 40}
    assert cause(now=T + WINDOW, **delivered, provider_seen_at=T) is Cause.PENDING
    assert cause(**delivered, provider_seen_at=T - 40) is Cause.PROVIDER_DEFAULT
    assert cause(**delivered, provider_seen_at=T + WINDOW) is Cause.PROVIDER_DEFAULT
    # Silent throughout, or only seen outside the window: possibly cut off from controller and chain.
    assert cause(**delivered) is Cause.UNATTRIBUTED
    assert cause(**delivered, provider_seen_at=T - 41) is Cause.UNATTRIBUTED
    assert cause(**delivered, provider_seen_at=T + WINDOW + 1) is Cause.UNATTRIBUTED


def test_acknowledgement_timing():
    assert cause(ack_occurred_at=T - 1, ack_submitted_at=T) is Cause.NONE
    delivered = {"command_signed_at": T - 60, "command_anchored_at": T - 40}
    # Signed in time but received late: the signed time is the provider's own claim (Assurance ASR-14),
    # so it neither clears the provider nor proves a default.
    for landed in (T + 1, T + WINDOW):
        assert cause(ack_occurred_at=T - 1, ack_submitted_at=landed) is Cause.CONTROLLER_FAILURE
        assert cause(ack_occurred_at=T - 1, ack_submitted_at=landed, **delivered) is Cause.UNATTRIBUTED
    # Received only after the window closed: silence through the window, whatever the signed time says.
    late = dict(ack_occurred_at=T - 1, ack_submitted_at=T + WINDOW + 1)
    assert cause(**late) is Cause.CONTROLLER_FAILURE  # Assurance ASR-09
    assert cause(**late, **delivered) is Cause.UNATTRIBUTED
    assert cause(**late, **delivered, provider_seen_at=T) is Cause.PROVIDER_DEFAULT
    assert cause(ack_occurred_at=T + 1, ack_submitted_at=T + 2, **delivered) is Cause.PROVIDER_DEFAULT
    with pytest.raises(TermsError):
        cause(ack_occurred_at=T)


def test_demo_claims_with_funded_bond():
    D, N = Cause.PROVIDER_DEFAULT, Cause.NONE
    # Handover default, nothing delivered: seller's 15 reimbursed plus (0.020 - 0.012) x 1000 = 8, capped at 20.
    out = settle_bond(DEMO, funded=True, handover=D, resume=N, seller_comp_paid=15_000_000,
                      rate=12_000, replacement_rate=20_000, undelivered_units=1_000)  # fmt: skip
    assert (out.buyer, out.seller, out.returned) == (20_000_000, 0, 5_000_000)
    out = settle_bond(DEMO, funded=True, handover=D, resume=N, seller_comp_paid=15_000_000,
                      rate=12_000, replacement_rate=14_000, undelivered_units=300)  # fmt: skip
    assert (out.buyer, out.seller, out.returned) == (15_600_000, 0, 9_400_000)
    # Late resumption: 61 s is two started minutes; 10 minutes is capped at 5.
    assert settle_bond(DEMO, funded=True, handover=N, resume=D, late_secs=61).seller == 2_000_000
    assert settle_bond(DEMO, funded=True, handover=N, resume=D, late_secs=600).seller == 5_000_000
    assert settle_bond(DEMO, funded=True, handover=N, resume=N, late_secs=600).returned == 25_000_000


@pytest.mark.parametrize(
    "other",
    [
        Cause.UNATTRIBUTED,
        Cause.CONTROLLER_FAILURE,
        Cause.NETWORK_PARTITION,
        Cause.DELAYED_SUBMISSION,
        Cause.NONE,
    ],
)
def test_only_provider_default_opens_a_claim(other):
    out = settle_bond(DEMO, funded=True, handover=other, resume=other, seller_comp_paid=15_000_000,
                      rate=12_000, replacement_rate=20_000, undelivered_units=1_000, late_secs=600)  # fmt: skip
    # Nothing is paid; the bond goes back only when the provider is established not to be at fault.
    released = other in (Cause.NONE, Cause.CONTROLLER_FAILURE)
    assert (VERDICT[other] is Verdict.RELEASE) == released
    assert (out.buyer, out.seller) == (0, 0)
    assert (out.returned, out.held) == ((25_000_000, 0) if released else (0, 25_000_000))


def test_a_backdated_answer_never_gets_the_bond_back():
    """Assurance ASR-14: deadline 100, answered at 120 but signed 100. Fault is undetermined, so the bond is held."""
    delivered = dict(command_signed_at=50, command_anchored_at=50)
    kwargs = dict(dispute_window_secs=300, min_response_secs=10)
    for received, seen in ((101, None), (120, None), (400, None), (401, None), (120, 120)):
        e = StepEvidence(100, **delivered, ack_occurred_at=100, ack_submitted_at=received, provider_seen_at=seen)
        got = attribute(e, now=1000, **kwargs)
        assert VERDICT[got] in (Verdict.DISPUTED, Verdict.SLASH), received
        out = settle_bond(DEMO, funded=True, handover=got, resume=Cause.NONE, seller_comp_paid=15_000_000)
        assert out.returned == 0 or got is Cause.PROVIDER_DEFAULT
        assert out.total == 25_000_000
    # A default still pays its capped claim while an undetermined step holds the rest.
    out = settle_bond(DEMO, funded=True, handover=Cause.PROVIDER_DEFAULT, resume=Cause.UNATTRIBUTED,
                      seller_comp_paid=15_000_000)  # fmt: skip
    assert (out.buyer, out.seller, out.returned, out.held) == (15_000_000, 0, 0, 10_000_000)


def test_unfunded_bond_pays_nothing():
    D = Cause.PROVIDER_DEFAULT
    out = settle_bond(DEMO, funded=False, handover=D, resume=D, seller_comp_paid=15_000_000, late_secs=600)
    assert (out.buyer, out.seller, out.returned) == (0, 0, 0)
    none = BondTerms(0, 0, 0, 0)
    assert settle_bond(none, funded=True, handover=D, resume=D, seller_comp_paid=15_000_000).total == 0


def test_bond_must_cover_both_caps():
    with pytest.raises(TermsError):
        settle_bond(
            BondTerms(24_999_999, 20_000_000, 5_000_000, 1), funded=True, handover=Cause.NONE, resume=Cause.NONE
        )


amount = st.integers(0, 10**12)
SETTLED = [c for c in Cause if c is not Cause.PENDING]


@given(amount, amount, amount, st.integers(0, 10**9), st.sampled_from(SETTLED), st.sampled_from(SETTLED), amount,
       st.integers(0, 10**9), st.integers(0, 10**9), st.integers(0, 10**6), st.integers(0, 10**7))  # fmt: skip
def test_bond_conservation_and_caps(
    buyer_cap, seller_cap, slack, late_rate, handover, resume, comp, rate, repl, units, late
):
    terms = BondTerms(buyer_cap + seller_cap + slack, buyer_cap, seller_cap, late_rate)
    out = settle_bond(terms, funded=True, handover=handover, resume=resume, seller_comp_paid=comp, rate=rate,
                      replacement_rate=repl, undelivered_units=units, late_secs=late)  # fmt: skip
    assert out.total == terms.bond and out.returned >= 0
    assert out.buyer <= buyer_cap and out.seller <= seller_cap


@pytest.mark.parametrize("funded", [True, False])
@pytest.mark.parametrize("steps", [(Cause.PENDING, Cause.NONE), (Cause.NONE, Cause.PENDING)])
def test_bond_is_not_settled_while_a_dispute_window_is_open(steps, funded):
    with pytest.raises(TermsError):
        settle_bond(DEMO, funded=funded, handover=steps[0], resume=steps[1])


def test_late_answer_to_a_late_or_missing_command_is_not_provider_default():
    late = {"ack_occurred_at": T + 1, "ack_submitted_at": T + 1}
    assert cause(**late) is Cause.CONTROLLER_FAILURE
    assert cause(**late, command_signed_at=T - MIN + 1) is Cause.CONTROLLER_FAILURE
    assert cause(**late, command_signed_at=T - 60) is Cause.NETWORK_PARTITION
    assert cause(**late, command_signed_at=T - 60, command_anchored_at=T - MIN + 1) is Cause.NETWORK_PARTITION
    assert cause(**late, command_signed_at=T - 60, command_anchored_at=T - 40) is Cause.PROVIDER_DEFAULT


def test_acknowledgement_landing_after_the_window_needs_a_deliverable_command():
    """Assurance ASR-09 and ASR-14: an answer received after the window is silence, whatever its signed time."""
    late_landing = dict(ack_occurred_at=100, ack_submitted_at=500)
    kwargs = dict(now=1000, dispute_window_secs=300, min_response_secs=10)
    assert attribute(StepEvidence(100, **late_landing), **kwargs) is Cause.CONTROLLER_FAILURE
    assert attribute(StepEvidence(100, 50, None, **late_landing), **kwargs) is Cause.NETWORK_PARTITION
    assert attribute(StepEvidence(100, 50, 50, **late_landing), **kwargs) is Cause.UNATTRIBUTED
    reachable = StepEvidence(100, 50, 50, **late_landing, provider_seen_at=120)
    assert attribute(reachable, **kwargs) is Cause.PROVIDER_DEFAULT


def test_a_late_answer_is_a_default_only_after_the_dispute_window_expires():
    """Assurance ASR16-03: no claim is paid or projected while the window is still open."""
    late = StepEvidence(T, T - 60, T - 60, ack_occurred_at=T + 1, ack_submitted_at=T + 1)
    for now in (T + 1, T + 2, T + WINDOW):
        got = attribute(late, now=now, dispute_window_secs=WINDOW, min_response_secs=MIN)
        assert got is Cause.PENDING and VERDICT[got] is Verdict.PENDING
        with pytest.raises(TermsError):
            settle_bond(DEMO, funded=True, handover=got, resume=Cause.NONE, seller_comp_paid=15_000_000)
    got = attribute(late, now=T + WINDOW + 1, dispute_window_secs=WINDOW, min_response_secs=MIN)
    assert got is Cause.PROVIDER_DEFAULT
