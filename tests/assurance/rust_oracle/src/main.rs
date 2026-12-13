//! Reads one JSON request per line on stdin and answers one JSON line each.
//! It only calls the Rust reference in `packages/schema/rust`; it holds no logic of its own.

use lifeboat_wire::settlement::{settle, Terms};
use lifeboat_wire::verify;
use serde_json::{json, Value};
use std::io::{self, BufRead, Write};

fn u(request: &Value, key: &str) -> u64 {
    request[key].as_str().unwrap().parse().unwrap()
}

fn answer(request: &Value) -> Value {
    match request["op"].as_str().unwrap() {
        "verify" => {
            let bytes = |key: &str| hex::decode(request[key].as_str().unwrap()).unwrap();
            let public: [u8; 32] = bytes("public_key").try_into().unwrap();
            let signature: [u8; 64] = bytes("signature").try_into().unwrap();
            json!({ "valid": verify(&public, &bytes("message"), &signature) })
        }
        "settle" => {
            let terms = Terms {
                escrow: u(request, "escrow"),
                rate: u(request, "rate"),
                max_units: u(request, "max_units"),
                seller_comp: u(request, "seller_comp"),
                fee_rate: u(request, "fee_rate"),
                fee_cap: u(request, "fee_cap"),
            };
            let interrupted = request["interrupted"].as_bool().unwrap();
            let resumed = request["resumed"].as_bool().unwrap();
            match settle(&terms, u(request, "accepted"), interrupted, resumed) {
                Ok(s) => {
                    json!({ "ok": [s.provider.to_string(), s.seller.to_string(), s.fee.to_string(), s.refund.to_string()] })
                }
                Err(error) => json!({ "error": format!("{error:?}") }),
            }
        }
        other => json!({ "error": format!("unknown op {other}") }),
    }
}

fn main() {
    let stdout = io::stdout();
    let mut out = stdout.lock();
    for line in io::stdin().lock().lines() {
        let request: Value = serde_json::from_str(&line.unwrap()).unwrap();
        writeln!(out, "{}", answer(&request)).unwrap();
    }
}
