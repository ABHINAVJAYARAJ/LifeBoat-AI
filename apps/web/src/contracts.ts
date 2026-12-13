import Ajv from 'ajv';
import addFormats from 'ajv-formats';
import snapshotSchema from '../../../packages/schema/json/run_snapshot.schema.json' with { type: 'json' };
import eventSchema from '../../../packages/schema/json/event.schema.json' with { type: 'json' };

export type Provenance = 'MEASURED' | 'PUBLIC_QUOTE' | 'CONFIGURED' | 'REPLAY' | 'UNKNOWN';
export type State = typeof snapshotSchema.$defs.State.enum[number];
export interface Worker {
  worker_id: string; provider_id: string; pool_id: string; resource_class: 'cpu' | 'gpu';
  capacity: number; last_seen_at: string | null; status: string; slot_id: string | null;
  lease_epoch: number; heartbeat_sequence: number; provenance: Provenance;
}
export interface Offer {
  offer_id: string; provider_id: string; slot_id: string; resource_class: 'cpu' | 'gpu';
  quantity: number; start_at: string; end_at: string; owner_id: string; lease_epoch: number;
  transfer_allowed: boolean; expires_at: string; rate_base_units: string; billing_unit: 'accepted_unit'; signature: string;
}
export interface Workload {
  workload_id: string; tenant_id: string; resource_class: 'cpu' | 'gpu'; quantity: number;
  max_delay_ms: number; deadline_at: string; estimated_remaining_ms: number;
  input_sha256: string; checkpoint_sha256: string | null; verification_policy: string; max_spend_base_units: string;
}
export interface Ledger {
  escrow_base_units: string; provider_payable_base_units: string; seller_payable_base_units: string;
  fee_payable_base_units: string; refund_base_units: string; remaining_locked_base_units: string;
  settlement_mode: 'simulated' | 'local_validator' | 'devnet';
  chain_status: 'none' | 'pending' | 'confirmed' | 'finalized' | 'failed';
  tx_signature: string | null; network_id: 0 | 1 | null; provenance: Provenance;
}
export interface Agreement {
  agreement_id: string; run_id: string; terms_hash: string; consents: Record<string, unknown>[]; state: string;
  terms: {
    escrow_base_units: string; rate_base_units: string; max_units: number; seller_comp_base_units: string;
    fee_rate_base_units: string; fee_cap_base_units: string; bond_base_units: string;
    buyer_claim_cap_base_units: string; seller_claim_cap_base_units: string;
    current_slot_id: string; future_slot_id: string; buyer_id: string; seller_id: string;
    resume_deadline: string; mint: string; verifier_id: string; controller_id: string;
    [key: string]: unknown;
  };
}
export interface Collateral {
  bond_base_units: string; buyer_claim_base_units: string; seller_claim_base_units: string;
  returned_base_units: string; remaining_locked_base_units: string; settlement_mode: string; provenance: Provenance;
}
export interface Snapshot {
  run_id: string; scenario_id: string; state: State; interrupted: boolean; resumed: boolean; latest_seq: number;
  workers: Worker[]; offers: Offer[]; agreement: Agreement | null; workloads: Workload[];
  ledger: Ledger | null; collateral: Collateral | null;
  metrics: Record<string, unknown>[]; error: string | null;
}
export interface RunEvent {
  schema_version: 1; run_id: string; seq: number; type: string; occurred_at: string;
  source: 'control' | 'worker' | 'verifier' | 'settlement' | 'provider';
  provenance: Provenance; payload: Record<string, unknown>;
}

const ajv = new Ajv({ allErrors: true, strict: false });
addFormats(ajv);
const snapshotValidator = ajv.compile<Snapshot>(snapshotSchema);
const eventValidator = ajv.compile<RunEvent>(eventSchema);

export function parseSnapshot(value: unknown): Snapshot {
  if (!snapshotValidator(value) || !Number.isSafeInteger(value.latest_seq)) {
    throw new Error('Snapshot does not match the shared v1 contract.');
  }
  return value;
}
export function parseEvent(value: unknown): RunEvent {
  if (!eventValidator(value) || !Number.isSafeInteger(value.seq) || value.schema_version !== 1) {
    throw new Error('Event does not match the shared v1 contract.');
  }
  return value;
}
