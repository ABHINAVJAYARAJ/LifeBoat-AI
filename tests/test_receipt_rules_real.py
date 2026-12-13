"""Assurance's receipt rules (tests/assurance/test_receipt_rules.py) run against the real ReceiptValidator.

The Assurance tests are imported unchanged; only `ReceiptLedger`/`Rejected` in that module
are swapped for a thin adapter over `lifeboat_control.verification.receipts.ReceiptValidator`.
"""

from __future__ import annotations

import pytest
from lifeboat_control.verification.receipts import ReceiptRejected, ReceiptValidator

from .assurance import test_receipt_rules as rules
from .assurance.test_receipt_rules import *  # noqa: F403 (re-collect Assurance's tests here)


class RealLedger:
    def __init__(self, terms: dict, slot_id: str, lease_epoch: int):
        self.now = 0
        self.v = ReceiptValidator(terms, slot_id=slot_id, lease_epoch=lease_epoch, clock=lambda: self.now)

    accepted = property(lambda self: self.v.cumulative)
    sequence = property(lambda self: self.v.sequence)
    jobs = property(lambda self: self.v.job_ids)

    def _state(self):
        v = self.v
        return (v.cumulative, v.sequence, frozenset(v.job_ids), v.slot_id, v.lease_epoch, v.settled)

    def __eq__(self, other):
        return self._state() == other._state()

    def accept(self, fields: dict, signature: str, now: int) -> int:
        self.now = now
        return self.v.validate({"fields": fields, "signature": signature})

    def advance_epoch(self, new_epoch: int) -> None:
        try:
            self.v.advance_lease(self.v.slot_id, new_epoch)
        except ValueError as exc:
            raise ReceiptRejected(str(exc)) from exc

    def settle(self) -> int:
        try:
            return self.v.settle()
        except ValueError as exc:
            raise ReceiptRejected(str(exc)) from exc


@pytest.fixture(autouse=True)
def _real_validator(monkeypatch):
    monkeypatch.setattr(rules, "ReceiptLedger", RealLedger)
    monkeypatch.setattr(rules, "Rejected", ReceiptRejected)


def test_adapter_is_in_use():
    assert isinstance(rules.ledger(), RealLedger)


def test_settled_rejects_everything_and_lease_changes():
    book = rules.ledger()
    book.accept(*rules.receipt(1), rules.NOW)
    assert book.settle() == 1
    with pytest.raises(ReceiptRejected, match="settled"):
        book.accept(*rules.receipt(2), rules.NOW)
    with pytest.raises(ReceiptRejected):
        book.advance_epoch(book.v.lease_epoch + 1)


@pytest.mark.parametrize("epoch", ["9", 9.0, True, None, -1, 2**64, 2**70])
def test_epochs_must_be_increasing_integers(epoch):
    book = rules.ledger()
    with pytest.raises(ReceiptRejected):
        book.advance_epoch(epoch)


def test_slot_is_bound_to_the_terms():
    v = rules.ledger().v
    with pytest.raises(ValueError, match="bound"):
        v.advance_lease(rules.TERMS["future_slot_id"], v.lease_epoch + 1)
    with pytest.raises(ValueError, match="bound"):
        ReceiptValidator(rules.TERMS, slot_id=rules.TERMS["future_slot_id"], lease_epoch=8)


@pytest.mark.parametrize("bad", [None, "receipt", 7, [], {"fields": None}, {"fields": {}, "signature": 1}])
def test_malformed_receipt_is_rejected(bad):
    with pytest.raises(ReceiptRejected, match="malformed"):
        rules.ledger().v.validate(bad)


def test_largest_u64_epoch_is_accepted_and_construction_rejects_overflow():
    book = rules.ledger()
    book.advance_epoch(2**64 - 1)
    assert book.v.lease_epoch == 2**64 - 1
    with pytest.raises(ValueError, match="u64"):
        ReceiptValidator(rules.TERMS, lease_epoch=2**64)
