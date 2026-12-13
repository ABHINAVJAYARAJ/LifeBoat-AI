import json

import pytest
from hypothesis import given
from hypothesis import strategies as st
from lifeboat_schema import vectors
from lifeboat_schema.settlement import MAX_BASE_UNITS, SettlementTerms, TermsError, settle

DOC = json.loads((vectors.VECTORS_DIR / "settlement_v1.json").read_text())
DEMO = SettlementTerms(**vectors.DEMO_TERMS)


@pytest.mark.parametrize("case", DOC["cases"], ids=lambda c: c["name"])
def test_settlement_case(case):
    terms = SettlementTerms(**{k: int(v) for k, v in case["terms"].items()})
    kwargs = dict(accepted=int(case["accepted"]), interrupted=case["interrupted"], resumed=case["resumed"])
    if case["expect"] == "error":
        with pytest.raises(TermsError):
            settle(terms, **kwargs)
        return
    out = settle(terms, **kwargs)
    assert {k: str(getattr(out, k)) for k in ("provider", "seller", "fee", "refund")} == case["expect"]
    assert out.total == terms.escrow


def test_approved_illustrative_paths():
    full = settle(DEMO, accepted=1000, interrupted=True, resumed=True)
    assert (full.provider, full.seller, full.fee, full.refund) == (12_000_000, 15_000_000, 3_000_000, 20_000_000)
    part = settle(DEMO, accepted=700, interrupted=True, resumed=True)
    assert (part.provider, part.seller, part.fee, part.refund) == (8_400_000, 15_000_000, 2_100_000, 24_500_000)
    none = settle(DEMO, accepted=0, interrupted=True, resumed=False)
    assert (none.provider, none.seller, none.fee, none.refund) == (0, 15_000_000, 0, 35_000_000)


@st.composite
def valid_terms(draw):
    rate = draw(st.integers(0, 10**9))
    max_units = draw(st.integers(0, 10**5))
    seller = draw(st.integers(0, 10**12))
    fee_rate = draw(st.integers(0, 10**9))
    fee_cap = draw(st.integers(0, 10**12))
    slack = draw(st.integers(0, 10**12))
    return SettlementTerms(rate * max_units + seller + fee_cap + slack, rate, max_units, seller, fee_rate, fee_cap)


@given(valid_terms(), st.data())
def test_conservation_and_bounds(terms, data):
    accepted = data.draw(st.integers(0, terms.max_units))
    interrupted = data.draw(st.booleans())
    resumed = data.draw(st.booleans()) if interrupted else False
    if not interrupted:
        accepted = 0
    out = settle(terms, accepted=accepted, interrupted=interrupted, resumed=resumed)
    assert out.total == terms.escrow
    assert min(out.provider, out.seller, out.fee, out.refund) >= 0
    assert out.provider == accepted * terms.rate <= terms.max_units * terms.rate
    assert out.seller == (terms.seller_comp if interrupted else 0)
    assert out.fee <= terms.fee_cap
    if accepted == 0:
        assert out.provider == 0 and out.fee == 0
    if not resumed:
        assert out.fee == 0


@given(valid_terms(), st.data())
def test_monotone_in_accepted(terms, data):
    a = data.draw(st.integers(0, terms.max_units))
    b = data.draw(st.integers(a, terms.max_units))
    resumed = data.draw(st.booleans())
    low = settle(terms, accepted=a, interrupted=True, resumed=resumed)
    high = settle(terms, accepted=b, interrupted=True, resumed=resumed)
    assert low.provider <= high.provider and low.fee <= high.fee and low.refund >= high.refund
    assert low.seller == high.seller


@pytest.mark.parametrize(
    "bad",
    [
        dict(escrow=-1),
        dict(rate=1.5),
        dict(max_units=True),
        dict(escrow=MAX_BASE_UNITS + 1),
        dict(max_units=10**9 + 1),
        dict(rate=10**9 + 1),
    ],
)
def test_invalid_terms_rejected(bad):
    with pytest.raises(TermsError):
        settle(SettlementTerms(**{**vectors.DEMO_TERMS, **bad}), accepted=0, interrupted=False, resumed=False)
