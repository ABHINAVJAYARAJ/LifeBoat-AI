use lifeboat_wire::settlement::{settle, Terms};
use lifeboat_wire::{encode, sha256, verify, Value};
use serde_json::Value as Json;
use std::path::PathBuf;

fn load(relative: &str) -> Json {
    let path = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join(relative);
    serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap()
}

/// Parse one vector field. Mirrors the strictness of the Python and
/// TypeScript encoders: canonical integers, range and allowed-value checks.
fn parse(kind: &str, rules: Option<&Json>, text: &str) -> Result<Value, String> {
    let int = |text: &str| -> Result<i128, String> {
        let digits = text.strip_prefix('-').unwrap_or(text);
        let canonical = !digits.is_empty()
            && digits.bytes().all(|b| b.is_ascii_digit())
            && (digits == "0" || !digits.starts_with('0'))
            && text != "-0";
        if !canonical {
            return Err("not a canonical integer".into());
        }
        let number: i128 = text.parse().map_err(|_| "integer too large")?;
        if let Some(allowed) = rules.and_then(|r| r.get("allowed")) {
            let ok = allowed
                .as_array()
                .unwrap()
                .iter()
                .any(|a| a.as_i64().map(i128::from) == Some(number));
            if !ok {
                return Err("value not allowed".into());
            }
        }
        Ok(number)
    };
    let range = |e: std::num::TryFromIntError| e.to_string();
    let bytes = |text: &str, len: usize| -> Result<Vec<u8>, String> {
        if text.len() != len * 2 || text.bytes().any(|b| b.is_ascii_uppercase()) {
            return Err("bad hex".into());
        }
        hex::decode(text).map_err(|e| e.to_string())
    };
    Ok(match kind {
        "u8" => Value::U8(int(text)?.try_into().map_err(range)?),
        "u16" => Value::U16(int(text)?.try_into().map_err(range)?),
        "u32" => Value::U32(int(text)?.try_into().map_err(range)?),
        "u64" => Value::U64(int(text)?.try_into().map_err(range)?),
        "i64" => Value::I64(int(text)?.try_into().map_err(range)?),
        "uuid" => {
            let parts: Vec<&str> = text.split('-').collect();
            let lengths: Vec<usize> = parts.iter().map(|p| p.len()).collect();
            if lengths != [8, 4, 4, 4, 12] {
                return Err("bad uuid".into());
            }
            Value::Uuid(bytes(&parts.concat(), 16)?.try_into().unwrap())
        }
        "bytes32" | "pubkey" => Value::Bytes32(bytes(text, 32)?.try_into().unwrap()),
        other => return Err(format!("unknown type {other}")),
    })
}

fn build(spec: &Json, fields: &Json) -> Result<Vec<u8>, String> {
    let layout = spec["fields"].as_array().unwrap();
    let given = fields.as_object().unwrap();
    if given.len() != layout.len() {
        return Err("field count mismatch".into());
    }
    let mut values = Vec::new();
    for field in layout {
        let name = field[0].as_str().unwrap();
        let text = given
            .get(name)
            .and_then(Json::as_str)
            .ok_or_else(|| format!("{name}: missing"))?;
        values.push(parse(field[1].as_str().unwrap(), field.get(2), text)?);
    }
    Ok(encode(spec["domain_tag"].as_str().unwrap(), &values))
}

fn check_signature(spec: &Json, fields: &Json, message: &[u8], signature_hex: &str) -> bool {
    let signer = fields[spec["signer_field"].as_str().unwrap()]
        .as_str()
        .unwrap();
    let key: [u8; 32] = hex::decode(signer).unwrap().try_into().unwrap();
    match hex::decode(signature_hex)
        .ok()
        .and_then(|s| <[u8; 64]>::try_from(s).ok())
    {
        Some(signature) => verify(&key, message, &signature),
        None => false,
    }
}

#[test]
fn wire_vectors_match_byte_for_byte() {
    let layouts = load("../layouts.json");
    let doc = load("../vectors/wire_v1.json");
    let cases = doc["cases"].as_array().unwrap();
    assert!(cases.len() >= 90);
    let (mut valid, mut invalid, mut errors) = (0, 0, 0);
    for case in cases {
        let name = case["name"].as_str().unwrap();
        let spec = &layouts["messages"][case["message"].as_str().unwrap()];
        let built = build(spec, &case["fields"]);
        let expect = case["expect"].as_str().unwrap();
        if expect == "encode_error" {
            assert!(built.is_err(), "{name}: expected an encode error");
            errors += 1;
            continue;
        }
        let message = built.unwrap_or_else(|e| panic!("{name}: {e}"));
        assert_eq!(
            hex::encode(&message),
            case["message_hex"].as_str().unwrap(),
            "{name}"
        );
        assert_eq!(
            hex::encode(sha256(&message)),
            case["sha256"].as_str().unwrap(),
            "{name}"
        );
        if let Some(signature) = case["signature_hex"].as_str() {
            let ok = check_signature(spec, &case["fields"], &message, signature);
            assert_eq!(ok, expect == "valid", "{name}");
            if ok {
                valid += 1
            } else {
                invalid += 1
            }
        } else {
            valid += 1;
        }
    }
    assert!(valid > 0 && invalid > 0 && errors > 0);
}

#[test]
fn message_lengths() {
    let layouts = load("../layouts.json");
    let doc = load("../vectors/wire_v1.json");
    for (message, length) in [
        ("terms", 412),
        ("receipt", 302),
        ("consent", 127),
        ("ack", 180),
        ("registration", 165),
        ("enrolment", 140),
        ("command", 159),
    ] {
        let case = doc["cases"]
            .as_array()
            .unwrap()
            .iter()
            .find(|c| c["name"] == format!("{message}/valid"))
            .unwrap();
        let bytes = build(&layouts["messages"][message], &case["fields"]).unwrap();
        assert_eq!(bytes.len(), length, "{message}");
    }
}

#[test]
fn settlement_vectors() {
    let doc = load("../vectors/settlement_v1.json");
    let num = |v: &Json| v.as_str().unwrap().parse::<u64>().unwrap();
    let cases = doc["cases"].as_array().unwrap();
    assert!(cases.len() >= 14);
    for case in cases {
        let name = case["name"].as_str().unwrap();
        let t = &case["terms"];
        let terms = Terms {
            escrow: num(&t["escrow"]),
            rate: num(&t["rate"]),
            max_units: num(&t["max_units"]),
            seller_comp: num(&t["seller_comp"]),
            fee_rate: num(&t["fee_rate"]),
            fee_cap: num(&t["fee_cap"]),
        };
        let out = settle(
            &terms,
            num(&case["accepted"]),
            case["interrupted"].as_bool().unwrap(),
            case["resumed"].as_bool().unwrap(),
        );
        match &case["expect"] {
            Json::String(_) => assert!(out.is_err(), "{name}"),
            expect => {
                let s = out.unwrap_or_else(|e| panic!("{name}: {e:?}"));
                assert_eq!(s.provider, num(&expect["provider"]), "{name}");
                assert_eq!(s.seller, num(&expect["seller"]), "{name}");
                assert_eq!(s.fee, num(&expect["fee"]), "{name}");
                assert_eq!(s.refund, num(&expect["refund"]), "{name}");
                assert_eq!(
                    s.provider + s.seller + s.fee + s.refund,
                    terms.escrow,
                    "{name}"
                );
            }
        }
    }
}
