from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing, contextmanager
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import UUID

from lifeboat_schema.models import Agreement, Workload
from lifeboat_schema.settlement import MAX_RATE, SettlementTerms

from .finance import DEFAULT_COLLATERAL, CollateralPolicy
from .policy import (
    MarketError,
    Policy,
    Quote,
    quote_bytes,
    utc,
    validate_consents,
    validate_policy,
    verify_market_signature,
    workload_hash,
)
from .routing import Plan, candidates


class Market:
    def __init__(
        self,
        db_path: str | Path,
        *,
        keys: Mapping[tuple[str, UUID], str],
        slots: Mapping[UUID, UUID],
        program_id: str,
        mint: str,
        verifier_id: str,
        controller_id: str,
        network_id: int = 0,
        collateral: CollateralPolicy = DEFAULT_COLLATERAL,
    ):
        self.path = Path(db_path)
        self.keys = dict(keys)
        self.slots = dict(slots)
        self.context = (network_id, program_id, mint, verifier_id, controller_id)
        self.collateral = collateral
        with closing(self._connect()) as db, db:
            db.executescript("""
                PRAGMA journal_mode = WAL;
                CREATE TABLE IF NOT EXISTS market_quotes (
                    offer TEXT PRIMARY KEY, slot TEXT NOT NULL, payload TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS market_slots (
                    slot TEXT PRIMARY KEY, offer TEXT NOT NULL REFERENCES market_quotes(offer),
                    active INTEGER NOT NULL DEFAULT 1
                );
                CREATE TABLE IF NOT EXISTS market_reservations (
                    agreement TEXT PRIMARY KEY, request TEXT NOT NULL, released INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS market_negotiations (
                    agreement TEXT PRIMARY KEY, request TEXT NOT NULL, expires_at TEXT
                );
                CREATE TABLE IF NOT EXISTS market_holds (
                    slot TEXT PRIMARY KEY, agreement TEXT NOT NULL REFERENCES market_reservations(agreement)
                );
            """)
            db.execute("BEGIN IMMEDIATE")
            if not any(column[1] == "expires_at" for column in db.execute("PRAGMA table_info(market_negotiations)")):
                db.execute("ALTER TABLE market_negotiations ADD COLUMN expires_at TEXT")

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=5)
        db.execute("PRAGMA foreign_keys = ON")
        return db

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    def _validate_quote(self, quote: Quote) -> None:
        o = quote.offer
        key = self.keys.get(("provider", o.provider_id))
        if (
            key is None
            or self.slots.get(o.slot_id) != o.provider_id
            or o.quantity <= 0
            or not utc(o.start_at) < utc(o.end_at)
            or not utc(o.expires_at) <= utc(o.end_at)
            or int(o.rate_base_units) > MAX_RATE
        ):
            raise MarketError("invalid or unauthorised slot quote")
        verify_market_signature(quote_bytes(quote), o.signature, key)

    def publish(self, quote: Quote, now: datetime) -> None:
        self._validate_quote(quote)
        o = quote.offer
        offer, slot = str(o.offer_id), str(o.slot_id)
        with self._write() as db:
            prior = db.execute("SELECT payload FROM market_quotes WHERE offer = ?", (offer,)).fetchone()
            if prior:
                if Quote.model_validate_json(prior[0]) != quote:
                    raise MarketError("quote id already used with a different payload")
                return
            if utc(now) >= utc(o.expires_at):
                raise MarketError("quote expired")
            if db.execute("SELECT 1 FROM market_holds WHERE slot = ?", (slot,)).fetchone():
                raise MarketError("slot is held")
            last = db.execute(
                """
                SELECT q.payload, s.active FROM market_slots s JOIN market_quotes q ON q.offer = s.offer
                WHERE s.slot = ?
            """,
                (slot,),
            ).fetchone()
            if last:
                previous = Quote.model_validate_json(last[0])
                p = previous.offer
                if o.lease_epoch < p.lease_epoch or (
                    o.lease_epoch == p.lease_epoch
                    and (
                        not last[1]
                        or utc(o.expires_at) <= utc(p.expires_at)
                        or (o.provider_id, o.owner_id, o.resource_class, o.quantity, o.transfer_allowed, quote.route)
                        != (p.provider_id, p.owner_id, p.resource_class, p.quantity, p.transfer_allowed, previous.route)
                        or (o.start_at, o.end_at) != (p.start_at, p.end_at)
                    )
                ):
                    raise MarketError("stale or conflicting quote epoch")
            db.execute("INSERT INTO market_quotes VALUES (?, ?, ?)", (offer, slot, quote.model_dump_json()))
            db.execute(
                """
                INSERT INTO market_slots (slot, offer) VALUES (?, ?)
                ON CONFLICT(slot) DO UPDATE SET offer = excluded.offer, active = 1
            """,
                (slot, offer),
            )

    def _available(self, db: sqlite3.Connection, now: datetime) -> Iterator[Quote]:
        for (payload,) in db.execute("""
            SELECT q.payload FROM market_slots s JOIN market_quotes q ON q.offer = s.offer
            LEFT JOIN market_holds h ON h.slot = s.slot WHERE s.active = 1 AND h.slot IS NULL ORDER BY s.slot
        """):
            q = Quote.model_validate_json(payload)
            if utc(now) < utc(q.offer.expires_at):
                try:
                    self._validate_quote(q)
                except MarketError:
                    continue
                yield q

    def inventory(self, now: datetime) -> tuple[Quote, ...]:
        with closing(self._connect()) as db:
            return tuple(self._available(db, now))

    @staticmethod
    def _reservation_request(
        agreement: Agreement,
        buyer: Workload,
        seller: Workload,
        mandate: Policy,
        seller_policy: Policy,
        current_offer_id: UUID,
        future_offer_id: UUID,
    ) -> str:
        return sha256(
            "\0".join(
                (
                    agreement.model_dump_json(),
                    workload_hash(buyer),
                    workload_hash(seller),
                    mandate.model_dump_json(),
                    seller_policy.model_dump_json(),
                    str(current_offer_id),
                    str(future_offer_id),
                )
            ).encode()
        ).hexdigest()

    @staticmethod
    def _check_binding(db: sqlite3.Connection, agreement: str, request: str, now: datetime) -> None:
        bound = db.execute(
            """
            SELECT n.request FROM market_negotiations n
            WHERE n.agreement = ? AND (
                n.expires_at IS NULL OR n.expires_at > ? OR EXISTS (
                    SELECT 1 FROM market_reservations r WHERE r.agreement = n.agreement
                )
            )
            """,
            (agreement, utc(now).isoformat(timespec="microseconds")),
        ).fetchone()
        if bound is not None and bound[0] != request:
            raise MarketError("agreement is bound to a different negotiated tier")

    def validate_flex(
        self,
        agreement: Agreement,
        *,
        buyer: Workload,
        seller: Workload,
        mandate: Policy,
        seller_policy: Policy,
        current_offer_id: UUID,
        future_offer_id: UUID,
        now: datetime,
    ) -> None:
        """Check eligibility without binding a tier or reserving capacity."""
        with closing(self._connect()) as db:
            db.execute("BEGIN")
            self._validate_unreserved_flex(
                db,
                agreement,
                buyer,
                seller,
                mandate,
                seller_policy,
                current_offer_id,
                future_offer_id,
                now,
            )

    def _bind_negotiated_flex(
        self,
        agreement: Agreement,
        *,
        buyer: Workload,
        seller: Workload,
        mandate: Policy,
        seller_policy: Policy,
        current_offer_id: UUID,
        future_offer_id: UUID,
        clock: Callable[[], datetime],
    ) -> None:
        key = str(agreement.agreement_id)
        with self._write() as db:
            request = self._validate_unreserved_flex(
                db,
                agreement,
                buyer,
                seller,
                mandate,
                seller_policy,
                current_offer_id,
                future_offer_id,
                utc(clock()),
            )
            # Validation requires every signed expiry to be at or after the funding deadline.
            expires_at = utc(agreement.terms.funding_deadline).isoformat(timespec="microseconds")
            db.execute(
                """
                INSERT INTO market_negotiations (agreement, request, expires_at) VALUES (?, ?, ?)
                ON CONFLICT(agreement) DO UPDATE SET request = excluded.request, expires_at = excluded.expires_at
                """,
                (key, request, expires_at),
            )

    def prune_expired_negotiations(self, now: datetime) -> int:
        """Remove expired bindings only for agreement IDs that have never been reserved."""
        with self._write() as db:
            return db.execute(
                """
                DELETE FROM market_negotiations WHERE expires_at <= ? AND NOT EXISTS (
                    SELECT 1 FROM market_reservations r WHERE r.agreement = market_negotiations.agreement
                )
                """,
                (utc(now).isoformat(timespec="microseconds"),),
            ).rowcount

    def _validate_unreserved_flex(
        self,
        db: sqlite3.Connection,
        agreement: Agreement,
        buyer: Workload,
        seller: Workload,
        mandate: Policy,
        seller_policy: Policy,
        current_offer_id: UUID,
        future_offer_id: UUID,
        now: datetime,
    ) -> str:
        key = str(agreement.agreement_id)
        if db.execute("SELECT 1 FROM market_reservations WHERE agreement = ?", (key,)).fetchone():
            raise MarketError("agreement id already used or released")
        request = self._reservation_request(
            agreement, buyer, seller, mandate, seller_policy, current_offer_id, future_offer_id
        )
        self._check_binding(db, key, request, now)
        self._validate_flex(
            db,
            agreement,
            buyer,
            seller,
            mandate,
            seller_policy,
            current_offer_id,
            future_offer_id,
            now,
        )
        return request

    def reserve_flex(
        self,
        agreement: Agreement,
        *,
        buyer: Workload,
        seller: Workload,
        mandate: Policy,
        seller_policy: Policy,
        current_offer_id: UUID,
        future_offer_id: UUID,
        clock: Callable[[], datetime],
    ) -> bool:
        """Reserve both slots using a trusted clock read under the write lock; False is an exact retry."""
        t = agreement.terms
        key = str(agreement.agreement_id)
        request = self._reservation_request(
            agreement, buyer, seller, mandate, seller_policy, current_offer_id, future_offer_id
        )
        with self._write() as db:
            now = utc(clock())
            self._check_binding(db, key, request, now)
            previous = db.execute(
                "SELECT request, released FROM market_reservations WHERE agreement = ?",
                (key,),
            ).fetchone()
            if previous:
                if previous != (request, 0):
                    raise MarketError("agreement id already used or released")
                return False
            self._validate_flex(
                db,
                agreement,
                buyer,
                seller,
                mandate,
                seller_policy,
                current_offer_id,
                future_offer_id,
                now,
            )
            db.execute(
                "DELETE FROM market_negotiations WHERE agreement = ? AND expires_at <= ?",
                (key, utc(now).isoformat(timespec="microseconds")),
            )
            db.execute("INSERT INTO market_reservations (agreement, request) VALUES (?, ?)", (key, request))
            db.executemany(
                "INSERT INTO market_holds VALUES (?, ?)",
                (
                    (str(t.current_slot_id), key),
                    (str(t.future_slot_id), key),
                ),
            )
            return True

    def _validate_flex(
        self,
        db: sqlite3.Connection,
        agreement: Agreement,
        buyer: Workload,
        seller: Workload,
        mandate: Policy,
        seller_policy: Policy,
        current_offer_id: UUID,
        future_offer_id: UUID,
        now: datetime,
    ) -> None:
        t = agreement.terms
        validate_consents(agreement, self.keys, now)
        validate_policy(mandate, "buyer", agreement, self.keys)
        validate_policy(seller_policy, "seller", agreement, self.keys)
        funds = SettlementTerms(
            int(t.escrow_base_units),
            int(t.rate_base_units),
            t.max_units,
            int(t.seller_comp_base_units),
            int(t.fee_rate_base_units),
            int(t.fee_cap_base_units),
        )
        funds.validate()
        self.collateral.validate_terms(t)
        if (
            (t.network_id, t.program_id, t.mint, t.verifier_id, t.controller_id) != self.context
            or (t.buyer_id, t.seller_id) != (buyer.tenant_id, seller.tenant_id)
            or (t.buyer_workload_sha256, t.seller_workload_sha256) != (workload_hash(buyer), workload_hash(seller))
            or funds.escrow > int(buyer.max_spend_base_units)
            or utc(t.resume_deadline) - utc(now) > timedelta(milliseconds=seller_policy.maximum_interruption_ms)
        ):
            raise MarketError("agreement defeats workload, settlement or interruption limits")
        plans = candidates(
            (q for q in self._available(db, now) if int(q.offer.rate_base_units) <= mandate.maximum_rate),
            buyer,
            now=now,
            units=t.max_units,
            seller=seller,
            compensation=funds.seller_comp,
            fee=min(funds.fee_cap, funds.fee_rate * funds.max_units),
            handover_at=t.handover_deadline,
            resume_deadline=t.resume_deadline,
            eligible_providers=frozenset(mandate.eligible_providers),
        )
        selected = next(
            (
                p
                for p in plans
                if p.future
                and p.current.offer.offer_id == current_offer_id
                and p.future.offer.offer_id == future_offer_id
            ),
            None,
        )
        if not self._matches(selected, agreement, seller_policy):
            raise MarketError("quotes unavailable or terms do not authorise the selected route")

    @staticmethod
    def _matches(plan: Plan | None, agreement: Agreement, policy: Policy) -> bool:
        if plan is None or plan.future is None:
            return False
        o, f, t = plan.current.offer, plan.future.offer, agreement.terms
        return (
            (o.slot_id, f.slot_id) == (t.current_slot_id, t.future_slot_id)
            and (o.lease_epoch, f.lease_epoch) == (t.current_slot_epoch, t.future_slot_epoch)
            and o.provider_id == t.provider_id
            and o.rate_base_units == t.rate_base_units
            and utc(o.expires_at) >= utc(t.funding_deadline)
            and utc(f.expires_at) >= utc(t.funding_deadline)
            and plan.buyer_start == utc(t.handover_deadline)
            and plan.seller_net >= policy.minimum_net_compensation
        )

    def release_reconciled(self, agreement_id: UUID) -> bool:
        """Trusted saga call only: invalidate both quotes before releasing a reconciled hold."""
        key = str(agreement_id)
        with self._write() as db:
            updated = db.execute(
                "UPDATE market_reservations SET released = 1 WHERE agreement = ? AND released = 0",
                (key,),
            )
            if not updated.rowcount:
                return False
            db.execute(
                """
                UPDATE market_slots SET active = 0 WHERE slot IN (
                    SELECT slot FROM market_holds WHERE agreement = ?
                )
            """,
                (key,),
            )
            db.execute("DELETE FROM market_holds WHERE agreement = ?", (key,))
            return True
