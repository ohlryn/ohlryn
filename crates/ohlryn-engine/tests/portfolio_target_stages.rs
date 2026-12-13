//! Shared target step cases: `tests/test_portfolio_target_stages.py` runs the same file.

use std::collections::HashMap;

use ohlryn_engine::portfolio::TargetDecision;
use ohlryn_engine::quantity::QuantityRule;
use ohlryn_engine::rebalance::{TargetSlot, size_target};
use ohlryn_engine::target_stages::{
    equal_weights, inverse_volatility_weights, rank, staged_target, volatility_scale,
};
use ohlryn_engine::trade::PositionSide;
use serde::Deserialize;

#[derive(Deserialize)]
struct Fixture {
    rank: Vec<RankCase>,
    examples: Vec<Example>,
}

#[derive(Deserialize)]
struct RankCase {
    name: String,
    scores: Vec<(String, f64)>,
    long_count: usize,
    short_count: usize,
    expected: Option<Vec<(String, String)>>,
}

#[derive(Deserialize, Clone)]
struct Allocation {
    method: String,
    #[serde(default)]
    volatility: HashMap<String, f64>,
}

#[derive(Deserialize, Clone, Copy)]
struct Risk {
    realized: f64,
    target: f64,
}

#[derive(Deserialize, Debug, PartialEq)]
struct Expected {
    target: Vec<(String, String, f64)>,
    cash_weight: f64,
    amounts: Vec<(String, f64)>,
    #[serde(default)]
    orders: Vec<(String, String, f64)>,
}

#[derive(Deserialize)]
struct Example {
    name: String,
    scores: Vec<(String, f64)>,
    long_count: usize,
    short_count: usize,
    allocation: Allocation,
    risk: Option<Risk>,
    budget: f64,
    price: f64,
    expected: Expected,
    swaps: Vec<Swap>,
}

#[derive(Deserialize)]
struct Swap {
    stage: String,
    long_count: Option<usize>,
    allocation: Option<Allocation>,
    risk: Option<Risk>,
    expected: Expected,
}

fn side_name(side: PositionSide) -> String {
    match side {
        PositionSide::Long => "long",
        PositionSide::Short => "short",
    }
    .into()
}

fn decide(
    example: &Example,
    long_count: usize,
    allocation: &Allocation,
    risk: Option<Risk>,
) -> Expected {
    let selection = rank(&example.scores, long_count, example.short_count).unwrap();
    let weights = match allocation.method.as_str() {
        "equal" => equal_weights(&selection),
        _ => {
            inverse_volatility_weights(&selection, |pair| allocation.volatility.get(pair).copied())
                .unwrap()
        }
    };
    let scale = risk.map_or(1.0, |r| volatility_scale(r.realized, r.target).unwrap());
    let TargetDecision::Allocate {
        weights,
        cash_weight,
    } = staged_target(&selection, &weights, scale).unwrap()
    else {
        panic!("{}: not an allocation", example.name);
    };
    let rule = QuantityRule::new(Some(0.001), Some(0.001), Some(5.0)).unwrap();
    let slots: Vec<_> = weights
        .iter()
        .map(|w| TargetSlot {
            instrument: w.pair.clone(),
            side: w.side,
            weight: w.weight,
            leverage: 1.0,
            sizing_price: example.price,
            notional_price: example.price,
            rule,
        })
        .collect();
    let sized = size_target(example.budget, &slots, &[], None)
        .unwrap()
        .expect("funded");
    Expected {
        target: weights
            .iter()
            .map(|w| (w.pair.clone(), side_name(w.side), w.weight))
            .collect(),
        cash_weight,
        amounts: sized.amounts,
        orders: Vec::new(),
    }
}

fn signed(expected: &Expected) -> Vec<(String, f64)> {
    expected
        .target
        .iter()
        .zip(&expected.amounts)
        .map(|((pair, side, _), (_, amount))| {
            (pair.clone(), if side == "long" { *amount } else { -amount })
        })
        .collect()
}

fn fixture() -> Fixture {
    serde_json::from_str(include_str!(
        "../../../tests/fixtures/portfolio-target-stages.json"
    ))
    .expect("valid target stage fixture")
}

#[test]
fn rank_cases() {
    for case in fixture().rank {
        let ranked = rank(&case.scores, case.long_count, case.short_count);
        match case.expected {
            None => assert!(ranked.is_err(), "{}", case.name),
            Some(expected) => {
                let ranked: Vec<_> = ranked
                    .unwrap()
                    .into_iter()
                    .map(|(pair, side)| (pair, side_name(side)))
                    .collect();
                assert_eq!(ranked, expected, "{}", case.name);
            }
        }
    }
}

#[test]
fn one_replaced_step_gives_the_shared_result() {
    for example in fixture().examples {
        let base = decide(
            &example,
            example.long_count,
            &example.allocation,
            example.risk,
        );
        assert_eq!(base, example.expected, "{}", example.name);
        let held = signed(&base);
        for swap in &example.swaps {
            let label = format!("{} {}", example.name, swap.stage);
            let mut result = decide(
                &example,
                swap.long_count.unwrap_or(example.long_count),
                swap.allocation.as_ref().unwrap_or(&example.allocation),
                if swap.stage == "risk_scale" {
                    swap.risk
                } else {
                    example.risk
                },
            );
            let wanted = signed(&result);
            let mut pairs: Vec<&String> = wanted.iter().map(|(p, _)| p).collect();
            pairs.extend(
                held.iter()
                    .map(|(p, _)| p)
                    .filter(|p| !pairs.contains(p))
                    .collect::<Vec<_>>(),
            );
            let amount = |list: &[(String, f64)], pair: &String| {
                list.iter()
                    .find(|(p, _)| p == pair)
                    .map_or(0.0, |(_, a)| *a)
            };
            let orders: Vec<_> = pairs
                .into_iter()
                .filter_map(|pair| {
                    let delta = amount(&wanted, pair) - amount(&held, pair);
                    (delta != 0.0).then(|| {
                        (
                            pair.clone(),
                            if delta > 0.0 { "buy" } else { "sell" }.to_string(),
                            delta.abs(),
                        )
                    })
                })
                .collect();
            assert_eq!(orders.len(), swap.expected.orders.len(), "{label}");
            for (order, expected) in orders.iter().zip(&swap.expected.orders) {
                assert_eq!((&order.0, &order.1), (&expected.0, &expected.1), "{label}");
                assert!((order.2 - expected.2).abs() < 1e-9, "{label}");
            }
            result.orders = swap.expected.orders.clone();
            assert_eq!(result, swap.expected, "{label}");
        }
    }
}
