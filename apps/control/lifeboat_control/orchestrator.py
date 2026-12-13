"""Evidence-driven saga: every state change is backed by evidence checked here.

One call verifies one piece of evidence against the run's immutable terms and
appends one event, in a single SQLite transaction. Nothing here executes a
workload, moves a token or revokes a lease; it records what others prove.
Chain funding and settlement are recorded as declared and marked unverified
until the escrow program's adapter exists.
"""

from __future__ import annotations

import base64
import json
import sqlite3
import time
from datetime import datetime

from lifeboat_schema import models, wire
from lifeboat_schema.collateral import BondTerms, StepEvidence, attribute
from lifeboat_schema.receipts import MeterState, fail_over, reject_reason
from lifeboat_schema.saga import State
from lifeboat_schema.settlement import SettlementTerms, TermsError, settle

CLOCK_SKEW_SECS = 30
ROLE_CODE = {"buyer": "1", "seller": "2", "provider": "3"}
ACK_KIND_CODE = {"checkpoint": "1", "stop": "2", "revoke": "3", "isolation": "4", "resume": "5"}
ACK_ROLE_CODE = {"worker": "1", "provider": "2"}
# event -> (acknowledgement kind, who must sign it)
ACK_EVENTS = {
    "checkpoint.verified": ("checkpoint", "worker"),
    "workload.interrupted": ("stop", "worker"),
    "lease.revoked": ("revoke", "provider"),
    "isolation.confirmed": ("isolation", "provider"),
    "workload.resumed": ("resume", "worker"),
}
# Events the controller records on its own authority, with a free-form detail.
CONTROL_EVENTS = frozenset(
    {
        "consent.rejected",
        "slot.future_locked",
        "delivery.accepted",
        "settlement.pending",
        "run.rejected",
        "run.aborting",
        "run.recovering",
        "run.disputed",
        "run.closed",
    }
)


class Refused(Exception):
    def __init__(self, status: int, reason: str):
        super().__init__(reason)
        self.status, self.reason = status, reason


def _unix(moment: datetime) -> int:
    if moment.tzinfo is None or moment.microsecond:
        raise Refused(422, "timestamps must be whole seconds with a UTC offset")
    return int(moment.timestamp())


def _key(b58: str) -> str:
    raw = wire.base58_decode(b58)
    if len(raw) != 32:
        raise Refused(422, "public key must be 32 bytes")
    return raw.hex()


def _sig(b64: str) -> str:
    return base64.b64decode(b64).hex()


def terms_fields(terms: models.Terms) -> dict[str, str]:
    out = {}
    for name, value in terms:
        if isinstance(value, datetime):
            out[name] = str(_unix(value))
        elif name in ("program_id", "mint", "verifier_id", "controller_id"):
            out[name] = _key(value)
        else:
            out[name] = str(value)
    return out


def _agreement(db: sqlite3.Connection, run_id: str) -> tuple[dict, dict]:
    row = db.execute("SELECT * FROM agreements WHERE run_id=?", (run_id,)).fetchone()
    if not row:
        raise Refused(409, "run has no agreement terms yet")
    return dict(row), json.loads(row["terms"])


def _once(db: sqlite3.Connection, run_id: str, kind: str, id_: str) -> None:
    try:
        db.execute("INSERT INTO used_evidence VALUES (?,?,?)", (run_id, kind, id_))
    except sqlite3.IntegrityError as exc:
        raise Refused(409, f"{kind} {id_} was already used for this run") from exc


def _quote(db, run, ev: models.Evidence):
    if ev.terms is None:
        raise Refused(422, "offer.quoted needs terms")
    f = terms_fields(ev.terms)
    try:
        SettlementTerms(
            int(f["escrow_base_units"]),
            int(f["rate_base_units"]),
            int(f["max_units"]),
            int(f["seller_comp_base_units"]),
            int(f["fee_rate_base_units"]),
            int(f["fee_cap_base_units"]),
        ).validate()
        BondTerms(
            int(f["bond_base_units"]),
            int(f["buyer_claim_cap_base_units"]),
            int(f["seller_claim_cap_base_units"]),
            int(f["late_rate_base_units"]),
        ).validate()
        terms_hash = wire.digest("terms", f)
    except (TermsError, wire.WireError) as exc:
        raise Refused(422, f"terms rejected: {exc}") from exc
    deadlines = [int(f[k]) for k in ("funding_deadline", "handover_deadline", "resume_deadline", "expires_at")]
    if deadlines != sorted(set(deadlines)) or deadlines[0] <= int(time.time()):
        raise Refused(422, "deadlines must be in the future and strictly increasing")
    if f["current_slot_id"] == f["future_slot_id"]:
        raise Refused(422, "current and future slot must differ")
    if not db.execute("SELECT 1 FROM providers WHERE provider_id=?", (f["provider_id"],)).fetchone():
        raise Refused(409, "provider is not registered")
    try:
        db.execute(
            "INSERT INTO agreements (run_id, agreement_id, terms, terms_body, terms_hash) VALUES (?,?,?,?,?)",
            (run["run_id"], f["agreement_id"], json.dumps(f, sort_keys=True), ev.terms.model_dump_json(), terms_hash),
        )
    except sqlite3.IntegrityError as exc:
        raise Refused(409, "agreement already bound to a run") from exc
    collateral = "bond in terms, not yet funded" if int(f["bond_base_units"]) else "no collateral"
    payload = {"agreement_id": f["agreement_id"], "terms_hash": terms_hash, "collateral": collateral}
    market_meta = _quote_market_detail(ev.detail)
    if market_meta:
        payload["market"] = market_meta
    return "offer.quoted", "control", "CONFIGURED", payload


_MARKET_DETAIL_STR_KEYS = (
    "negotiation_mode",
    "route",
    "current_offer_id",
    "future_offer_id",
    "cash_base_units",
    "economic_base_units",
    "seller_net_base_units",
    "seller_comp_base_units",
)
_MARKET_DETAIL_BOOL_KEYS = ("negotiation_live", "best_route_selected")
_MARKET_DETAIL_INT_KEYS = ("tiers_considered", "tiers_rejected")


def _quote_market_detail(detail: dict) -> dict:
    """Keep only allowlisted, type-checked market/negotiation provenance fields for offer.quoted."""
    if not detail:
        return {}
    out: dict = {}
    for k in _MARKET_DETAIL_STR_KEYS:
        if k in detail:
            if not isinstance(detail[k], str) or len(detail[k]) > 128:
                raise Refused(422, f"invalid market detail field {k}")
            out[k] = detail[k]
    for k in _MARKET_DETAIL_BOOL_KEYS:
        if k in detail:
            if not isinstance(detail[k], bool):
                raise Refused(422, f"invalid market detail field {k}")
            out[k] = detail[k]
    for k in _MARKET_DETAIL_INT_KEYS:
        if k in detail:
            if type(detail[k]) is not int or detail[k] < 0:
                raise Refused(422, f"invalid market detail field {k}")
            out[k] = detail[k]
    return out


def _consent(db, run, ev: models.Evidence):
    agreement, terms = _agreement(db, run["run_id"])
    if sorted(c.role for c in ev.consents) != ["buyer", "provider", "seller"]:
        raise Refused(422, "consent.accepted needs exactly one buyer, seller and provider consent")
    now = int(time.time())
    for c in ev.consents:
        if str(c.party_id) != terms[f"{c.role}_id"]:
            raise Refused(403, f"{c.role} consent is from a party that is not in the terms")
        if c.role == "provider":
            row = db.execute("SELECT signer_id FROM providers WHERE provider_id=?", (str(c.party_id),)).fetchone()
        else:
            row = db.execute(
                "SELECT signer_id FROM parties WHERE role=? AND party_id=?", (c.role, str(c.party_id))
            ).fetchone()
        signer = _key(c.signer_id)
        if not row or row["signer_id"] != signer:
            raise Refused(403, f"{c.role} consent is not signed by that party's registered key")
        fields = {
            "version": "1",
            "network_id": terms["network_id"],
            "role": ROLE_CODE[c.role],
            "party_id": str(c.party_id),
            "agreement_id": str(c.agreement_id),
            "terms_hash": c.terms_hash,
            "expires_at": str(_unix(c.expires_at)),
            "signer_id": signer,
        }
        if fields["agreement_id"] != terms["agreement_id"] or c.terms_hash != agreement["terms_hash"]:
            raise Refused(403, f"{c.role} consent is for different terms")
        if not wire.verify("consent", fields, _sig(c.signature)):
            raise Refused(403, f"{c.role} consent signature invalid")
        if _unix(c.expires_at) <= now:
            raise Refused(409, f"{c.role} consent has expired")
    consents = [c.model_dump(mode="json") for c in ev.consents]
    db.execute("UPDATE agreements SET consents=? WHERE run_id=?", (json.dumps(consents), run["run_id"]))
    return "consent.accepted", "control", "CONFIGURED", {"terms_hash": agreement["terms_hash"]}


NETWORK_OF_MODE = {"local_validator": "0", "devnet": "1"}


def _funded(db, run, ev: models.Evidence):
    agreement, terms = _agreement(db, run["run_id"])
    d = ev.detail
    now = int(time.time())
    if any(
        _unix(datetime.fromisoformat(c["expires_at"].replace("Z", "+00:00"))) <= now
        for c in json.loads(agreement["consents"])
    ):
        raise Refused(409, "a consent has expired since it was accepted")
    mode = d.get("settlement_mode")
    if mode not in [m.value for m in models.SettlementMode]:
        raise Refused(422, "detail.settlement_mode must be simulated, local_validator or devnet")
    if str(d.get("amount_base_units")) != terms["escrow_base_units"]:
        raise Refused(409, "funded amount differs from the escrow in the terms")
    tx = d.get("tx_signature")
    if (mode == "simulated") != (tx is None):
        raise Refused(422, "a transaction signature is required on a chain and forbidden when simulated")
    if mode != "simulated" and NETWORK_OF_MODE[mode] != terms["network_id"]:
        raise Refused(409, "settlement mode names a different network from the signed terms")
    if now > int(terms["funding_deadline"]):
        raise Refused(409, "funding deadline has passed")
    bond_funded = bool(d.get("bond_funded"))
    if bond_funded and not int(terms["bond_base_units"]):
        raise Refused(409, "terms carry no bond to fund")
    db.execute(
        "UPDATE agreements SET settlement_mode=?, tx_signature=?, bond_funded=? WHERE run_id=?",
        (mode, tx, int(bond_funded), run["run_id"]),
    )
    payload = {
        "amount_base_units": terms["escrow_base_units"],
        "settlement_mode": mode,
        "tx_signature": tx,
        # The controller has no chain adapter yet, so a declared transaction is not checked.
        "verified_on_chain": False,
        "collateral": "funded" if bond_funded else "no collateral",
    }
    return "escrow.funded", "settlement", "CONFIGURED", payload


def _ack(db, run, ev: models.Evidence, received_at: int | None = None):
    agreement, terms = _agreement(db, run["run_id"])
    kind, role = ACK_EVENTS[ev.type]
    a = ev.ack
    if a is None or a.kind != kind or a.role != role:
        raise Refused(422, f"{ev.type} needs a {kind} acknowledgement signed by the {role}")
    signer = _key(a.signer_id)
    if role == "provider":
        ok = db.execute(
            "SELECT 1 FROM providers WHERE provider_id=? AND signer_id=?", (terms["provider_id"], signer)
        ).fetchone()
    else:
        ok = db.execute(
            "SELECT 1 FROM workers WHERE worker_id=? AND provider_id=?", (signer, terms["provider_id"])
        ).fetchone()
    if not ok:
        raise Refused(403, f"acknowledgement signer is not a registered {role} of this agreement's provider")
    resume = kind == "resume"
    slot = terms["future_slot_id"] if resume else terms["current_slot_id"]
    epoch = int(terms["future_slot_epoch"] if resume else terms["current_slot_epoch"])
    if str(a.agreement_id) != terms["agreement_id"] or a.terms_hash != agreement["terms_hash"]:
        raise Refused(403, "acknowledgement is for different terms")
    # The seller resumes on the later slot under a new lease; older steps name the current lease.
    if str(a.slot_id) != slot or (a.lease_epoch <= epoch if resume else a.lease_epoch != epoch):
        raise Refused(409, "acknowledgement names the wrong slot or lease epoch")
    occurred = _unix(a.occurred_at)
    fields = {
        "version": "1",
        "network_id": terms["network_id"],
        "kind": ACK_KIND_CODE[kind],
        "role": ACK_ROLE_CODE[role],
        "agreement_id": str(a.agreement_id),
        "terms_hash": a.terms_hash,
        "slot_id": str(a.slot_id),
        "lease_epoch": str(a.lease_epoch),
        "command_id": str(a.command_id),
        "subject_sha256": a.subject_sha256,
        "occurred_at": str(occurred),
        "signer_id": signer,
    }
    if not wire.verify("ack", fields, _sig(a.signature)):
        raise Refused(403, "acknowledgement signature invalid")
    # Received before the write lock was taken, so waiting for it never makes evidence late.
    observed = int(time.time()) if received_at is None else received_at
    if occurred > observed + CLOCK_SKEW_SECS:
        raise Refused(409, "acknowledgement is dated in the future")
    # Deadlines are judged on when the controller received the acknowledgement, never on the
    # signer's own clock alone: a late party cannot clear itself by backdating.
    effective = max(occurred, observed)
    _once(db, run["run_id"], "command", str(a.command_id))
    payload = {"ack": a.model_dump(mode="json"), "observed_at": observed}
    if resume:
        row = db.execute(
            "SELECT payload FROM events WHERE run_id=? AND type='checkpoint.verified' ORDER BY seq DESC LIMIT 1",
            (run["run_id"],),
        ).fetchone()
        if not row or json.loads(row["payload"])["ack"]["subject_sha256"] != a.subject_sha256:
            raise Refused(409, "resume acknowledgement does not name the verified checkpoint")
        stopped = db.execute(
            "SELECT payload FROM events WHERE run_id=? AND type IN ('workload.interrupted','lease.revoked') "
            "ORDER BY seq LIMIT 1",
            (run["run_id"],),
        ).fetchone()
        # The stop's own signed time: it is never after the time it was received.
        interrupted_at = stopped and _unix(
            datetime.fromisoformat(json.loads(stopped["payload"])["ack"]["occurred_at"].replace("Z", "+00:00"))
        )
        if not stopped or occurred + CLOCK_SKEW_SECS < interrupted_at:
            raise Refused(409, "resume acknowledgement is dated before the interruption")
        payload["within_resume_deadline"] = effective <= int(terms["resume_deadline"])
        db.execute("UPDATE agreements SET resumed_at=? WHERE run_id=?", (effective, run["run_id"]))
    elif kind in ("revoke", "isolation"):
        payload["within_handover_deadline"] = effective <= int(terms["handover_deadline"])
    return ev.type, role, "MEASURED", payload


def provider_seen_at(events: list[dict]) -> int | None:
    """Latest time the controller received a provider-signed message in this run.

    Only acknowledgements recorded with the provider role count: `_ack` verified them against the
    provider's registered key. Worker acknowledgements and heartbeats prove nothing about the provider.
    The provider's own signed time is not used: it could be written to fall inside any window.
    """
    times = [
        e["payload"]["observed_at"]
        for e in events
        if e["source"] == "provider"
        and "ack" in e["payload"]
        and e["payload"]["ack"]["role"] == "provider"
        and "observed_at" in e["payload"]  # events stored before receipt times were recorded prove nothing
    ]
    return max(times, default=None)


def handover_attribution(events: list[dict], terms: dict, now: int) -> dict:
    """Attribute the provider's handover step (lease revocation) from the run's recorded evidence.

    The controller does not issue signed, chain-anchored commands yet, so the command times are
    absent and a missed handover can only come out as CONTROLLER_FAILURE, never PROVIDER_DEFAULT.
    """
    revoked = next((e["payload"] for e in events if e["type"] == "lease.revoked"), None)
    if revoked and "observed_at" not in revoked:
        # Stored before receipt times were recorded: when it arrived is not known.
        return {"handover": None, "provider_seen_at": provider_seen_at(events)}
    evidence = StepEvidence(
        int(terms["handover_deadline"]),
        ack_occurred_at=revoked and _unix(datetime.fromisoformat(revoked["ack"]["occurred_at"].replace("Z", "+00:00"))),
        ack_submitted_at=revoked and revoked["observed_at"],
        provider_seen_at=provider_seen_at(events),
    )
    cause = attribute(
        evidence,
        now=now,
        dispute_window_secs=int(terms["dispute_window_secs"]),
        min_response_secs=int(terms["min_response_secs"]),
    )
    return {"handover": cause.value, "provider_seen_at": evidence.provider_seen_at}


def _swap(db, run, ev: models.Evidence):
    _, terms = _agreement(db, run["run_id"])
    if int(time.time()) > int(terms["handover_deadline"]):
        raise Refused(409, "handover deadline has passed; the buyer gets no lease")
    epoch = int(terms["current_slot_epoch"]) + 1
    db.execute("UPDATE agreements SET buyer_epoch=? WHERE run_id=?", (epoch, run["run_id"]))
    payload = {**ev.detail, "slot_id": terms["current_slot_id"], "lease_epoch": epoch}
    return "swap.committed", "control", "CONFIGURED", payload


def _started(db, run, ev: models.Evidence):
    """Buyer workload (re)started. After recovery it runs under a new, higher lease epoch."""
    agreement, _ = _agreement(db, run["run_id"])
    epoch = agreement["buyer_epoch"]
    if run["state"] == State.RECOVERING.value:
        if epoch is None:
            raise Refused(409, "the buyer never held the slot, so there is no lease to fail over")
        meter = fail_over(MeterState(epoch, agreement["accepted_units"], agreement["receipt_sequence"]), epoch + 1)
        epoch = meter.active_epoch
        db.execute("UPDATE agreements SET buyer_epoch=? WHERE run_id=?", (epoch, run["run_id"]))
    return "workload.started", "control", "CONFIGURED", {**ev.detail, "lease_epoch": epoch}


def _receipt(db, run, ev: models.Evidence):
    agreement, terms = _agreement(db, run["run_id"])
    r = ev.receipt
    if r is None:
        raise Refused(422, "receipt.accepted needs a receipt")
    fields = {
        name: str(_unix(value)) if isinstance(value, datetime) else str(value)
        for name, value in r
        if name != "signature"
    }
    fields["program_id"], fields["verifier_id"] = _key(r.program_id), _key(r.verifier_id)
    # Authenticity first: only the terms' verifier can cause any event to be recorded.
    if fields["verifier_id"] != terms["verifier_id"] or not wire.verify("receipt", fields, _sig(r.signature)):
        raise Refused(403, "receipt is not signed by the verifier named in the terms")
    if run["state"] != State.BUYER_RUNNING.value:
        raise Refused(409, "receipts are accepted only while the buyer workload is running")
    used = {
        row["id"] for row in db.execute("SELECT id FROM used_evidence WHERE run_id=? AND kind='job'", (run["run_id"],))
    }
    meter = MeterState(agreement["buyer_epoch"], agreement["accepted_units"], agreement["receipt_sequence"])
    reason = reject_reason(fields, _sig(r.signature), terms=terms, meter=meter, used_job_ids=used, now=int(time.time()))
    summary = {
        "job_id": str(r.job_id),
        "sequence": r.sequence,
        "cumulative_accepted_units": r.cumulative_accepted_units,
    }
    if reason:
        return "receipt.rejected", "verifier", "MEASURED", {**summary, "reason": reason}
    _once(db, run["run_id"], "job", str(r.job_id))
    db.execute(
        "UPDATE agreements SET accepted_units=?, receipt_sequence=? WHERE run_id=?",
        (r.cumulative_accepted_units, r.sequence, run["run_id"]),
    )
    return "receipt.accepted", "verifier", "MEASURED", {**summary, "receipt": r.model_dump(mode="json")}


def _settle(db, run, ev: models.Evidence, received_at: int):
    agreement, terms = _agreement(db, run["run_id"])
    if run["interrupted"] and agreement["resumed_at"] is None and received_at <= int(terms["resume_deadline"]):
        # The fee and any late-resumption compensation are only known once the seller has
        # resumed or the deadline has passed.
        raise Refused(409, "the seller has not resumed: settlement waits for resume_deadline")
    resumed = agreement["resumed_at"] is not None and agreement["resumed_at"] <= int(terms["resume_deadline"])
    interrupted = bool(run["interrupted"])
    out = settle(
        SettlementTerms(
            int(terms["escrow_base_units"]),
            int(terms["rate_base_units"]),
            int(terms["max_units"]),
            int(terms["seller_comp_base_units"]),
            int(terms["fee_rate_base_units"]),
            int(terms["fee_cap_base_units"]),
        ),
        accepted=agreement["accepted_units"] if interrupted else 0,
        interrupted=interrupted,
        resumed=interrupted and resumed,
    )
    ledger = {
        "escrow_base_units": terms["escrow_base_units"],
        "provider_payable_base_units": str(out.provider),
        "seller_payable_base_units": str(out.seller),
        "fee_payable_base_units": str(out.fee),
        "refund_base_units": str(out.refund),
        "remaining_locked_base_units": "0",
    }
    db.execute("UPDATE agreements SET ledger=? WHERE run_id=?", (json.dumps(ledger), run["run_id"]))
    events = [
        {"type": r["type"], "source": r["source"], "payload": json.loads(r["payload"])}
        for r in db.execute("SELECT type, source, payload FROM events WHERE run_id=? ORDER BY seq", (run["run_id"],))
    ]
    payload = {
        **ledger,
        "attribution": handover_attribution(events, terms, int(time.time())),
        "accepted_units": agreement["accepted_units"],
        "seller_interrupted": interrupted,
        "seller_resumed_within_deadline": interrupted and resumed,
        "settlement_mode": agreement["settlement_mode"],
        "verified_on_chain": False,
    }
    return "settlement.confirmed", "settlement", "CONFIGURED", payload


def decide(
    db: sqlite3.Connection, run: dict, ev: models.Evidence, received_at: int | None = None
) -> tuple[str, str, str, dict]:
    """Check one piece of evidence and return the event to append. Raises Refused."""
    if ev.type == "offer.quoted":
        return _quote(db, run, ev)
    if ev.type == "consent.accepted":
        return _consent(db, run, ev)
    if ev.type == "escrow.funded":
        return _funded(db, run, ev)
    if ev.type in ACK_EVENTS:
        return _ack(db, run, ev, received_at)
    if ev.type == "swap.committed":
        return _swap(db, run, ev)
    if ev.type == "workload.started":
        return _started(db, run, ev)
    if ev.type == "receipt.accepted":
        return _receipt(db, run, ev)
    if ev.type == "settlement.confirmed":
        return _settle(db, run, ev, received_at)
    if ev.type in CONTROL_EVENTS:
        return ev.type, "control", "CONFIGURED", ev.detail
    raise Refused(422, f"{ev.type} cannot be submitted as evidence")


def snapshot_parts(store, run: dict) -> tuple[dict | None, dict | None, dict | None]:
    """Agreement, ledger and collateral views for the run snapshot."""
    rows = store.read("SELECT * FROM agreements WHERE run_id=?", (run["run_id"],))
    if not rows:
        return None, None, None
    a = rows[0]
    f = json.loads(a["terms"])
    state = State(run["state"])
    order = list(State)
    if state is State.DISPUTED:
        phase = "disputed"
    elif state in (State.CLOSED, State.REJECTED):
        phase = "closed"
    elif state in (State.SETTLED, State.ABORTING):
        phase = "settling"
    elif a["settlement_mode"] is None:
        phase = "draft"
    elif state is State.RECOVERING or order.index(state) >= order.index(State.SWAP_COMMITTED):
        phase = "active"
    else:
        phase = "funded"
    agreement = {
        "agreement_id": a["agreement_id"],
        "run_id": run["run_id"],
        "terms": json.loads(a["terms_body"]),
        "terms_hash": a["terms_hash"],
        "consents": json.loads(a["consents"]),
        "state": phase,
    }
    ledger = collateral = None
    if a["settlement_mode"]:
        settled = json.loads(a["ledger"]) if a["ledger"] else None
        zero = {
            k: "0"
            for k in (
                "provider_payable_base_units",
                "seller_payable_base_units",
                "fee_payable_base_units",
                "refund_base_units",
            )
        }
        ledger = {
            **(
                settled
                or {
                    **zero,
                    "escrow_base_units": f["escrow_base_units"],
                    "remaining_locked_base_units": f["escrow_base_units"],
                }
            ),
            "settlement_mode": a["settlement_mode"],
            "chain_status": "none",
            "tx_signature": a["tx_signature"],
            "network_id": None if a["settlement_mode"] == "simulated" else int(f["network_id"]),
            "provenance": "CONFIGURED",
        }
        if a["bond_funded"]:
            # Claims and return are not implemented (G3); the bond is shown as locked.
            collateral = {
                "bond_base_units": f["bond_base_units"],
                "buyer_claim_base_units": "0",
                "seller_claim_base_units": "0",
                "returned_base_units": "0",
                "remaining_locked_base_units": f["bond_base_units"],
                "settlement_mode": a["settlement_mode"],
                "provenance": "CONFIGURED",
            }
    return agreement, ledger, collateral
