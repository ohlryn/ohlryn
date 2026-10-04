//! `ENGINE_CONTRACT` is the number recorded beside the parity fixture it replays.
//!
//! `tests/fixtures/engine_contract.json` lists every contract with the SHA-256
//! of the `python_parity.json` that defined it. The Python suite requires the
//! last entry to hash the current fixture and to equal Python's
//! `ENGINE_CONTRACT`; this test requires it to equal the crate's, so a rewritten
//! fixture cannot ship under the number of the rules it replaced.

use std::path::PathBuf;

use serde_json::Value;

#[test]
fn engine_contract_is_the_last_recorded_contract() {
    let path = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/engine_contract.json");
    let text = std::fs::read_to_string(&path).expect("the engine contract record exists");
    let record: Value = serde_json::from_str(&text).expect("the engine contract record is JSON");
    let last = record["contracts"]
        .as_array()
        .and_then(|contracts| contracts.last())
        .expect("the record lists at least one contract");
    assert_eq!(last["contract"].as_u64(), Some(u64::from(ohlryn_engine::ENGINE_CONTRACT)));
}
