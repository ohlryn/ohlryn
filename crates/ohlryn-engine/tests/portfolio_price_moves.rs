//! Run the shared price-move cases through the native candle loop.

use std::collections::HashMap;

use ohlryn_engine::backtester::{BacktestConfig, Backtester, StrategyConfig};
use ohlryn_engine::data::DataFrame;
use ohlryn_engine::portfolio::{
    PortfolioContext, PortfolioData, PortfolioWeight, RebalanceSchedule, TargetDecision,
};
use ohlryn_engine::quantity::QuantityRule;
use ohlryn_engine::strategy::IStrategy;
use ohlryn_engine::trade::PositionSide;
use serde::Deserialize;

const HOUR_MS: i64 = 3_600_000;
const DECISION_HOUR: usize = 8;

#[derive(Deserialize)]
struct Fixture {
    capital: f64,
    capital_weight: f64,
    price: f64,
    quantity_step: f64,
    slots: Vec<(String, String, f64)>,
    cases: Vec<Case>,
}

#[derive(Deserialize)]
struct Case {
    name: String,
    held: f64,
    prices_after_first_fill: Vec<f64>,
    orders: Vec<(usize, f64, f64)>,
}

struct Target {
    first: Vec<PortfolioWeight>,
    last: Vec<PortfolioWeight>,
}

impl IStrategy for Target {
    fn name(&self) -> &str {
        "portfolio"
    }
    fn can_short(&self) -> bool {
        true
    }
    fn calculate_indicators(&self, _: &str, _: &mut DataFrame) {}
    fn calculate_entry_trend(&self, _: &str, _: &mut DataFrame) {}
    fn calculate_exit_trend(&self, _: &str, _: &mut DataFrame) {}
    fn portfolio_rebalance_enable(&self) -> bool {
        true
    }
    fn portfolio_schedule(&self) -> Option<RebalanceSchedule> {
        Some(RebalanceSchedule::new(2 * HOUR_MS, 6 * HOUR_MS))
    }
    fn portfolio_data(&self) -> PortfolioData {
        PortfolioData::default()
    }
    fn compute_portfolio_target(&self, ctx: &PortfolioContext<'_>) -> TargetDecision {
        let weights = if ctx.data_through == DECISION_HOUR as i64 * HOUR_MS { &self.last } else { &self.first };
        if weights.is_empty() {
            return TargetDecision::cash();
        }
        let cash_weight = 1.0 - weights.iter().map(|slot| slot.weight).sum::<f64>();
        TargetDecision::Allocate { weights: weights.clone(), cash_weight }
    }
}

fn frame(prices: &[f64], missing: Option<usize>) -> DataFrame {
    let bars: Vec<usize> = (0..prices.len()).filter(|bar| Some(*bar) != missing).collect();
    let values: Vec<f64> = bars.iter().map(|&bar| prices[bar]).collect();
    DataFrame {
        timestamps: bars.iter().map(|&bar| bar as i64 * HOUR_MS).collect(),
        open: values.clone(),
        high: values.clone(),
        low: values.clone(),
        volume: vec![1_000.0; values.len()],
        close: values,
        ..DataFrame::empty()
    }
}

#[test]
fn a_target_is_filled_across_prices_as_live_and_python_fill_it() {
    let fixture: Fixture =
        serde_json::from_str(include_str!("../../../tests/fixtures/portfolio-price-moves.json")).unwrap();
    let pairs: Vec<String> = fixture.slots.iter().map(|(pair, _, _)| pair.clone()).collect();
    for case in &fixture.cases {
        let weights = |share: Option<f64>| -> Vec<PortfolioWeight> {
            fixture
                .slots
                .iter()
                .map(|(pair, side, weight)| PortfolioWeight {
                    pair: pair.clone(),
                    side: if side == "long" { PositionSide::Long } else { PositionSide::Short },
                    weight: share.unwrap_or(*weight),
                })
                .collect()
        };
        let share = case.held * fixture.price / (fixture.capital * fixture.capital_weight);
        let first = if case.held == 0.0 { Vec::new() } else { weights(Some(share)) };
        let strategy = Target { first, last: weights(None) };
        let mut prices = vec![fixture.price; DECISION_HOUR + 1];
        prices.extend(&case.prices_after_first_fill);
        let frames: HashMap<String, DataFrame> = [
            (pairs[0].clone(), frame(&prices, None)),
            (pairs[1].clone(), frame(&prices, Some(DECISION_HOUR))),
        ]
        .into();
        let rules = pairs
            .iter()
            .map(|pair| (pair.clone(), QuantityRule::new(Some(fixture.quantity_step), None, None).unwrap()))
            .collect();
        let entry = StrategyConfig::new(
            "portfolio".into(),
            serde_json::Value::Null,
            pairs.clone(),
            fixture.capital_weight,
            "portfolio".into(),
        );
        let config = BacktestConfig::single(
            "portfolio".into(),
            serde_json::Value::Null,
            pairs.clone(),
            "1h".into(),
            0,
            (prices.len() as i64 - 1) * HOUR_MS,
            fixture.capital,
            0.0,
            0.0,
            false,
        );
        let result = Backtester::new(config)
            .with_quantity_rules(rules)
            .run_with_analyzed_data(&[(&strategy, &entry)], &[frames])
            .unwrap();
        let mut orders: Vec<_> = result
            .trades
            .iter()
            .flat_map(|trade| trade.orders.iter().map(move |order| (trade, order)))
            .filter(|(_, order)| {
                order.tag.as_deref() == Some("portfolio_rebalance")
                    && order.timestamp >= DECISION_HOUR as i64 * HOUR_MS
            })
            .map(|(trade, order)| {
                let slot = pairs.iter().position(|pair| *pair == trade.pair).unwrap();
                (order.order_id, (slot, order.amount, order.requested_price))
            })
            .collect();
        orders.sort_by_key(|(id, _)| *id);
        let orders: Vec<_> = orders.into_iter().map(|(_, order)| order).collect();
        assert_eq!(orders, case.orders, "{}", case.name);
    }
}
