"""`AgreementClient`: the lifecycle the controller's adapter drives, from signed evidence only."""

from __future__ import annotations

import uuid

import pytest
from lifeboat_chain import AgreementClient, MeteringStalled, Outcome, Recipient, State
from lifeboat_chain import instructions as ix
from solders.keypair import Keypair

from .harness import NETWORK_ID, TOKEN, Deal, raw_public


def signed_parties(world, deal):
    message = world.parties().message(
        int(NETWORK_ID),
        uuid.UUID(deal.terms["agreement_id"]).bytes,
        bytes.fromhex(deal.terms_hash),
        raw_public(world.controller),
    )
    return raw_public(world.controller), world.controller.sign(message), message


def test_client_runs_the_lifecycle_and_repeating_a_step_sends_nothing_new(world):
    deal = Deal.build(world, max_units=40, escrow_base_units=30 * TOKEN)
    relayer = Keypair()
    world.airdrop(relayer.pubkey(), 4_000_000_000)
    agreement = AgreementClient(world.client, deal.terms_bytes, world.mint, relayer)
    assert agreement.address == deal.address
    assert agreement.state() is None
    before = world.balances()

    opened = agreement.open(world.controller_keypair)
    assert opened.outcome is Outcome.CONFIRMED
    assert agreement.open(world.controller_keypair).signature == opened.signature
    assert agreement.bind_parties(signed_parties(world, deal)).outcome is Outcome.CONFIRMED
    assert agreement.confirm_party("seller", deal.consent(2, world.seller_key)).outcome is Outcome.CONFIRMED
    assert agreement.confirm_party("provider", deal.consent(3, world.provider_key)).outcome is Outcome.CONFIRMED
    assert agreement.confirm_party("enrolment", deal.enrolment(world.provider_key)).outcome is Outcome.CONFIRMED
    funded = agreement.fund(world.buyer, world.tokens["buyer"])
    assert funded.outcome is Outcome.CONFIRMED
    assert agreement.fund(world.buyer, world.tokens["buyer"]).signature == funded.signature
    assert agreement.state().state is State.FUNDED
    assert world.balances(deal)["vault"] == 30 * TOKEN

    assert agreement.accept_release(*deal.release()).outcome is Outcome.CONFIRMED
    receipts = {}

    def receipt(n):
        return receipts.setdefault(n, deal.receipt(n))

    assert agreement.meter_to(25, receipt)
    assert agreement.state().accepted_units == 25
    assert agreement.meter_to(25, receipt) == []  # already there: nothing is sent
    agreement.meter_to(40, receipt)
    assert agreement.state().accepted_units == 40
    with pytest.raises(MeteringStalled):  # receipt 41 exceeds the terms' cap and is refused
        agreement.meter_to(41, receipt, wait_secs=2)
    assert agreement.state().accepted_units == 40

    resume = deal.ack(
        5, 1, world.seller_worker, slot_id=deal.terms["future_slot_id"], lease_epoch=deal.terms["future_slot_epoch"]
    )
    assert agreement.confirm_resume(resume).outcome is Outcome.CONFIRMED
    assert agreement.settle().outcome is Outcome.CONFIRMED
    names = {Recipient.PROVIDER: "provider", Recipient.SELLER: "seller", Recipient.FEE: "fee"}
    owed = agreement.state().owed
    for recipient in Recipient:
        if owed[recipient]:
            paid = agreement.payout(recipient, world.tokens[names.get(recipient, "buyer")])
            assert paid.outcome is Outcome.CONFIRMED
    assert agreement.state().state is State.CLOSED
    after = world.balances(deal)
    assert after["vault"] == 0
    assert sum(after[n] - before[n] for n in ("buyer", "provider", "seller", "fee")) == 0
    assert after["provider"] - before["provider"] == 40 * int(deal.terms["rate_base_units"])

    lamports = world.rpc.lamports(relayer.pubkey())
    rent = world.rpc.lamports(ix.jobs_address(deal.address))
    closed = agreement.close_jobs()
    assert closed.outcome is Outcome.CONFIRMED
    assert world.rpc.lamports(relayer.pubkey()) == lamports + rent - 5000
    assert world.rpc.account_data(ix.jobs_address(deal.address)) is None


def test_a_refused_step_can_be_sent_again_and_partial_delivery_settles_early_with_both_signatures(world):
    deal = Deal.build(world, max_units=40, escrow_base_units=30 * TOKEN)
    agreement = AgreementClient(world.client, deal.terms_bytes, world.mint, world.payer)
    agreement.open(world.controller_keypair)

    # Funding before the parties are bound is refused; the same call works once they are.
    early = agreement.fund(world.buyer, world.tokens["buyer"])
    assert early.outcome is Outcome.FAILED
    assert agreement.state().state is State.DRAFT
    agreement.bind_parties(signed_parties(world, deal))
    agreement.confirm_party("seller", deal.consent(2, world.seller_key))
    agreement.confirm_party("provider", deal.consent(3, world.provider_key))
    agreement.confirm_party("enrolment", deal.enrolment(world.provider_key))
    funded = agreement.fund(world.buyer, world.tokens["buyer"])
    assert funded.outcome is Outcome.CONFIRMED
    assert funded.key == f"{deal.address}:fund#2"
    assert agreement.fund(world.buyer, world.tokens["buyer"]).signature == funded.signature
    assert world.balances(deal)["vault"] == 30 * TOKEN  # funded once

    agreement.accept_release(*deal.release())
    agreement.meter_to(25, deal.receipt)
    resume = deal.ack(
        5, 1, world.seller_worker, slot_id=deal.terms["future_slot_id"], lease_epoch=deal.terms["future_slot_epoch"]
    )
    agreement.confirm_resume(resume)

    # Below the cap and before expiry nobody can settle alone.
    assert agreement.settle().outcome is Outcome.FAILED
    assert agreement.state().state is State.ACTIVE
    settled = agreement.settle(buyer=world.buyer, provider=world.provider)
    assert settled.outcome is Outcome.CONFIRMED
    assert agreement.state().state is State.SETTLING
    assert agreement.state().owed[Recipient.PROVIDER] == 25 * int(deal.terms["rate_base_units"])
