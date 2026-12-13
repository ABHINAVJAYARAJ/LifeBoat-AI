"""Journalled transaction submission with reconciliation.

A financial transaction is never blindly retried. Each logical action has an
idempotency key. The signed transaction is written to a SQLite journal before
it is sent, so after a crash, a timeout or a lost response the same signed
bytes can be looked up on-chain by signature. A new transaction for the same
key is signed only once the old one is provably dead: the node has never seen
its signature and the cluster's block height is past the transaction's
`lastValidBlockHeight`, after which no validator can include it.
"""

from __future__ import annotations

import enum
import hashlib
import sqlite3
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from solders.hash import Hash
from solders.instruction import Instruction
from solders.keypair import Keypair
from solders.message import Message
from solders.transaction import Transaction

from .rpc import Rpc, RpcError
from .state import error_name


class Outcome(enum.Enum):
    PENDING = "pending"  # signed and journalled; outcome not yet known
    CONFIRMED = "confirmed"  # executed successfully at the client's commitment
    FAILED = "failed"  # executed and rejected by a programme, or rejected in preflight; no state change
    EXPIRED = "expired"  # provably never executed; safe to sign again


class IntentConflict(RuntimeError):
    """The idempotency key was already used for different instructions."""


@dataclass(frozen=True)
class Intent:
    key: str
    outcome: Outcome
    signature: str
    last_valid_block_height: int
    error: str | None
    attempts: int


_SCHEMA = """
CREATE TABLE IF NOT EXISTS chain_intents (
    key TEXT PRIMARY KEY,
    payload_sha256 TEXT NOT NULL,
    signature TEXT NOT NULL,
    raw BLOB NOT NULL,
    last_valid_block_height INTEGER NOT NULL,
    outcome TEXT NOT NULL,
    error TEXT,
    attempts INTEGER NOT NULL
)
"""


def _describe(err: object) -> str:
    """Readable form of a transaction error, naming the programme's custom error."""
    if isinstance(err, dict) and "InstructionError" in err:
        index, detail = err["InstructionError"]
        if isinstance(detail, dict) and "Custom" in detail:
            return f"instruction {index}: {error_name(detail['Custom'])}"
        return f"instruction {index}: {detail}"
    return str(err)


class EscrowClient:
    def __init__(self, rpc: Rpc, journal: Path | str, *, clock: Callable[[], float] = time.monotonic):
        self.rpc = rpc
        self._clock = clock
        self._db = sqlite3.connect(str(journal), isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=FULL")
        self._db.execute(_SCHEMA)

    def close(self) -> None:
        self._db.close()

    def intent(self, key: str) -> Intent | None:
        row = self._db.execute(
            "SELECT key, outcome, signature, last_valid_block_height, error, attempts FROM chain_intents WHERE key = ?",
            (key,),
        ).fetchone()
        return None if row is None else Intent(row[0], Outcome(row[1]), row[2], row[3], row[4], row[5])

    def submit(
        self,
        key: str,
        instructions: Sequence[Instruction],
        payer: Keypair,
        signers: Sequence[Keypair] = (),
        *,
        wait_secs: float = 30.0,
    ) -> Intent:
        """Execute `instructions` at most once for `key` and report what is known.

        Returns PENDING when the outcome could not be established in
        `wait_secs`; call `reconcile(key)` later. Calling `submit` again with
        the same key and instructions is always safe.
        """
        payload = hashlib.sha256(
            b"".join(bytes(ix) for ix in instructions) + b"".join(bytes(k.pubkey()) for k in (payer, *signers))
        ).hexdigest()
        row = self._db.execute("SELECT payload_sha256 FROM chain_intents WHERE key = ?", (key,)).fetchone()
        if row is not None:
            if row[0] != payload:
                raise IntentConflict(f"intent {key!r} already exists with different instructions")
            known = self.reconcile(key, wait_secs=wait_secs)
            if known.outcome is not Outcome.EXPIRED:
                return known

        deadline = self._clock() + wait_secs
        while True:
            blockhash, last_valid = self.rpc.latest_blockhash()
            message = Message.new_with_blockhash(list(instructions), payer.pubkey(), Hash.from_string(blockhash))
            transaction = Transaction([payer, *signers], message, Hash.from_string(blockhash))
            signature = str(transaction.signatures[0])
            # Identical instructions under another key sign to the same transaction while the
            # blockhash is unchanged; the cluster would run it once for both intents.
            shared = self._db.execute(
                "SELECT 1 FROM chain_intents WHERE signature = ? AND key != ?", (signature, key)
            ).fetchone()
            if shared is None:
                break
            if self._clock() >= deadline:
                raise IntentConflict(f"intent {key!r} would share a transaction with another intent; retry")
            time.sleep(0.4)
        # Durable before the first byte leaves the process. Only one writer may claim a new key or
        # replace an expired transaction; a writer that loses the race adopts the journalled one.
        if row is None:
            claimed = self._db.execute(
                "INSERT INTO chain_intents (key, payload_sha256, signature, raw, last_valid_block_height, outcome,"
                " error, attempts) VALUES (?, ?, ?, ?, ?, 'pending', NULL, 1) ON CONFLICT(key) DO NOTHING",
                (key, payload, signature, bytes(transaction), last_valid),
            )
        else:
            claimed = self._db.execute(
                "UPDATE chain_intents SET signature = ?, raw = ?, last_valid_block_height = ?, outcome = 'pending',"
                " error = NULL, attempts = attempts + 1 WHERE key = ? AND outcome = 'expired' AND signature = ?",
                (signature, bytes(transaction), last_valid, key, known.signature),
            )
        if claimed.rowcount != 1:
            return self.submit(key, instructions, payer, signers, wait_secs=wait_secs)
        self._send(key, bytes(transaction))
        return self.reconcile(key, wait_secs=wait_secs)

    def reconcile(self, key: str, *, wait_secs: float = 0.0) -> Intent:
        """Establish the outcome of a journalled transaction from chain state.

        While the outcome is unknown and the blockhash is still valid the same
        signed bytes are re-sent; the cluster deduplicates by signature, so
        this cannot execute the transaction twice.
        """
        deadline = self._clock() + wait_secs
        while True:
            intent = self.intent(key)
            if intent is None:
                raise KeyError(key)
            if intent.outcome is not Outcome.PENDING:
                return intent
            try:
                status = self.rpc.signature_status(intent.signature)
                if status is not None:
                    if status.get("err") is not None:
                        return self._finish(key, Outcome.FAILED, _describe(status["err"]))
                    if status.get("confirmationStatus") in self._accepted_levels():
                        return self._finish(key, Outcome.CONFIRMED, None)
                elif self.rpc.block_height() > intent.last_valid_block_height:
                    # Ask once more: the transaction may have landed in the last valid block.
                    if self.rpc.signature_status(intent.signature) is None:
                        return self._finish(key, Outcome.EXPIRED, None)
                    continue
                else:
                    raw = self._db.execute("SELECT raw FROM chain_intents WHERE key = ?", (key,)).fetchone()[0]
                    self._send(key, raw)
            except RpcError as exc:
                if not exc.unreachable:
                    raise
            if self._clock() >= deadline:
                return self.intent(key)
            time.sleep(0.2)

    def _accepted_levels(self) -> tuple[str, ...]:
        return ("finalized",) if self.rpc.commitment == "finalized" else ("confirmed", "finalized")

    def _send(self, key: str, raw: bytes) -> None:
        try:
            self.rpc.send_raw(raw)
        except RpcError as exc:
            if exc.unreachable:
                return  # outcome unknown; reconcile decides
            data = exc.data if isinstance(exc.data, dict) else {}
            if data.get("err") is not None and data.get("err") != "BlockhashNotFound":
                # Preflight simulation rejected it, so it was not broadcast. `AlreadyProcessed`
                # means an earlier send landed; the status lookup settles that case.
                if data["err"] != "AlreadyProcessed":
                    self._finish(key, Outcome.FAILED, _describe(data["err"]))

    def _finish(self, key: str, outcome: Outcome, error: str | None) -> Intent:
        self._db.execute(
            "UPDATE chain_intents SET outcome = ?, error = ? WHERE key = ? AND outcome = 'pending'",
            (outcome.value, error, key),
        )
        return self.intent(key)
