"""Worker CLI. Each command prints one JSON document on stdout.

Exit codes: 0 done, 3 fenced (newer epoch), 4 lease unverified (paused, fail safe),
5 checkpoint corrupt, 2 usage error.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from pathlib import Path

from . import acks, checkpoint, commands, risk, telemetry, training
from .fence import Fenced, FileFence, Lease, LeaseUnverified, StaticFence
from .identity import load_or_create

EXIT_FENCED, EXIT_UNVERIFIED, EXIT_CORRUPT, EXIT_COMMAND_REJECTED = 3, 4, 5, 6


def _emit(doc: dict) -> None:
    sys.stdout.write(json.dumps(doc, sort_keys=True) + "\n")
    sys.stdout.flush()


def _parse_rows(text: str) -> list[int]:
    rows: list[int] = []
    for part in text.split(","):
        if "-" in part:
            a, b = part.split("-")
            rows.extend(range(int(a), int(b) + 1))
        elif part:
            rows.append(int(part))
    return rows


def _fence(args, identity):
    if args.no_lease:
        return StaticFence(Lease(args.slot or str(uuid.UUID(int=0)), args.epoch or 0)), "none (reference run)"
    if not (args.lease_file and args.slot and args.epoch is not None):
        raise SystemExit("--lease-file, --slot and --epoch are required unless --no-lease")
    return FileFence(args.lease_file, Lease(args.slot, args.epoch), identity.public_hex), "lease file (single host)"


class _Throttle:
    """Test-only pacing so a harness can kill the process mid-run. Labelled in output."""

    def __init__(self, fence, delay_ms: int):
        self.inner, self.delay = fence, delay_ms / 1000
        self.lease = fence.lease

    def check(self) -> None:
        if self.delay:
            time.sleep(self.delay)
        self.inner.check()


def _common(p: argparse.ArgumentParser) -> None:
    p.add_argument("--key", required=True, help="worker Ed25519 seed file (created 0600 if absent)")
    p.add_argument("--lease-file")
    p.add_argument("--slot")
    p.add_argument("--epoch", type=int)
    p.add_argument("--no-lease", action="store_true")
    p.add_argument("--delay-ms", type=int, default=0, help="test-only pause before each chunk")


def cmd_keygen(args) -> int:
    ident = load_or_create(args.key)
    _emit({"worker_id_hex": ident.public_hex, "worker_id_b58": ident.public_b58})
    return 0


def cmd_train(args) -> int:
    ident = load_or_create(args.key)
    fence, fence_kind = _fence(args, ident)
    fence = _Throttle(fence, args.delay_ms)
    terms = json.load(open(args.terms)) if args.terms else None
    started_at = time.time()
    base = {"command": "train", "pid": os.getpid(), "worker_id": ident.public_hex, "fence": fence_kind}
    resume_ack: list[dict] = []
    late: list[str] = []
    signs_acks = bool(terms) and not args.no_lease

    # A command is acted on and acknowledged only after it verifies against the terms' controller key.
    # A command whose ack is already stored is a redelivery: the stored ack is re-emitted, never re-signed.
    verified: dict[str, dict] = {}
    redelivered: dict[str, dict] = {}
    given = {"checkpoint": args.checkpoint_command, "stop": args.stop_command, "resume": args.resume_command}
    try:
        store = commands.AckStore(Path(args.dir) / "commands.seen")
        # Verify against a scratch copy: an id is spent only when its acknowledgement is signed.
        scratch = set(store)
        for kind, path in given.items():
            if not path:
                continue
            if not terms or args.no_lease:
                raise commands.CommandRejected("commands need --terms and a lease")
            doc = commands.load(path)
            f = commands.check_binding(doc, terms=terms, slot_id=args.slot, lease_epoch=args.epoch, kind=kind)
            stored = store.get(f["command_id"])
            if stored is not None:
                if f["command_id"] in (a["fields"]["command_id"] for a in redelivered.values()):
                    raise commands.CommandRejected("command replayed")
                try:
                    # Re-emit only an ack this worker signed for exactly this command, terms, slot and epoch.
                    acks.verify(
                        stored,
                        terms=terms,
                        signer_hex=ident.public_hex,
                        kind=kind,
                        slot_id=args.slot,
                        lease_epoch=args.epoch,
                        command_id=f["command_id"],
                    )
                except acks.AckRejected as exc:
                    if stored["fields"].get("kind") != f["kind"]:
                        raise commands.CommandRejected("command replayed") from None
                    raise commands.CommandRejected(f"stored ack does not answer this command: {exc}") from None
                except (KeyError, TypeError, ValueError):
                    raise commands.CommandRejected("stored ack is malformed") from None
                redelivered[kind] = stored
                if int(stored["fields"]["occurred_at"]) > int(f["respond_by"]):
                    late.append(f["command_id"])
                scratch.add(f["command_id"])
                continue
            if kind in ("checkpoint", "stop") and args.stop_at is None:
                raise commands.CommandRejected(f"a {kind} command needs --stop-at, the chunk boundary to stop at")
            commands.verify(doc, terms=terms, slot_id=args.slot, lease_epoch=args.epoch, seen=scratch, kind=kind)
            verified[kind] = f
        stopping = sorted({"checkpoint", "stop"} & redelivered.keys())
        if stopping and "resume" in verified:
            raise commands.CommandRejected("a resume cannot be combined with a redelivered stop")
    except commands.CommandRejected as exc:
        _emit({**base, "outcome": "command_rejected", "reason": exc.reason, "acks": []})
        return EXIT_COMMAND_REJECTED

    def ack(kind: str, subject: str) -> dict:
        f = verified[kind]
        doc = acks.build(
            ident,
            kind=kind,
            role="worker",
            terms=terms,
            slot_id=args.slot,
            lease_epoch=args.epoch,
            command_id=f["command_id"],
            subject_sha256=subject,
        )
        store.add(f["command_id"], doc)
        if int(doc["fields"]["occurred_at"]) > int(f["respond_by"]):
            late.append(f["command_id"])
        return doc

    if stopping:
        # The stop already happened. Re-emit the stored acks and sign only the ones a crash cut off,
        # over the checkpoint it stopped at; acting again could only move the stop point.
        subject = redelivered[stopping[0]]["fields"]["subject_sha256"]
        if verified.keys() - {"resume"}:
            # A new stop is true only if the worker still sits at the checkpoint the stored ack names.
            try:
                latest = checkpoint.latest(args.dir)
            except checkpoint.CheckpointCorrupt:
                latest = None
            if latest is None or latest[1] != subject:
                reason = "a new stop cannot be signed over a redelivered stop once training moved on"
                _emit({**base, "outcome": "command_rejected", "reason": reason, "acks": []})
                return EXIT_COMMAND_REJECTED
        out = []
        for k in ("checkpoint", "stop", "resume"):
            if k in redelivered:
                out.append(redelivered[k])
            elif k in verified:
                out.append(ack(k, subject))
        _emit({**base, "outcome": "redelivered", "acks": out, "late_acks": late})
        return 0
    if "resume" in redelivered:
        resume_ack.append(redelivered["resume"])

    def on_chunk(record: dict) -> None:
        # The seller has resumed once its first chunk after restoring commits, not when training finishes.
        if signs_acks and record["restored_sha256"] and "resume" in verified and not resume_ack:
            resume_ack.append(ack("resume", record["restored_sha256"]))

    # Acks already signed are in every output, so a fence or lapsed lease cannot lose them.
    try:
        result = training.train(
            args.dir, args.target, fence, chunk_steps=args.chunk, stop_at_step=args.stop_at, on_chunk=on_chunk
        )
    except Fenced as exc:
        _emit(
            {
                **base,
                "outcome": "fenced",
                "reason": str(exc),
                "checkpoint": checkpoint.latest(args.dir),
                "acks": resume_ack,
                "late_acks": late,
            }
        )
        return EXIT_FENCED
    except LeaseUnverified as exc:
        _emit(
            {
                **base,
                "outcome": "lease_unverified",
                "reason": str(exc),
                "checkpoint": checkpoint.latest(args.dir),
                "acks": resume_ack,
                "late_acks": late,
            }
        )
        return EXIT_UNVERIFIED
    except checkpoint.CheckpointCorrupt as exc:
        _emit({**base, "outcome": "checkpoint_corrupt", "reason": str(exc), "acks": resume_ack, "late_acks": late})
        return EXIT_CORRUPT
    signed = []
    if signs_acks:
        if result["stopped_by_command"]:
            for kind in ("checkpoint", "stop"):
                if kind in verified:
                    signed.append(ack(kind, result["checkpoint_sha256"]))
        signed.extend(resume_ack)
    _emit(
        {
            **base,
            "outcome": "ok",
            "started_at": started_at,
            "ended_at": time.time(),
            **result,
            "acks": signed,
            "late_acks": late,
        }
    )
    return 0


def cmd_risk(args) -> int:
    ident = load_or_create(args.key)
    fence, fence_kind = _fence(args, ident)
    fence = _Throttle(fence, args.delay_ms)
    exposure, shocks = risk.read_inputs(args.inputs, args.inputs_sha256)
    rows = _parse_rows(args.rows)
    started_at = time.time()
    base = {
        "command": "risk",
        "pid": os.getpid(),
        "worker_id": ident.public_hex,
        "fence": fence_kind,
        "resource_class": "cpu",
        "started_at": started_at,
    }
    try:
        written = risk.execute(
            args.agreement_id,
            exposure,
            shocks,
            rows,
            fence,
            args.out,
            chunk_rows=args.chunk_rows,
            corrupt_rows=frozenset(args.corrupt_row or []),
        )
    except Fenced as exc:
        _emit({**base, "outcome": "fenced", "reason": str(exc)})
        return EXIT_FENCED
    except LeaseUnverified as exc:
        _emit({**base, "outcome": "lease_unverified", "reason": str(exc)})
        return EXIT_UNVERIFIED
    _emit(
        {
            **base,
            "outcome": "ok",
            "rows_written": written,
            "ended_at": time.time(),
            "fault_injected_rows": sorted(args.corrupt_row or []),
        }
    )
    return 0


def cmd_telemetry(args) -> int:
    _emit(telemetry.sample())
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m lifeboat_worker")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("keygen")
    p.add_argument("--key", required=True)
    p.set_defaults(fn=cmd_keygen)

    p = sub.add_parser("train", help="deterministic training with fenced chunks and durable checkpoints")
    _common(p)
    p.add_argument("--dir", required=True)
    p.add_argument("--target", type=int, default=100)
    p.add_argument("--stop-at", type=int)
    p.add_argument("--chunk", type=int, default=10)
    p.add_argument("--terms", help="terms JSON (wire fields); required for signed acks")
    for kind in ("checkpoint", "stop", "resume"):
        p.add_argument(f"--{kind}-command", help=f"controller-signed {kind} command JSON file")
    p.set_defaults(fn=cmd_train)

    p = sub.add_parser("risk", help="integer risk rows with fenced chunks")
    _common(p)
    p.add_argument("--inputs", required=True)
    p.add_argument("--inputs-sha256")
    p.add_argument("--out", required=True)
    p.add_argument("--agreement-id", required=True)
    p.add_argument("--rows", default="0-999")
    p.add_argument("--chunk-rows", type=int, default=50)
    p.add_argument("--corrupt-row", type=int, action="append", help="labelled fault injection")
    p.set_defaults(fn=cmd_risk)

    p = sub.add_parser("telemetry")
    p.set_defaults(fn=cmd_telemetry)

    args = parser.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
