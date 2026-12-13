// Canonical signed-byte encodings, driven by ../layouts.json. Mirrors
// python/lifeboat_schema/wire.py; the golden vectors keep them identical.
import { createHash, createPublicKey, verify as nodeVerify } from "node:crypto";

export type FieldType = "u8" | "u16" | "u32" | "u64" | "i64" | "uuid" | "bytes32" | "pubkey";
export type FieldSpec = [name: string, type: FieldType, rules?: { allowed?: number[] }];
export interface MessageSpec {
  domain_tag: string;
  signed: boolean;
  signer_field?: string;
  fields: FieldSpec[];
}
export type Layouts = Record<string, MessageSpec>;
export type Fields = Record<string, string>;

export class WireError extends Error {}

const INT_BITS: Record<string, [bits: number, signed: boolean]> = {
  u8: [8, false],
  u16: [16, false],
  u32: [32, false],
  u64: [64, false],
  i64: [64, true],
};
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const HEX32_RE = /^[0-9a-f]{64}$/;
const INT_RE = /^(0|-?[1-9][0-9]*)$/;

function encodeField(name: string, type: FieldType, rules: { allowed?: number[] }, value: unknown): Uint8Array {
  if (typeof value !== "string") throw new WireError(`${name}: expected string`);
  if (type in INT_BITS) {
    const [bits, signed] = INT_BITS[type];
    if (!INT_RE.test(value) || (!signed && value.startsWith("-"))) {
      throw new WireError(`${name}: not a canonical integer`);
    }
    const n = BigInt(value);
    const min = signed ? -(1n << BigInt(bits - 1)) : 0n;
    const max = signed ? (1n << BigInt(bits - 1)) - 1n : (1n << BigInt(bits)) - 1n;
    if (n < min || n > max) throw new WireError(`${name}: out of range for ${type}`);
    if (rules.allowed && !rules.allowed.includes(Number(n))) throw new WireError(`${name}: value not allowed`);
    const out = new Uint8Array(bits / 8);
    let rest = BigInt.asUintN(bits, n);
    for (let i = 0; i < out.length; i++) {
      out[i] = Number(rest & 0xffn);
      rest >>= 8n;
    }
    return out;
  }
  if (type === "uuid") {
    if (!UUID_RE.test(value)) throw new WireError(`${name}: invalid UUID`);
    return Buffer.from(value.replaceAll("-", ""), "hex");
  }
  if (type === "bytes32" || type === "pubkey") {
    if (!HEX32_RE.test(value)) throw new WireError(`${name}: expected 64 lowercase hex characters`);
    return Buffer.from(value, "hex");
  }
  throw new WireError(`${name}: unknown type ${type}`);
}

export function encode(layouts: Layouts, message: string, fields: Fields): Uint8Array {
  const spec = layouts[message];
  if (!spec) throw new WireError(`unknown message ${message}`);
  const names = new Set(spec.fields.map((f) => f[0]));
  for (const key of Object.keys(fields)) {
    if (!names.has(key)) throw new WireError(`unknown field ${key}`);
  }
  const parts: Uint8Array[] = [Buffer.from(spec.domain_tag, "ascii")];
  for (const [name, type, rules] of spec.fields) {
    if (!(name in fields)) throw new WireError(`${name}: missing`);
    parts.push(encodeField(name, type, rules ?? {}, fields[name]));
  }
  return Buffer.concat(parts);
}

export function sha256Hex(bytes: Uint8Array): string {
  return createHash("sha256").update(bytes).digest("hex");
}

// DER prefix of an Ed25519 SubjectPublicKeyInfo; the raw 32-byte key follows it.
const SPKI_PREFIX = Buffer.from("302a300506032b6570032100", "hex");

export function verify(layouts: Layouts, message: string, fields: Fields, signatureHex: string): boolean {
  const spec = layouts[message];
  if (!spec?.signed || !spec.signer_field) return false;
  try {
    const payload = encode(layouts, message, fields);
    if (!/^[0-9a-f]{128}$/.test(signatureHex)) return false;
    const raw = Buffer.from(fields[spec.signer_field], "hex");
    const key = createPublicKey({ key: Buffer.concat([SPKI_PREFIX, raw]), format: "der", type: "spki" });
    return nodeVerify(null, payload, key, Buffer.from(signatureHex, "hex"));
  } catch {
    return false;
  }
}
