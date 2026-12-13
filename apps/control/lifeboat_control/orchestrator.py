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
import os
import sqlite3
import threading
import time
from datetime import datetime

from lifeboat_schema import models, wire
from lifeboat_schema.collateral import BondTerms, StepEvidence, attribute
from lifeboat_schema.receipts import MeterState, fail_over, reject_reason
from lifeboat_schema.saga import RunState, State, TransitionError, reduce
from lifeboat_schema.settlement import SettlementTerms, TermsError, settle

from .chain import ChainError, ChainFundingResult, ChainMeterResult, ChainSettleResult, ChainStepResult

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


def _funded(db, run, ev: models.Evidence, chain_result: ChainFundingResult | None = None):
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
    if chain_result is None:
        tx = d.get("tx_signature")
        if (mode == "simulated") != (tx is None):
            raise Refused(422, "a transaction signature is required on a chain and forbidden when simulated")
    if mode != "simulated" and NETWORK_OF_MODE[mode] != terms["network_id"]:
        raise Refused(409, "settlement mode names a different network from the signed terms")
    if chain_result is None and now > int(terms["funding_deadline"]):
        raise Refused(409, "funding deadline has passed")
    bond_funded = bool(d.get("bond_funded"))
    if bond_funded and not int(terms["bond_base_units"]):
        raise Refused(409, "terms carry no bond to fund")
    if chain_result is not None:
        tx = chain_result.tx_signature
        db.execute(
            "UPDATE agreements SET settlement_mode=?, tx_signature=?, chain_status=?, agreement_address=?, "
            "funded_at=?, chain_balances=?, bond_funded=? WHERE run_id=?",
            (
                mode,
                tx,
                "confirmed",
                chain_result.agreement_address,
                chain_result.funded_at,
                json.dumps(chain_result.balances_after, sort_keys=True),
                int(bond_funded),
                run["run_id"],
            ),
        )
        payload = {
            "amount_base_units": terms["escrow_base_units"],
            "settlement_mode": mode,
            "tx_signature": tx,
            "chain_signatures": chain_result.signatures,
            "chain_state": chain_result.chain_state,
            "agreement_address": chain_result.agreement_address,
            "funded_at": chain_result.funded_at,
            "on_chain_balances_before": chain_result.balances_before,
            "on_chain_balances": chain_result.balances_after,
            "verified_on_chain": True,
            "collateral": "funded" if bond_funded else "no collateral",
        }
        return "escrow.funded", "settlement", "MEASURED", payload
    tx = d.get("tx_signature")
    if (mode == "simulated") != (tx is None):
        raise Refused(422, "a transaction signature is required on a chain and forbidden when simulated")
    db.execute(
        "UPDATE agreements SET settlement_mode=?, tx_signature=?, bond_funded=? WHERE run_id=?",
        (mode, tx, int(bond_funded), run["run_id"]),
    )
    payload = {
        "amount_base_units": terms["escrow_base_units"],
        "settlement_mode": mode,
        "tx_signature": tx,
        # The controller has no chain adapter configured, so a declared transaction is not checked.
        "verified_on_chain": False,
        "collateral": "funded" if bond_funded else "no collateral",
    }
    return "escrow.funded", "settlement", "CONFIGURED", payload


def _validate_ack(db, run, ev: models.Evidence, received_at: int | None = None):
    """Validate an acknowledgement without mutating the database."""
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
    sig_hex = _sig(a.signature)
    if not wire.verify("ack", fields, sig_hex):
        raise Refused(403, "acknowledgement signature invalid")
    # Received before the write lock was taken, so waiting for it never makes evidence late.
    observed = int(time.time()) if received_at is None else received_at
    if occurred > observed + CLOCK_SKEW_SECS:
        raise Refused(409, "acknowledgement is dated in the future")
    # Deadlines are judged on when the controller received the acknowledgement, never on the
    # signer's own clock alone: a late party cannot clear itself by backdating.
    effective = max(occurred, observed)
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
    return kind, role, fields, sig_hex, observed, effective


def _ack(
    db,
    run,
    ev: models.Evidence,
    received_at: int | None = None,
    chain_result: ChainStepResult | None = None,
):
    _, terms = _agreement(db, run["run_id"])
    kind, role, _, _, observed, effective = _validate_ack(db, run, ev, received_at)
    a = ev.ack
    _once(db, run["run_id"], "command", str(a.command_id))
    payload = {"ack": a.model_dump(mode="json"), "observed_at": observed}
    if chain_result is not None:
        payload.update(
            {
                "verified_on_chain": True,
                "tx_signature": chain_result.tx_signature,
                "chain_state": chain_result.chain_state,
                "agreement_address": chain_result.agreement_address,
            }
        )
    if kind == "resume":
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
    """Buyer workload (re)started. After recovery it runs under a new, higher lease epoch.

    ASR14-05 ordering: advance `buyer_epoch` BEFORE reading `settled_sequence`, so no receipt
    under the old epoch can be accepted after `settled_sequence` is snapshotted.
    """
    agreement, _ = _agreement(db, run["run_id"])
    epoch = agreement["buyer_epoch"]
    payload = {**ev.detail, "lease_epoch": epoch}
    if run["state"] == State.RECOVERING.value:
        if epoch is None:
            raise Refused(409, "the buyer never held the slot, so there is no lease to fail over")
        meter = fail_over(MeterState(epoch, agreement["accepted_units"], agreement["receipt_sequence"]), epoch + 1)
        epoch = meter.active_epoch
        db.execute("UPDATE agreements SET buyer_epoch=? WHERE run_id=?", (epoch, run["run_id"]))
        settled_seq = db.execute("SELECT receipt_sequence FROM agreements WHERE run_id=?", (run["run_id"],)).fetchone()[
            "receipt_sequence"
        ]
        payload["lease_epoch"] = epoch
        payload["settled_sequence"] = settled_seq
    return "workload.started", "control", "CONFIGURED", payload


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
        "INSERT INTO accepted_receipts (run_id, sequence, job_id, fields, signature, posted_on_chain) "
        "VALUES (?,?,?,?,?,0)",
        (run["run_id"], r.sequence, str(r.job_id), json.dumps(fields, sort_keys=True), _sig(r.signature)),
    )
    db.execute(
        "UPDATE agreements SET accepted_units=?, receipt_sequence=? WHERE run_id=?",
        (r.cumulative_accepted_units, r.sequence, run["run_id"]),
    )
    return "receipt.accepted", "verifier", "MEASURED", {**summary, "receipt": r.model_dump(mode="json")}


def _settle(db, run, ev: models.Evidence, received_at: int, chain_result: ChainSettleResult | None = None):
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
    if chain_result is not None and tuple(chain_result.owed) != (out.provider, out.seller, out.fee, out.refund):
        raise Refused(
            502,
            f"on-chain settlement split {chain_result.owed} disagrees with saga split "
            f"{(out.provider, out.seller, out.fee, out.refund)}",
        )
    ledger = {
        "escrow_base_units": terms["escrow_base_units"],
        "provider_payable_base_units": str(out.provider),
        "seller_payable_base_units": str(out.seller),
        "fee_payable_base_units": str(out.fee),
        "refund_base_units": str(out.refund),
        "remaining_locked_base_units": "0",
    }
    if chain_result is not None:
        db.execute(
            "UPDATE agreements SET ledger=?, tx_signature=?, chain_status=?, chain_balances=? WHERE run_id=?",
            (
                json.dumps(ledger),
                chain_result.settle_signature,
                "confirmed",
                json.dumps(chain_result.balances_after, sort_keys=True),
                run["run_id"],
            ),
        )
    else:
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
        "verified_on_chain": chain_result is not None,
    }
    if chain_result is not None:
        payload.update(
            {
                "tx_signature": chain_result.settle_signature,
                "payout_signature": chain_result.payout_signature,
                "chain_state": chain_result.chain_state,
                "agreement_address": chain_result.agreement_address,
                "on_chain_balances_before": chain_result.balances_before,
                "on_chain_balances": chain_result.balances_after,
            }
        )
        return "settlement.confirmed", "settlement", "MEASURED", payload
    return "settlement.confirmed", "settlement", "CONFIGURED", payload


def decide(
    db: sqlite3.Connection,
    run: dict,
    ev: models.Evidence,
    received_at: int | None = None,
    *,
    chain_result=None,
) -> tuple[str, str, str, dict]:
    """Check one piece of evidence and return the event to append. Raises Refused."""
    if ev.type == "offer.quoted":
        return _quote(db, run, ev)
    if ev.type == "consent.accepted":
        return _consent(db, run, ev)
    if ev.type == "escrow.funded":
        return _funded(db, run, ev, chain_result)
    if ev.type in ACK_EVENTS:
        return _ack(db, run, ev, received_at, chain_result)
    if ev.type == "swap.committed":
        return _swap(db, run, ev)
    if ev.type == "workload.started":
        return _started(db, run, ev)
    if ev.type == "receipt.accepted":
        return _receipt(db, run, ev)
    if ev.type == "settlement.confirmed":
        return _settle(db, run, ev, received_at, chain_result)
    if ev.type in CONTROL_EVENTS:
        if isinstance(chain_result, ChainMeterResult):
            payload = {
                **ev.detail,
                "verified_on_chain": True,
                "accepted_units": chain_result.accepted_units,
                "last_sequence": chain_result.last_sequence,
                "meter_epoch": chain_result.meter_epoch,
                "tx_signatures": chain_result.tx_signatures,
                "chain_state": chain_result.chain_state,
                "agreement_address": chain_result.agreement_address,
            }
            return ev.type, "settlement", "MEASURED", payload
        return ev.type, "control", "CONFIGURED", ev.detail
    raise Refused(422, f"{ev.type} cannot be submitted as evidence")


def _signed_consent(consent_json: dict, terms: dict) -> dict:
    """Reconstruct canonical signed consent fields + hex signature from stored JSON."""
    return {
        "fields": {
            "version": "1",
            "network_id": terms["network_id"],
            "role": ROLE_CODE[consent_json["role"]],
            "party_id": str(consent_json["party_id"]),
            "agreement_id": str(consent_json["agreement_id"]),
            "terms_hash": consent_json["terms_hash"],
            "expires_at": str(_unix(datetime.fromisoformat(consent_json["expires_at"].replace("Z", "+00:00")))),
            "signer_id": _key(consent_json["signer_id"]),
        },
        "signature": _sig(consent_json["signature"]),
    }


def _signed_enrolment(enrolment_json: dict) -> dict:
    """Reconstruct canonical signed enrolment fields + hex signature from stored JSON."""
    rc = {"cpu": "1", "gpu": "2"}[enrolment_json["resource_class"]]
    return {
        "fields": {
            "version": "1",
            "provider_id": str(enrolment_json["provider_id"]),
            "pool_id": str(enrolment_json["pool_id"]),
            "worker_id": _key(enrolment_json["worker_id"]),
            "resource_class": rc,
            "capacity": str(enrolment_json["capacity"]),
            "not_before": str(_unix(datetime.fromisoformat(enrolment_json["not_before"].replace("Z", "+00:00")))),
            "expires_at": str(_unix(datetime.fromisoformat(enrolment_json["expires_at"].replace("Z", "+00:00")))),
            "signer_id": _key(enrolment_json["signer_id"]),
        },
        "signature": _sig(enrolment_json["signature"]),
    }


_RUN_LOCKS_GUARD = threading.Lock()
_RUN_LOCKS: dict[str, threading.Lock] = {}
_ON_CHAIN_EVENTS = frozenset(
    {
        "workload.interrupted",
        "lease.revoked",
        "delivery.accepted",
        "run.recovering",
        "workload.resumed",
        "settlement.confirmed",
    }
)


def _run_lock(run_id: str) -> threading.Lock:
    with _RUN_LOCKS_GUARD:
        lock = _RUN_LOCKS.get(run_id)
        if lock is None:
            lock = threading.Lock()
            _RUN_LOCKS[run_id] = lock
        return lock


def submit_evidence(store, run_id: str, ev: models.Evidence, received_at: int, chain_adapter=None) -> tuple[int, str]:
    """Two-phase evidence submission: confirm on chain first when an adapter is active, then advance the saga."""
    with _run_lock(run_id):
        return _submit_evidence_locked(store, run_id, ev, received_at, chain_adapter)


def _submit_evidence_locked(
    store, run_id: str, ev: models.Evidence, received_at: int, chain_adapter=None
) -> tuple[int, str]:
    if chain_adapter is None:
        if ev.type in _ON_CHAIN_EVENTS:
            rows = store.read("SELECT chain_status FROM agreements WHERE run_id=?", (run_id,))
            if rows and rows[0]["chain_status"] == "confirmed":
                raise Refused(
                    409,
                    "run was funded on chain; restart controller with matching chain adapter before settling",
                )
        return store.advance(run_id, lambda db, run: decide(db, run, ev, received_at))

    run = store.get_run(run_id)
    current = RunState(
        State(run["state"]),
        run["latest_seq"],
        bool(run["interrupted"]),
        bool(run["resumed"]),
        bool(run["checkpointed"]),
        bool(run["isolated"]),
    )
    if ev.type != "receipt.accepted":
        try:
            reduce(current, ev.type)
        except TransitionError as exc:
            raise Refused(409, str(exc)) from exc

    rows = store.read("SELECT * FROM agreements WHERE run_id=?", (run_id,))
    agreement = rows[0] if rows else None
    terms = json.loads(agreement["terms"]) if agreement else None
    chain_result = None

    try:
        if ev.type == "escrow.funded":
            if agreement is None or terms is None:
                raise Refused(409, "run has no agreement terms yet")
            mode = ev.detail.get("settlement_mode") or chain_adapter.settlement_mode
            if mode != chain_adapter.settlement_mode:
                raise Refused(
                    409,
                    f"controller is configured for {chain_adapter.settlement_mode} settlement; refusing {mode!r}",
                )
            ev = ev.model_copy(update={"detail": {**ev.detail, "settlement_mode": mode}})
            now = int(time.time())
            consents_raw = json.loads(agreement["consents"])
            if any(_unix(datetime.fromisoformat(c["expires_at"].replace("Z", "+00:00"))) <= now for c in consents_raw):
                raise Refused(409, "a consent has expired since it was accepted")
            if str(ev.detail.get("amount_base_units")) != terms["escrow_base_units"]:
                raise Refused(409, "funded amount differs from the escrow in the terms")
            if NETWORK_OF_MODE.get(mode) != terms["network_id"]:
                raise Refused(409, "settlement mode names a different network from the signed terms")
            if now > int(terms["funding_deadline"]):
                raise Refused(409, "funding deadline has passed")
            bond_funded = bool(ev.detail.get("bond_funded"))
            if bond_funded and not int(terms["bond_base_units"]):
                raise Refused(409, "terms carry no bond to fund")

            buyer_rows = store.read(
                "SELECT signer_id FROM parties WHERE role='buyer' AND party_id=?", (terms["buyer_id"],)
            )
            seller_rows = store.read(
                "SELECT signer_id FROM parties WHERE role='seller' AND party_id=?", (terms["seller_id"],)
            )
            provider_rows = store.read("SELECT signer_id FROM providers WHERE provider_id=?", (terms["provider_id"],))
            if not buyer_rows or not seller_rows or not provider_rows:
                raise Refused(409, "buyer, seller and provider keys must be registered before on-chain funding")

            worker_filter = ev.detail.get("seller_worker_id")
            if worker_filter:
                worker_rows = store.read(
                    "SELECT worker_id, enrolment FROM workers WHERE worker_id=? AND provider_id=?",
                    (_key(worker_filter), terms["provider_id"]),
                )
            else:
                worker_rows = store.read(
                    "SELECT worker_id, enrolment FROM workers WHERE provider_id=? AND enrolment IS NOT NULL",
                    (terms["provider_id"],),
                )
            if not worker_rows or not worker_rows[0]["enrolment"]:
                raise Refused(409, "seller worker must be enrolled before on-chain funding")

            consents_by_role = {c["role"]: c for c in consents_raw}
            chain_result = chain_adapter.open_and_fund(
                run_id,
                terms,
                buyer_wallet=buyer_rows[0]["signer_id"],
                seller_wallet=seller_rows[0]["signer_id"],
                provider_wallet=provider_rows[0]["signer_id"],
                seller_ack_key=worker_rows[0]["worker_id"],
                seller_consent=_signed_consent(consents_by_role["seller"], terms),
                provider_consent=_signed_consent(consents_by_role["provider"], terms),
                seller_enrolment=_signed_enrolment(json.loads(worker_rows[0]["enrolment"])),
                bond_funded=bond_funded,
            )

        elif agreement is not None and agreement["settlement_mode"] not in (None, "simulated"):
            on_chain = agreement["chain_status"] == "confirmed"
            if on_chain and ev.type in ("workload.interrupted", "lease.revoked"):
                with store._tx() as db:
                    _, _, fields, sig_hex, _, _ = _validate_ack(db, run, ev, received_at)
                cmd = store.get_command(run_id, str(ev.ack.command_id))
                if cmd is None:
                    # Provider lease.revoked may arrive after workload.interrupted already confirmed release on chain.
                    state_now = chain_adapter.agreement_state(chain_adapter.agreement_address(terms))
                    if not (ev.type == "lease.revoked" and state_now.interrupted):
                        raise Refused(409, f"no controller command recorded for command_id {ev.ack.command_id}")
                    cmd = {"fields": {}, "signature": ""}
                chain_result = chain_adapter.accept_release(
                    run_id, terms, command=cmd, ack={"fields": fields, "signature": sig_hex}
                )
            elif on_chain and ev.type == "receipt.accepted":
                # Continuous bounded-batch on-chain metering before receipt expiry.
                batch_size = max(1, int(os.environ.get("LIFEBOAT_METER_BATCH_SIZE", "32")))
                receipts = store.accepted_receipts(run_id)
                posted = int(agreement["chain_metered_units"])
                pending_count = len(receipts) - posted
                expiring_soon = False
                if pending_count > 0:
                    oldest_pending = receipts[posted]["fields"]
                    exp = int(oldest_pending.get("expires_at", 0))
                    expiring_soon = exp > 0 and (exp - received_at) <= 60
                if pending_count >= batch_size or (pending_count > 0 and expiring_soon):
                    unexpired = [
                        r
                        for r in receipts
                        if int(r["fields"].get("expires_at", 0)) == 0
                        or int(r["fields"].get("expires_at", 0)) > received_at
                    ]
                    if len(unexpired) > posted:
                        chain_result = chain_adapter.meter_to(run_id, terms, unexpired)
                        store.mark_receipts_posted_on_chain(run_id, chain_result.last_sequence)
            elif on_chain and ev.type in ("delivery.accepted", "run.recovering"):
                receipts = [
                    r
                    for r in store.accepted_receipts(run_id)
                    if int(r["fields"].get("expires_at", 0)) == 0
                    or int(r["fields"].get("expires_at", 0)) > received_at
                ]
                if len(receipts) > int(agreement["chain_metered_units"]):
                    chain_result = chain_adapter.meter_to(run_id, terms, receipts)
                    store.mark_receipts_posted_on_chain(run_id, chain_result.last_sequence)
            elif on_chain and ev.type == "workload.resumed":
                with store._tx() as db:
                    _, _, fields, sig_hex, _, effective = _validate_ack(db, run, ev, received_at)
                if effective <= int(terms["resume_deadline"]):
                    chain_result = chain_adapter.confirm_resume(
                        run_id, terms, ack={"fields": fields, "signature": sig_hex}
                    )
            elif on_chain and ev.type == "settlement.confirmed":
                if (
                    run["interrupted"]
                    and agreement["resumed_at"] is None
                    and received_at <= int(terms["resume_deadline"])
                ):
                    raise Refused(409, "the seller has not resumed: settlement waits for resume_deadline")
                if run["interrupted"]:
                    receipts = [
                        r
                        for r in store.accepted_receipts(run_id)
                        if int(r["fields"].get("expires_at", 0)) == 0
                        or int(r["fields"].get("expires_at", 0)) > received_at
                    ]
                    if len(receipts) > int(agreement["chain_metered_units"]):
                        meter_res = chain_adapter.meter_to(run_id, terms, receipts)
                        store.mark_receipts_posted_on_chain(run_id, meter_res.last_sequence)
                chain_result = chain_adapter.settle_and_pay(
                    run_id,
                    terms,
                    interrupted=bool(run["interrupted"]),
                    mutual=bool(ev.detail.get("mutual")),
                )
    except ChainError as exc:
        raise Refused(502, f"on-chain {ev.type} failed: {exc}") from exc

    return store.advance(run_id, lambda db, run: decide(db, run, ev, received_at, chain_result=chain_result))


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
        chain_status = a.get("chain_status") or "none"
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
            "chain_status": chain_status,
            "tx_signature": a["tx_signature"],
            "network_id": None if a["settlement_mode"] == "simulated" else int(f["network_id"]),
            "provenance": "MEASURED" if chain_status in ("confirmed", "finalized") else "CONFIGURED",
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
