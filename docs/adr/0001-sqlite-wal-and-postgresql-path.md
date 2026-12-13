# ADR 0001: SQLite WAL now, PostgreSQL when there is more than one controller

Status: accepted for the foundation gate (decision by Abhinav, 2026-12-13: SQLite WAL is acceptable initially, with a documented migration path).

## Context

The control plane needs durable, ordered events, exclusive leases with compare-and-swap epochs, an outbox and idempotent commands. The first deployments run one controller process on one host.

## Decision

Use SQLite in WAL mode with `synchronous=FULL` and `BEGIN IMMEDIATE` write transactions. One controller process is the only writer.

## Why this is enough for now

A single writer serialises every state change, which is exactly the property the saga needs. WAL lets SSE readers proceed while a write commits. There is nothing to deploy or pay for.

## What it cannot do

- Run two controllers against the same data: there is no network-safe locking and no failover.
- Survive the loss of the host's disk.
- Wake listeners on change: SSE polls the event table (every 200 ms today).

## Rules that keep the migration cheap

1. All SQL lives in `apps/control/lifeboat_control/store.py`. No other module opens a connection.
2. Use only types that exist in both systems: TEXT, INTEGER, and JSON stored as TEXT. Money is never stored as REAL. Amounts above 2^63 − 1 are stored as TEXT.
3. Timestamps are stored as UTC ISO-8601 text or integer seconds.
4. Ordering comes from an explicit per-run `seq` column, never from `rowid` or insertion order.
5. Uniqueness and idempotency are enforced by primary keys and unique constraints, not by application checks alone.
6. Every write path is one transaction that reads the current state, validates and writes.

## Migration path

1. Add a PostgreSQL implementation of the same `Store` interface. `BEGIN IMMEDIATE` becomes a transaction that takes `SELECT ... FOR UPDATE` on the run row (or a per-run advisory lock); JSON TEXT becomes `jsonb`; polling becomes `LISTEN/NOTIFY` with polling as the fallback.
2. Run the existing store tests against both implementations in CI.
3. Export: stop the controller, copy `runs`, `events`, `idempotency`, `workers` in primary-key order, verify row counts and a SHA-256 over each run's ordered events on both sides.
4. Switch `LIFEBOAT_DB` to the PostgreSQL URL and start one controller. Add a second controller only after lease and outbox handling have been tested under concurrent writers.

## Trigger

Migrate when any of these holds: a second controller is needed for availability; the controller must run on a host without a durable local disk; write contention is measured to delay saga transitions.
