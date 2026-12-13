# workers/ — LifeBoat compute worker (Compute lane)

CPU worker process: host-generated Ed25519 identity, provider-enrolled
registration, signed heartbeats, lease fencing before every bounded chunk,
durable content-addressed checkpoints, signed acknowledgements, measured telemetry.
The verifier and receipt validator live in `apps/control/lifeboat_control/verification/`.

| Module | Role |
|---|---|
| `identity.py` | Ed25519 seed created on the host (0600), refuses group/world-readable keys |
| `client.py` | `/nodes/challenge` + `/nodes/register` with a provider enrolment grant; signed heartbeats; `sign_enrolment` for providers |
| `fence.py` | `FileFence` (single-host lease file), `HeartbeatFence` (controller ack + TTL); `Fenced` stops, `LeaseUnverified` pauses (fail safe) |
| `checkpoint.py` | deterministic `LBCKPT01` format, per-array SHA-256 manifest, atomic write + fsync + `LATEST` pointer |
| `training.py` | deterministic MLP + Adam + dropout; checkpoint holds weights, optimiser moments, PCG64 state, permutation, cursor |
| `risk.py` | 1,000-row integer risk workload, job ids, input/output commitments, fsynced per chunk |
| `acks.py` | `ack` layout (checkpoint/stop/revoke/isolation/resume), build/verify |
| `telemetry.py` | psutil MEASURED; GPU only via `nvidia-smi`, else UNKNOWN |
| `g1.py` | G1 Compute evidence run (real subprocesses) |

```bash
python -m lifeboat_worker keygen --key var/worker.key
python -m lifeboat_worker train --key var/worker.key --dir var/ckpt --no-lease --stop-at 40
python -m lifeboat_worker train --key var/worker.key --dir var/ckpt --no-lease        # resumes at 40
python -m lifeboat_worker telemetry
python -m lifeboat_worker.g1 --out var/g1-evidence.json
```

Exit codes: 0 done, 3 fenced, 4 lease unverified, 5 checkpoint corrupt.
