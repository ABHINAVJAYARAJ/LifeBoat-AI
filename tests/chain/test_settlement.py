"""Settlement paths on a real local validator, checked against SPL token
account balances read back from the node before and after."""

import random

from lifeboat_chain import Recipient, State
from lifeboat_chain import instructions as ix
from lifeboat_schema import settlement as reference

from .harness import BONDED, TOKEN, Deal

PARTIES = ("buyer", "provider", "seller", "fee")


def deltas(before, after):
    return {k: after[k] - before[k] for k in PARTIES}


def test_full_delivery_pays_12_15_3_and_refunds_20(world):
    deal = Deal.build(world)
    before = world.balances()
    deal.active()
    locked = world.balances(deal)
    assert locked["vault"] == 50 * TOKEN
    assert locked["buyer"] == before["buyer"] - 50 * TOKEN
    world.send(deal.meter_ixs(400))
    world.send(deal.meter_ixs(1000))
    world.send(deal.resume_ixs())
    deal.settle_and_pay()
    after = world.balances(deal)
    assert after["vault"] == 0
    assert deltas(before, after) == {
        "buyer": -30 * TOKEN,
        "provider": 12 * TOKEN,
        "seller": 15 * TOKEN,
        "fee": 3 * TOKEN,
    }
    state = deal.state()
    assert state.state is State.CLOSED
    assert state.remaining_locked == 0
    assert state.owed == state.paid == (12 * TOKEN, 15 * TOKEN, 3 * TOKEN, 20 * TOKEN)


def test_partial_delivery_of_700_pays_only_accepted_work(world):
    deal = Deal.build(world)
    before = world.balances()
    deal.active()
    world.send(deal.meter_ixs(700))
    world.send(deal.resume_ixs())
    # Below the cap, closing early needs both the buyer and the provider to sign.
    assert "TooEarly" in world.rejected(ix.settle(deal.address))
    assert "InvalidState" in world.rejected(deal.payout_ix(Recipient.PROVIDER))
    deal.settle_and_pay(buyer=True)
    after = world.balances(deal)
    assert after["vault"] == 0
    assert deltas(before, after) == {
        "buyer": -25_500_000,
        "provider": 8_400_000,
        "seller": 15 * TOKEN,
        "fee": 2_100_000,
    }


def test_release_by_provider_lease_revocation_then_zero_units(world):
    deal = Deal.build(world).funded()
    before = world.balances(deal)
    world.send(deal.release_ixs(by_provider=True))
    world.send(deal.resume_ixs())
    deal.settle_and_pay(buyer=True)
    after = world.balances(deal)
    # Interrupted with nothing accepted: seller is still owed, provider and fee get nothing.
    assert deltas(before, after) == {"buyer": 35 * TOKEN, "provider": 0, "seller": 15 * TOKEN, "fee": 0}
    assert after["vault"] == 0


def test_no_resumption_by_the_deadline_pays_no_platform_fee(world):
    deal = Deal.build(world, funding=14, handover=14, resume=15, expires=16, window=1)
    before = world.balances()
    deal.active()
    world.send(deal.meter_ixs(1000))
    # Nobody can settle while the seller may still resume in time.
    assert "TooEarly" in world.rejected(ix.settle(deal.address))
    world.wait_chain_time(deal.deadline("resume_deadline"))
    late = deal.resume_ixs(occurred_at=deal.deadline("resume_deadline") + 1)
    assert "MessageTimeInvalid" in world.rejected(late)
    world.wait_chain_time(deal.deadline("resume_deadline") + deal.window)
    assert "DeadlinePassed" in world.rejected(deal.resume_ixs(occurred_at=deal.deadline("resume_deadline")))
    deal.settle_and_pay()
    after = world.balances(deal)
    assert deltas(before, after) == {"buyer": -27 * TOKEN, "provider": 12 * TOKEN, "seller": 15 * TOKEN, "fee": 0}
    assert after["vault"] == 0


def test_refund_in_full_when_the_seller_was_never_interrupted(world):
    deal = Deal.build(world, funding=12, handover=12, resume=13, expires=14, window=1).funded()
    before = world.balances(deal)
    assert before["vault"] == 50 * TOKEN
    assert "TooEarly" in world.rejected(deal.refund_ix())
    world.wait_chain_time(deal.deadline("handover_deadline") + deal.window)
    # Too late to present a stop acknowledgement, so settle and refund cannot both win.
    assert "DeadlinePassed" in world.rejected(
        deal.release_ixs(
            occurred_at=deal.deadline("handover_deadline"), command={"issued_at": deal.deadline("handover_deadline")}
        )
    )
    world.send(deal.refund_ix())
    after = world.balances(deal)
    assert deltas(before, after) == {"buyer": 50 * TOKEN, "provider": 0, "seller": 0, "fee": 0}
    assert after["vault"] == 0
    assert deal.state().state is State.CLOSED
    assert "InvalidState" in world.rejected(deal.refund_ix())


def test_seller_can_waive_and_release_the_refund_early(world):
    deal = Deal.build(world).funded()
    before = world.balances()
    assert "TooEarly" in world.rejected(deal.refund_ix())
    world.send(deal.refund_ix(seller=True), [world.seller])
    assert world.balances()["buyer"] == before["buyer"] + 50 * TOKEN


def test_bond_sits_in_its_own_vault_and_returns_to_the_provider(world):
    deal = Deal.build(world, **BONDED)
    before = world.balances()
    deal.opened()
    # The buyer cannot fund an agreement whose promised collateral is absent.
    assert "BondNotFunded" in world.rejected(deal.fund_ix(), [world.buyer])
    deal.fund_bond()
    # A second deposit fails when the system programme refuses to re-create the bond vault.
    again = ix.fund_bond(world.provider.pubkey(), deal.address, world.tokens["provider"], world.mint)
    assert world.rejected(again, payer=world.provider) == "instruction 0: Custom(0)"
    deal.fund()
    locked = world.balances(deal)
    assert locked["vault"] == 50 * TOKEN and locked["bond_vault"] == 25 * TOKEN
    assert locked["provider"] == before["provider"] - 25 * TOKEN
    # The bond cannot leave while the agreement is live.
    assert "InvalidState" in world.rejected(deal_return_bond(deal))
    world.send(deal.release_ixs())
    world.send(deal.meter_ixs(1000))
    world.send(deal.resume_ixs())
    deal.settle_and_pay()
    mid = world.balances(deal)
    # Buyer money never touched the bond and the bond never paid a buyer-side obligation.
    assert mid["vault"] == 0 and mid["bond_vault"] == 25 * TOKEN
    world.send(deal_return_bond(deal))
    after = world.balances(deal)
    assert after["bond_vault"] == 0
    assert deltas(before, after) == {
        "buyer": -30 * TOKEN,
        "provider": 12 * TOKEN,
        "seller": 15 * TOKEN,
        "fee": 3 * TOKEN,
    }
    assert "BondNotApplicable" in world.rejected(deal_return_bond(deal))
    state = deal.state()
    assert state.bond_deposited == state.bond_returned == 25 * TOKEN


def deal_return_bond(deal, destination=None):
    w = deal.world
    return ix.return_bond(deal.address, destination or w.tokens["provider"], w.mint)


def test_bond_is_recoverable_when_the_buyer_never_funds(world):
    deal = Deal.build(world, funding=8, handover=9, resume=10, expires=11, window=1, **BONDED)
    before = world.balances()
    deal.opened()
    deal.fund_bond()
    assert "TooEarly" in world.rejected(deal.refund_ix())
    world.wait_chain_time(deal.deadline("funding_deadline"))
    assert "DeadlinePassed" in world.rejected(deal.fund_ix(), [world.buyer])
    world.send(deal.refund_ix())
    world.send(deal_return_bond(deal))
    assert world.balances() == before


def test_conservation_over_randomised_agreements(world):
    """Deposits equal payouts plus refunds plus what is still locked, at every
    step, and the on-chain split equals the shared Python reference."""
    rng = random.Random(20261213)
    for _ in range(6):
        max_units = rng.randint(1, 400)  # one receipt per unit, so keep the runs short
        rate = rng.randint(0, 20_000)
        fee_rate = rng.randint(0, 5_000)
        fee_cap = rng.randint(0, 4 * TOKEN)
        seller_comp = rng.randint(0, 20 * TOKEN)
        escrow = max_units * rate + seller_comp + fee_cap + rng.randint(0, 10 * TOKEN)
        bonded = rng.random() < 0.5
        deal = Deal.build(
            world,
            escrow_base_units=escrow,
            rate_base_units=rate,
            max_units=max_units,
            seller_comp_base_units=seller_comp,
            fee_rate_base_units=fee_rate,
            fee_cap_base_units=fee_cap,
            **(BONDED if bonded else {}),
        )
        start = world.balances()
        total = sum(start.values())
        deal.active()
        units, resumed = 0, rng.random() < 0.7
        for _ in range(rng.randint(0, 3)):
            if units == max_units:
                break
            units = rng.randint(units + 1, max_units)
            world.send(deal.meter_ixs(units))
            assert sum(world.balances(deal).values()) == total
        if resumed:
            world.send(deal.resume_ixs())
        # Without a resume nobody can settle before the resume deadline, so the money must still be locked.
        if not resumed:
            assert "TooEarly" in world.rejected(_mutual_settle(deal), [world.buyer, world.provider])
            snapshot = world.balances(deal)
            assert snapshot["vault"] == escrow and sum(snapshot.values()) == total
            continue
        world.send(_mutual_settle(deal), [world.buyer, world.provider])
        owed = deal.state().owed
        want = reference.settle(
            reference.SettlementTerms(
                escrow=escrow,
                rate=rate,
                max_units=max_units,
                seller_comp=seller_comp,
                fee_rate=fee_rate,
                fee_cap=fee_cap,
            ),
            accepted=units,
            interrupted=True,
            resumed=True,
        )
        assert owed == (want.provider, want.seller, want.fee, want.refund)
        assert sum(owed) == escrow
        order = [r for r in Recipient if owed[r]]
        rng.shuffle(order)
        for recipient in order:
            world.send(deal.payout_ix(recipient))
            state = deal.state()
            snapshot = world.balances(deal)
            assert snapshot["vault"] == state.remaining_locked
            assert sum(snapshot.values()) == total
        if bonded:
            world.send(deal_return_bond(deal))
        end = world.balances(deal)
        assert end["vault"] == 0 and end.get("bond_vault", 0) == 0
        assert deltas(start, end) == {
            "buyer": want.refund - escrow,
            "provider": want.provider,
            "seller": want.seller,
            "fee": want.fee,
        }


def _mutual_settle(deal):
    w = deal.world
    return ix.settle(deal.address, buyer=w.buyer.pubkey(), provider=w.provider.pubkey())
