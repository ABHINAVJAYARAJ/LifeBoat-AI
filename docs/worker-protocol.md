# Worker protocol: authentication, lease fencing, heartbeat and acknowledgements

Status: specification for the foundation gate. Registration and heartbeat are implemented in `apps/control`; leases, commands and acknowledgements are specified here and their signed bytes are fixed by `packages/schema/layouts.json`, but the saga does not yet issue them (Compute and Principal, G1).

## Identities and trust

- A worker's identity is an Ed25519 key pair generated on its host. `worker_id` is the public key. The private key never leaves the host and is never committed.
- The provider has its own key. Lease revocation and isolation confirmation are provider statements, not worker statements.
- The controller is trusted to order events. It is not trusted to assert that a workload stopped: that needs a signed acknowledgement.
- Transport is HTTPS, or localhost in development. Signatures give authenticity and replay protection; they do not give confidentiality.

## Registration

1. An operator holding the provider's enrolment credential calls `POST /nodes/challenge`. The controller returns 32 random bytes, valid for 60 s and usable once. In the foundation skeleton the credential is the API bearer token; per-provider enrolment credentials are a G1 item.
2. The worker signs the `registration` message (provider, pool, resource class, the challenge, `issued_at`, its public key) and calls `POST /nodes/register`.
3. The controller verifies the signature under the key in the message, checks that the challenge is known, unused and unexpired and that `issued_at` is within 60 s, then stores the worker with `lease_epoch = 0` and no slot.

Rejected: unknown, expired or reused challenge (409); a key that is already registered (409); invalid signature or stale `issued_at` (403). A signature proves possession of the key. It does not prove what hardware the host has; hardware claims stay UNKNOWN until measured telemetry supports them.

## Lease and fencing

- A lease is `{slot_id, worker_id, lease_epoch, expires_at}`. The controller is the only writer. Granting or revoking a slot increments its epoch in the same database transaction that records the event (compare-and-swap on the old epoch).
- The epoch is a fencing token. The worker checks its epoch before every bounded chunk of work and stops when it is told of a newer one. The verifier rejects any receipt whose `lease_epoch` is not the agreement's current epoch, so work done by a fenced worker is never billable even if the worker ignores the fence.
- Lease TTL is 10 s (proposed), renewed by heartbeats. Expiry stops renewal. It does not prove that the workload stopped, and the slot is not reassigned on expiry alone.

## Heartbeat

`POST /nodes/{worker_id}/heartbeat` carries the `heartbeat` message: slot (nil UUID when idle), lease epoch, a strictly increasing sequence, `sent_at`, the SHA-256 of the telemetry JSON (sorted keys, no insignificant whitespace) and the signature. Proposed interval 2 s; a worker is stale after 6 s.

The controller rejects an invalid signature, a signer that is not the worker in the path, or a `sent_at` more than 30 s from its clock (403), and a sequence that does not increase (409). The response returns the controller's epoch for that worker and `fenced: true` when the worker's slot or epoch differs, which tells the worker to stop at the next chunk boundary.

A missing or stale heartbeat never proves revocation and never frees capacity.

## Commands and acknowledgements

The worker pulls commands for its slot; each command has a `command_id`, the `terms_hash`, the slot and the epoch it applies to. The saga advances only on the signed `ack` message that answers a command:

| kind | Signer | Meaning | `subject_sha256` | Saga effect |
|---|---|---|---|---|
| 1 checkpoint | seller worker | Checkpoint written and durable | checkpoint content hash | Controller verifies the hash, then `checkpoint.verified` |
| 2 stop | seller worker | Workload stopped at this epoch | checkpoint hash it stopped at | `workload.interrupted`: the seller is interrupted |
| 3 revoke | provider | Seller's lease on the slot revoked | checkpoint hash | `lease.revoked`: also proves interruption |
| 4 isolation | provider | Slot sanitised and isolated for the buyer | digest of the isolation report | `isolation.confirmed` |
| 5 resume | seller worker | Workload running again from the checkpoint | checkpoint hash resumed from | `workload.resumed` |

Rules:
- An acknowledgement is accepted once per `command_id`. A repeat with identical bytes is a no-op; a different one is a conflict.
- It must carry the agreement's `terms_hash`, the slot and the epoch the command named, and be signed by the key registered for that role.
- An acknowledgement for a stale epoch is rejected.
- Time-outs move the run to ABORTING (seller not interrupted) or RECOVERING (seller interrupted). They never fabricate an acknowledgement.

## Single-host development

One host can run several workers with distinct keys. The run is then labelled single-host, and "trusted local process exit" may stand in for the provider's revocation only in that mode, visibly labelled.

## Not covered yet

Key rotation and revocation, per-provider enrolment credentials, mutual TLS, hardware attestation, and the command pull endpoint schema.
