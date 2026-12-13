//! Canonical signed-byte encodings and settlement arithmetic.
//!
//! Mirrors `packages/schema/python/lifeboat_schema`; the golden vectors in
//! `packages/schema/vectors` keep the implementations byte-identical.

pub mod settlement;

use ed25519_dalek::{Signature, VerifyingKey};
use sha2::{Digest, Sha256};

/// One field value, already parsed from its transport form.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Value {
    U8(u8),
    U16(u16),
    U32(u32),
    U64(u64),
    I64(i64),
    Uuid([u8; 16]),
    Bytes32([u8; 32]),
}

impl Value {
    fn write(&self, out: &mut Vec<u8>) {
        match self {
            Value::U8(v) => out.push(*v),
            Value::U16(v) => out.extend_from_slice(&v.to_le_bytes()),
            Value::U32(v) => out.extend_from_slice(&v.to_le_bytes()),
            Value::U64(v) => out.extend_from_slice(&v.to_le_bytes()),
            Value::I64(v) => out.extend_from_slice(&v.to_le_bytes()),
            Value::Uuid(v) => out.extend_from_slice(v),
            Value::Bytes32(v) => out.extend_from_slice(v),
        }
    }
}

/// Domain tag followed by the fields in layout order: no padding, no length
/// prefixes, little-endian integers.
pub fn encode(domain_tag: &str, values: &[Value]) -> Vec<u8> {
    let mut out = Vec::with_capacity(domain_tag.len() + values.len() * 32);
    out.extend_from_slice(domain_tag.as_bytes());
    for value in values {
        value.write(&mut out);
    }
    out
}

pub fn sha256(message: &[u8]) -> [u8; 32] {
    Sha256::digest(message).into()
}

/// Pure Ed25519 (RFC 8032) verification with strict canonical checks.
pub fn verify(public_key: &[u8; 32], message: &[u8], signature: &[u8; 64]) -> bool {
    match VerifyingKey::from_bytes(public_key) {
        Ok(key) => key
            .verify_strict(message, &Signature::from_bytes(signature))
            .is_ok(),
        Err(_) => false,
    }
}
