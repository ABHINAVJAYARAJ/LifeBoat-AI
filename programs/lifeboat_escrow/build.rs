//! Derives message tags, lengths and field order from the shared
//! `packages/schema/layouts.json`, so the programme cannot drift from the
//! canonical layouts: `src/wire.rs` refuses to compile when the field list a
//! parser reads differs from the layout file.

use std::{env, fs, path::Path};

const MESSAGES: [&str; 6] = ["terms", "receipt", "ack", "consent", "enrolment", "command"];

fn size(kind: &str) -> usize {
    match kind {
        "u8" => 1,
        "u16" => 2,
        "u32" => 4,
        "u64" | "i64" => 8,
        "uuid" => 16,
        "pubkey" | "bytes32" => 32,
        other => panic!("layouts.json: unknown field type {other}"),
    }
}

fn main() {
    let manifest = env::var("CARGO_MANIFEST_DIR").unwrap();
    let layouts = Path::new(&manifest).join("../../packages/schema/layouts.json");
    println!("cargo:rerun-if-changed={}", layouts.display());
    let parsed: serde_json::Value =
        serde_json::from_str(&fs::read_to_string(&layouts).expect("read layouts.json"))
            .expect("parse layouts.json");
    let mut out = String::new();
    for name in MESSAGES {
        let message = &parsed["messages"][name];
        let tag = message["domain_tag"].as_str().expect("domain_tag");
        let mut len = tag.len();
        let mut fields = Vec::new();
        for field in message["fields"].as_array().expect("fields") {
            let (field_name, kind) = (field[0].as_str().unwrap(), field[1].as_str().unwrap());
            len += size(kind);
            fields.push(format!("{field_name}:{kind}"));
        }
        let upper = name.to_uppercase();
        out.push_str(&format!("pub const {upper}_TAG: &[u8] = b\"{tag}\";\n"));
        out.push_str(&format!("pub const {upper}_LEN: usize = {len};\n"));
        out.push_str(&format!(
            "pub const {upper}_LAYOUT: &str = \"{}\";\n",
            fields.join(",")
        ));
    }
    fs::write(
        Path::new(&env::var("OUT_DIR").unwrap()).join("layouts.rs"),
        out,
    )
    .unwrap();
}
