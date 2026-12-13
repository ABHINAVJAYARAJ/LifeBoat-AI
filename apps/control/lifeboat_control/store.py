"""Durable state on SQLite WAL: append-only events, run state, idempotency, workers.

All SQL lives here so the PostgreSQL migration (docs/adr/0001) touches one module.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from lifeboat_schema.saga import RunState, State, TransitionError, reduce

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
  run_id TEXT PRIMARY KEY,
  scenario_id TEXT NOT NULL,
  state TEXT NOT NULL,
  interrupted INTEGER NOT NULL DEFAULT 0,
  resumed INTEGER NOT NULL DEFAULT 0,
  checkpointed INTEGER NOT NULL DEFAULT 0,
  isolated INTEGER NOT NULL DEFAULT 0,
  latest_seq INTEGER NOT NULL,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
  run_id TEXT NOT NULL REFERENCES runs(run_id),
  seq INTEGER NOT NULL,
  type TEXT NOT NULL,
  occurred_at TEXT NOT NULL,
  source TEXT NOT NULL,
  provenance TEXT NOT NULL,
  payload TEXT NOT NULL,
  PRIMARY KEY (run_id, seq)
);
CREATE TABLE IF NOT EXISTS idempotency (
  key TEXT PRIMARY KEY,
  request_sha256 TEXT NOT NULL,
  run_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS worker_challenges (
  worker_id TEXT PRIMARY KEY,
  challenge TEXT NOT NULL,
  expires_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS providers (
  provider_id TEXT PRIMARY KEY,
  signer_id TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS parties (
  role TEXT NOT NULL,
  party_id TEXT NOT NULL,
  signer_id TEXT NOT NULL,
  PRIMARY KEY (role, party_id)
);
CREATE TABLE IF NOT EXISTS agreements (
  run_id TEXT PRIMARY KEY REFERENCES runs(run_id),
  agreement_id TEXT NOT NULL UNIQUE,
  terms TEXT NOT NULL,
  terms_body TEXT NOT NULL,
  terms_hash TEXT NOT NULL,
  consents TEXT NOT NULL DEFAULT '[]',
  settlement_mode TEXT,
  tx_signature TEXT,
  chain_status TEXT NOT NULL DEFAULT 'none',
  agreement_address TEXT,
  funded_at INTEGER,
  chain_metered_units INTEGER NOT NULL DEFAULT 0,
  chain_balances TEXT,
  bond_funded INTEGER NOT NULL DEFAULT 0,
  buyer_epoch INTEGER,
  accepted_units INTEGER NOT NULL DEFAULT 0,
  receipt_sequence INTEGER NOT NULL DEFAULT 0,
  resumed_at INTEGER,
  ledger TEXT
);
CREATE TABLE IF NOT EXISTS commands (
  run_id TEXT NOT NULL REFERENCES runs(run_id),
  command_id TEXT NOT NULL,
  kind INTEGER NOT NULL,
  fields TEXT NOT NULL,
  signature TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY (run_id, command_id)
);
CREATE TABLE IF NOT EXISTS accepted_receipts (
  run_id TEXT NOT NULL REFERENCES runs(run_id),
  sequence INTEGER NOT NULL,
  job_id TEXT NOT NULL,
  fields TEXT NOT NULL,
  signature TEXT NOT NULL,
  posted_on_chain INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (run_id, sequence)
);
CREATE TABLE IF NOT EXISTS used_evidence (
  run_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  id TEXT NOT NULL,
  PRIMARY KEY (run_id, kind, id)
);
CREATE TABLE IF NOT EXISTS workers (
  worker_id TEXT PRIMARY KEY,
  provider_id TEXT NOT NULL,
  pool_id TEXT NOT NULL,
  resource_class TEXT NOT NULL,
  capacity INTEGER NOT NULL,
  enrolment TEXT,
  last_seen_at TEXT,
  slot_id TEXT,
  lease_epoch INTEGER NOT NULL DEFAULT 0,
  heartbeat_sequence INTEGER NOT NULL DEFAULT 0
);
"""


class Conflict(Exception):
    """State conflict (HTTP 409)."""


class NotFound(Exception):
    pass


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Store:
    def __init__(self, path: str | Path):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        db = self._connect()
        try:
            db.executescript(SCHEMA)
            # Databases created before the isolation guard: the flag is rebuilt from the event log.
            if "isolated" not in {c["name"] for c in db.execute("PRAGMA table_info(runs)")}:
                db.execute("ALTER TABLE runs ADD COLUMN isolated INTEGER NOT NULL DEFAULT 0")
                db.execute(
                    "UPDATE runs SET isolated=1 "
                    "WHERE run_id IN (SELECT run_id FROM events WHERE type='isolation.confirmed')"
                )
            agreement_cols = {c["name"] for c in db.execute("PRAGMA table_info(agreements)")}
            for col, ddl in (
                ("chain_status", "TEXT NOT NULL DEFAULT 'none'"),
                ("agreement_address", "TEXT"),
                ("funded_at", "INTEGER"),
                ("chain_metered_units", "INTEGER NOT NULL DEFAULT 0"),
                ("chain_balances", "TEXT"),
            ):
                if col not in agreement_cols:
                    db.execute(f"ALTER TABLE agreements ADD COLUMN {col} {ddl}")
            if "enrolment" not in {c["name"] for c in db.execute("PRAGMA table_info(workers)")}:
                db.execute("ALTER TABLE workers ADD COLUMN enrolment TEXT")
        finally:
            db.close()

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=FULL")
        db.execute("PRAGMA foreign_keys=ON")
        return db

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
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

    # --- runs and events -------------------------------------------------

    @staticmethod
    def _insert_event(db, run_id, seq, type_, source, provenance, payload) -> None:
        db.execute(
            "INSERT INTO events VALUES (?,?,?,?,?,?,?)",
            (run_id, seq, type_, now_iso(), source, provenance, json.dumps(payload, sort_keys=True)),
        )

    def create_run(self, scenario_id: str, idempotency_key: str, request: dict) -> tuple[str, bool]:
        """Create a run with its run.created event. Returns (run_id, created)."""
        digest = hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()
        with self._tx() as db:
            row = db.execute("SELECT * FROM idempotency WHERE key=?", (idempotency_key,)).fetchone()
            if row:
                if row["request_sha256"] != digest:
                    raise Conflict("idempotency key reused with a different payload")
                return row["run_id"], False
            run_id = str(uuid.uuid4())
            state = reduce(RunState(), "run.created")
            db.execute(
                "INSERT INTO runs (run_id, scenario_id, state, latest_seq, created_at) VALUES (?,?,?,?,?)",
                (run_id, scenario_id, state.state.value, state.seq, now_iso()),
            )
            self._insert_event(
                db, run_id, state.seq, "run.created", "control", "CONFIGURED", {"scenario_id": scenario_id}
            )
            db.execute("INSERT INTO idempotency VALUES (?,?,?)", (idempotency_key, digest, run_id))
            return run_id, True

    def append_event(self, run_id: str, type_: str, source: str, provenance: str, payload: dict[str, Any]) -> int:
        """Append one event if the saga allows it. Returns its sequence number."""
        return self.advance(run_id, lambda db, run: (type_, source, provenance, payload))[0]

    def advance(self, run_id: str, decide: Callable[[sqlite3.Connection, dict], tuple]) -> tuple[int, str]:
        """Append the event `decide` returns, in the transaction that read the run.

        `decide(db, run)` returns (type, source, provenance, payload) and may write
        its own rows; they commit with the event or not at all. Returns (seq, type).
        """
        with self._tx() as db:
            row = db.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
            if not row:
                raise NotFound(run_id)
            current = RunState(
                State(row["state"]),
                row["latest_seq"],
                bool(row["interrupted"]),
                bool(row["resumed"]),
                bool(row["checkpointed"]),
                bool(row["isolated"]),
            )
            type_, source, provenance, payload = decide(db, dict(row))
            try:
                nxt = reduce(current, type_)
            except TransitionError as exc:
                raise Conflict(str(exc)) from exc
            self._insert_event(db, run_id, nxt.seq, type_, source, provenance, payload)
            db.execute(
                "UPDATE runs SET state=?, interrupted=?, resumed=?, checkpointed=?, isolated=?, latest_seq=? "
                "WHERE run_id=?",
                (
                    nxt.state.value,
                    int(nxt.interrupted),
                    int(nxt.resumed),
                    int(nxt.checkpointed),
                    int(nxt.isolated),
                    nxt.seq,
                    run_id,
                ),
            )
            return nxt.seq, type_

    def read(self, sql: str, params: tuple = ()) -> list[dict]:
        db = self._connect()
        try:
            return [dict(r) for r in db.execute(sql, params).fetchall()]
        finally:
            db.close()

    def add_party(self, role: str, party_id: str, signer_id: str) -> None:
        with self._tx() as db:
            row = db.execute("SELECT signer_id FROM parties WHERE role=? AND party_id=?", (role, party_id)).fetchone()
            if row and row["signer_id"] != signer_id:
                raise Conflict("party already registered with a different key")
            db.execute("INSERT OR IGNORE INTO parties VALUES (?,?,?)", (role, party_id, signer_id))

    def get_run(self, run_id: str) -> dict:
        db = self._connect()
        try:
            row = db.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        finally:
            db.close()
        if not row:
            raise NotFound(run_id)
        return dict(row)

    def events_after(self, run_id: str, seq: int) -> list[dict]:
        db = self._connect()
        try:
            rows = db.execute("SELECT * FROM events WHERE run_id=? AND seq>? ORDER BY seq", (run_id, seq)).fetchall()
        finally:
            db.close()
        return [
            {
                "schema_version": 1,
                "run_id": r["run_id"],
                "seq": r["seq"],
                "type": r["type"],
                "occurred_at": r["occurred_at"],
                "source": r["source"],
                "provenance": r["provenance"],
                "payload": json.loads(r["payload"]),
            }
            for r in rows
        ]

    # --- workers ---------------------------------------------------------

    def add_provider(self, provider_id: str, signer_id: str) -> None:
        with self._tx() as db:
            row = db.execute("SELECT signer_id FROM providers WHERE provider_id=?", (provider_id,)).fetchone()
            if row:
                if row["signer_id"] != signer_id:
                    raise Conflict("provider already registered with a different key")
                return
            if db.execute("SELECT 1 FROM providers WHERE signer_id=?", (signer_id,)).fetchone():
                raise Conflict("key already registered for another provider")
            db.execute("INSERT INTO providers VALUES (?,?)", (provider_id, signer_id))

    def provider_key(self, provider_id: str) -> str | None:
        db = self._connect()
        try:
            row = db.execute("SELECT signer_id FROM providers WHERE provider_id=?", (provider_id,)).fetchone()
        finally:
            db.close()
        return row["signer_id"] if row else None

    def add_challenge(self, worker_id: str, challenge: str, expires_at: int, now: int) -> None:
        """Keep one live challenge per granted worker key, so issuance cannot grow storage."""
        with self._tx() as db:
            db.execute("DELETE FROM worker_challenges WHERE expires_at < ?", (now,))
            db.execute("INSERT OR REPLACE INTO worker_challenges VALUES (?,?,?)", (worker_id, challenge, expires_at))

    def register_worker(self, challenge: str, now: int, worker: dict) -> None:
        with self._tx() as db:
            row = db.execute("SELECT * FROM worker_challenges WHERE worker_id=?", (worker["worker_id"],)).fetchone()
            if not row or row["challenge"] != challenge or row["expires_at"] < now:
                raise Conflict("challenge unknown, used or expired")
            db.execute("DELETE FROM worker_challenges WHERE worker_id=?", (worker["worker_id"],))
            if db.execute("SELECT 1 FROM workers WHERE worker_id=?", (worker["worker_id"],)).fetchone():
                raise Conflict("worker already registered")
            db.execute(
                "INSERT INTO workers (worker_id, provider_id, pool_id, resource_class, capacity, enrolment) "
                "VALUES (:worker_id, :provider_id, :pool_id, :resource_class, :capacity, :enrolment)",
                {"enrolment": None, **worker},
            )

    def heartbeat(self, worker_id: str, slot_id: str | None, lease_epoch: int, sequence: int) -> dict:
        """Record a verified heartbeat. `fenced` is true when the worker's epoch is stale."""
        with self._tx() as db:
            row = db.execute("SELECT * FROM workers WHERE worker_id=?", (worker_id,)).fetchone()
            if not row:
                raise NotFound(worker_id)
            if sequence <= row["heartbeat_sequence"]:
                raise Conflict("heartbeat sequence not increasing")
            fenced = lease_epoch != row["lease_epoch"] or slot_id != row["slot_id"]
            db.execute(
                "UPDATE workers SET heartbeat_sequence=?, last_seen_at=? WHERE worker_id=?",
                (sequence, now_iso(), worker_id),
            )
            return {"lease_epoch": row["lease_epoch"], "fenced": fenced}

    def get_worker(self, worker_id: str) -> dict:
        db = self._connect()
        try:
            row = db.execute("SELECT * FROM workers WHERE worker_id=?", (worker_id,)).fetchone()
        finally:
            db.close()
        if not row:
            raise NotFound(worker_id)
        return dict(row)

    # --- controller commands and accepted receipts -----------------------

    def save_command(self, run_id: str, command_id: str, kind: int, fields: dict, signature: str) -> None:
        with self._tx() as db:
            row = db.execute(
                "SELECT signature FROM commands WHERE run_id=? AND command_id=?", (run_id, command_id)
            ).fetchone()
            if row:
                if row["signature"] != signature:
                    raise Conflict(f"command {command_id} already recorded with a different signature")
                return
            db.execute(
                "INSERT INTO commands (run_id, command_id, kind, fields, signature, created_at) VALUES (?,?,?,?,?,?)",
                (run_id, command_id, kind, json.dumps(fields, sort_keys=True), signature, now_iso()),
            )

    def get_command(self, run_id: str, command_id: str) -> dict | None:
        db = self._connect()
        try:
            row = db.execute(
                "SELECT kind, fields, signature FROM commands WHERE run_id=? AND command_id=?", (run_id, command_id)
            ).fetchone()
        finally:
            db.close()
        if not row:
            return None
        return {"kind": row["kind"], "fields": json.loads(row["fields"]), "signature": row["signature"]}

    def accepted_receipts(self, run_id: str) -> list[dict]:
        db = self._connect()
        try:
            rows = db.execute(
                "SELECT fields, signature FROM accepted_receipts WHERE run_id=? ORDER BY sequence", (run_id,)
            ).fetchall()
        finally:
            db.close()
        return [{"fields": json.loads(r["fields"]), "signature": r["signature"]} for r in rows]

    def mark_receipts_posted_on_chain(self, run_id: str, upto_sequence: int) -> None:
        with self._tx() as db:
            db.execute(
                "UPDATE accepted_receipts SET posted_on_chain=1 WHERE run_id=? AND sequence<=?",
                (run_id, upto_sequence),
            )
            db.execute(
                "UPDATE agreements SET chain_metered_units=MAX(chain_metered_units, ?) WHERE run_id=?",
                (upto_sequence, run_id),
            )
