# Saga transitions

Generated from `packages/schema/python/lifeboat_schema/saga.py` by `python -m lifeboat_schema.export`. Do not edit by hand. State names are those of ARCHITECTURE.md.

## State entered on event

| State | Event |
|---|---|
| OBSERVE | run.created |
| QUOTED | offer.quoted |
| CONSENTED | consent.accepted |
| FUTURE_LOCKED | slot.future_locked |
| FUNDED | escrow.funded |
| CHECKPOINT_VERIFIED | checkpoint.verified |
| LEASE_REVOKED | lease.revoked |
| ISOLATION_CONFIRMED | isolation.confirmed |
| SWAP_COMMITTED | swap.committed |
| BUYER_RUNNING | workload.started |
| DELIVERY_ACCEPTED | delivery.accepted |
| SELLER_RESUMED | workload.resumed |
| SETTLED | settlement.confirmed |
| CLOSED | run.closed |
| REJECTED | run.rejected |
| ABORTING | run.aborting |
| RECOVERING | run.recovering |
| DISPUTED | run.disputed |

Events that never change state: consent.rejected, receipt.accepted, receipt.rejected, settlement.pending, telemetry.sample, workload.interrupted. `workload.interrupted` sets the run's `interrupted` flag and is valid in DISPUTED after a verified checkpoint, otherwise only in CHECKPOINT_VERIFIED; `lease.revoked` sets it too.

## Allowed transitions

Any pair not listed is rejected with HTTP 409. CLOSED and REJECTED are terminal.

| From | Event | To | Guard |
|---|---|---|---|
| (none) | run.created | OBSERVE | first event of a run |
| OBSERVE | offer.quoted | QUOTED |  |
| OBSERVE | run.rejected | REJECTED |  |
| QUOTED | consent.accepted | CONSENTED |  |
| QUOTED | run.rejected | REJECTED |  |
| CONSENTED | slot.future_locked | FUTURE_LOCKED |  |
| CONSENTED | run.rejected | REJECTED |  |
| FUTURE_LOCKED | escrow.funded | FUNDED |  |
| FUTURE_LOCKED | run.rejected | REJECTED |  |
| FUNDED | checkpoint.verified | CHECKPOINT_VERIFIED |  |
| FUNDED | run.aborting | ABORTING | seller not interrupted |
| FUNDED | run.disputed | DISPUTED |  |
| CHECKPOINT_VERIFIED | lease.revoked | LEASE_REVOKED |  |
| CHECKPOINT_VERIFIED | run.aborting | ABORTING | seller not interrupted |
| CHECKPOINT_VERIFIED | run.recovering | RECOVERING | seller interrupted (workload.interrupted persisted) |
| CHECKPOINT_VERIFIED | run.disputed | DISPUTED |  |
| LEASE_REVOKED | isolation.confirmed | ISOLATION_CONFIRMED |  |
| LEASE_REVOKED | run.recovering | RECOVERING |  |
| LEASE_REVOKED | run.disputed | DISPUTED |  |
| ISOLATION_CONFIRMED | swap.committed | SWAP_COMMITTED |  |
| ISOLATION_CONFIRMED | run.recovering | RECOVERING |  |
| ISOLATION_CONFIRMED | run.disputed | DISPUTED |  |
| SWAP_COMMITTED | workload.started | BUYER_RUNNING |  |
| SWAP_COMMITTED | run.recovering | RECOVERING |  |
| SWAP_COMMITTED | run.disputed | DISPUTED |  |
| BUYER_RUNNING | delivery.accepted | DELIVERY_ACCEPTED |  |
| BUYER_RUNNING | run.recovering | RECOVERING |  |
| BUYER_RUNNING | run.disputed | DISPUTED |  |
| DELIVERY_ACCEPTED | workload.resumed | SELLER_RESUMED |  |
| DELIVERY_ACCEPTED | run.recovering | RECOVERING |  |
| DELIVERY_ACCEPTED | run.disputed | DISPUTED |  |
| SELLER_RESUMED | settlement.confirmed | SETTLED |  |
| SELLER_RESUMED | run.disputed | DISPUTED |  |
| SETTLED | run.closed | CLOSED |  |
| ABORTING | settlement.confirmed | SETTLED |  |
| ABORTING | run.disputed | DISPUTED |  |
| RECOVERING | workload.started | BUYER_RUNNING | isolation confirmed earlier and seller not resumed |
| RECOVERING | workload.resumed | SELLER_RESUMED |  |
| RECOVERING | settlement.confirmed | SETTLED |  |
| RECOVERING | run.disputed | DISPUTED |  |
| DISPUTED | settlement.confirmed | SETTLED |  |
| DISPUTED | run.recovering | RECOVERING | seller interrupted (workload.interrupted persisted) |
