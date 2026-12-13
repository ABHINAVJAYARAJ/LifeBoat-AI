import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

import { encode, type Fields, type Layouts, sha256Hex, verify, WireError } from "./wire.ts";

interface Case {
  name: string;
  message: string;
  fields: Fields;
  message_hex: string | null;
  sha256: string | null;
  signature_hex: string | null;
  expect: "valid" | "invalid_signature" | "encode_error";
}

const read = (path: string) => JSON.parse(readFileSync(new URL(path, import.meta.url), "utf8"));
const layouts: Layouts = read("../layouts.json").messages;
const cases: Case[] = read("../vectors/wire_v1.json").cases;

test("vector file is not empty and covers every message", () => {
  assert.ok(cases.length >= 90);
  assert.deepEqual(new Set(cases.map((c) => c.message)), new Set(Object.keys(layouts)));
});

for (const c of cases) {
  test(c.name, () => {
    if (c.expect === "encode_error") {
      assert.throws(() => encode(layouts, c.message, c.fields), WireError);
      if (c.signature_hex) assert.equal(verify(layouts, c.message, c.fields, c.signature_hex), false);
      return;
    }
    const payload = encode(layouts, c.message, c.fields);
    assert.equal(Buffer.from(payload).toString("hex"), c.message_hex);
    assert.equal(sha256Hex(payload), c.sha256);
    if (c.signature_hex === null) return;
    assert.equal(verify(layouts, c.message, c.fields, c.signature_hex), c.expect === "valid");
  });
}

test("malformed values are rejected", () => {
  const receipt = cases.find((c) => c.name === "receipt/valid")!.fields;
  const bads: Fields[] = [
    { lease_epoch: "08" },
    { lease_epoch: "-1" },
    { lease_epoch: (2n ** 64n).toString() },
    { agreement_id: "NOT-A-UUID" },
    { input_sha256: "AB".repeat(32) },
    { extra: "1" },
  ];
  for (const bad of bads) {
    assert.throws(() => encode(layouts, "receipt", { ...receipt, ...bad }), WireError);
  }
  const { sequence: _omitted, ...missing } = receipt;
  assert.throws(() => encode(layouts, "receipt", missing), WireError);
});
