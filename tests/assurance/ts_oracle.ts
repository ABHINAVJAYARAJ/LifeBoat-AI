// Reads a JSON array of requests on stdin and answers with the TypeScript reference.
// {op:"verify", message, fields, signature} -> boolean
// {op:"encode", message, fields} -> hex string, or null when the encoder rejects.
// It holds no logic of its own.
import { readFileSync } from "node:fs";

import { encode, type Layouts, verify } from "../../packages/schema/ts/wire.ts";

const layouts: Layouts = JSON.parse(
  readFileSync(new URL("../../packages/schema/layouts.json", import.meta.url), "utf8"),
).messages;
const requests = JSON.parse(readFileSync(0, "utf8"));
const answers = requests.map((r: any) => {
  if (r.op === "verify") return verify(layouts, r.message, r.fields, r.signature);
  try {
    return Buffer.from(encode(layouts, r.message, r.fields)).toString("hex");
  } catch {
    return null;
  }
});
console.log(JSON.stringify(answers));
