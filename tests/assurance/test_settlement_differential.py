"""Financial conservation: Python reference against the Rust reference, case by case.

The committed settlement vectors are 20-odd hand-picked cases. Here both
implementations settle the same randomly drawn and boundary terms, and every
result is also checked against the invariants of docs/settlement-terms.md stated
independently of either implementation.
"""

from __future__ import annotations

import random

from lifeboat_schema.settlement import MAX_BASE_UNITS, MAX_RATE, MAX_UNITS, U64_MAX, SettlementTerms, TermsError, settle

APPROVED = dict(
    escrow=50_000_000, rate=12_000, max_units=1_000, seller_comp=15_000_000, fee_rate=3_000, fee_cap=3_000_000
)
EDGES = [
    0,
    1,
    2,
    999,
    1_000,
    1_001,
    MAX_UNITS,
    MAX_UNITS + 1,
    MAX_RATE,
    MAX_RATE + 1,
    MAX_BASE_UNITS,
    MAX_BASE_UNITS + 1,
]
EDGES += [2**32, 2**53, 2**63 - 1, 2**63, U64_MAX]


def draw(rng: random.Random) -> dict:
    def pick(limit):
        return rng.choice(EDGES) if rng.random() < 0.3 else rng.randrange(0, limit + 1)

    if rng.random() < 0.5:  # around the approved terms, so most cases are valid
        terms = {k: max(0, v + rng.choice([-1, 0, 0, 1]) * rng.randrange(0, v // 2 + 2)) for k, v in APPROVED.items()}
    else:
        terms = dict(
            escrow=pick(MAX_BASE_UNITS),
            rate=pick(10**6),
            max_units=pick(10**6),
            seller_comp=pick(10**9),
            fee_rate=pick(10**6),
            fee_cap=pick(10**9),
        )
    accepted = rng.choice([0, 1, terms["max_units"], terms["max_units"] + 1, rng.randrange(0, terms["max_units"] + 2)])
    interrupted = rng.random() < 0.8
    resumed = rng.random() < 0.5
    return {**terms, "accepted": accepted, "interrupted": interrupted, "resumed": resumed}


def python_settle(case: dict):
    terms = SettlementTerms(**{k: case[k] for k in APPROVED})
    try:
        s = settle(terms, accepted=case["accepted"], interrupted=case["interrupted"], resumed=case["resumed"])
    except TermsError:
        return None
    return [s.provider, s.seller, s.fee, s.refund]


def check_invariants(case: dict, result: list[int]) -> None:
    provider, seller, fee, refund = result
    assert provider + seller + fee + refund == case["escrow"], "conservation"
    assert min(result) >= 0, "no negative payout"
    assert provider == case["accepted"] * case["rate"], "provider is paid for accepted units only"
    assert provider <= case["max_units"] * case["rate"], "provider cap"
    assert fee <= case["fee_cap"], "fee cap"
    if not case["resumed"]:
        assert fee == 0, "no fee unless the seller resumed in time"
    if case["accepted"] == 0:
        assert provider == 0 and fee == 0, "zero accepted units pay nothing"
    assert seller == (case["seller_comp"] if case["interrupted"] else 0), "seller compensation follows interruption"
    if not case["interrupted"]:
        assert refund == case["escrow"], "abort before interruption refunds in full"


def test_python_and_rust_settle_identically(rust_oracle):
    rng = random.Random(20261213)
    cases = [draw(rng) for _ in range(20_000)]
    cases = [c for c in cases if all(v <= U64_MAX for k, v in c.items() if k not in ("interrupted", "resumed"))]
    requests = [{"op": "settle", **{k: (v if isinstance(v, bool) else str(v)) for k, v in c.items()}} for c in cases]
    rust = [r.get("ok") and [int(x) for x in r["ok"]] for r in rust_oracle(requests)]
    python = [python_settle(c) for c in cases]
    disagreements = [(c, p, r) for c, p, r in zip(cases, python, rust, strict=True) if p != r]
    assert disagreements == []
    settled = [(c, p) for c, p in zip(cases, python, strict=True) if p is not None]
    assert len(settled) > 3_000 and len(cases) - len(settled) > 3_000, "both outcomes must be well represented"
    for case, result in settled:
        check_invariants(case, result)


def test_approved_paths_exhaustively():
    """Every accepted count from 0 to 1,000 under the approved terms, in all three outcome classes."""
    terms = SettlementTerms(**APPROVED)
    previous = None
    for accepted in range(0, 1_001):
        resumed = settle(terms, accepted=accepted, interrupted=True, resumed=True)
        late = settle(terms, accepted=accepted, interrupted=True, resumed=False)
        for s, was_resumed in ((resumed, True), (late, False)):
            case = {**APPROVED, "accepted": accepted, "interrupted": True, "resumed": was_resumed}
            check_invariants(case, [s.provider, s.seller, s.fee, s.refund])
        assert late.refund - resumed.refund == resumed.fee
        if previous is not None:
            assert resumed.provider - previous.provider == 12_000, "each unit is paid exactly once"
            assert resumed.refund < previous.refund
        previous = resumed
    assert (previous.provider, previous.seller, previous.fee, previous.refund) == (
        12_000_000,
        15_000_000,
        3_000_000,
        20_000_000,
    )
    partial = settle(terms, accepted=700, interrupted=True, resumed=True)
    assert (partial.provider, partial.seller, partial.fee, partial.refund) == (
        8_400_000,
        15_000_000,
        2_100_000,
        24_500_000,
    )
    never_resumed = settle(terms, accepted=700, interrupted=True, resumed=False)
    assert (never_resumed.provider, never_resumed.seller, never_resumed.fee, never_resumed.refund) == (
        8_400_000,
        15_000_000,
        0,
        26_600_000,
    )
    aborted = settle(terms, accepted=0, interrupted=False, resumed=False)
    assert (aborted.provider, aborted.seller, aborted.fee, aborted.refund) == (0, 0, 0, 50_000_000)
