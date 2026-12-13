"""Pydantic models for the shared JSON contracts (CONTRACTS.md).

Money is a decimal string of integer base units. Public keys are base58,
digests lowercase hex and signatures base64 in API JSON. The golden vectors use
hex for every byte field (see wire.py).
"""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from .saga import EVENT_TYPES, State

BaseUnits = Annotated[str, StringConstraints(pattern=r"^(0|[1-9][0-9]{0,18})$")]
Sha256Hex = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
PubkeyB58 = Annotated[str, StringConstraints(pattern=r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")]
SignatureB64 = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9+/]{86}==$")]
Count = Annotated[int, Field(ge=0, le=2**53 - 1)]


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Provenance(str, Enum):
    MEASURED = "MEASURED"
    PUBLIC_QUOTE = "PUBLIC_QUOTE"
    CONFIGURED = "CONFIGURED"
    REPLAY = "REPLAY"
    UNKNOWN = "UNKNOWN"


class ResourceClass(str, Enum):
    cpu = "cpu"
    gpu = "gpu"


class SettlementMode(str, Enum):
    simulated = "simulated"
    local_validator = "local_validator"
    devnet = "devnet"


class Worker(Model):
    worker_id: PubkeyB58
    provider_id: UUID
    pool_id: UUID
    resource_class: ResourceClass
    capacity: Count
    last_seen_at: datetime | None
    status: Literal["registered", "healthy", "stale", "fenced"]
    slot_id: UUID | None
    lease_epoch: Count
    heartbeat_sequence: Count
    provenance: Provenance


class Offer(Model):
    offer_id: UUID
    provider_id: UUID
    slot_id: UUID
    resource_class: ResourceClass
    quantity: Count
    start_at: datetime
    end_at: datetime
    owner_id: UUID
    lease_epoch: Count
    transfer_allowed: bool
    expires_at: datetime
    rate_base_units: BaseUnits
    billing_unit: Literal["accepted_unit"]
    signature: SignatureB64


class Workload(Model):
    workload_id: UUID
    tenant_id: UUID
    resource_class: ResourceClass
    quantity: Count
    max_delay_ms: Count
    deadline_at: datetime
    estimated_remaining_ms: Count
    input_sha256: Sha256Hex
    checkpoint_sha256: Sha256Hex | None
    verification_policy: Literal["recompute_all"]
    max_spend_base_units: BaseUnits


class Terms(Model):
    """Immutable agreement terms. `terms_hash` is SHA-256 of their canonical bytes."""

    version: Literal[1] = 1
    network_id: Literal[0, 1]
    program_id: PubkeyB58
    agreement_id: UUID
    buyer_id: UUID
    seller_id: UUID
    provider_id: UUID
    current_slot_id: UUID
    current_slot_epoch: Count
    future_slot_id: UUID
    future_slot_epoch: Count
    mint: PubkeyB58
    verifier_id: PubkeyB58
    controller_id: PubkeyB58
    buyer_workload_sha256: Sha256Hex
    seller_workload_sha256: Sha256Hex
    escrow_base_units: BaseUnits
    rate_base_units: BaseUnits
    max_units: Count
    seller_comp_base_units: BaseUnits
    fee_rate_base_units: BaseUnits
    fee_cap_base_units: BaseUnits
    bond_base_units: BaseUnits
    buyer_claim_cap_base_units: BaseUnits
    seller_claim_cap_base_units: BaseUnits
    late_rate_base_units: BaseUnits
    funding_deadline: datetime
    handover_deadline: datetime
    resume_deadline: datetime
    expires_at: datetime
    dispute_window_secs: Annotated[int, Field(ge=0, le=2**32 - 1)]
    min_response_secs: Annotated[int, Field(ge=0, le=2**32 - 1)]


class Consent(Model):
    """Mandate (buyer), consent (seller) or authorisation (provider) over one terms_hash."""

    role: Literal["buyer", "seller", "provider"]
    party_id: UUID
    agreement_id: UUID
    terms_hash: Sha256Hex
    expires_at: datetime
    signer_id: PubkeyB58
    signature: SignatureB64


class Agreement(Model):
    agreement_id: UUID
    run_id: UUID
    terms: Terms
    terms_hash: Sha256Hex
    consents: list[Consent]
    state: Literal["draft", "funded", "active", "settling", "closed", "disputed"]


class Receipt(Model):
    version: Literal[1] = 1
    network_id: Literal[0, 1]
    program_id: PubkeyB58
    agreement_id: UUID
    terms_hash: Sha256Hex
    provider_id: UUID
    buyer_id: UUID
    slot_id: UUID
    lease_epoch: Count
    job_id: UUID
    input_sha256: Sha256Hex
    output_sha256: Sha256Hex
    cumulative_accepted_units: Count
    sequence: Count
    issued_at: datetime
    expires_at: datetime
    verifier_id: PubkeyB58
    signature: SignatureB64


class Ack(Model):
    """Signed acknowledgement the saga waits for (docs/worker-protocol.md)."""

    kind: Literal["checkpoint", "stop", "revoke", "isolation", "resume"]
    role: Literal["worker", "provider"]
    agreement_id: UUID
    terms_hash: Sha256Hex
    slot_id: UUID
    lease_epoch: Count
    command_id: UUID
    subject_sha256: Sha256Hex
    occurred_at: datetime
    signer_id: PubkeyB58
    signature: SignatureB64


class Ledger(Model):
    escrow_base_units: BaseUnits
    provider_payable_base_units: BaseUnits
    seller_payable_base_units: BaseUnits
    fee_payable_base_units: BaseUnits
    refund_base_units: BaseUnits
    remaining_locked_base_units: BaseUnits
    settlement_mode: SettlementMode
    chain_status: Literal["none", "pending", "confirmed", "finalized", "failed"]
    tx_signature: str | None
    network_id: Literal[0, 1] | None
    provenance: Provenance


class CollateralLedger(Model):
    bond_base_units: BaseUnits
    buyer_claim_base_units: BaseUnits
    seller_claim_base_units: BaseUnits
    returned_base_units: BaseUnits
    remaining_locked_base_units: BaseUnits
    settlement_mode: SettlementMode
    provenance: Provenance


class Event(Model):
    schema_version: Literal[1] = 1
    run_id: UUID
    seq: Annotated[int, Field(ge=1)]
    type: str = Field(json_schema_extra={"enum": sorted(EVENT_TYPES)})
    occurred_at: datetime
    source: Literal["control", "worker", "verifier", "settlement", "provider"]
    provenance: Provenance
    payload: dict[str, Any]


class RunSnapshot(Model):
    run_id: UUID
    scenario_id: str
    state: State
    interrupted: bool
    resumed: bool
    latest_seq: Count
    workers: list[Worker]
    offers: list[Offer]
    agreement: Agreement | None
    workloads: list[Workload]
    ledger: Ledger | None
    collateral: CollateralLedger | None
    metrics: list[dict[str, Any]]
    error: str | None


class Health(Model):
    status: Literal["ok", "degraded"]
    schema_version: int
    service: str
    version: str
    settlement_mode: SettlementMode | Literal["degraded"]
    payer_lamports: int | None = None


class RunCreate(Model):
    scenario_id: Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9-]{0,63}$")]
    mandate_id: UUID | None = None
    idempotency_key: Annotated[str, StringConstraints(min_length=8, max_length=128)]


class RunAccepted(Model):
    run_id: UUID
    state: State
    snapshot_url: str
    events_url: str


class ReadTokenRequest(Model):
    ttl_secs: Annotated[int, Field(strict=True, ge=60, le=300)] = 300


class ReadToken(Model):
    """A bearer credential that reads one run's snapshot and events until `expires_at`."""

    run_id: UUID
    token: str
    expires_at: datetime


class Challenge(Model):
    challenge: Sha256Hex
    expires_at: datetime


class ProviderRegister(Model):
    """Admin-only: record the key a provider signs enrolment grants with."""

    provider_id: UUID
    signer_id: PubkeyB58


class Provider(Model):
    provider_id: UUID
    signer_id: PubkeyB58
    provenance: Provenance


class Enrolment(Model):
    """Provider-signed grant authorising one worker key for one pool."""

    provider_id: UUID
    pool_id: UUID
    worker_id: PubkeyB58
    resource_class: ResourceClass
    capacity: Annotated[int, Field(ge=1, le=2**32 - 1)]
    not_before: datetime
    expires_at: datetime
    signer_id: PubkeyB58
    signature: SignatureB64


class PartyRegister(Model):
    """Admin-only: record the key a buyer or seller signs consents with."""

    role: Literal["buyer", "seller"]
    party_id: UUID
    signer_id: PubkeyB58


class Evidence(Model):
    """One piece of evidence for one saga event. Which field is required depends on `type`."""

    type: str = Field(json_schema_extra={"enum": sorted(EVENT_TYPES - {"run.created", "telemetry.sample"})})
    terms: Terms | None = None
    consents: list[Consent] = Field(default_factory=list, max_length=3)
    ack: Ack | None = None
    receipt: Receipt | None = None
    detail: dict[str, Any] = Field(default_factory=dict)


class EvidenceResult(Model):
    run_id: UUID
    seq: Annotated[int, Field(ge=1)]
    type: str
    state: State
    reason: str | None


class NodeRegister(Model):
    enrolment: Enrolment
    challenge: Sha256Hex
    issued_at: datetime
    signer_id: PubkeyB58
    signature: SignatureB64


class Heartbeat(Model):
    slot_id: UUID | None
    lease_epoch: Count
    sequence: Annotated[int, Field(ge=1, le=2**53 - 1)]
    sent_at: datetime
    telemetry: dict[str, Any]
    signer_id: PubkeyB58
    signature: SignatureB64


class HeartbeatAck(Model):
    worker_id: PubkeyB58
    sequence: Count
    lease_epoch: Count
    fenced: bool


EXPORTED = (
    Worker,
    Offer,
    Workload,
    Terms,
    Consent,
    Agreement,
    Receipt,
    Ack,
    Ledger,
    CollateralLedger,
    Event,
    RunSnapshot,
    Health,
    RunCreate,
    RunAccepted,
    Challenge,
    NodeRegister,
    PartyRegister,
    Evidence,
    EvidenceResult,
    Heartbeat,
    HeartbeatAck,
)
