# Worker protocol: authentication, lease fencing, heartbeat and acknowledgements

Status: specification for the foundation gate. Registration and heartbeat are implemented in `apps/control`; leases, commands and acknowledgements are specified here and their signed bytes are fixed by `packages/schema/layouts.json`, but the saga does not yet issue them (Compute and Principal, G1).

## Identities and trust

- A worker's identity is an Ed25519 key pair generated on its host. `worker_id` is the public key. The private key never leaves the host and is never committed.
- The provider has its own key. Lease revocation and isolation confirmation are provider statements, not worker statements.
- The controller is trusted to order events. It is not trusted to assert that a workload stopped: that needs a signed acknowledgement.
- Transport is HTTPS, or localhost in development. Signatures give authenticity and replay protection; they do not give confidentiality.

## Registration

Onboarding establishes four separate things, and only the first two are proven cryptographically:

| Claim | How it is established | Status |
|---|---|---|
| The worker holds its signing key | Worker signature over a one-time controller challenge | Verified |
| The provider authorised this key for this pool, class and capacity | Provider-signed `enrolment` grant, checked against the provider key an admin registered | Verified |
| The declared capacity exists | Nothing yet. It is the provider's declaration and is tagged CONFIGURED | Not proven |
| The host is the hardware the provider owns, and tenants are isolated on it | Nothing yet | Not proven |

1. An admin registers the provider's signing key with `POST /providers` (admin token). One key per provider; a key cannot serve two providers.
2. The provider signs an `enrolment` grant: provider, pool, the worker's public key, resource class, capacity, `not_before`, `expires_at`. The worker cannot change any of these fields.
3. The worker presents the grant to `POST /nodes/challenge` and receives 32 random bytes, valid for 60 s and usable once. No API token is involved; the grant is the credential.
4. The worker signs the `registration` message (provider, pool, resource class, capacity, the SHA-256 of the grant bytes, the challenge, `issued_at`, its public key) and calls `POST /nodes/register` with the grant.
5. The controller re-verifies the grant, checks that the worker key is the one the grant names, verifies the worker signature, and checks that the challenge is known, unused and unexpired and that `issued_at` is within 60 s. It stores the worker with `lease_epoch = 0` and no slot.

Rejected with 403: a grant from an unregistered provider, a grant not signed by that provider's registered key (including self-signed), an expired or not-yet-valid grant, a grant issued for another worker key, any changed grant field, an invalid worker signature, a stale `issued_at`. Rejected with 409: unknown, expired or reused challenge; a key that is already registered.

Not built yet: revoking a grant or a provider key, re-enrolment after a grant expires, capacity checked against measured telemetry, hardware attestation, and tenant-isolation evidence beyond the provider's signed isolation acknowledgement (`ack` kind 4). Until they exist, hardware claims stay UNKNOWN or CONFIGURED and the terminal must not present declared capacity as measured.

## Lease and fencing

- A lease is `{slot_id, worker_id, lease_epoch, expires_at}`. The controller is the only writer. Granting or revoking a slot increments its epoch in the same database transaction that records the event (compare-and-swap on the old epoch).
- The epoch is a fencing token. The worker checks its epoch before every bounded chunk of work and stops when it is told of a newer one. The verifier rejects any receipt whose `lease_epoch` is not the agreement's current epoch, so work done by a fenced worker is never billable even if the worker ignores the fence.
- Lease TTL is 10 s (proposed), renewed by heartbeats. Expiry stops renewal. It does not prove that the workload stopped, and the slot is not reassigned on expiry alone.

## Heartbeat

`POST /nodes/{worker_id}/heartbeat` carries the `heartbeat` message: slot (nil UUID when idle), lease epoch, a strictly increasing sequence, `sent_at`, the SHA-256 of the telemetry JSON (sorted keys, no insignificant whitespace) and the signature. Proposed interval 2 s; a worker is stale after 6 s.

The controller rejects an invalid signature, a signer that is not the worker in the path, or a `sent_at` more than 30 s from its clock (403), and a sequence that does not increase (409). The response returns the controller's epoch for that worker and `fenced: true` when the worker's slot or epoch differs, which tells the worker to stop at the next chunk boundary.

A missing or stale heartbeat never proves revocation and never frees capacity.

## Commands and acknowledgements

The worker pulls commands for its slot; each command has a `command_id`, the `terms_hash`, the slot and the epoch it applies to. A worker acts on a command, and acknowledges it, only after `workers/lifeboat_worker/commands.py` verifies it: signed by the terms' `controller_id` (`lifeboat_schema.collateral.command_reject_reason` checks signer, strict Ed25519 signature, network, agreement, `terms_hash`, slot, epoch, kind and `respond_by <= expires_at`), issued at most 30 s ahead of the worker clock, still inside `respond_by`, and never seen before. Each spent id is stored durably with the ack signed for it, as one fsynced record in `<dir>/commands.seen`. A redelivered command that verifies (signature and binding; the window may have passed) gets that stored ack re-emitted, never a second one. A redelivered stop or checkpoint exits 0 with `outcome: redelivered` and does no work; it signs only an ack of the same stop that a crash cut off, over the checkpoint the stored ack names. A redelivered resume continues training. Acks already signed appear in every output, including `fenced`, `lease_unverified` and `checkpoint_corrupt`. Before a stored ack is re-emitted it is checked like any received ack: it must be signed by this worker and name this network, agreement, `terms_hash`, slot, epoch, kind and `command_id`. A malformed or foreign stored ack exits 6. An ack whose `occurred_at` is after its command's `respond_by` is listed in `late_acks`, both when it is signed and when it is re-emitted. An unreadable store exits 6. The acknowledgement repeats the verified `command_id`. The CLI takes each command as a signed JSON file (`--checkpoint-command`, `--stop-command`, `--resume-command`); a command that fails verification exits 6 (`command_rejected`) before any work and signs nothing. The saga advances only on the signed `ack` message that answers a command:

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

Key rotation, grant and provider-key revocation, mutual TLS, hardware attestation, and the command pull endpoint schema.

### Known limitation: the terms file is trusted (ASR19-03)

The worker takes `controller_id` from its local `--terms` JSON. It does not check those terms against the parties' consent signatures, its lease or an on-chain hash. Anyone who can rewrite that file can bind their own key as controller, and the worker will then obey their stop. The ack it signs commits to the altered `terms_hash`, so a controller holding the real terms rejects that ack and no false evidence reaches settlement, but the seller's workload has still stopped. This closes when the saga delivers terms the worker can authenticate.
