"""FastAPI control-plane skeleton (foundation gate).

Implemented: health, authenticated run creation, snapshot, SSE with
Last-Event-ID replay, provider registration, provider-authorised worker
registration and heartbeat with Ed25519 verification. Everything else in CONTRACTS.md answers 501 until its owner
builds it; nothing here simulates a market, a worker or a chain.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from lifeboat_schema import SCHEMA_VERSION, models, wire
from lifeboat_schema.saga import TERMINAL, State

from . import __version__, orchestrator
from .chain import ChainError, adapter_from_env
from .demo_runner import ActiveRunError, DemoRunner
from .store import Conflict, NotFound, Store

CHALLENGE_TTL_SECS = 60
CLOCK_SKEW_SECS = 30
HEARTBEAT_STALE_SECS = 6
SSE_POLL_SECS = 0.2
SSE_KEEPALIVE_SECS = 15
READ_TOKEN_PREFIX = "lbr1"
READ_TOKEN_TTL_SECS = 300
RESOURCE_CLASS_CODE = {"cpu": "1", "gpu": "2"}
NIL_UUID = "00000000-0000-0000-0000-000000000000"
NOT_IN_FOUNDATION = {
    ("GET", "/market/offers"): "Market",
    ("POST", "/mandates"): "Market",
    ("GET", "/receipts/{receipt_id}"): "Compute",
    ("POST", "/runs/{run_id}/inject-failure"): "Assurance",
}


def telemetry_sha256(telemetry: dict) -> str:
    """SHA-256 of the telemetry JSON with sorted keys and no insignificant whitespace."""
    text = json.dumps(telemetry, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(text.encode()).hexdigest()


def _hex_key(b58: str) -> str:
    raw = wire.base58_decode(b58)
    if len(raw) != 32:
        raise HTTPException(422, "public key must be 32 bytes")
    return raw.hex()


def _hex_sig(b64: str) -> str:
    return base64.b64decode(b64).hex()


def _signing_key(b58: str) -> str:
    """A key to put on file. One of small order would let anyone sign for its holder."""
    key = _hex_key(b58)
    if not wire.usable_public_key(key):
        raise HTTPException(403, "not a usable Ed25519 public key")
    return key


def _unix(moment: datetime) -> int:
    if moment.tzinfo is None or moment.microsecond:
        raise HTTPException(422, "timestamps must be whole seconds with a UTC offset")
    return int(moment.timestamp())


bearer_scheme = HTTPBearer(
    auto_error=False, description="Admin token, the read-scoped UI token, or one run's read token"
)
BEARER = Depends(bearer_scheme)


def _is_loopback_host(host: str | None) -> bool:
    if not host:
        return False
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped.is_loopback
    return addr.is_loopback


def _is_loopback_origin(origin: str) -> bool:
    from urllib.parse import urlparse

    parsed = urlparse(origin.strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    if parsed.path not in ("", "/") or parsed.params or parsed.query or parsed.fragment:
        return False
    return parsed.hostname.lower() == "localhost" or _is_loopback_host(parsed.hostname)


def _require_loopback(request: Request) -> None:
    host = request.client.host if request.client else None
    if not _is_loopback_host(host):
        raise HTTPException(403, "demo operator is restricted to loopback clients")
    forwarded_for = request.headers.get("x-forwarded-for")
    if forwarded_for:
        hops = [part.strip() for part in forwarded_for.split(",") if part.strip()]
        if not hops or not all(_is_loopback_host(hop) for hop in hops):
            raise HTTPException(403, "demo operator is restricted to loopback clients")
    if request.headers.get("forwarded"):
        raise HTTPException(403, "demo operator does not accept Forwarded headers")
    origin = request.headers.get("origin")
    if origin is not None and not _is_loopback_origin(origin):
        raise HTTPException(403, "demo operator rejects non-loopback Origin")


def create_app(
    db_path: str | Path | None = None,
    api_token: str | None = None,
    ui_token: str | None = None,
    chain_adapter=None,
    demo_operator: bool | None = None,
    demo_runner_fn=None,
) -> FastAPI:
    db_path = db_path or os.environ.get("LIFEBOAT_DB", "var/lifeboat.sqlite3")
    api_token = api_token or os.environ.get("LIFEBOAT_API_TOKEN")
    if not api_token or len(api_token) < 16:
        raise RuntimeError("LIFEBOAT_API_TOKEN must be set to at least 16 characters")
    ui_token = ui_token or os.environ.get("LIFEBOAT_UI_TOKEN")
    if ui_token is not None and (len(ui_token) < 16 or hmac.compare_digest(ui_token.encode(), api_token.encode())):
        raise RuntimeError("LIFEBOAT_UI_TOKEN must be at least 16 characters and differ from LIFEBOAT_API_TOKEN")
    store = Store(db_path)
    if chain_adapter is None:
        chain_adapter = adapter_from_env(db_path)
    app = FastAPI(title="LifeBoat control plane", version=__version__)
    app.state.store = store
    app.state.chain_adapter = chain_adapter

    def _bearer(request: Request, *tokens: str | None) -> None:
        """Exactly `Bearer <token>`: the scheme's case and any extra whitespace are not forgiven."""
        given = request.headers.get("authorization", "").encode()
        if not any(t and hmac.compare_digest(given, f"Bearer {t}".encode()) for t in tokens):
            raise HTTPException(403, "missing or invalid bearer token")

    def admin(request: Request, _: HTTPAuthorizationCredentials | None = BEARER) -> None:
        _bearer(request, api_token)

    def ui(request: Request, _: HTTPAuthorizationCredentials | None = BEARER) -> None:
        """Read runs and events and start a run. Accepts the UI token or the admin token."""
        _bearer(request, api_token, ui_token)

    # Read tokens are not stored: each is an HMAC over its run and expiry under a random key held
    # only by this process, so a token says nothing about the admin token and restarting the
    # controller revokes every one of them.
    read_key = secrets.token_bytes(32)

    def _read_token(run_id: str, expires_at: int) -> str:
        scope = f"{READ_TOKEN_PREFIX}.{run_id}.{expires_at}"
        return f"{scope}.{hmac.new(read_key, scope.encode(), hashlib.sha256).hexdigest()}"

    def _read_token_expiry(request: Request, run_id: str) -> int | None:
        """Expiry of the presented read token if it is genuine, for this run and unexpired; else None."""
        scheme, _, given = request.headers.get("authorization", "").partition(" ")
        parts = given.split(".")
        if scheme != "Bearer" or len(parts) != 4 or parts[0] != READ_TOKEN_PREFIX or not parts[2].isascii():
            return None
        if not parts[2].isdigit() or len(parts[2]) > 12:
            return None
        expires_at = int(parts[2])
        if not hmac.compare_digest(given.encode(), _read_token(parts[1], expires_at).encode()):
            return None
        if not hmac.compare_digest(parts[1].encode(), run_id.encode()) or time.time() >= expires_at:
            return None
        return expires_at

    def reader(request: Request, run_id: str, _: HTTPAuthorizationCredentials | None = BEARER) -> int | None:
        """Read one run. Accepts that run's unexpired read token, the UI token or the admin token.

        Returns the read token's expiry, or None for the two static tokens, which do not expire.
        """
        expires_at = _read_token_expiry(request, run_id)
        if expires_at is None:
            _bearer(request, api_token, ui_token)
        return expires_at

    @app.get("/health", response_model=models.Health)
    def health():
        if chain_adapter is None:
            status, mode, payer_lamports = "ok", "simulated", None
        else:
            ready, mode, payer_lamports = chain_adapter.probe_health()
            status = "ok" if ready else "degraded"
        return {
            "status": status,
            "schema_version": SCHEMA_VERSION,
            "service": "lifeboat-control",
            "version": __version__,
            "settlement_mode": mode,
            "payer_lamports": payer_lamports,
        }

    @app.post("/runs", status_code=202, response_model=models.RunAccepted, dependencies=[Depends(ui)])
    def create_run(body: models.RunCreate):
        request = body.model_dump(mode="json")
        try:
            run_id, _ = store.create_run(body.scenario_id, body.idempotency_key, request)
        except Conflict as exc:
            raise HTTPException(409, str(exc)) from exc
        run = store.get_run(run_id)
        return {
            "run_id": run_id,
            "state": run["state"],
            "snapshot_url": f"/runs/{run_id}",
            "events_url": f"/runs/{run_id}/events",
        }

    @app.post(
        "/runs/{run_id}/read-token",
        status_code=201,
        response_model=models.ReadToken,
        dependencies=[Depends(admin)],
    )
    def mint_read_token(run_id: UUID, body: models.ReadTokenRequest | None = None):
        """Issue a credential that reads this run's snapshot and events, and nothing else, until it expires."""
        run = str(run_id)
        try:
            store.get_run(run)
        except NotFound as exc:
            raise HTTPException(404, "run not found") from exc
        expires_at = int(time.time()) + (body.ttl_secs if body else READ_TOKEN_TTL_SECS)
        return {
            "run_id": run,
            "token": _read_token(run, expires_at),
            "expires_at": datetime.fromtimestamp(expires_at, timezone.utc),
        }

    demo_enabled = (os.environ.get("LIFEBOAT_DEMO_OPERATOR") == "1") if demo_operator is None else demo_operator
    if demo_enabled:
        demo_runner = DemoRunner(store, chain_adapter, runner_fn=demo_runner_fn)
        app.state.demo_runner = demo_runner

        @app.post("/demo/runs", status_code=201, response_model=models.ReadToken)
        def start_demo_run(request: Request):
            """Start one real autonomous lifecycle run (loopback-only, LIFEBOAT_DEMO_OPERATOR=1)."""
            _require_loopback(request)
            try:
                run_id = demo_runner.start()
            except ActiveRunError as exc:
                raise HTTPException(409, str(exc)) from exc
            expires_at = int(time.time()) + READ_TOKEN_TTL_SECS
            return {
                "run_id": run_id,
                "token": _read_token(run_id, expires_at),
                "expires_at": datetime.fromtimestamp(expires_at, timezone.utc),
            }

    @app.get("/runs/{run_id}", response_model=models.RunSnapshot, dependencies=[Depends(reader)])
    def snapshot(run_id: str):
        try:
            run = store.get_run(run_id)
        except NotFound as exc:
            raise HTTPException(404, "run not found") from exc
        agreement, ledger, collateral = orchestrator.snapshot_parts(store, run)
        return {
            "run_id": run["run_id"],
            "scenario_id": run["scenario_id"],
            "state": run["state"],
            "interrupted": bool(run["interrupted"]),
            "resumed": bool(run["resumed"]),
            "latest_seq": run["latest_seq"],
            "workers": [],
            "offers": [],
            "agreement": agreement,
            "workloads": [],
            "ledger": ledger,
            "collateral": collateral,
            "metrics": [],
            "error": None,
        }

    @app.post("/parties", status_code=201, response_model=models.PartyRegister, dependencies=[Depends(admin)])
    def register_party(body: models.PartyRegister):
        try:
            store.add_party(body.role, str(body.party_id), _signing_key(body.signer_id))
        except Conflict as exc:
            raise HTTPException(409, str(exc)) from exc
        return body

    @app.post(
        "/runs/{run_id}/evidence",
        status_code=201,
        response_model=models.EvidenceResult,
        dependencies=[Depends(admin)],
    )
    def evidence(run_id: str, body: models.Evidence):
        """Verify one piece of evidence and append the event it supports."""
        received_at = int(time.time())
        try:
            seq, type_ = orchestrator.submit_evidence(store, run_id, body, received_at, chain_adapter)
        except NotFound as exc:
            raise HTTPException(404, "run not found") from exc
        except orchestrator.Refused as exc:
            raise HTTPException(exc.status, exc.reason) from exc
        except Conflict as exc:
            raise HTTPException(409, str(exc)) from exc
        reason = None
        if type_ == "receipt.rejected":
            reason = store.events_after(run_id, seq - 1)[0]["payload"]["reason"]
        return {"run_id": run_id, "seq": seq, "type": type_, "state": store.get_run(run_id)["state"], "reason": reason}

    @app.post("/runs/{run_id}/commands", status_code=201, dependencies=[Depends(admin)])
    def issue_command(run_id: str, body: dict):
        """Issue and persist a controller-signed command (stop/revoke) bound to the run's terms."""
        if chain_adapter is None:
            raise HTTPException(501, "no chain adapter configured")
        try:
            store.get_run(run_id)
        except NotFound as exc:
            raise HTTPException(404, "run not found") from exc
        rows = store.read("SELECT terms, funded_at FROM agreements WHERE run_id=?", (run_id,))
        if not rows:
            raise HTTPException(409, "run has no agreement terms yet")
        kind_map = {"stop": 2, "revoke": 3}
        raw_kind = body.get("kind")
        kind = kind_map.get(raw_kind, raw_kind)
        if kind not in (2, 3):
            raise HTTPException(422, "kind must be 'stop' (2) or 'revoke' (3)")
        try:
            cmd = chain_adapter.issue_command(
                json.loads(rows[0]["terms"]),
                kind=kind,
                command_id=body.get("command_id"),
                respond_secs=int(body.get("respond_secs", 60)),
                funded_at=rows[0]["funded_at"],
            )
        except ChainError as exc:
            raise HTTPException(502, str(exc)) from exc
        store.save_command(run_id, cmd["fields"]["command_id"], kind, cmd["fields"], cmd["signature"])
        return {"run_id": run_id, "command_id": cmd["fields"]["command_id"], "kind": kind, **cmd}

    @app.post("/runs/{run_id}/meter", status_code=200, dependencies=[Depends(admin)])
    def meter_on_chain(run_id: str):
        """Flush accepted receipts for a run to the escrow programme via `meter_to`."""
        if chain_adapter is None:
            raise HTTPException(501, "no chain adapter configured")
        try:
            store.get_run(run_id)
        except NotFound as exc:
            raise HTTPException(404, "run not found") from exc
        rows = store.read("SELECT terms, chain_status FROM agreements WHERE run_id=?", (run_id,))
        if not rows or rows[0]["chain_status"] != "confirmed":
            raise HTTPException(409, "run is not funded on chain")
        receipts = store.accepted_receipts(run_id)
        try:
            res = chain_adapter.meter_to(run_id, json.loads(rows[0]["terms"]), receipts)
        except ChainError as exc:
            raise HTTPException(502, str(exc)) from exc
        store.mark_receipts_posted_on_chain(run_id, res.last_sequence)
        return {
            "run_id": run_id,
            "agreement_address": res.agreement_address,
            "accepted_units": res.accepted_units,
            "last_sequence": res.last_sequence,
            "meter_epoch": res.meter_epoch,
            "tx_signatures": res.tx_signatures,
            "chain_state": res.chain_state,
            "verified_on_chain": True,
        }

    @app.get("/runs/{run_id}/events", dependencies=[Depends(reader)])
    async def events(
        run_id: str, last_event_id: str | None = Header(default=None), token_expires_at: int | None = Depends(reader)
    ):
        try:
            await asyncio.to_thread(store.get_run, run_id)
        except NotFound as exc:
            raise HTTPException(404, "run not found") from exc
        try:
            cursor = int(last_event_id) if last_event_id else 0
        except ValueError as exc:
            raise HTTPException(422, "Last-Event-ID must be an integer sequence") from exc
        if cursor < 0:
            raise HTTPException(422, "Last-Event-ID must be an integer sequence")

        async def stream():
            seq = cursor
            idle = 0.0
            while True:
                batch = await asyncio.to_thread(store.events_after, run_id, seq)
                if token_expires_at is not None and time.time() >= token_expires_at:
                    return  # the read token expired: the reader reconnects with a new one and Last-Event-ID
                for event in batch:
                    seq = event["seq"]
                    data = json.dumps(event, separators=(",", ":"))
                    yield f"id: {seq}\nevent: {event['type']}\ndata: {data}\n\n"
                run = await asyncio.to_thread(store.get_run, run_id)
                if State(run["state"]) in TERMINAL and run["latest_seq"] <= seq:
                    return
                if batch:
                    idle = 0.0
                else:
                    idle += SSE_POLL_SECS
                    if idle >= SSE_KEEPALIVE_SECS:
                        idle = 0.0
                        yield ": keepalive\n\n"
                await asyncio.sleep(SSE_POLL_SECS)

        return StreamingResponse(
            stream(), media_type="text/event-stream", headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"}
        )

    @app.post("/providers", status_code=201, response_model=models.Provider, dependencies=[Depends(admin)])
    def register_provider(body: models.ProviderRegister):
        try:
            store.add_provider(str(body.provider_id), _signing_key(body.signer_id))
        except Conflict as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"provider_id": body.provider_id, "signer_id": body.signer_id, "provenance": "CONFIGURED"}

    def _enrolment_fields(grant: models.Enrolment) -> dict[str, str]:
        """Verify a provider's enrolment grant and return its canonical fields."""
        fields = {
            "version": "1",
            "provider_id": str(grant.provider_id),
            "pool_id": str(grant.pool_id),
            "worker_id": _signing_key(grant.worker_id),
            "resource_class": RESOURCE_CLASS_CODE[grant.resource_class.value],
            "capacity": str(grant.capacity),
            "not_before": str(_unix(grant.not_before)),
            "expires_at": str(_unix(grant.expires_at)),
            "signer_id": _hex_key(grant.signer_id),
        }
        registered = store.provider_key(str(grant.provider_id))
        if registered is None or not hmac.compare_digest(registered, fields["signer_id"]):
            raise HTTPException(403, "enrolment is not signed by this provider's registered key")
        if not wire.verify("enrolment", fields, _hex_sig(grant.signature)):
            raise HTTPException(403, "enrolment signature invalid")
        now = int(time.time())
        if not _unix(grant.not_before) <= now < _unix(grant.expires_at):
            raise HTTPException(403, "enrolment is not valid at this time")
        return fields

    @app.post("/nodes/challenge", response_model=models.Challenge)
    def challenge(body: models.Enrolment):
        """Issue a one-time challenge to the holder of a valid provider enrolment grant."""
        worker = _enrolment_fields(body)["worker_id"]
        value = secrets.token_bytes(32).hex()
        now = int(time.time())
        expires = now + CHALLENGE_TTL_SECS
        store.add_challenge(worker, value, expires, now)
        return {"challenge": value, "expires_at": datetime.fromtimestamp(expires, timezone.utc)}

    @app.post("/nodes/register", status_code=201, response_model=models.Worker)
    def register(body: models.NodeRegister):
        grant = body.enrolment
        enrolment = _enrolment_fields(grant)
        signer = _hex_key(body.signer_id)
        if signer != enrolment["worker_id"]:
            raise HTTPException(403, "enrolment was issued for a different worker key")
        fields = {
            "version": "1",
            "provider_id": enrolment["provider_id"],
            "pool_id": enrolment["pool_id"],
            "resource_class": enrolment["resource_class"],
            "capacity": enrolment["capacity"],
            "enrolment_sha256": wire.digest("enrolment", enrolment),
            "challenge": body.challenge,
            "issued_at": str(_unix(body.issued_at)),
            "signer_id": signer,
        }
        if not wire.verify("registration", fields, _hex_sig(body.signature)):
            raise HTTPException(403, "registration signature invalid")
        now = int(time.time())
        if abs(now - _unix(body.issued_at)) > CHALLENGE_TTL_SECS:
            raise HTTPException(403, "registration is stale")
        try:
            store.register_worker(
                body.challenge,
                now,
                {
                    "worker_id": signer,
                    "provider_id": enrolment["provider_id"],
                    "pool_id": enrolment["pool_id"],
                    "resource_class": grant.resource_class.value,
                    "capacity": grant.capacity,
                    "enrolment": grant.model_dump_json(),
                },
            )
        except Conflict as exc:
            raise HTTPException(409, str(exc)) from exc
        return _worker_view(store.get_worker(signer))

    @app.post("/nodes/{worker_id}/heartbeat", response_model=models.HeartbeatAck)
    def heartbeat(worker_id: str, body: models.Heartbeat):
        signer = _hex_key(body.signer_id)
        if worker_id != body.signer_id:
            raise HTTPException(403, "heartbeat signer is not this worker")
        fields = {
            "version": "1",
            "slot_id": str(body.slot_id) if body.slot_id else NIL_UUID,
            "lease_epoch": str(body.lease_epoch),
            "sequence": str(body.sequence),
            "sent_at": str(_unix(body.sent_at)),
            "telemetry_sha256": telemetry_sha256(body.telemetry),
            "signer_id": signer,
        }
        if not wire.verify("heartbeat", fields, _hex_sig(body.signature)):
            raise HTTPException(403, "heartbeat signature invalid")
        if abs(int(time.time()) - _unix(body.sent_at)) > CLOCK_SKEW_SECS:
            raise HTTPException(403, "heartbeat is stale")
        slot_id = str(body.slot_id) if body.slot_id and str(body.slot_id) != NIL_UUID else None
        try:
            result = store.heartbeat(signer, slot_id, body.lease_epoch, body.sequence)
        except NotFound as exc:
            raise HTTPException(403, "worker not registered") from exc
        except Conflict as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"worker_id": body.signer_id, "sequence": body.sequence, **result}

    def _worker_view(row: dict) -> dict:
        return {
            "worker_id": wire.base58_encode(bytes.fromhex(row["worker_id"])),
            "provider_id": row["provider_id"],
            "pool_id": row["pool_id"],
            "resource_class": row["resource_class"],
            "capacity": row["capacity"],
            "last_seen_at": row["last_seen_at"],
            "status": _status(row["last_seen_at"]),
            "slot_id": row["slot_id"],
            "lease_epoch": row["lease_epoch"],
            "heartbeat_sequence": row["heartbeat_sequence"],
            # Declared by the provider's grant; nothing here is measured hardware.
            "provenance": "CONFIGURED",
        }

    def _status(last_seen_at: str | None) -> str:
        if not last_seen_at:
            return "registered"
        seen = datetime.strptime(last_seen_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        return "healthy" if time.time() - seen.timestamp() <= HEARTBEAT_STALE_SECS else "stale"

    def _not_implemented(owner: str):
        def handler():
            raise HTTPException(501, f"not implemented in the foundation gate; owner: {owner}")

        return handler

    for (method, path), owner in NOT_IN_FOUNDATION.items():
        app.add_api_route(
            path,
            _not_implemented(owner),
            methods=[method],
            status_code=501,
            dependencies=[Depends(admin if method == "POST" else ui)],
            name=f"{method} {path}",
            responses={501: {"description": "Not implemented in the foundation gate"}},
        )
    return app
