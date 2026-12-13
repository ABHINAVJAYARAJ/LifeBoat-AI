"""Worker-side verification of controller-signed commands against the terms' controller key."""

from __future__ import annotations

import copy

import pytest
from lifeboat_schema import vectors, wire
from lifeboat_worker.commands import AckStore, CommandRejected, sign, verify

CONTROLLER = vectors.key("controller")
TERMS, _ = vectors.base_fields()["terms"]
SLOT, EPOCH = TERMS["current_slot_id"], 7
NOW = int(vectors.base_fields()["command"][0]["issued_at"]) + 1


def cmd(key=CONTROLLER, terms=TERMS, **changes):
    args = dict(
        kind="stop",
        terms=terms,
        slot_id=SLOT,
        lease_epoch=EPOCH,
        command_id=vectors.uid("cmd-1"),
        issued_at=NOW - 1,
        respond_by=NOW + 29,
    )
    args.update(changes)
    return sign(key, **args)


def test_terms_bind_the_controller_key():
    assert TERMS["controller_id"] == wire.public_key_hex(CONTROLLER)


def test_valid_command_is_accepted_once():
    seen: set[str] = set()
    assert verify(cmd(), terms=TERMS, slot_id=SLOT, lease_epoch=EPOCH, seen=seen, kind="stop", now=NOW) == "stop"
    with pytest.raises(CommandRejected, match="replayed"):
        verify(cmd(), terms=TERMS, slot_id=SLOT, lease_epoch=EPOCH, seen=seen, kind="stop", now=NOW)


OTHER_TERMS = {**TERMS, "rate_base_units": str(int(TERMS["rate_base_units"]) + 1)}
ATTACKS = {
    "signed by the buyer": lambda: cmd(key=vectors.key("buyer")),
    "signed by the provider": lambda: cmd(key=vectors.key("provider")),
    "forged signature": lambda: {**cmd(), "signature": "00" * 64},
    "signature from another command": lambda: {**cmd(), "signature": cmd(command_id=vectors.uid("x"))["signature"]},
    "other terms": lambda: cmd(terms=OTHER_TERMS),
    "wrong slot": lambda: cmd(slot_id=TERMS["future_slot_id"]),
    "stale epoch": lambda: cmd(lease_epoch=EPOCH - 1),
    "future epoch": lambda: cmd(lease_epoch=EPOCH + 1),
    "issued in the future": lambda: cmd(issued_at=NOW + 31, respond_by=NOW + 60),
    "window passed": lambda: cmd(issued_at=NOW - 60, respond_by=NOW - 1),
    "empty window": lambda: cmd(issued_at=NOW, respond_by=NOW),
}


@pytest.mark.parametrize("name", list(ATTACKS))
def test_attack_is_refused_and_records_nothing(name):
    seen = {vectors.uid("earlier")}
    before = copy.copy(seen)
    with pytest.raises(CommandRejected):
        verify(ATTACKS[name](), terms=TERMS, slot_id=SLOT, lease_epoch=EPOCH, seen=seen, kind="stop", now=NOW)
    assert seen == before


def test_terms_without_a_controller_key_refuse_every_command():
    terms = {k: v for k, v in TERMS.items() if k != "controller_id"}
    with pytest.raises(CommandRejected, match="no controller"):
        verify(cmd(), terms=terms, slot_id=SLOT, lease_epoch=EPOCH, seen=set(), kind="stop", now=NOW)


def test_a_window_shorter_than_min_response_is_still_obeyed():
    """The worker obeys an authenticated command with a short window; attribution calls it CONTROLLER_FAILURE."""
    short = cmd(issued_at=NOW, respond_by=NOW + 1)
    assert int(TERMS["min_response_secs"]) > 1
    assert verify(short, terms=TERMS, slot_id=SLOT, lease_epoch=EPOCH, seen=set(), kind="stop", now=NOW) == "stop"


def test_ack_store_keeps_acks_and_ignores_a_torn_tail(tmp_path):
    path = tmp_path / "commands.seen"
    store = AckStore(path)
    store.add("a", {"fields": {"kind": "2"}, "signature": "s"})
    with pytest.raises(CommandRejected, match="replayed"):
        store.add("a", {"fields": {"kind": "2"}, "signature": "t"})
    with open(path, "a") as fh:
        fh.write('{"command_id":"b","ack":{')  # crash mid-write
    again = AckStore(path)
    assert again == {"a": {"fields": {"kind": "2"}, "signature": "s"}}
    again.add("c", {"fields": {"kind": "3"}, "signature": "u"})
    assert set(AckStore(path)) == {"a", "c"}  # a record after a torn tail is readable
