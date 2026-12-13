from __future__ import annotations

from base64 import b64decode, b64encode
from collections.abc import Mapping
from datetime import datetime, timezone
from enum import Enum
from hashlib import sha256
from typing import Annotated, Literal
from uuid import UUID

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from lifeboat_schema.models import Agreement, Count, Model, Offer, SignatureB64, Terms, Workload
from lifeboat_schema.wire import base58_decode, base58_encode, digest, verify
from pydantic import ConfigDict, Field


class MarketError(ValueError):
    pass


class Route(str, Enum):
    EXISTING = "existing"
    SPOT = "spot"
    RESERVE = "reserve"
    FLEX = "flex"
    FUTURE = "future"


Amount = Annotated[int, Field(strict=True, ge=0, le=10**15)]


class Quote(Model):
    offer: Offer
    route: Route
    opportunity: Amount = 0
    overhead: Amount = 0
    risk: Amount = 0
    seller_cost: Amount = 0


class Policy(Model):
    model_config = ConfigDict(extra="forbid", frozen=True)

    role: Literal["buyer", "seller"]
    party_id: UUID
    agreement_id: UUID
    terms_hash: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    expires_at: datetime
    eligible_providers: tuple[UUID, ...]
    maximum_escrow: Amount = 0
    maximum_rate: Amount = 0
    minimum_net_compensation: Amount = 0
    maximum_interruption_ms: Count = 0
    signature: SignatureB64


EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def utc(value: datetime) -> datetime:
    if value.utcoffset() is None:
        raise MarketError("timestamp must be timezone-aware")
    return value.astimezone(timezone.utc)


def seconds(value: datetime) -> str:
    delta = utc(value) - EPOCH
    if delta.microseconds:
        raise MarketError("wire timestamps require whole seconds")
    return str(delta.days * 86400 + delta.seconds)


def _frame(tag: str, *fields: str) -> bytes:
    data = (field.encode("ascii") for field in fields)
    return tag.encode("ascii") + b"\x00" + b"".join(len(field).to_bytes(4, "little") + field for field in data)


def quote_bytes(quote: Quote) -> bytes:
    o = quote.offer
    return _frame(
        "LIFEBOAT_MARKET_QUOTE_V1",
        str(o.offer_id),
        str(o.provider_id),
        str(o.slot_id),
        o.resource_class.value,
        str(o.quantity),
        seconds(o.start_at),
        seconds(o.end_at),
        str(o.owner_id),
        str(o.lease_epoch),
        str(int(o.transfer_allowed)),
        seconds(o.expires_at),
        o.rate_base_units,
        o.billing_unit,
        quote.route.value,
        str(quote.opportunity),
        str(quote.overhead),
        str(quote.risk),
        str(quote.seller_cost),
    )


def workload_hash(workload: Workload) -> str:
    return sha256(
        _frame(
            "LIFEBOAT_MARKET_WORKLOAD_V1",
            str(workload.workload_id),
            str(workload.tenant_id),
            workload.resource_class.value,
            str(workload.quantity),
            str(workload.max_delay_ms),
            seconds(workload.deadline_at),
            str(workload.estimated_remaining_ms),
            workload.input_sha256,
            workload.checkpoint_sha256 or "",
            workload.verification_policy,
            workload.max_spend_base_units,
        )
    ).hexdigest()


def policy_bytes(policy: Policy) -> bytes:
    return _frame(
        "LIFEBOAT_MARKET_POLICY_V1",
        policy.role,
        str(policy.party_id),
        str(policy.agreement_id),
        policy.terms_hash,
        seconds(policy.expires_at),
        ",".join(sorted(map(str, set(policy.eligible_providers)))),
        str(policy.maximum_escrow),
        str(policy.maximum_rate),
        str(policy.minimum_net_compensation),
        str(policy.maximum_interruption_ms),
    )


def _signature(value: str) -> bytes:
    signature = b64decode(value, validate=True)
    if len(signature) != 64 or b64encode(signature).decode() != value:
        raise MarketError("noncanonical signature")
    return signature


def _public_key(value: str) -> bytes:
    raw = base58_decode(value)
    if len(raw) != 32 or base58_encode(raw) != value:
        raise MarketError("noncanonical signer key")
    return raw


def verify_market_signature(payload: bytes, signature: str, key: str) -> None:
    try:
        Ed25519PublicKey.from_public_bytes(_public_key(key)).verify(_signature(signature), payload)
    except (ValueError, InvalidSignature) as exc:
        raise MarketError("invalid market signature") from exc


def terms_fields(terms: Terms) -> dict[str, str]:
    fields = {}
    for name, value in terms:
        if isinstance(value, datetime):
            fields[name] = seconds(value)
        elif name in {"program_id", "mint", "verifier_id", "controller_id"}:
            fields[name] = _public_key(value).hex()
        else:
            fields[name] = str(value)
    return fields


def terms_hash(terms: Terms) -> str:
    return digest("terms", terms_fields(terms))


def validate_consents(agreement: Agreement, keys: Mapping[tuple[str, UUID], str], now: datetime) -> None:
    t = agreement.terms
    expected = {"buyer": t.buyer_id, "seller": t.seller_id, "provider": t.provider_id}
    h = terms_hash(t)
    if (
        agreement.state != "draft"
        or agreement.agreement_id != t.agreement_id
        or agreement.terms_hash != h
        or len(set(expected.values())) != len(expected)
        or len(agreement.consents) != len(expected)
        or not utc(now)
        < utc(t.funding_deadline)
        <= utc(t.handover_deadline)
        < utc(t.resume_deadline)
        <= utc(t.expires_at)
    ):
        raise MarketError("inconsistent draft agreement")
    ids = {"buyer": 1, "seller": 2, "provider": 3}
    seen = set()
    for c in agreement.consents:
        if (
            c.role in seen
            or c.party_id != expected[c.role]
            or c.agreement_id != t.agreement_id
            or c.terms_hash != h
            or utc(c.expires_at) < utc(t.funding_deadline)
            or c.signer_id != keys.get((c.role, c.party_id))
        ):
            raise MarketError("missing, stale or unauthorised consent")
        fields = {
            "version": str(t.version),
            "network_id": str(t.network_id),
            "role": str(ids[c.role]),
            "party_id": str(c.party_id),
            "agreement_id": str(c.agreement_id),
            "terms_hash": h,
            "expires_at": seconds(c.expires_at),
            "signer_id": _public_key(c.signer_id).hex(),
        }
        if not verify("consent", fields, _signature(c.signature).hex()):
            raise MarketError("invalid consent signature")
        seen.add(c.role)


def validate_policy(
    policy: Policy,
    role: Literal["buyer", "seller"],
    agreement: Agreement,
    keys: Mapping[tuple[str, UUID], str],
) -> None:
    t = agreement.terms
    party_id = t.buyer_id if role == "buyer" else t.seller_id
    key = keys.get((role, party_id))
    if (
        key is None
        or policy.role != role
        or policy.party_id != party_id
        or policy.agreement_id != t.agreement_id
        or policy.terms_hash != agreement.terms_hash
        or utc(policy.expires_at) < utc(t.funding_deadline)
        or t.provider_id not in policy.eligible_providers
    ):
        raise MarketError("mandate or seller policy does not authorise agreement")
    verify_market_signature(policy_bytes(policy), policy.signature, key)
    if role == "buyer" and (
        int(t.escrow_base_units) > policy.maximum_escrow or int(t.rate_base_units) > policy.maximum_rate
    ):
        raise MarketError("buyer mandate limit exceeded")
