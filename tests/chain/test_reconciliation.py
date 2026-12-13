"""The journalled client never signs a second transaction for an action whose
first transaction might still execute. Faults are injected between the client
and a real validator; the token balances show how often the action ran."""

import pytest
from lifeboat_chain import AgreementClient, EscrowClient, IntentConflict, Outcome, Rpc, RpcError, spl
from lifeboat_chain import instructions as ix
from solders.keypair import Keypair

from .harness import TOKEN, Deal


class FaultyRpc(Rpc):
    """Forwards to the real node, with switchable failures on the send path."""

    def __init__(self, url):
        super().__init__(url)
        self.lose_response = False
        self.drop_sends = False
        self.offline = False
        self.sent = 0
        self.height_offset = 0

    def call(self, method, *params):
        if self.offline:
            raise RpcError(f"{method}: node unreachable", unreachable=True)
        return super().call(method, *params)

    def send_raw(self, raw, *, skip_preflight=False):
        if self.drop_sends:
            raise RpcError("sendTransaction: node unreachable", unreachable=True)
        self.sent += 1
        signature = super().send_raw(raw, skip_preflight=skip_preflight)
        if self.lose_response:
            raise RpcError("sendTransaction: node unreachable", unreachable=True)
        return signature

    def block_height(self):
        return super().block_height() + self.height_offset


@pytest.fixture
def faulty(rpc, tmp_path):
    node = FaultyRpc(rpc.url)
    client = EscrowClient(node, tmp_path / "intents.sqlite3")
    yield node, client, tmp_path / "intents.sqlite3"
    client.close()


def transfer(world, amount=TOKEN):
    return [spl.transfer(world.tokens["buyer"], world.tokens["seller"], world.buyer.pubkey(), amount)]


def test_lost_response_is_reconciled_and_not_sent_as_a_new_transaction(world, faulty):
    node, client, _ = faulty
    before = world.balances()
    node.lose_response = True
    first = client.submit("pay-1", transfer(world), world.payer, [world.buyer])
    assert first.outcome is Outcome.CONFIRMED and first.attempts == 1
    node.lose_response = False
    again = client.submit("pay-1", transfer(world), world.payer, [world.buyer])
    assert again.signature == first.signature and again.attempts == 1
    assert world.balances()["seller"] == before["seller"] + TOKEN


def test_restart_with_an_unknown_outcome_resends_the_same_signed_bytes(world, faulty):
    node, client, journal = faulty
    before = world.balances()
    node.drop_sends = True
    pending = client.submit("pay-2", transfer(world), world.payer, [world.buyer], wait_secs=0.5)
    assert pending.outcome is Outcome.PENDING
    assert world.balances() == before
    client.close()
    # A new process: the journal, not memory, says what was signed.
    node.drop_sends = False
    restarted = EscrowClient(node, journal)
    try:
        done = restarted.submit("pay-2", transfer(world), world.payer, [world.buyer])
        assert done.outcome is Outcome.CONFIRMED
        assert done.signature == pending.signature and done.attempts == 1
        assert world.balances()["seller"] == before["seller"] + TOKEN
    finally:
        restarted.close()


def test_new_transaction_is_signed_only_after_the_old_one_can_no_longer_land(world, faulty):
    node, client, _ = faulty
    before = world.balances()
    node.drop_sends = True
    pending = client.submit("pay-3", transfer(world), world.payer, [world.buyer], wait_secs=0.5)
    assert pending.outcome is Outcome.PENDING
    # Still inside the blockhash lifetime: not expired, so no second signature.
    assert client.reconcile("pay-3").outcome is Outcome.PENDING
    # Report a height past lastValidBlockHeight: the old transaction is dead.
    node.height_offset = 1000
    assert client.reconcile("pay-3").outcome is Outcome.EXPIRED
    node.drop_sends = False
    node.height_offset = 0
    done = client.submit("pay-3", transfer(world), world.payer, [world.buyer])
    assert done.outcome is Outcome.CONFIRMED
    assert done.signature != pending.signature and done.attempts == 2
    assert world.balances()["seller"] == before["seller"] + TOKEN


def test_node_outage_leaves_the_intent_pending(world, faulty):
    node, client, _ = faulty
    node.drop_sends = True
    client.submit("pay-4", transfer(world), world.payer, [world.buyer], wait_secs=0.3)
    node.offline = True
    assert client.reconcile("pay-4", wait_secs=0.5).outcome is Outcome.PENDING


def test_rejected_transaction_is_recorded_failed_and_not_resent(world, faulty):
    node, client, _ = faulty
    before = world.balances()
    too_much = transfer(world, before["buyer"] + 1)
    failed = client.submit("pay-5", too_much, world.payer, [world.buyer])
    assert failed.outcome is Outcome.FAILED and failed.error
    sent = node.sent
    assert client.submit("pay-5", too_much, world.payer, [world.buyer]) == failed
    assert node.sent == sent
    assert world.balances() == before


def test_idempotency_key_cannot_be_reused_for_a_different_payment(world, faulty):
    _, client, _ = faulty
    client.submit("pay-6", transfer(world), world.payer, [world.buyer])
    with pytest.raises(IntentConflict):
        client.submit("pay-6", transfer(world, 2 * TOKEN), world.payer, [world.buyer])


def test_identical_payments_under_two_keys_are_two_transactions(world, faulty):
    _, client, _ = faulty
    before = world.balances()
    first = client.submit("pay-7a", transfer(world), world.payer, [world.buyer])
    second = client.submit("pay-7b", transfer(world), world.payer, [world.buyer])
    assert first.outcome is Outcome.CONFIRMED and second.outcome is Outcome.CONFIRMED
    assert first.signature != second.signature
    assert world.balances()["seller"] == before["seller"] + 2 * TOKEN


def test_second_client_on_the_same_journal_cannot_replace_a_claimed_intent(world, faulty):
    node, client, journal = faulty
    before = world.balances()
    node.drop_sends = True
    first = client.submit("pay-8", transfer(world), world.payer, [world.buyer], wait_secs=0)
    assert first.outcome is Outcome.PENDING
    node.drop_sends = False
    other = EscrowClient(Rpc(node.url), journal)
    try:
        landed = other.submit("pay-8", transfer(world), world.payer, [world.buyer])
    finally:
        other.close()
    assert landed.outcome is Outcome.CONFIRMED and landed.signature == first.signature
    assert world.balances()["seller"] == before["seller"] + TOKEN


def test_an_expired_attempt_can_be_replaced_with_different_signers_but_a_live_one_cannot(world, faulty):
    node, client, _ = faulty
    deal = Deal.build(world, max_units=40, escrow_base_units=30 * TOKEN)
    agreement = AgreementClient(client, deal.terms_bytes, world.mint, world.payer)
    node.drop_sends = True
    pending = agreement._submit(
        "open",
        ix.open_agreement(
            world.payer.pubkey(), world.mint, deal.terms_bytes, controller=world.controller_keypair.pubkey()
        ),
        [world.controller_keypair],
        wait_secs=0.5,
    )
    assert pending.outcome is Outcome.PENDING
    other = Keypair().pubkey()
    # The first transaction could still land: a different one is not signed.
    with pytest.raises(IntentConflict):
        agreement.open(world.controller_keypair, rent_recipient=other)
    node.height_offset = 1000  # past lastValidBlockHeight: it can no longer land
    assert client.reconcile(pending.key).outcome is Outcome.EXPIRED
    node.drop_sends = False
    node.height_offset = 0
    opened = agreement.open(world.controller_keypair, rent_recipient=other)
    assert opened.outcome is Outcome.CONFIRMED
    assert opened.key == f"{deal.address}:open#2"
    assert agreement.state().rent_recipient == other
