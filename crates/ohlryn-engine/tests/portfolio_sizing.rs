//! Shared sizing cases: `tests/test_portfolio_sizing.py` runs the same file.

use std::path::PathBuf;

use ohlryn_engine::quantity::QuantityRule;
use ohlryn_engine::rebalance::{headroom_quantity, size_target, Funding, Holding, TargetSlot};
use ohlryn_engine::trade::PositionSide;
use serde::Deserialize;

#[derive(Deserialize)]
struct Fixture {
    sizing: Vec<SizingCase>,
    headroom: Vec<HeadroomCase>,
}

#[derive(Deserialize, Clone, Copy)]
struct Rule {
    step: Option<f64>,
    min_quantity: Option<f64>,
    min_notional: Option<f64>,
}

impl Rule {
    fn build(self) -> QuantityRule {
        QuantityRule::new(self.step, self.min_quantity, self.min_notional).unwrap()
    }
}

#[derive(Deserialize)]
struct SizingCase {
    name: String,
    budget: f64,
    funding: Option<FundingInput>,
    slots: Vec<SlotInput>,
    holdings: Vec<HoldingInput>,
    expected: Option<Expected>,
}

#[derive(Deserialize)]
struct FundingInput {
    free: f64,
    fee_rate: f64,
    slippage_rate: f64,
}

#[derive(Deserialize)]
struct SlotInput {
    instrument: String,
    side: String,
    weight: f64,
    leverage: f64,
    sizing_price: f64,
    notional_price: f64,
    rule: Rule,
}

#[derive(Deserialize)]
struct HoldingInput {
    instrument: String,
    side: String,
    amount: f64,
    price: f64,
    multiplier: f64,
    leverage: f64,
    release: f64,
    profit: f64,
    rule: Rule,
}

#[derive(Deserialize, Debug, PartialEq)]
struct Expected {
    spendable: f64,
    amounts: Vec<(String, f64)>,
    skipped: Vec<(String, Option<String>)>,
}

#[derive(Deserialize)]
struct HeadroomCase {
    name: String,
    wanted: f64,
    headroom: f64,
    leverage: f64,
    sizing_price: f64,
    notional_price: f64,
    rule: Rule,
    expected: f64,
}

fn side(name: &str) -> PositionSide {
    match name {
        "long" => PositionSide::Long,
        "short" => PositionSide::Short,
        other => panic!("unknown side {other}"),
    }
}

fn side_name(side: PositionSide) -> String {
    match side {
        PositionSide::Long => "long".to_string(),
        PositionSide::Short => "short".to_string(),
    }
}

fn fixture() -> Fixture {
    let path = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../tests/fixtures/portfolio-sizing.json");
    serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap()
}

#[test]
fn every_sizing_case_matches_python() {
    for case in fixture().sizing {
        let slots: Vec<TargetSlot<String>> = case
            .slots
            .iter()
            .map(|s| TargetSlot {
                instrument: s.instrument.clone(),
                side: side(&s.side),
                weight: s.weight,
                leverage: s.leverage,
                sizing_price: s.sizing_price,
                notional_price: s.notional_price,
                rule: s.rule.build(),
            })
            .collect();
        let holdings: Vec<Holding<String>> = case
            .holdings
            .iter()
            .map(|h| Holding {
                instrument: h.instrument.clone(),
                side: side(&h.side),
                amount: h.amount,
                price: h.price,
                multiplier: h.multiplier,
                leverage: h.leverage,
                release: h.release,
                profit: h.profit,
                rule: h.rule.build(),
            })
            .collect();
        let funding = case.funding.as_ref().map(|f| Funding {
            free: f.free,
            fee_rate: f.fee_rate,
            slippage_rate: f.slippage_rate,
        });
        let observed = size_target(case.budget, &slots, &holdings, funding).unwrap().map(|sized| Expected {
            spendable: sized.spendable,
            amounts: sized.amounts,
            skipped: sized.skipped.into_iter().map(|(pair, held)| (pair, held.map(side_name))).collect(),
        });
        assert_eq!(observed, case.expected, "{}", case.name);
    }
}

#[test]
fn every_headroom_case_matches_python() {
    for case in fixture().headroom {
        let observed = headroom_quantity(
            case.wanted,
            case.headroom,
            case.leverage,
            case.sizing_price,
            case.notional_price,
            &case.rule.build(),
        )
        .unwrap();
        assert_eq!(observed, case.expected, "{}", case.name);
    }
}
