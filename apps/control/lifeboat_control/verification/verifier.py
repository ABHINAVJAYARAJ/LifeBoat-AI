"""Row-level verifier with a durable accepted-job ledger and Ed25519 meter receipts.

For each submitted job the verifier checks the job id derivation, the input
commitment against its own copy of the inputs, the output range, the output
commitment and the output itself (exact recomputation, or a per-row Freivalds
check if the agreement's verification policy says so). Only then, inside one
SQLite transaction that also checks the current lease epoch, it assigns the next
sequence and cumulative count and signs a `receipt` (packages/schema/layouts.json).

A signed receipt only counts once it is posted: the settlement side accepted it
(`ReceiptValidator.validate`) and reported it back with `mark_posted`. On failover
(`set_lease` to a higher epoch) every receipt signed but not yet posted is void, and
sequence/cumulative go back to the last posted values. A voided job is no longer
held: re-submitted under the new epoch, it is signed again and paid once.

Invariants enforced by the schema and the transaction:
- a job id has at most one live (signed or posted) receipt per agreement;
- cumulative accepted units increase by exactly one per receipt and never exceed max_units;
- receipts are posted in sequence order, so the posted count is a contiguous prefix;
- work submitted under a stale lease epoch or for another slot is never accepted.
"""

from __future__ import annotations

import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from lifeboat_schema import wire

from .risk import RiskInputs, job_id, output_commitment

SCHEMA = """
CREATE TABLE IF NOT EXISTS agreements (
  agreement_id TEXT PRIMARY KEY,
  terms_hash TEXT NOT NULL,
  slot_id TEXT,
  lease_epoch INTEGER,
  sequence INTEGER NOT NULL DEFAULT 0,
  cumulative INTEGER NOT NULL DEFAULT 0,
  posted_sequence INTEGER NOT NULL DEFAULT 0,
  posted_cumulative INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS accepted (
  agreement_id TEXT NOT NULL,
  job_id TEXT NOT NULL,
  row INTEGER NOT NULL,
  input_sha256 TEXT NOT NULL,
  output_sha256 TEXT NOT NULL,
  slot_id TEXT NOT NULL,
  lease_epoch INTEGER NOT NULL,
  sequence INTEGER NOT NULL,
  cumulative INTEGER NOT NULL,
  issued_at INTEGER NOT NULL,
  expires_at INTEGER NOT NULL,
  signature TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'signed' CHECK (status IN ('signed', 'posted', 'void'))
);
CREATE UNIQUE INDEX IF NOT EXISTS accepted_live_job ON accepted (agreement_id, job_id) WHERE status != 'void';
CREATE UNIQUE INDEX IF NOT EXISTS accepted_live_seq ON accepted (agreement_id, sequence) WHERE status != 'void';
CREATE UNIQUE INDEX IF NOT EXISTS accepted_live_cum ON accepted (agreement_id, cumulative) WHERE status != 'void';
CREATE TABLE IF NOT EXISTS rejected (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  agreement_id TEXT NOT NULL,
  job_id TEXT,
  row INTEGER,
  reason TEXT NOT NULL,
  output_sha256 TEXT,
  lease_epoch INTEGER,
  at INTEGER NOT NULL
);
"""

POLICIES = ("full", "freivalds")


class LeaseConflict(Exception):
    """set_lease would not move the epoch strictly forward."""


class PostRejected(ValueError):
    """mark_posted named a receipt that is unknown, void or out of sequence order."""


@dataclass(frozen=True)
class Decision:
    job_id: str | None
    row: int | None
    accepted: bool
    reason: str | None = None
    receipt: dict | None = None  # {"fields": ..., "signature": hex}


class Verifier:
    def __init__(
        self,
        db_path: str | Path,
        signing_key,
        terms: dict,
        inputs: RiskInputs,
        *,
        policy: str = "full",
        clock=time.time,
    ):
        if policy not in POLICIES:
            raise ValueError(f"unknown verification policy {policy}")
        if wire.public_key_hex(signing_key) != terms["verifier_id"]:
            raise ValueError("signing key is not the verifier named in the terms")
        self.key, self.terms, self.inputs, self.policy, self.clock = signing_key, terms, inputs, policy, clock
        self.terms_hash = wire.digest("terms", terms)
        self.agreement_id = terms["agreement_id"]
        self.max_units = int(terms["max_units"])
        self.path = str(db_path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        db = self._connect()
        try:
            columns = {r["name"] for r in db.execute("PRAGMA table_info(accepted)")}
            if columns and "status" not in columns:
                raise ValueError("ledger predates posted/void receipt tracking; start a fresh ledger")
            db.executescript(SCHEMA)
            db.execute(
                "INSERT OR IGNORE INTO agreements (agreement_id, terms_hash) VALUES (?,?)",
                (self.agreement_id, self.terms_hash),
            )
            row = db.execute("SELECT terms_hash FROM agreements WHERE agreement_id=?", (self.agreement_id,)).fetchone()
            if row["terms_hash"] != self.terms_hash:
                raise ValueError("ledger holds this agreement under different terms")
        finally:
            db.close()

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=FULL")
        return db

    @contextmanager
    def _tx(self):
        db = self._connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise
        finally:
            db.close()

    # --- lease ------------------------------------------------------------

    def set_lease(self, slot_id: str, lease_epoch: int, *, settled_sequence: int) -> None:
        """Record the controller's current lease. The epoch only moves forward.

        `settled_sequence` is the last sequence settlement has accepted (`ReceiptValidator.sequence`).
        Receipts up to it are marked posted first, so a failover that races `mark_posted` never
        voids work settlement already accepted. Every other receipt signed but not posted under an
        older epoch is then void, and sequence/cumulative reset to the last posted values.
        """
        if type(lease_epoch) is not int or not 0 <= lease_epoch < 2**64:
            raise LeaseConflict("lease epoch must be an integer in the u64 range")
        if type(settled_sequence) is not int or settled_sequence < 0:
            raise LeaseConflict("settled sequence must be a non-negative integer")
        with self._tx() as db:
            row = db.execute(
                "SELECT lease_epoch, posted_sequence FROM agreements WHERE agreement_id=?", (self.agreement_id,)
            ).fetchone()
            if row["lease_epoch"] is not None and lease_epoch <= row["lease_epoch"]:
                raise LeaseConflict(f"epoch {lease_epoch} does not advance {row['lease_epoch']}")
            posted = row["posted_sequence"]
            if settled_sequence < posted:
                raise LeaseConflict(f"settled sequence {settled_sequence} is behind posted sequence {posted}")
            if settled_sequence > posted:
                pending = db.execute(
                    "SELECT sequence, cumulative FROM accepted WHERE agreement_id=? AND status='signed' "
                    "AND sequence>? AND sequence<=? ORDER BY sequence",
                    (self.agreement_id, posted, settled_sequence),
                ).fetchall()
                if [r["sequence"] for r in pending] != list(range(posted + 1, settled_sequence + 1)):
                    raise LeaseConflict(f"settlement reports sequence {settled_sequence} this verifier did not sign")
                db.execute(
                    "UPDATE accepted SET status='posted' WHERE agreement_id=? AND status='signed' AND sequence<=?",
                    (self.agreement_id, settled_sequence),
                )
                db.execute(
                    "UPDATE agreements SET posted_sequence=?, posted_cumulative=? WHERE agreement_id=?",
                    (settled_sequence, pending[-1]["cumulative"], self.agreement_id),
                )
            db.execute(
                "UPDATE accepted SET status='void' WHERE agreement_id=? AND status='signed' AND lease_epoch<?",
                (self.agreement_id, lease_epoch),
            )
            db.execute(
                "UPDATE agreements SET slot_id=?, lease_epoch=?, sequence=posted_sequence, "
                "cumulative=posted_cumulative WHERE agreement_id=?",
                (slot_id, lease_epoch, self.agreement_id),
            )

    def mark_posted(self, receipt: dict) -> None:
        """Record that settlement accepted `receipt`. Idempotent; receipts post in sequence order.

        Trusts its caller: call it only after `ReceiptValidator.validate(receipt)` succeeded, since a
        posted receipt survives failover and is never re-signed.
        """
        f = receipt["fields"]
        with self._tx() as db:
            row = db.execute(
                "SELECT status, sequence, cumulative FROM accepted WHERE agreement_id=? AND sequence=? AND signature=?",
                (self.agreement_id, int(f["sequence"]), receipt["signature"]),
            ).fetchone()
            if row is None:
                raise PostRejected("unknown receipt")
            if row["status"] == "void":
                raise PostRejected("receipt is void: it was not posted before failover")
            if row["status"] == "posted":
                return
            agreement = db.execute(
                "SELECT posted_sequence FROM agreements WHERE agreement_id=?", (self.agreement_id,)
            ).fetchone()
            if row["sequence"] != agreement["posted_sequence"] + 1:
                raise PostRejected("receipts are posted in sequence order")
            db.execute(
                "UPDATE accepted SET status='posted' WHERE agreement_id=? AND sequence=? AND status='signed'",
                (self.agreement_id, row["sequence"]),
            )
            db.execute(
                "UPDATE agreements SET posted_sequence=?, posted_cumulative=? WHERE agreement_id=?",
                (row["sequence"], row["cumulative"], self.agreement_id),
            )

    # --- verification -----------------------------------------------------

    def _check(self, jobs: list[dict]) -> list[str | None]:
        """Pure checks (no ledger). Returns a rejection reason or None per job."""
        reasons: list[str | None] = [None] * len(jobs)
        pending, rows, outs = [], [], []
        for i, job in enumerate(jobs):
            try:
                row, jid, out = job["row"], job["job_id"], job["output"]
                if not isinstance(row, int) or isinstance(row, bool) or not 0 <= row < self.inputs.rows:
                    reasons[i] = "row_out_of_range"
                    continue
                if jid != job_id(self.agreement_id, row):
                    reasons[i] = "wrong_job_id"
                    continue
                if job["input_sha256"] != self.inputs.input_commitment(row):
                    reasons[i] = "input_commitment_mismatch"
                    continue
                if (
                    not isinstance(out, list)
                    or len(out) != self.inputs.k
                    or any(isinstance(v, bool) or not isinstance(v, int) for v in out)
                ):
                    reasons[i] = "malformed_output"
                    continue
                if any(abs(v) > self.inputs.output_bound for v in out):
                    reasons[i] = "output_out_of_range"
                    continue
                if job["output_sha256"] != output_commitment(jid, out):
                    reasons[i] = "output_commitment_mismatch"
                    continue
            except (KeyError, TypeError, ValueError):
                reasons[i] = "malformed_job"
                continue
            pending.append(i)
            rows.append(row)
            outs.append(out)
        if pending:
            claimed = np.array(outs, dtype=np.int64)
            if self.policy == "full":
                ok = (self.inputs.recompute(rows) == claimed).all(axis=1)
            else:
                ok = self.inputs.freivalds(rows, claimed)
            for i, good in zip(pending, ok, strict=True):
                if not good:
                    reasons[i] = "wrong_output"
        return reasons

    def _receipt_fields(self, job: dict, slot_id: str, epoch: int, seq: int, cum: int, issued: int) -> dict:
        t = self.terms
        return {
            "version": "1",
            "network_id": t["network_id"],
            "program_id": t["program_id"],
            "agreement_id": self.agreement_id,
            "terms_hash": self.terms_hash,
            "provider_id": t["provider_id"],
            "buyer_id": t["buyer_id"],
            "slot_id": slot_id,
            "lease_epoch": str(epoch),
            "job_id": job["job_id"],
            "input_sha256": job["input_sha256"],
            "output_sha256": job["output_sha256"],
            "cumulative_accepted_units": str(cum),
            "sequence": str(seq),
            "issued_at": str(issued),
            "expires_at": t["expires_at"],
            "verifier_id": t["verifier_id"],
        }

    def submit_batch(self, jobs: list[dict], *, slot_id: str, lease_epoch: int) -> list[Decision]:
        reasons = self._check(jobs)
        decisions: list[Decision] = []
        now = int(self.clock())
        with self._tx() as db:
            agreement = db.execute("SELECT * FROM agreements WHERE agreement_id=?", (self.agreement_id,)).fetchone()
            seq, cum = agreement["sequence"], agreement["cumulative"]
            if agreement["lease_epoch"] is None:
                fence_reason = "no_lease"
            elif lease_epoch != agreement["lease_epoch"]:
                fence_reason = "stale_epoch"
            elif slot_id != agreement["slot_id"]:
                fence_reason = "wrong_slot"
            elif now >= int(self.terms["expires_at"]):
                fence_reason = "agreement_expired"
            else:
                fence_reason = None
            for job, reason in zip(jobs, reasons, strict=True):
                jid = job.get("job_id") if isinstance(job, dict) else None
                row = job.get("row") if isinstance(job, dict) else None
                reason = fence_reason or reason
                if reason is None:
                    if db.execute(
                        "SELECT 1 FROM accepted WHERE agreement_id=? AND job_id=? AND status!='void'",
                        (self.agreement_id, jid),
                    ).fetchone():
                        reason = "duplicate"
                    elif cum >= self.max_units:
                        reason = "over_cap"
                if reason is not None:
                    db.execute(
                        "INSERT INTO rejected (agreement_id, job_id, row, reason, output_sha256, lease_epoch, at) "
                        "VALUES (?,?,?,?,?,?,?)",
                        (
                            self.agreement_id,
                            jid if isinstance(jid, str) else None,
                            row if isinstance(row, int) else None,
                            reason,
                            job.get("output_sha256") if isinstance(job, dict) else None,
                            lease_epoch,
                            now,
                        ),
                    )
                    decisions.append(Decision(jid, row, False, reason))
                    continue
                seq, cum = seq + 1, cum + 1
                fields = self._receipt_fields(job, slot_id, lease_epoch, seq, cum, now)
                signature = wire.sign("receipt", fields, self.key)
                db.execute(
                    "INSERT INTO accepted (agreement_id, job_id, row, input_sha256, output_sha256, slot_id, "
                    "lease_epoch, sequence, cumulative, issued_at, expires_at, signature) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        self.agreement_id,
                        jid,
                        row,
                        job["input_sha256"],
                        job["output_sha256"],
                        slot_id,
                        lease_epoch,
                        seq,
                        cum,
                        now,
                        int(fields["expires_at"]),
                        signature,
                    ),
                )
                decisions.append(Decision(jid, row, True, None, {"fields": fields, "signature": signature}))
            db.execute(
                "UPDATE agreements SET sequence=?, cumulative=? WHERE agreement_id=?", (seq, cum, self.agreement_id)
            )
        return decisions

    # --- queries ----------------------------------------------------------

    def accepted_rows(self) -> set[int]:
        db = self._connect()
        try:
            rows = db.execute("SELECT row FROM accepted WHERE agreement_id=? AND status!='void'", (self.agreement_id,))
            return {r["row"] for r in rows}
        finally:
            db.close()

    def _agreement(self, column: str) -> int:
        db = self._connect()
        try:
            return db.execute(f"SELECT {column} FROM agreements WHERE agreement_id=?", (self.agreement_id,)).fetchone()[
                0
            ]
        finally:
            db.close()

    def cumulative(self) -> int:
        """Units with a live (signed or posted) receipt."""
        return self._agreement("cumulative")

    def posted_cumulative(self) -> int:
        """Units settlement has accepted; what carries over a failover."""
        return self._agreement("posted_cumulative")

    def receipts(self, *, include_void: bool = False) -> list[dict]:
        """Live receipts (or all, with voided ones) in signing order, re-encoded from the ledger."""
        db = self._connect()
        try:
            rows = db.execute(
                "SELECT * FROM accepted WHERE agreement_id=? AND (? OR status!='void') ORDER BY rowid",
                (self.agreement_id, include_void),
            ).fetchall()
        finally:
            db.close()
        out = []
        for r in rows:
            job = {"job_id": r["job_id"], "input_sha256": r["input_sha256"], "output_sha256": r["output_sha256"]}
            fields = self._receipt_fields(job, r["slot_id"], r["lease_epoch"], r["sequence"], r["cumulative"], 0)
            fields["issued_at"] = str(r["issued_at"])
            fields["expires_at"] = str(r["expires_at"])
            out.append({"fields": fields, "signature": r["signature"]})
        return out

    def rejections(self) -> list[dict]:
        db = self._connect()
        try:
            return [
                dict(r)
                for r in db.execute(
                    "SELECT job_id, row, reason, lease_epoch FROM rejected WHERE agreement_id=? ORDER BY id",
                    (self.agreement_id,),
                )
            ]
        finally:
            db.close()
