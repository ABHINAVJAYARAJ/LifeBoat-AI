"""Attacks the programme must refuse. Every case is a real transaction that
the local validator rejects; balances are read back to show nothing moved."""

import dataclasses
import time
import uuid

import pytest
from lifeboat_chain import Recipient, State
from lifeboat_chain import instructions as ix
from lifeboat_schema import wire
from solders.hash import Hash
from solders.instruction import AccountMeta, Instruction
from solders.keypair import Keypair
from solders.message import Message
from solders.pubkey import Pubkey
from solders.transaction import Transaction

from .harness import TOKEN, Deal, as_wire_key, raw_public, wire_key


@pytest.fixture(scope="module")
def live(world):
    """One funded, interrupted agreement with 100 units accepted, shared by the receipt attacks."""
    deal = Deal.build(world).active()
    world.send(deal.meter_ixs(100))
    return deal


def unchanged(deal, units=100):
    state = deal.state()
    assert state.accepted_units == units
    assert deal.world.rpc.token_balance(deal.vault) == 50 * TOKEN


# -- receipts ---------------------------------------------------------------


def test_replayed_receipt_is_rejected(world, live):
    signed = live.receipt(101)
    world.send(live.meter_raw(*signed))
    assert "ReplayedReceipt" in world.rejected(live.meter_raw(*signed))
    unchanged(live, 101)


def test_stale_sequence_and_decreasing_count_are_rejected(world, live):
    current = live.state()
    count, fresh = current.accepted_units, current.last_sequence + 1
    stale = live.receipt(count + 1, sequence=current.last_sequence)
    assert "ReplayedReceipt" in world.rejected(live.meter_raw(*stale))
    for units in (count - 1, count):
        lower = live.receipt(units, sequence=fresh)
        assert "CumulativeNotIncreasing" in world.rejected(live.meter_raw(*lower))
    unchanged(live, count)


def test_sequence_gap_and_cumulative_jump_are_rejected(world, live):
    """ASR13-04: each receipt is exactly the previous sequence and count plus one."""
    current = live.state()
    count, last = current.accepted_units, current.last_sequence
    cases = [
        (live.receipt(count + 1, sequence=last + 2), "SequenceGap"),
        (live.receipt(count + 1, sequence=last + 1000), "SequenceGap"),
        (live.receipt(count + 2, sequence=last + 1), "CumulativeGap"),
        (live.receipt(900, sequence=last + 1), "CumulativeGap"),
        (live.receipt(900, sequence=900), "SequenceGap"),
    ]
    for signed, error in cases:
        assert error in world.rejected(live.meter_raw(*signed)), error
    unchanged(live, count)


def test_out_of_order_replay_of_an_earlier_receipt_pays_nothing(world):
    deal = Deal.build(world).active()
    before = world.balances()
    deal.meter_to(299)
    earlier = deal.receipt(300)
    world.send(deal.meter_raw(*earlier))
    deal.meter_to(700)
    # The earlier receipt arrives again after later ones, twice.
    for _ in range(2):
        assert "ReplayedReceipt" in world.rejected(deal.meter_raw(*earlier))
    # Re-signed with the next sequence, the older count still adds nothing.
    resigned = deal.receipt(300, sequence=701)
    assert "CumulativeNotIncreasing" in world.rejected(deal.meter_raw(*resigned))
    assert deal.state().accepted_units == 700
    world.send(deal.resume_ixs())
    deal.settle_and_pay(buyer=True)
    after = world.balances()
    # Paid once for the accepted count: 700 x 0.012, not 700 + 300.
    assert after["provider"] - before["provider"] == 8_400_000
    assert after["buyer"] - before["buyer"] == 24_500_000


def test_a_job_id_is_accepted_once_per_agreement(world, live):
    """ASR13-05: a job cannot come back later, not only directly after itself."""
    first, second = str(uuid.uuid4()), str(uuid.uuid4())
    before = live.state().accepted_units
    world.send(live.meter_ixs(before + 1, job_id=first))
    assert "DuplicateJob" in world.rejected(live.meter_ixs(before + 2, job_id=first))
    world.send(live.meter_ixs(before + 2, job_id=second))
    for job in (first, second):
        assert "DuplicateJob" in world.rejected(live.meter_ixs(before + 3, job_id=job))
    # Every job accepted so far is still refused, including the very first.
    data = world.rpc.account_data(ix.jobs_address(live.address))
    count = int.from_bytes(data[8:16], "little")
    jobs = [data[16 + 16 * i : 32 + 16 * i] for i in range(count)]
    assert count == before + 2 and jobs == sorted(set(jobs))
    for job in (jobs[0], jobs[-1]):
        assert "DuplicateJob" in world.rejected(live.meter_ixs(before + 3, job_id=str(uuid.UUID(bytes=job))))
    unchanged(live, before + 2)


def test_the_job_ledger_of_another_agreement_cannot_be_substituted(world, live):
    other = Deal.build(world).active()
    before = live.state().accepted_units
    verify, accept = live.meter_raw(*live.receipt(before + 1))
    accounts = list(accept.accounts)
    accounts[2] = AccountMeta(ix.jobs_address(other.address), False, True)
    assert "ConstraintSeeds" in world.rejected([verify, Instruction(ix.PROGRAM_ID, accept.data, accounts)])
    unchanged(live, before)


@pytest.mark.parametrize(
    ("override", "error"),
    [
        ({"cumulative_accepted_units": 1001}, "OverCap"),
        ({"provider_id": str(uuid.uuid4())}, "PartyMismatch"),
        ({"buyer_id": str(uuid.uuid4())}, "PartyMismatch"),
        ({"slot_id": str(uuid.uuid4())}, "SlotMismatch"),
        ({"lease_epoch": 7}, "EpochMismatch"),  # the seller's fenced epoch
        ({"lease_epoch": 6}, "EpochMismatch"),
        # The top epoch would leave the seller no higher epoch to resume under.
        ({"lease_epoch": 2**64 - 1}, "EpochMismatch"),
        ({"agreement_id": str(uuid.uuid4())}, "AgreementMismatch"),
        ({"terms_hash": "ab" * 32}, "AgreementMismatch"),
        ({"program_id": "cd" * 32}, "AgreementMismatch"),
        ({"network_id": 1}, "AgreementMismatch"),
    ],
    ids=lambda v: next(iter(v)) + "=" + str(next(iter(v.values())))[:8] if isinstance(v, dict) else v,
)
def test_receipt_with_a_wrong_binding_is_rejected(world, live, override, error):
    before = live.state().accepted_units
    assert error in world.rejected(live.meter_raw(*live.receipt(before + 1, **override)))
    unchanged(live, before)


def test_expired_and_post_dated_receipts_are_rejected(world, live):
    now = world.rpc.chain_time()
    before = live.state().accepted_units
    expired = live.meter_ixs(before + 1, issued_at=now - 100, expires_at=now - 50)
    assert "MessageTimeInvalid" in world.rejected(expired)
    post_dated = live.meter_ixs(before + 1, issued_at=now + 500, expires_at=now + 600)
    assert "MessageTimeInvalid" in world.rejected(post_dated)
    unchanged(live, before)


def test_receipt_signed_by_another_key_is_rejected(world, live):
    before = live.state().accepted_units
    attacker = wire_key()
    # Honest about its own key, but that key is not the verifier in the terms.
    assert "UnauthorizedSigner" in world.rejected(live.meter_ixs(before + 1, key=attacker))
    # Claims to be the verifier inside the message while signing with its own key.
    forged = live.meter_ixs(before + 1, key=attacker, verifier_id=wire.public_key_hex(world.verifier))
    assert "UnauthorizedSigner" in world.rejected(forged)
    unchanged(live, before)


def test_forged_or_altered_signature_fails_in_the_ed25519_programme(world, live):
    before = live.state().accepted_units
    key, signature, message = live.receipt(before + 1)
    bad_signature = bytes([signature[0] ^ 1]) + signature[1:]
    error = world.rejected(live.meter_raw(key, bad_signature, message))
    assert error.startswith("instruction 0:"), error  # the native verification, before our programme runs
    # A genuine signature over 100 units does not cover a message altered to claim more.
    altered = bytearray(message)
    altered[230] ^= 0x40
    error = world.rejected(live.meter_raw(key, signature, bytes(altered)))
    assert error.startswith("instruction 0:"), error
    unchanged(live, before)


def test_receipt_without_a_verified_signature_instruction_is_rejected(world, live):
    before = live.state().accepted_units
    key, signature, message = live.receipt(before + 1)
    verify, accept = live.meter_raw(key, signature, message)
    assert "MissingSignatureInstruction" in world.rejected(accept)
    # The verification must be the instruction immediately before, not merely present.
    noop = Instruction(Pubkey.from_string("ComputeBudget111111111111111111111111111111"), bytes([2, 64, 13, 3, 0]), [])
    assert "MissingSignatureInstruction" in world.rejected([verify, noop, accept])
    unchanged(live, before)


def test_signature_instruction_that_points_at_other_bytes_is_rejected(world, live):
    """The native programme can verify data held in a different instruction.
    The escrow programme only reads the Ed25519 instruction's own data, so it
    must refuse a verification that looked elsewhere."""
    before = live.state().accepted_units
    key, signature, message = live.receipt(before + 1)
    genuine = ix.ed25519_verify(key, signature, message)
    decoy_message = bytearray(message)
    decoy_message[230] ^= 0x40  # a different cumulative count, never signed
    decoy = bytearray(ix.ed25519_verify(key, signature, bytes(decoy_message)).data)
    # Header words: sig offset, sig ix, key offset, key ix, msg offset, msg len, msg ix.
    for word in (1, 3, 6):
        decoy[2 + 2 * word : 4 + 2 * word] = (0).to_bytes(2, "little")  # read from instruction 0
    accept = Instruction(
        ix.PROGRAM_ID,
        live.meter_raw(key, signature, message)[1].data,
        live.meter_raw(key, signature, message)[1].accounts,
    )
    error = world.rejected([genuine, Instruction(ix.ED25519_PROGRAM_ID, bytes(decoy), []), accept])
    assert "MalformedSignatureInstruction" in error
    unchanged(live, before)


def test_meter_epoch_only_moves_forward_and_count_carries_over(world):
    deal = Deal.build(world).active()
    world.send(deal.meter_ixs(3, lease_epoch=8))
    # Failover: the replacement lease has a higher epoch and continues the count.
    world.send(deal.meter_ixs(5, lease_epoch=9))
    assert "EpochMismatch" in world.rejected(deal.meter_raw(*deal.receipt(6, lease_epoch=8)))
    restart = deal.receipt(1, sequence=6, lease_epoch=10)
    assert "CumulativeNotIncreasing" in world.rejected(deal.meter_raw(*restart))
    state = deal.state()
    assert (state.accepted_units, state.meter_epoch) == (5, 9)


def test_no_receipt_meters_after_the_seller_resumes_in_the_original_slot(world):
    """ASR13-03: the buyer's epoch 8 is fenced once the seller is back at epoch 9."""
    deal = Deal.build(world).active()
    world.send(deal.meter_ixs(100, lease_epoch=8))
    world.send(deal.resume_ixs(slot_id=deal.terms["current_slot_id"], lease_epoch=9))
    state = deal.state()
    assert state.slot_returned and state.meter_epoch == 9
    for epoch in (8, 9, 10):
        late = deal.receipt(101, lease_epoch=epoch)
        assert "SlotReturned" in world.rejected(deal.meter_raw(*late)), epoch
    assert deal.state().accepted_units == 100
    # A resume in the later slot leaves the buyer's lease on the original slot running.
    other = Deal.build(world).active()
    world.send(other.meter_ixs(1))
    world.send(other.resume_ixs())
    world.send(other.meter_ixs(2))
    assert other.state().accepted_units == 2


# -- acknowledgements ---------------------------------------------------------


def test_release_needs_the_right_signer_kind_slot_and_epoch(world):
    deal = Deal.build(world).funded()
    attacker = wire_key()
    cases = [
        (deal.release_ixs(key=attacker), "UnauthorizedSigner"),
        # The provider's key cannot sign the seller worker's stop, nor the reverse.
        (deal.release_ixs(key=world.provider_key), "UnauthorizedSigner"),
        (deal.release_ixs(by_provider=True, key=world.seller_worker), "UnauthorizedSigner"),
        (deal.release_ixs(kind=1), "WrongAckKind"),  # a checkpoint is not an interruption
        (deal.release_ixs(kind=5), "WrongAckKind"),
        (deal.release_ixs(role=2), "WrongAckKind"),
        (deal.release_ixs(slot_id=deal.terms["future_slot_id"]), "SlotMismatch"),
        (deal.release_ixs(lease_epoch=8), "EpochMismatch"),
        (deal.release_ixs(terms_hash="ee" * 32), "AgreementMismatch"),
        (deal.release_ixs(occurred_at=deal.deadline("handover_deadline") + 1), "MessageTimeInvalid"),
    ]
    for instructions, error in cases:
        assert error in world.rejected(instructions), error
    assert deal.state().state is State.FUNDED
    # No receipt or resume counts before the interruption is verified.
    assert "InvalidState" in world.rejected(deal.meter_ixs(1))
    assert "InvalidState" in world.rejected(deal.resume_ixs())
    assert "InvalidState" in world.rejected(ix.settle(deal.address))


def test_release_must_answer_a_command_signed_by_the_terms_controller(world):
    """ASR13-06: the seller's worker cannot create an interruption on its own."""
    deal = Deal.build(world).funded()
    before = world.balances(deal)
    funded_at = deal.state().funded_at
    now = world.rpc.chain_time()
    attacker = wire_key()
    other = Deal.build(world)
    cases = [
        # Signed by someone else, or naming the controller while signed by someone else.
        (deal.release_ixs(command={"key": attacker}), "UnauthorizedSigner"),
        (
            deal.release_ixs(command={"key": attacker, "signer_id": wire.public_key_hex(world.controller)}),
            "UnauthorizedSigner",
        ),
        # The seller's worker ordering its own stop.
        (deal.release_ixs(command={"key": world.seller_worker}), "UnauthorizedSigner"),
        # A command for another step, agreement or network.
        (deal.release_ixs(command={"command_id": str(uuid.uuid4())}), "CommandMismatch"),
        (deal.release_ixs(command={"kind": 3}), "CommandMismatch"),
        (deal.release_ixs(by_provider=True, command={"kind": 2}), "CommandMismatch"),
        (deal.release_ixs(command={"lease_epoch": 8}), "CommandMismatch"),
        (deal.release_ixs(command={"slot_id": deal.terms["future_slot_id"]}), "CommandMismatch"),
        (deal.release_ixs(command={"terms_hash": other.terms_hash}), "CommandMismatch"),
        (deal.release_ixs(command={"agreement_id": other.terms["agreement_id"]}), "CommandMismatch"),
        (deal.release_ixs(command={"network_id": 1}), "CommandMismatch"),
        # Backdated: an acknowledgement or a command from before the deposit, or an answer before its command.
        (deal.release_ixs(occurred_at=1, command={"issued_at": 1, "respond_by": 2}), "MessageTimeInvalid"),
        (deal.release_ixs(command={"issued_at": funded_at - 1}), "MessageTimeInvalid"),
        (deal.release_ixs(occurred_at=funded_at - 1), "MessageTimeInvalid"),
        (
            deal.release_ixs(occurred_at=now, command={"issued_at": now + 1, "respond_by": now + 9}),
            "MessageTimeInvalid",
        ),  # noqa: E501
        (deal.release_ixs(command={"issued_at": now, "respond_by": now}), "MessageTimeInvalid"),
        # An answer dated after the time the command allowed for it.
        (deal.release_ixs(occurred_at=now + 31, command={"respond_by": now + 30}), "MessageTimeInvalid"),
    ]
    for instructions, error in cases:
        assert error in world.rejected(instructions), error
    # An acknowledgement on its own, with no command before it.
    _, ack = deal.release()
    alone = [ix.ed25519_verify(*ack), ix.accept_release(deal.address, ack, ack)[-1]]
    assert "MissingSignatureInstruction" in world.rejected(alone)
    assert "MalformedMessage" in world.rejected(ix.accept_release(deal.address, ack, ack))
    state = deal.state()
    assert state.state is State.FUNDED and not state.interrupted
    assert world.balances(deal) == before
    world.send(deal.release_ixs())
    assert deal.state().interrupted_at >= funded_at


def test_backdated_stop_and_resume_take_nothing_once_the_deadlines_pass(world):
    """Assurance probe F6: after the buyer's deposit the seller's worker alone
    signs a backdated stop and resume and collects the compensation."""
    deal = Deal.build(world, funding=5, handover=6, resume=7, expires=8, window=2)
    before = world.balances()
    deal.funded()
    world.wait_chain_time(deal.deadline("handover_deadline") + 1)
    backdated = deal.release_ixs(occurred_at=1, subject_sha256="ab" * 32, command={"issued_at": 1, "respond_by": 2})
    assert "MessageTimeInvalid" in world.rejected(backdated)
    forged = deal.release_ixs(occurred_at=1, command={"key": world.seller_worker, "issued_at": 1, "respond_by": 2})
    assert "UnauthorizedSigner" in world.rejected(forged)
    assert "InvalidState" in world.rejected(deal.resume_ixs(occurred_at=1, subject_sha256="ab" * 32))
    world.wait_chain_time(deal.deadline("handover_deadline") + deal.window)
    world.send(deal.refund_ix())
    assert world.balances() == before


def test_stop_evidence_from_another_agreement_cannot_be_reused(world):
    first = Deal.build(world).funded()
    second = Deal.build(world).funded()
    signed = first.release()
    assert "AgreementMismatch" in world.rejected(ix.accept_release(second.address, *signed))
    # The first agreement's command does not authorise a stop of the second.
    crossed = (signed[0], second.ack(2, 1, world.seller_worker, command_id=str(uuid.uuid4())))
    assert "CommandMismatch" in world.rejected(ix.accept_release(second.address, *crossed))
    world.send(ix.accept_release(first.address, *signed))
    assert "InvalidState" in world.rejected(ix.accept_release(first.address, *signed))


def test_resume_needs_the_seller_worker_and_a_live_lease(world):
    deal = Deal.build(world).active()
    world.send(deal.meter_ixs(10, lease_epoch=9))
    cases = [
        (deal.resume_ixs(key=wire_key()), "UnauthorizedSigner"),
        (deal.resume_ixs(key=world.provider_key), "UnauthorizedSigner"),
        (deal.resume_ixs(kind=2), "WrongAckKind"),
        (deal.resume_ixs(slot_id=str(uuid.uuid4())), "SlotMismatch"),
        (deal.resume_ixs(lease_epoch=2), "EpochMismatch"),
        # Resuming from anything but the checkpoint the seller was stopped at earns no fee.
        (deal.resume_ixs(subject_sha256="44" * 32), "CheckpointMismatch"),
        # Back on the original slot only under an epoch newer than the buyer's lease.
        (deal.resume_ixs(slot_id=deal.terms["current_slot_id"], lease_epoch=9), "EpochMismatch"),
    ]
    for instructions, error in cases:
        assert error in world.rejected(instructions), error
    # A resume dated before the interruption it follows is refused.
    early = deal.resume_ixs(occurred_at=deal.state().interrupted_at - 1)
    assert "MessageTimeInvalid" in world.rejected(early)
    assert not deal.state().resumed
    world.send(deal.resume_ixs(slot_id=deal.terms["current_slot_id"], lease_epoch=10))
    assert deal.state().resumed
    assert "InvalidState" in world.rejected(deal.resume_ixs())


# -- wallets and keys bound by the controller ---------------------------------------


def test_funding_is_refused_until_every_declared_key_is_confirmed(world):
    deal = Deal.build(world)
    world.send(deal.open_ix())
    before = world.balances()
    # Nothing can be confirmed or funded before the controller has named the keys.
    assert "PartiesNotBound" in world.rejected(deal.seller_consent_ixs())
    assert "Unauthorized" in world.rejected(deal.fund_ix(), [world.buyer])
    world.send(deal.parties_ixs())
    assert "PartiesNotBound" in world.rejected(deal.fund_ix(), [world.buyer])
    world.send(deal.seller_consent_ixs())
    assert "PartiesNotBound" in world.rejected(deal.fund_ix(), [world.buyer])
    # The stop key can only be vouched for by a provider key that is itself confirmed.
    assert "PartiesNotBound" in world.rejected(deal.enrolment_ixs())
    world.send(deal.provider_consent_ixs())
    assert "PartiesNotBound" in world.rejected(deal.fund_ix(), [world.buyer])
    world.send(deal.enrolment_ixs())
    assert world.balances() == before
    deal.fund()
    assert deal.state().parties_bound
    # Confirmation is closed once money is in.
    assert "InvalidState" in world.rejected(deal.seller_consent_ixs())


def test_swapped_payout_wallet_cannot_be_confirmed_by_the_real_party(world):
    attacker = Keypair()
    for field in ("seller_wallet", "provider_wallet"):
        deal = Deal.build(world)
        deal.open(dataclasses.replace(world.parties(), **{field: attacker.pubkey()}))
        consent = deal.seller_consent_ixs() if field == "seller_wallet" else deal.provider_consent_ixs()
        assert "BindingMismatch" in world.rejected(consent), field
        if field == "provider_wallet":
            # The real provider's grant is not accepted for an agreement that names another provider key.
            assert "PartiesNotBound" in world.rejected(deal.enrolment_ixs())
        else:
            world.send(deal.provider_consent_ixs())
            world.send(deal.enrolment_ixs())
        before = world.balances()
        assert "PartiesNotBound" in world.rejected(deal.fund_ix(), [world.buyer])
        assert world.balances() == before


def test_swapped_stop_key_cannot_be_confirmed(world):
    attacker = wire_key()
    deal = Deal.build(world)
    deal.open(dataclasses.replace(world.parties(), seller_ack_key=Pubkey.from_bytes(raw_public(attacker))))
    world.send(deal.seller_consent_ixs())
    world.send(deal.provider_consent_ixs())
    # The provider's grant names the genuine worker key, not the swapped one.
    assert "BindingMismatch" in world.rejected(deal.enrolment_ixs())
    # A grant for the swapped key signed by anyone but the provider is refused.
    self_issued = deal.enrolment_ixs(key=attacker, worker_id=wire.public_key_hex(attacker))
    assert "UnauthorizedSigner" in world.rejected(self_issued)
    assert "PartiesNotBound" in world.rejected(deal.fund_ix(), [world.buyer])


def test_consent_and_grant_must_be_for_this_agreement_role_and_time(world):
    deal = Deal.build(world)
    other = Deal.build(world)
    deal.open()
    now = world.rpc.chain_time()
    cases = [
        (ix.confirm_party(deal.address, *other.consent(2, world.seller_key)), "AgreementMismatch"),
        (deal.seller_consent_ixs(expires_at=now - 1), "MessageTimeInvalid"),
        # A consent that lapses inside the funding window could be used after it expired.
        (deal.seller_consent_ixs(expires_at=int(deal.terms["funding_deadline"]) - 1), "MessageTimeInvalid"),
        (deal.seller_consent_ixs(party_id=deal.terms["provider_id"]), "PartyMismatch"),
        (deal.seller_consent_ixs(role=1), "WrongAckKind"),  # a buyer consent binds nothing
        # The seller's key cannot stand in as the provider, and the reverse.
        (deal.provider_consent_ixs(key=world.seller_key), "BindingMismatch"),
        (deal.seller_consent_ixs(key=world.provider_key), "BindingMismatch"),
    ]
    for instructions, error in cases:
        assert error in world.rejected(instructions), error
    world.send(deal.provider_consent_ixs())
    grants = [
        (deal.enrolment_ixs(expires_at=now - 1), "MessageTimeInvalid"),
        (deal.enrolment_ixs(not_before=now + 600), "MessageTimeInvalid"),
        (deal.enrolment_ixs(provider_id=str(uuid.uuid4())), "PartyMismatch"),
        (deal.enrolment_ixs(key=world.seller_key), "UnauthorizedSigner"),
    ]
    for instructions, error in grants:
        assert error in world.rejected(instructions), error
    assert not deal.state().parties_bound


def test_only_the_terms_controller_can_name_the_party_keys(world):
    """ASR13-01: a buyer cannot declare its own keys as seller, provider and stop key."""
    fake_seller, fake_provider, fake_worker = Keypair(), Keypair(), wire_key()
    fakes = dataclasses.replace(
        world.parties(),
        seller_wallet=fake_seller.pubkey(),
        provider_wallet=fake_provider.pubkey(),
        seller_ack_key=Pubkey.from_bytes(raw_public(fake_worker)),
    )
    buyer_key = as_wire_key(world.buyer)
    deal = Deal.build(world)
    other = Deal.build(world)
    world.send(deal.open_ix())
    before = world.balances()
    cases = [
        # Signed by the buyer, as itself or claiming to be the controller.
        (deal.parties_ixs(fakes, key=buyer_key), "UnauthorizedSigner"),
        (deal.parties_ixs(fakes, key=buyer_key, signer_id=wire.public_key_hex(world.controller)), "UnauthorizedSigner"),
        # The controller's binding for other terms, another agreement, network or programme build.
        (deal.parties_ixs(terms_hash=other.terms_hash), "AgreementMismatch"),
        (deal.parties_ixs(agreement_id=other.terms["agreement_id"]), "AgreementMismatch"),
        (deal.parties_ixs(network_id="1"), "AgreementMismatch"),
    ]
    for instructions, error in cases:
        assert error in world.rejected(instructions), error
    # The buyer's own consents and grant for the fake keys bind nothing.
    for forged in (
        deal.seller_consent_ixs(key=as_wire_key(fake_seller)),
        deal.provider_consent_ixs(key=as_wire_key(fake_provider)),
        deal.enrolment_ixs(key=as_wire_key(fake_provider), worker_id=wire.public_key_hex(fake_worker)),
    ):
        assert "PartiesNotBound" in world.rejected(forged)
    assert not deal.state().parties_bound
    world.send(deal.parties_ixs())
    # The binding is made once; the controller's keys stand and the fakes are refused.
    assert "InvalidState" in world.rejected(deal.parties_ixs(fakes))
    assert "BindingMismatch" in world.rejected(deal.seller_consent_ixs(key=as_wire_key(fake_seller)))
    assert "BindingMismatch" in world.rejected(deal.provider_consent_ixs(key=as_wire_key(fake_provider)))
    state = deal.state()
    assert (state.buyer_wallet, state.seller_wallet, state.provider_wallet) == (
        world.buyer.pubkey(),
        world.seller.pubkey(),
        world.provider.pubkey(),
    )
    assert world.balances() == before


def test_only_the_buyer_the_controller_named_can_fund(world):
    stranger = Keypair()
    world.airdrop(stranger.pubkey())
    token = world.token_account(stranger.pubkey(), world.mint)
    world.mint_to(token, 50 * TOKEN, world.mint)
    deal = Deal.build(world).opened()
    assert "Unauthorized" in world.rejected(ix.fund(stranger.pubkey(), deal.address, token, world.mint), [stranger])
    assert world.rpc.token_balance(token) == 50 * TOKEN


def test_fee_wallet_comes_from_the_config_only_the_upgrade_authority_sets(world):
    attacker = Keypair()
    world.airdrop(attacker.pubkey())
    error = world.rejected(ix.configure(attacker.pubkey(), attacker.pubkey()), payer=attacker)
    assert "ConfigAuthority" in error
    deal = Deal.build(world)
    deal.open()
    assert deal.state().fee_wallet == world.fee.pubkey()


# -- terms, mints and accounts -------------------------------------------------


def test_open_rejects_terms_for_another_programme_mint_or_with_bad_numbers(world):
    other_mint = world.new_mint()
    cases = [
        (Deal.build(world).open_ix(mint=other_mint), "TermsBindingMismatch"),
        (Deal.build(world, program_id="ab" * 32).open_ix(), "TermsBindingMismatch"),
        # Terms written for Devnet cannot open an agreement on the local build.
        (Deal.build(world, network_id="1").open_ix(), "TermsBindingMismatch"),
        # Worst case 12 + 15 + 3 = 30 tokens must fit in the escrow.
        (Deal.build(world, escrow_base_units=30 * TOKEN - 1).open_ix(), "TermsOutOfBounds"),
        (Deal.build(world, rate_base_units=2**63, max_units=4).open_ix(), "TermsOutOfBounds"),
        (Deal.build(world, escrow_base_units=2**64 - 1).open_ix(), "TermsOutOfBounds"),
        # More units than the job ledger can ever hold.
        (Deal.build(world, max_units=600_001, rate_base_units=1).open_ix(), "TermsOutOfBounds"),
        # A bond must cover both claim caps.
        (
            Deal.build(
                world,
                bond_base_units=24 * TOKEN,
                buyer_claim_cap_base_units=20 * TOKEN,
                seller_claim_cap_base_units=5 * TOKEN,
            ).open_ix(),
            "TermsOutOfBounds",
        ),
        (Deal.build(world, funding=-5).open_ix(), "TermsDeadlines"),
        (Deal.build(world, handover=100, resume=50).open_ix(), "TermsDeadlines"),
        (Deal.build(world).open_ix(terms=Deal.build(world).terms_bytes[:-1]), "MalformedTerms"),
    ]
    for instruction, error in cases:
        assert error in world.rejected(instruction), error


def test_the_same_terms_cannot_be_opened_twice_by_anyone(world):
    """ASR13-02: the agreement address comes from the terms hash alone, so
    signed evidence for these terms has exactly one agreement to land in."""
    deal = Deal.build(world).active()
    world.send(deal.meter_ixs(2))
    attacker = Keypair()
    world.airdrop(attacker.pubkey())
    assert world.rejected(deal.open_ix()) == "instruction 0: Custom(0)"
    clone = deal.open_ix(payer=attacker.pubkey())
    assert world.rejected(clone, payer=attacker) == "instruction 0: Custom(0)"
    # Terms that differ in any byte are another agreement, and its evidence does not cross over.
    twin = Deal.build(world, window=301, agreement_id=deal.terms["agreement_id"]).funded()
    assert twin.address != deal.address
    assert "AgreementMismatch" in world.rejected(ix.accept_release(twin.address, *deal.release()))
    world.send(twin.release_ixs())
    assert "AgreementMismatch" in world.rejected(twin.meter_raw(*deal.receipt(1)))
    assert twin.state().accepted_units == 0


def test_wrong_mint_and_token_2022_accounts_are_rejected(world):
    deal = Deal.build(world).opened()
    other_mint = world.new_mint()
    other_token = world.token_account(world.buyer.pubkey(), other_mint)
    world.mint_to(other_token, 100 * TOKEN, other_mint)
    before = world.balances()
    # Paying from an account of another mint, with either mint passed.
    wrong_source = ix.fund(world.buyer.pubkey(), deal.address, other_token, world.mint)
    assert "ConstraintTokenMint" in world.rejected(wrong_source, [world.buyer])
    wrong_mint = ix.fund(world.buyer.pubkey(), deal.address, other_token, other_mint)
    assert "ConstraintAddress" in world.rejected(wrong_mint, [world.buyer])
    # A Token-2022 mint is not the legacy SPL Token mint the programme accepts.
    mint_2022 = world.new_mint(ix.TOKEN_2022_PROGRAM_ID)
    error = world.rejected(Deal.build(world, mint=bytes(mint_2022).hex()).open_ix(mint=mint_2022))
    assert "AccountOwnedByWrongProgram" in error
    assert world.balances() == before
    assert world.rpc.token_balance(other_token) == 100 * TOKEN


def test_only_the_buyer_can_fund_and_only_from_a_signature(world):
    deal = Deal.build(world).opened()
    attacker = Keypair()
    world.airdrop(attacker.pubkey())
    # Someone else naming themselves as buyer derives a different agreement address.
    forged = ix.fund(attacker.pubkey(), deal.address, world.tokens["buyer"], world.mint)
    assert "Unauthorized" in world.rejected(forged, [attacker])
    unsigned = deal.fund_ix()
    unsigned = Instruction(
        unsigned.program_id, unsigned.data, [AccountMeta(m.pubkey, False, m.is_writable) for m in unsigned.accounts]
    )
    assert "AccountNotSigner" in world.rejected(unsigned)
    assert deal.state().state is State.DRAFT


def test_payout_goes_only_to_the_recorded_wallets_and_only_once(world):
    deal = Deal.build(world).active()
    world.send(deal.meter_ixs(1000))
    world.send(deal.resume_ixs())
    world.send(ix.settle(deal.address))
    attacker = Keypair()
    attacker_token = world.token_account(attacker.pubkey())
    before = world.balances(deal)
    for recipient in Recipient:
        assert "WrongRecipient" in world.rejected(deal.payout_ix(recipient, attacker_token))
    # The seller's share cannot be redirected to the provider's own account either.
    assert "WrongRecipient" in world.rejected(deal.payout_ix(Recipient.SELLER, world.tokens["provider"]))
    assert world.balances(deal) == before
    assert world.rpc.token_balance(attacker_token) == 0
    for recipient in Recipient:
        world.send(deal.payout_ix(recipient))
        closed = deal.state().state is State.CLOSED
        assert ("InvalidState" if closed else "AlreadyPaid") in world.rejected(deal.payout_ix(recipient))
    assert "InvalidState" in world.rejected(deal.payout_ix(Recipient.PROVIDER))
    assert "InvalidState" in world.rejected(ix.settle(deal.address))
    assert "InvalidState" in world.rejected(deal.refund_ix())
    assert world.rpc.token_balance(deal.vault) == 0


def test_vault_of_another_agreement_cannot_be_drained(world):
    victim = Deal.build(world).funded()
    deal = Deal.build(world).active()
    world.send(deal.meter_ixs(1000))
    world.send(deal.resume_ixs())
    world.send(ix.settle(deal.address))
    pay = deal.payout_ix(Recipient.PROVIDER)
    accounts = list(pay.accounts)
    accounts[1] = AccountMeta(victim.vault, False, True)
    assert "ConstraintSeeds" in world.rejected(Instruction(pay.program_id, pay.data, accounts))
    assert world.rpc.token_balance(victim.vault) == 50 * TOKEN


def test_refund_and_settlement_cannot_both_happen(world):
    deal = Deal.build(world).active()
    before = world.rpc.token_balance(deal.vault)
    # Once the interruption is verified the full-refund path is closed, even with the seller's signature.
    assert "InvalidState" in world.rejected(deal.refund_ix())
    assert "InvalidState" in world.rejected(deal.refund_ix(seller=True), [world.seller])
    assert world.rpc.token_balance(deal.vault) == before
    refunded = Deal.build(world).funded()
    world.send(refunded.refund_ix(seller=True), [world.seller])
    assert "InvalidState" in world.rejected(refunded.release_ixs())
    assert "InvalidState" in world.rejected(ix.settle(refunded.address))
    assert "InvalidState" in world.rejected(refunded.payout_ix(Recipient.SELLER))


def test_refund_cannot_be_sent_to_someone_else(world):
    deal = Deal.build(world).funded()
    assert "WrongRecipient" in world.rejected(
        deal.refund_ix(seller=True, buyer_token=world.tokens["seller"]), [world.seller]
    )
    attacker = Keypair()
    world.airdrop(attacker.pubkey())
    # A stranger's signature in the seller slot waives nothing.
    forged = ix.expire_refund(deal.address, world.tokens["buyer"], world.mint, seller=attacker.pubkey())
    assert "TooEarly" in world.rejected(forged, [attacker])
    assert world.rpc.token_balance(deal.vault) == 50 * TOKEN


def test_early_settlement_needs_both_buyer_and_provider(world):
    deal = Deal.build(world).active()
    world.send(deal.meter_ixs(700))
    world.send(deal.resume_ixs())
    attacker = Keypair()
    world.airdrop(attacker.pubkey())
    w = world
    attempts = [
        (ix.settle(deal.address), []),
        (ix.settle(deal.address, buyer=w.buyer.pubkey()), [w.buyer]),
        (ix.settle(deal.address, provider=w.provider.pubkey()), [w.provider]),
        (ix.settle(deal.address, buyer=attacker.pubkey(), provider=w.provider.pubkey()), [attacker, w.provider]),
        (ix.settle(deal.address, buyer=w.provider.pubkey(), provider=w.buyer.pubkey()), [w.provider, w.buyer]),
    ]
    for instruction, signers in attempts:
        assert "TooEarly" in world.rejected(instruction, signers)
    assert deal.state().state is State.ACTIVE


def _race(world, instructions_a, instructions_b):
    """Send two conflicting transactions back to back without simulation and
    return how many of them the cluster executed successfully."""
    blockhash = Hash.from_string(world.rpc.latest_blockhash()[0])
    payers = [world.payer, world.buyer]
    signatures = []
    raws = []
    for payer, instructions in zip(payers, (instructions_a, instructions_b), strict=True):
        message = Message.new_with_blockhash(list(instructions), payer.pubkey(), blockhash)
        transaction = Transaction([payer], message, blockhash)
        signatures.append(str(transaction.signatures[0]))
        raws.append(bytes(transaction))
    for raw in raws:
        world.rpc.send_raw(raw, skip_preflight=True)
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        statuses = [world.rpc.signature_status(s) for s in signatures]
        if all(s and s.get("confirmationStatus") in ("confirmed", "finalized") for s in statuses):
            return sum(1 for s in statuses if s["err"] is None)
        time.sleep(0.2)
    raise AssertionError("race transactions were not confirmed")


def test_concurrent_duplicate_payouts_pay_once(world):
    deal = Deal.build(world).active()
    world.send(deal.meter_ixs(1000))
    world.send(deal.resume_ixs())
    world.send(ix.settle(deal.address))
    before = world.balances(deal)
    assert _race(world, [deal.payout_ix(Recipient.SELLER)], [deal.payout_ix(Recipient.SELLER)]) == 1
    after = world.balances(deal)
    assert after["seller"] - before["seller"] == 15 * TOKEN
    assert before["vault"] - after["vault"] == 15 * TOKEN


def test_concurrent_release_and_refund_have_one_winner(world):
    deal = Deal.build(world, funding=10, handover=10, resume=40, expires=50, window=4).funded()
    signed = deal.release(occurred_at=deal.deadline("handover_deadline"))
    world.wait_chain_time(deal.deadline("handover_deadline") + deal.window)
    before = world.balances(deal)
    # Past the window only the refund is valid; submit both at once anyway.
    assert _race(world, ix.accept_release(deal.address, *signed), [deal.refund_ix()]) == 1
    after = world.balances(deal)
    assert after["vault"] == 0 and after["buyer"] - before["buyer"] == 50 * TOKEN
    assert deal.state().state is State.CLOSED


# -- strictness of the validator's Ed25519 verification ------------------------

GROUP_ORDER = 2**252 + 27742317777372353535851937790883648493


def test_validator_rejects_non_canonical_ed25519_signatures(world, live):
    """The programme relies on the validator's native Ed25519 programme. These
    are the two classic malleability cases; both must fail there."""
    before = live.state().accepted_units
    key, signature, message = live.receipt(before + 1)
    # S + L verifies under a lax implementation and yields a second valid-looking signature.
    s = int.from_bytes(signature[32:], "little") + GROUP_ORDER
    malleated = signature[:32] + s.to_bytes(32, "little")
    error = world.rejected(live.meter_raw(key, malleated, message))
    assert error.startswith("instruction 0:"), error
    # A small-order public key with R = identity and S = 0 "signs" every message
    # under cofactorless, non-strict verification.
    identity = (1).to_bytes(32, "little")
    error = world.rejected(ix.ed25519_verify(identity, identity + bytes(32), message))
    assert error.startswith("instruction 0:"), error
    unchanged(live, before)


def test_job_ledger_rent_is_reclaimed_only_after_the_agreement_closes(world):
    deal = Deal.build(world, max_units=6, escrow_base_units=30 * TOKEN).active()
    jobs = ix.jobs_address(deal.address)
    opener = world.payer.pubkey()  # also the rent recipient: open_ix names the payer by default
    close = ix.close_jobs(deal.address, opener)
    assert "InvalidState" in world.rejected(close)
    world.send(deal.meter_ixs(6))
    world.send(deal.resume_ixs())
    assert "InvalidState" in world.rejected(close)
    world.send(ix.settle(deal.address))
    # Settling is not Closed: payouts are still outstanding.
    assert "InvalidState" in world.rejected(close)
    for recipient in Recipient:
        if deal.state().owed[recipient]:
            world.send(deal.payout_ix(recipient))
    assert deal.state().state is State.CLOSED
    rent = world.rpc.lamports(jobs)
    assert rent == world.rpc.rent_exempt_minimum(16 + 6 * 16)
    # The rent goes to the wallet that opened the agreement, whoever submits the close.
    stranger = Keypair()
    world.airdrop(stranger.pubkey())
    assert "WrongRecipient" in world.rejected(ix.close_jobs(deal.address, stranger.pubkey()), payer=stranger)
    target = Keypair().pubkey()
    assert "WrongRecipient" in world.rejected(ix.close_jobs(deal.address, target))
    before = world.rpc.lamports(opener)
    world.send(close, payer=stranger)
    assert world.rpc.lamports(opener) == before + rent
    assert world.rpc.account_data(jobs) is None
    # Closed for good: no second close, no reopening of the same terms, no metering.
    assert world.rejected(close, payer=stranger)
    assert world.rejected(deal.open_ix()) == "instruction 0: Custom(0)"
    assert "InvalidState" in world.rejected(deal.meter_raw(*deal.receipt(7)))
    assert deal.state().state is State.CLOSED


def test_only_the_controller_can_open_and_it_names_who_gets_the_job_rent(world):
    """ASR13-D1: a stranger cannot open the terms first and collect the
    relayer's job-id rent; the rent goes to the wallet named in the
    controller-signed open."""
    stranger, relayer = Keypair(), Keypair()
    world.airdrop(stranger.pubkey())
    world.airdrop(relayer.pubkey(), 4_000_000_000)
    deal = Deal.build(world, max_units=6, escrow_base_units=30 * TOKEN)
    # The stranger signs as "controller" with its own key: not the terms' controller.
    forged = ix.open_agreement(
        stranger.pubkey(), world.mint, deal.terms_bytes, controller=stranger.pubkey(), rent_recipient=stranger.pubkey()
    )
    assert "UnauthorizedSigner" in world.rejected(forged, payer=stranger)
    # The stranger names the real controller but has no signature from it.
    unsigned = deal.open_ix(payer=stranger.pubkey(), rent_recipient=stranger.pubkey())
    accounts = [
        AccountMeta(m.pubkey, False, m.is_writable) if m.pubkey == world.controller_keypair.pubkey() else m
        for m in unsigned.accounts
    ]
    assert world.rejected(Instruction(unsigned.program_id, unsigned.data, accounts), payer=stranger)
    assert world.rpc.account_data(deal.address) is None

    # The programme's own accounts cannot be the recipient: the rent would be stuck there.
    for own in (ix.jobs_address(deal.address), deal.address, ix.vault_address(deal.address)):
        assert "WrongRecipient" in world.rejected(deal.open_ix(rent_recipient=own))
    # The controller-signed open names the relayer; the opener is another wallet.
    world.send(deal.open_ix(rent_recipient=relayer.pubkey()))
    world.send(deal.parties_ixs())
    deal.bind()
    if int(deal.terms["bond_base_units"]):
        deal.fund_bond()
    deal.fund()
    world.send(deal.release_ixs())
    opener_before = world.rpc.lamports(world.payer.pubkey())
    relayer_before = world.rpc.lamports(relayer.pubkey())
    for n in range(1, 7):
        world.send(ix.accept_meter(deal.address, *deal.receipt(n), payer=relayer.pubkey()), payer=relayer)
    paid = relayer_before - world.rpc.lamports(relayer.pubkey())
    world.send(deal.resume_ixs(), payer=stranger)
    world.send(ix.settle(deal.address), payer=stranger)
    for recipient in Recipient:
        if deal.state().owed[recipient]:
            world.send(deal.payout_ix(recipient), payer=stranger)
    rent = world.rpc.lamports(ix.jobs_address(deal.address))
    assert "WrongRecipient" in world.rejected(ix.close_jobs(deal.address, stranger.pubkey()), payer=stranger)
    assert "WrongRecipient" in world.rejected(ix.close_jobs(deal.address, world.payer.pubkey()), payer=stranger)
    world.send(ix.close_jobs(deal.address, relayer.pubkey()), payer=stranger)
    # The relayer is out only its transaction fees; it also receives the
    # 16-byte empty ledger's rent the opener paid.
    after = world.rpc.lamports(relayer.pubkey())
    assert after == relayer_before - paid + rent
    assert rent >= 6 * (world.rpc.rent_exempt_minimum(32) - world.rpc.rent_exempt_minimum(16))
    assert relayer_before - after <= 6 * 15_000
    assert world.rpc.lamports(world.payer.pubkey()) == opener_before
