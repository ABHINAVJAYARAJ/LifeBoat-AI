//! Parsers for the canonical v1 byte layouts in `packages/schema/layouts.json`.
//! Pure functions: no account access, so they run in host unit tests against
//! the golden vectors.

include!(concat!(env!("OUT_DIR"), "/layouts.rs"));

/// The fields each parser below reads, in order. Compared at compile time
/// with `layouts.json`: when a shared layout changes, the build fails here
/// until the parser is updated to match.
const TERMS_PARSED: &str = "version:u16,network_id:u8,program_id:pubkey,agreement_id:uuid,buyer_id:uuid,seller_id:uuid,provider_id:uuid,current_slot_id:uuid,current_slot_epoch:u64,future_slot_id:uuid,future_slot_epoch:u64,mint:pubkey,verifier_id:pubkey,controller_id:pubkey,buyer_workload_sha256:bytes32,seller_workload_sha256:bytes32,escrow_base_units:u64,rate_base_units:u64,max_units:u64,seller_comp_base_units:u64,fee_rate_base_units:u64,fee_cap_base_units:u64,bond_base_units:u64,buyer_claim_cap_base_units:u64,seller_claim_cap_base_units:u64,late_rate_base_units:u64,funding_deadline:i64,handover_deadline:i64,resume_deadline:i64,expires_at:i64,dispute_window_secs:u32,min_response_secs:u32";
const RECEIPT_PARSED: &str = "version:u16,network_id:u8,program_id:pubkey,agreement_id:uuid,terms_hash:bytes32,provider_id:uuid,buyer_id:uuid,slot_id:uuid,lease_epoch:u64,job_id:uuid,input_sha256:bytes32,output_sha256:bytes32,cumulative_accepted_units:u64,sequence:u64,issued_at:i64,expires_at:i64,verifier_id:pubkey";
const ACK_PARSED: &str = "version:u16,network_id:u8,kind:u8,role:u8,agreement_id:uuid,terms_hash:bytes32,slot_id:uuid,lease_epoch:u64,command_id:uuid,subject_sha256:bytes32,occurred_at:i64,signer_id:pubkey";
const CONSENT_PARSED: &str = "version:u16,network_id:u8,role:u8,party_id:uuid,agreement_id:uuid,terms_hash:bytes32,expires_at:i64,signer_id:pubkey";
const ENROLMENT_PARSED: &str = "version:u16,provider_id:uuid,pool_id:uuid,worker_id:pubkey,resource_class:u8,capacity:u32,not_before:i64,expires_at:i64,signer_id:pubkey";

const COMMAND_PARSED: &str = "version:u16,network_id:u8,kind:u8,agreement_id:uuid,terms_hash:bytes32,slot_id:uuid,lease_epoch:u64,command_id:uuid,issued_at:i64,respond_by:i64,signer_id:pubkey";

const fn same(a: &str, b: &str) -> bool {
    let (a, b) = (a.as_bytes(), b.as_bytes());
    if a.len() != b.len() {
        return false;
    }
    let mut i = 0;
    while i < a.len() {
        if a[i] != b[i] {
            return false;
        }
        i += 1;
    }
    true
}

const _: () = {
    assert!(
        same(TERMS_PARSED, TERMS_LAYOUT),
        "terms layout changed in layouts.json"
    );
    assert!(
        same(RECEIPT_PARSED, RECEIPT_LAYOUT),
        "receipt layout changed in layouts.json"
    );
    assert!(
        same(ACK_PARSED, ACK_LAYOUT),
        "ack layout changed in layouts.json"
    );
    assert!(
        same(CONSENT_PARSED, CONSENT_LAYOUT),
        "consent layout changed in layouts.json"
    );
    assert!(
        same(ENROLMENT_PARSED, ENROLMENT_LAYOUT),
        "enrolment layout changed in layouts.json"
    );
    assert!(
        same(COMMAND_PARSED, COMMAND_LAYOUT),
        "command layout changed in layouts.json"
    );
};

pub const CONSENT_SELLER: u8 = 2;
pub const CONSENT_PROVIDER: u8 = 3;

pub const ACK_STOP: u8 = 2;
pub const ACK_LEASE_REVOCATION: u8 = 3;
pub const ACK_RESUME: u8 = 5;
pub const ROLE_WORKER: u8 = 1;
pub const ROLE_PROVIDER: u8 = 2;

struct Reader<'a> {
    data: &'a [u8],
    at: usize,
}

impl<'a> Reader<'a> {
    fn open(data: &'a [u8], tag: &[u8], len: usize) -> Option<Self> {
        if data.len() != len || !data.starts_with(tag) {
            return None;
        }
        let mut r = Reader {
            data,
            at: tag.len(),
        };
        if r.u16()? != 1 {
            return None;
        }
        Some(r)
    }
    fn take<const N: usize>(&mut self) -> Option<[u8; N]> {
        let out = self.data.get(self.at..self.at + N)?.try_into().ok()?;
        self.at += N;
        Some(out)
    }
    /// `network_id`: 0 local validator, 1 Devnet; nothing else is assigned.
    fn network(&mut self) -> Option<u8> {
        self.u8().filter(|n| *n <= 1)
    }
    fn u8(&mut self) -> Option<u8> {
        Some(self.take::<1>()?[0])
    }
    fn u16(&mut self) -> Option<u16> {
        Some(u16::from_le_bytes(self.take()?))
    }
    fn u32(&mut self) -> Option<u32> {
        Some(u32::from_le_bytes(self.take()?))
    }
    fn u64(&mut self) -> Option<u64> {
        Some(u64::from_le_bytes(self.take()?))
    }
    fn i64(&mut self) -> Option<i64> {
        Some(i64::from_le_bytes(self.take()?))
    }
    fn done(self) -> Option<()> {
        (self.at == self.data.len()).then_some(())
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Terms {
    pub network_id: u8,
    pub program_id: [u8; 32],
    pub agreement_id: [u8; 16],
    pub buyer_id: [u8; 16],
    pub seller_id: [u8; 16],
    pub provider_id: [u8; 16],
    pub current_slot_id: [u8; 16],
    pub current_slot_epoch: u64,
    pub future_slot_id: [u8; 16],
    pub future_slot_epoch: u64,
    pub mint: [u8; 32],
    pub verifier_id: [u8; 32],
    pub controller_id: [u8; 32],
    pub buyer_workload_sha256: [u8; 32],
    pub seller_workload_sha256: [u8; 32],
    pub escrow: u64,
    pub rate: u64,
    pub max_units: u64,
    pub seller_comp: u64,
    pub fee_rate: u64,
    pub fee_cap: u64,
    pub bond: u64,
    pub buyer_claim_cap: u64,
    pub seller_claim_cap: u64,
    pub late_rate: u64,
    pub funding_deadline: i64,
    pub handover_deadline: i64,
    pub resume_deadline: i64,
    pub expires_at: i64,
    pub dispute_window_secs: u32,
    pub min_response_secs: u32,
}

pub fn parse_terms(data: &[u8]) -> Option<Terms> {
    let mut r = Reader::open(data, TERMS_TAG, TERMS_LEN)?;
    let t = Terms {
        network_id: r.network()?,
        program_id: r.take()?,
        agreement_id: r.take()?,
        buyer_id: r.take()?,
        seller_id: r.take()?,
        provider_id: r.take()?,
        current_slot_id: r.take()?,
        current_slot_epoch: r.u64()?,
        future_slot_id: r.take()?,
        future_slot_epoch: r.u64()?,
        mint: r.take()?,
        verifier_id: r.take()?,
        controller_id: r.take()?,
        buyer_workload_sha256: r.take()?,
        seller_workload_sha256: r.take()?,
        escrow: r.u64()?,
        rate: r.u64()?,
        max_units: r.u64()?,
        seller_comp: r.u64()?,
        fee_rate: r.u64()?,
        fee_cap: r.u64()?,
        bond: r.u64()?,
        buyer_claim_cap: r.u64()?,
        seller_claim_cap: r.u64()?,
        late_rate: r.u64()?,
        funding_deadline: r.i64()?,
        handover_deadline: r.i64()?,
        resume_deadline: r.i64()?,
        expires_at: r.i64()?,
        dispute_window_secs: r.u32()?,
        min_response_secs: r.u32()?,
    };
    r.done()?;
    Some(t)
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Receipt {
    pub network_id: u8,
    pub program_id: [u8; 32],
    pub agreement_id: [u8; 16],
    pub terms_hash: [u8; 32],
    pub provider_id: [u8; 16],
    pub buyer_id: [u8; 16],
    pub slot_id: [u8; 16],
    pub lease_epoch: u64,
    pub job_id: [u8; 16],
    pub input_sha256: [u8; 32],
    pub output_sha256: [u8; 32],
    pub cumulative_accepted_units: u64,
    pub sequence: u64,
    pub issued_at: i64,
    pub expires_at: i64,
    pub verifier_id: [u8; 32],
}

pub fn parse_receipt(data: &[u8]) -> Option<Receipt> {
    let mut r = Reader::open(data, RECEIPT_TAG, RECEIPT_LEN)?;
    let m = Receipt {
        network_id: r.network()?,
        program_id: r.take()?,
        agreement_id: r.take()?,
        terms_hash: r.take()?,
        provider_id: r.take()?,
        buyer_id: r.take()?,
        slot_id: r.take()?,
        lease_epoch: r.u64()?,
        job_id: r.take()?,
        input_sha256: r.take()?,
        output_sha256: r.take()?,
        cumulative_accepted_units: r.u64()?,
        sequence: r.u64()?,
        issued_at: r.i64()?,
        expires_at: r.i64()?,
        verifier_id: r.take()?,
    };
    r.done()?;
    Some(m)
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Ack {
    pub network_id: u8,
    pub kind: u8,
    pub role: u8,
    pub agreement_id: [u8; 16],
    pub terms_hash: [u8; 32],
    pub slot_id: [u8; 16],
    pub lease_epoch: u64,
    pub command_id: [u8; 16],
    pub subject_sha256: [u8; 32],
    pub occurred_at: i64,
    pub signer_id: [u8; 32],
}

pub fn parse_ack(data: &[u8]) -> Option<Ack> {
    let mut r = Reader::open(data, ACK_TAG, ACK_LEN)?;
    let m = Ack {
        network_id: r.network()?,
        kind: r.u8()?,
        role: r.u8()?,
        agreement_id: r.take()?,
        terms_hash: r.take()?,
        slot_id: r.take()?,
        lease_epoch: r.u64()?,
        command_id: r.take()?,
        subject_sha256: r.take()?,
        occurred_at: r.i64()?,
        signer_id: r.take()?,
    };
    r.done()?;
    Some(m)
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Consent {
    pub network_id: u8,
    pub role: u8,
    pub party_id: [u8; 16],
    pub agreement_id: [u8; 16],
    pub terms_hash: [u8; 32],
    pub expires_at: i64,
    pub signer_id: [u8; 32],
}

pub fn parse_consent(data: &[u8]) -> Option<Consent> {
    let mut r = Reader::open(data, CONSENT_TAG, CONSENT_LEN)?;
    let m = Consent {
        network_id: r.network()?,
        role: r.u8()?,
        party_id: r.take()?,
        agreement_id: r.take()?,
        terms_hash: r.take()?,
        expires_at: r.i64()?,
        signer_id: r.take()?,
    };
    r.done()?;
    Some(m)
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Enrolment {
    pub provider_id: [u8; 16],
    pub pool_id: [u8; 16],
    pub worker_id: [u8; 32],
    pub resource_class: u8,
    pub capacity: u32,
    pub not_before: i64,
    pub expires_at: i64,
    pub signer_id: [u8; 32],
}

pub fn parse_enrolment(data: &[u8]) -> Option<Enrolment> {
    let mut r = Reader::open(data, ENROLMENT_TAG, ENROLMENT_LEN)?;
    let m = Enrolment {
        provider_id: r.take()?,
        pool_id: r.take()?,
        worker_id: r.take()?,
        resource_class: r.u8().filter(|c| matches!(c, 1 | 2))?,
        capacity: r.u32()?,
        not_before: r.i64()?,
        expires_at: r.i64()?,
        signer_id: r.take()?,
    };
    r.done()?;
    Some(m)
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Command {
    pub network_id: u8,
    pub kind: u8,
    pub agreement_id: [u8; 16],
    pub terms_hash: [u8; 32],
    pub slot_id: [u8; 16],
    pub lease_epoch: u64,
    pub command_id: [u8; 16],
    pub issued_at: i64,
    pub respond_by: i64,
    pub signer_id: [u8; 32],
}

pub fn parse_command(data: &[u8]) -> Option<Command> {
    let mut r = Reader::open(data, COMMAND_TAG, COMMAND_LEN)?;
    let m = Command {
        network_id: r.network()?,
        kind: r.u8()?,
        agreement_id: r.take()?,
        terms_hash: r.take()?,
        slot_id: r.take()?,
        lease_epoch: r.u64()?,
        command_id: r.take()?,
        issued_at: r.i64()?,
        respond_by: r.i64()?,
        signer_id: r.take()?,
    };
    r.done()?;
    Some(m)
}

/// Controller-signed binding of the keys the terms do not carry. Not in
/// `layouts.json` yet: defined here and in `lifeboat_chain.parties`.
pub const PARTIES_TAG: &[u8] = b"LIFEBOAT_PARTIES_V1";
pub const PARTIES_LEN: usize = PARTIES_TAG.len() + 2 + 1 + 32 + 16 + 32 + 5 * 32;

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct PartyKeys {
    pub network_id: u8,
    pub program_id: [u8; 32],
    pub agreement_id: [u8; 16],
    pub terms_hash: [u8; 32],
    pub buyer_wallet: [u8; 32],
    pub seller_wallet: [u8; 32],
    pub provider_wallet: [u8; 32],
    pub seller_worker_id: [u8; 32],
    pub signer_id: [u8; 32],
}

pub fn parse_parties(data: &[u8]) -> Option<PartyKeys> {
    let mut r = Reader::open(data, PARTIES_TAG, PARTIES_LEN)?;
    let m = PartyKeys {
        network_id: r.network()?,
        program_id: r.take()?,
        agreement_id: r.take()?,
        terms_hash: r.take()?,
        buyer_wallet: r.take()?,
        seller_wallet: r.take()?,
        provider_wallet: r.take()?,
        seller_worker_id: r.take()?,
        signer_id: r.take()?,
    };
    r.done()?;
    Some(m)
}

/// One signature whose key, signature and message all live in the Ed25519
/// instruction's own data. Returns (public key, message).
///
/// The native programme verifies whatever the offsets point at, so a caller
/// that ignored the `*_instruction_index` fields could be shown a message
/// taken from a different instruction than the one that was verified.
pub fn parse_ed25519_instruction(data: &[u8]) -> Option<([u8; 32], &[u8])> {
    const HEADER: usize = 2;
    const OFFSETS: usize = 14;
    const SAME_INSTRUCTION: u16 = u16::MAX;
    if data.len() < HEADER + OFFSETS || data[0] != 1 || data[1] != 0 {
        return None;
    }
    let word = |i: usize| u16::from_le_bytes([data[HEADER + 2 * i], data[HEADER + 2 * i + 1]]);
    let (sig_at, sig_ix, key_at, key_ix, msg_at, msg_len, msg_ix) = (
        word(0),
        word(1),
        word(2),
        word(3),
        word(4),
        word(5),
        word(6),
    );
    if sig_ix != SAME_INSTRUCTION || key_ix != SAME_INSTRUCTION || msg_ix != SAME_INSTRUCTION {
        return None;
    }
    let first = HEADER + OFFSETS;
    let (sig_at, key_at, msg_at, msg_len) = (
        sig_at as usize,
        key_at as usize,
        msg_at as usize,
        msg_len as usize,
    );
    if sig_at < first || key_at < first || msg_at < first {
        return None;
    }
    data.get(sig_at..sig_at.checked_add(64)?)?;
    let key: [u8; 32] = data.get(key_at..key_at.checked_add(32)?)?.try_into().ok()?;
    let message = data.get(msg_at..msg_at.checked_add(msg_len)?)?;
    Some((key, message))
}
