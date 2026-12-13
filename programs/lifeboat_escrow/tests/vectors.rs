//! Host tests: the on-chain parsers and settlement arithmetic against the
//! shared golden vectors in `packages/schema/vectors`.

use lifeboat_escrow::settlement::{split, Economics, Split};
use lifeboat_escrow::wire;
use serde_json::Value;

fn load(name: &str) -> Value {
    let path = format!(
        "{}/../../packages/schema/vectors/{name}",
        env!("CARGO_MANIFEST_DIR")
    );
    serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap()
}

fn num(v: &Value) -> u64 {
    v.as_str().unwrap().parse().unwrap()
}

fn parses(message: &str, bytes: &[u8]) -> Option<bool> {
    Some(match message {
        "terms" => wire::parse_terms(bytes).is_some(),
        "receipt" => wire::parse_receipt(bytes).is_some(),
        "ack" => wire::parse_ack(bytes).is_some(),
        "consent" => wire::parse_consent(bytes).is_some(),
        "enrolment" => wire::parse_enrolment(bytes).is_some(),
        _ => return None,
    })
}

#[test]
fn every_valid_vector_parses_and_round_trips_its_fields() {
    let vectors = load("wire_v1.json");
    let mut seen = 0;
    for case in vectors["cases"].as_array().unwrap() {
        if case["expect"] != "valid" {
            continue;
        }
        let message = case["message"].as_str().unwrap();
        let bytes = hex::decode(case["message_hex"].as_str().unwrap()).unwrap();
        let Some(ok) = parses(message, &bytes) else {
            continue;
        };
        assert!(ok, "{} must parse", case["name"]);
        seen += 1;
        let f = &case["fields"];
        match message {
            "terms" => {
                let t = wire::parse_terms(&bytes).unwrap();
                assert_eq!(t.escrow, num(&f["escrow_base_units"]));
                assert_eq!(t.rate, num(&f["rate_base_units"]));
                assert_eq!(t.max_units, num(&f["max_units"]));
                assert_eq!(t.seller_comp, num(&f["seller_comp_base_units"]));
                assert_eq!(t.fee_rate, num(&f["fee_rate_base_units"]));
                assert_eq!(t.fee_cap, num(&f["fee_cap_base_units"]));
                assert_eq!(t.bond, num(&f["bond_base_units"]));
                assert_eq!(t.buyer_claim_cap, num(&f["buyer_claim_cap_base_units"]));
                assert_eq!(t.seller_claim_cap, num(&f["seller_claim_cap_base_units"]));
                assert_eq!(t.late_rate, num(&f["late_rate_base_units"]));
                assert_eq!(t.expires_at as u64, num(&f["expires_at"]));
                assert_eq!(
                    u64::from(t.dispute_window_secs),
                    num(&f["dispute_window_secs"])
                );
                assert_eq!(u64::from(t.min_response_secs), num(&f["min_response_secs"]));
                assert_eq!(hex::encode(t.mint), f["mint"].as_str().unwrap());
                assert_eq!(
                    hex::encode(t.verifier_id),
                    f["verifier_id"].as_str().unwrap()
                );
            }
            "receipt" => {
                let r = wire::parse_receipt(&bytes).unwrap();
                assert_eq!(
                    r.cumulative_accepted_units,
                    num(&f["cumulative_accepted_units"])
                );
                assert_eq!(r.sequence, num(&f["sequence"]));
                assert_eq!(r.lease_epoch, num(&f["lease_epoch"]));
                assert_eq!(r.expires_at as u64, num(&f["expires_at"]));
                assert_eq!(hex::encode(r.terms_hash), f["terms_hash"].as_str().unwrap());
                assert_eq!(
                    hex::encode(r.verifier_id),
                    f["verifier_id"].as_str().unwrap()
                );
            }
            "ack" => {
                let a = wire::parse_ack(&bytes).unwrap();
                assert_eq!(u64::from(a.kind), num(&f["kind"]));
                assert_eq!(u64::from(a.role), num(&f["role"]));
                assert_eq!(a.lease_epoch, num(&f["lease_epoch"]));
                assert_eq!(hex::encode(a.signer_id), f["signer_id"].as_str().unwrap());
            }
            "consent" => {
                let c = wire::parse_consent(&bytes).unwrap();
                assert_eq!(u64::from(c.role), num(&f["role"]));
                assert_eq!(hex::encode(c.terms_hash), f["terms_hash"].as_str().unwrap());
                assert_eq!(hex::encode(c.signer_id), f["signer_id"].as_str().unwrap());
            }
            "enrolment" => {
                let e = wire::parse_enrolment(&bytes).unwrap();
                assert_eq!(u64::from(e.capacity), num(&f["capacity"]));
                assert_eq!(hex::encode(e.worker_id), f["worker_id"].as_str().unwrap());
                assert_eq!(hex::encode(e.signer_id), f["signer_id"].as_str().unwrap());
            }
            _ => unreachable!(),
        }
    }
    assert!(
        seen >= 5,
        "expected a valid vector for each parsed message, saw {seen}"
    );
}

#[test]
fn truncated_extended_retagged_and_cross_type_bytes_are_rejected() {
    let vectors = load("wire_v1.json");
    for case in vectors["cases"].as_array().unwrap() {
        if case["expect"] != "valid" {
            continue;
        }
        let message = case["message"].as_str().unwrap();
        let bytes = hex::decode(case["message_hex"].as_str().unwrap()).unwrap();
        if parses(message, &bytes).is_none() {
            continue;
        }
        let mut longer = bytes.clone();
        longer.push(0);
        assert_eq!(parses(message, &longer), Some(false));
        assert_eq!(parses(message, &bytes[..bytes.len() - 1]), Some(false));
        let mut retagged = bytes.clone();
        retagged[0] ^= 1;
        assert_eq!(parses(message, &retagged), Some(false));
        for other in ["terms", "receipt", "ack", "consent", "enrolment"] {
            if other != message {
                assert_eq!(
                    parses(other, &bytes),
                    Some(false),
                    "{message} parsed as {other}"
                );
            }
        }
    }
}

#[test]
fn ed25519_instruction_must_carry_its_own_key_and_message() {
    let key = [7u8; 32];
    let message = b"hello";
    let build = |sig_ix: u16, key_ix: u16, msg_ix: u16| {
        let mut data = vec![1u8, 0];
        for word in [48u16, sig_ix, 16, key_ix, 112, message.len() as u16, msg_ix] {
            data.extend_from_slice(&word.to_le_bytes());
        }
        data.extend_from_slice(&key);
        data.extend_from_slice(&[9u8; 64]);
        data.extend_from_slice(message);
        data
    };
    let good = build(u16::MAX, u16::MAX, u16::MAX);
    assert_eq!(
        wire::parse_ed25519_instruction(&good),
        Some((key, &message[..]))
    );
    // Offsets that point into another instruction would let the caller show
    // this programme bytes the native programme never verified.
    assert!(wire::parse_ed25519_instruction(&build(0, u16::MAX, u16::MAX)).is_none());
    assert!(wire::parse_ed25519_instruction(&build(u16::MAX, 0, u16::MAX)).is_none());
    assert!(wire::parse_ed25519_instruction(&build(u16::MAX, u16::MAX, 0)).is_none());
    let mut two = good.clone();
    two[0] = 2;
    assert!(wire::parse_ed25519_instruction(&two).is_none());
    assert!(wire::parse_ed25519_instruction(&good[..good.len() - 1]).is_none());
    assert!(wire::parse_ed25519_instruction(&[]).is_none());
}

#[test]
fn settlement_matches_every_shared_vector_and_conserves() {
    let vectors = load("settlement_v1.json");
    let cases = vectors["cases"].as_array().unwrap();
    assert!(!cases.is_empty());
    for case in cases {
        let t = &case["terms"];
        let economics = Economics {
            escrow: num(&t["escrow"]),
            rate: num(&t["rate"]),
            max_units: num(&t["max_units"]),
            seller_comp: num(&t["seller_comp"]),
            fee_rate: num(&t["fee_rate"]),
            fee_cap: num(&t["fee_cap"]),
        };
        let got = economics.validate().and_then(|()| {
            split(
                &economics,
                num(&case["accepted"]),
                case["interrupted"].as_bool().unwrap(),
                case["resumed"].as_bool().unwrap(),
            )
        });
        let expect = &case["expect"];
        if expect.is_object() {
            let want = Split {
                provider: num(&expect["provider"]),
                seller: num(&expect["seller"]),
                fee: num(&expect["fee"]),
                refund: num(&expect["refund"]),
            };
            assert_eq!(got, Some(want), "{}", case["name"]);
            assert_eq!(
                want.provider + want.seller + want.fee + want.refund,
                economics.escrow
            );
        } else {
            assert_eq!(got, None, "{} must be rejected", case["name"]);
        }
    }
}

#[test]
fn extreme_terms_cannot_overflow() {
    let huge = Economics {
        escrow: u64::MAX,
        rate: u64::MAX,
        max_units: u64::MAX,
        seller_comp: u64::MAX,
        fee_rate: u64::MAX,
        fee_cap: u64::MAX,
    };
    assert_eq!(huge.validate(), None);
    let underfunded = Economics {
        escrow: 10,
        rate: 1,
        max_units: 10,
        seller_comp: 1,
        fee_rate: 0,
        fee_cap: 0,
    };
    assert_eq!(underfunded.validate(), None);
    let ok = Economics {
        escrow: 11,
        ..underfunded
    };
    assert_eq!(ok.validate(), Some(()));
    assert_eq!(
        split(&ok, 11, true, true),
        None,
        "units above the cap are refused"
    );
}

#[test]
fn parties_binding_vector_parses_field_for_field() {
    let path = format!("{}/tests/parties_v1.json", env!("CARGO_MANIFEST_DIR"));
    let vectors: Value = serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap();
    assert_eq!(
        vectors["length"].as_u64().unwrap() as usize,
        wire::PARTIES_LEN
    );
    let mut valid = 0;
    for case in vectors["cases"].as_array().unwrap() {
        let bytes = hex::decode(case["message_hex"].as_str().unwrap()).unwrap();
        let parsed = wire::parse_parties(&bytes);
        if case["expect"] != "valid" {
            assert!(parsed.is_none(), "{} must be refused", case["name"]);
            continue;
        }
        valid += 1;
        let p = parsed.unwrap();
        let f = &case["fields"];
        let field = |name: &str| f[name].as_str().unwrap().to_string();
        assert_eq!(p.network_id as u64, num(&f["network_id"]));
        assert_eq!(hex::encode(p.program_id), field("program_id"));
        assert_eq!(hex::encode(p.agreement_id), field("agreement_id"));
        assert_eq!(hex::encode(p.terms_hash), field("terms_hash"));
        assert_eq!(hex::encode(p.buyer_wallet), field("buyer_wallet"));
        assert_eq!(hex::encode(p.seller_wallet), field("seller_wallet"));
        assert_eq!(hex::encode(p.provider_wallet), field("provider_wallet"));
        assert_eq!(hex::encode(p.seller_worker_id), field("seller_worker_id"));
        assert_eq!(hex::encode(p.signer_id), field("signer_id"));
    }
    assert_eq!(valid, 1);
}
