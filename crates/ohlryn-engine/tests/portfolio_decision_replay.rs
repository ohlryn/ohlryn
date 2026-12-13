//! Run the shared portfolio replay fixture through the native candle loop.

use std::collections::{BTreeMap, HashMap};
use std::sync::Mutex;
use std::sync::atomic::{AtomicI32, Ordering};

use ohlryn_engine::backtester::{BacktestConfig, Backtester, StrategyConfig};
use ohlryn_engine::data::DataFrame;
use ohlryn_engine::portfolio::{
    PortfolioContext, PortfolioData, PortfolioWeight, RebalanceSchedule, TargetDecision,
};
use ohlryn_engine::quantity::QuantityRule;
use ohlryn_engine::strategy::{IStrategy, ParamScheduleEntry, ScheduleEffect, ScheduledParam};
use ohlryn_engine::trade::{OrderEffect, PositionSide};
use serde::Deserialize;

const HOUR_MS: i64 = 3_600_000;
type OrderPlan = (String, String, f64, bool);

#[derive(Deserialize)]
struct Fixture {
    start_ms: i64,
    decision_hour: usize,
    interval_hours: usize,
    price: f64,
    quantity_step: f64,
    min_quantity: f64,
    leverage: i32,
    instruments: Vec<Instrument>,
    long_weight: f64,
    short_weight: f64,
    cash_weight: f64,
    expected_target: Vec<(String, String, f64)>,
    cases: Vec<Case>,
    rotation: Rotation,
    rule_history: RuleHistoryCase,
    held_leverage: HeldLeverageCase,
}

#[derive(Deserialize)]
struct RotationOverride {
    long_weight: f64,
    cash_weight: f64,
    target: Vec<(String, String, f64)>,
}

#[derive(Deserialize)]
struct HeldLeverageCase {
    #[serde(flatten)]
    case: Case,
    rotation_leverage: i32,
    rotation: RotationOverride,
    rotation_orders: Vec<OrderPlan>,
}

#[derive(Deserialize)]
struct RuleEntry {
    effective_hour: i64,
    quantity_step: f64,
    min_quantity: f64,
    min_notional: f64,
}

#[derive(Deserialize)]
struct RuleHistoryCase {
    #[serde(flatten)]
    case: Case,
    history: BTreeMap<String, Vec<RuleEntry>>,
    orders: Vec<OrderPlan>,
    rotation_orders: Vec<OrderPlan>,
}

#[derive(Deserialize)]
struct Instrument {
    pair: String,
    prior_close: f64,
    rotation_prior_close: f64,
    min_notional: f64,
}

#[derive(Deserialize)]
struct Rotation {
    first_short_weight: f64,
    cash_weight: f64,
    target: Vec<(String, String, f64)>,
    orders: Vec<OrderPlan>,
}

#[derive(Debug, Deserialize)]
struct Case {
    capital: f64,
    slippage: f64,
    #[serde(default)]
    rotate: bool,
    backtest: Vec<Option<f64>>,
}

struct CandlePortfolio<'a> {
    fixture: &'a Fixture,
    case: &'a Case,
    /// The rotation's weights when the case states its own.
    rotation: Option<&'a RotationOverride>,
    leverage: AtomicI32,
    decisions: Mutex<Vec<i64>>,
}

impl IStrategy for CandlePortfolio<'_> {
    fn name(&self) -> &str {
        "portfolio"
    }

    fn can_short(&self) -> bool {
        true
    }

    fn custom_leverage(&self) -> i32 {
        self.leverage.load(Ordering::SeqCst)
    }

    fn scheduled_params(&self) -> &'static [ScheduledParam] {
        const PARAMS: &[ScheduledParam] =
            &[ScheduledParam::new("custom_leverage", ScheduleEffect::RuntimeOnly)];
        PARAMS
    }

    fn apply_schedule_params(&self, params: &serde_json::Value) {
        let leverage = params["custom_leverage"].as_i64().expect("scheduled leverage");
        self.leverage.store(leverage as i32, Ordering::SeqCst);
    }

    fn restore_schedule_params(&self) {
        self.leverage.store(self.fixture.leverage, Ordering::SeqCst);
    }

    fn calculate_indicators(&self, _pair: &str, _df: &mut DataFrame) {}
    fn calculate_entry_trend(&self, _pair: &str, _df: &mut DataFrame) {}
    fn calculate_exit_trend(&self, _pair: &str, _df: &mut DataFrame) {}

    fn portfolio_rebalance_enable(&self) -> bool {
        true
    }

    fn portfolio_schedule(&self) -> Option<RebalanceSchedule> {
        Some(RebalanceSchedule::new(
            self.fixture.start_ms + self.fixture.decision_hour as i64 * HOUR_MS,
            self.fixture.interval_hours as i64 * HOUR_MS,
        ))
    }

    fn portfolio_data(&self) -> PortfolioData {
        PortfolioData {
            history_bars: 2,
            min_history_bars: 2,
            include_holdings: true,
            ..PortfolioData::default()
        }
    }

    fn compute_portfolio_target(&self, ctx: &PortfolioContext<'_>) -> TargetDecision {
        self.decisions.lock().unwrap().push(ctx.data_through);
        assert_eq!(ctx.as_of, ctx.data_through - HOUR_MS);
        let fixture = self.fixture;
        let rotated = ctx.data_through
            == fixture.start_ms + (fixture.decision_hour + fixture.interval_hours) as i64 * HOUR_MS;
        if rotated {
            let held: BTreeMap<_, _> = ctx
                .holdings
                .iter()
                .map(|holding| {
                    (
                        holding.pair.as_str(),
                        (entry_side(holding.side), holding.amount),
                    )
                })
                .collect();
            let expected: BTreeMap<_, _> = fixture
                .expected_target
                .iter()
                .zip(&self.case.backtest)
                .map(|((pair, side, _), amount)| (pair.as_str(), (side.as_str(), amount.unwrap())))
                .collect();
            assert_eq!(held, expected);
        } else {
            assert!(ctx.holdings.is_empty());
        }
        let prices: Vec<_> = ctx
            .price_data
            .iter()
            .map(|window| (window.pair, &window.frame.close[window.rows()]))
            .collect();
        let expected: Vec<_> = self
            .fixture
            .instruments
            .iter()
            .map(|inst| {
                let prior = if rotated {
                    inst.rotation_prior_close
                } else {
                    inst.prior_close
                };
                (inst.pair.as_str(), [prior, fixture.price])
            })
            .collect();
        assert_eq!(
            prices,
            expected
                .iter()
                .map(|(p, c)| (*p, c.as_slice()))
                .collect::<Vec<_>>()
        );

        let mut ranked: Vec<_> = prices
            .iter()
            .map(|(pair, values)| (*pair, values[1] / values[0]))
            .collect();
        ranked.sort_by(|(a, x), (b, y)| x.total_cmp(y).then_with(|| a.cmp(b)));
        let mut weights = vec![PortfolioWeight {
            pair: ranked.last().unwrap().0.into(),
            side: PositionSide::Long,
            weight: match self.rotation {
                Some(rotation) if rotated => rotation.long_weight,
                _ => fixture.long_weight,
            },
        }];
        let first_short = if rotated {
            fixture.rotation.first_short_weight
        } else {
            fixture.short_weight
        };
        weights.extend(
            ranked[..2]
                .iter()
                .zip([first_short, fixture.short_weight])
                .map(|((pair, _), weight)| PortfolioWeight {
                    pair: (*pair).into(),
                    side: PositionSide::Short,
                    weight,
                }),
        );
        let actual: Vec<_> = weights
            .iter()
            .map(|w| (w.pair.clone(), entry_side(w.side).to_owned(), w.weight))
            .collect();
        let (expected, cash_weight) = if rotated {
            match self.rotation {
                Some(rotation) => (&rotation.target, rotation.cash_weight),
                None => (&fixture.rotation.target, fixture.rotation.cash_weight),
            }
        } else {
            (&fixture.expected_target, fixture.cash_weight)
        };
        assert_eq!(&actual, expected);
        TargetDecision::Allocate {
            weights,
            cash_weight,
        }
    }
}

fn entry_side(side: PositionSide) -> &'static str {
    match side {
        PositionSide::Long => "buy",
        PositionSide::Short => "sell",
    }
}

fn replay(
    fixture: &Fixture,
    case: &Case,
    history: &BTreeMap<String, Vec<RuleEntry>>,
) -> BTreeMap<i64, Vec<OrderPlan>> {
    replay_with(fixture, case, history, None, None)
}

/// `rotation_leverage` moves the strategy's leverage from just after the
/// first decision through the rotation, as the Python replay's schedule does.
fn replay_with(
    fixture: &Fixture,
    case: &Case,
    history: &BTreeMap<String, Vec<RuleEntry>>,
    rotation: Option<&RotationOverride>,
    rotation_leverage: Option<i32>,
) -> BTreeMap<i64, Vec<OrderPlan>> {
    let strategy = CandlePortfolio {
        fixture,
        case,
        rotation,
        leverage: AtomicI32::new(fixture.leverage),
        decisions: Mutex::new(Vec::new()),
    };
    let decision_hours = if case.rotate {
        vec![
            fixture.decision_hour,
            fixture.decision_hour + fixture.interval_hours,
        ]
    } else {
        vec![fixture.decision_hour]
    };
    let decision_times: Vec<_> = decision_hours
        .iter()
        .map(|hour| fixture.start_ms + *hour as i64 * HOUR_MS)
        .collect();
    let last_decision = *decision_times.last().unwrap();
    let mut frames = HashMap::new();
    let mut rules = HashMap::new();
    let mut pairs = Vec::new();
    for instrument in &fixture.instruments {
        let pair = &instrument.pair;
        let count = decision_hours.last().unwrap() + 2;
        let mut prices = vec![fixture.price; count];
        prices[fixture.decision_hour - 2] = instrument.prior_close;
        if case.rotate {
            prices[decision_hours[1] - 2] = instrument.rotation_prior_close;
        }
        frames.insert(
            pair.clone(),
            DataFrame {
                timestamps: (0..count)
                    .map(|i| fixture.start_ms + i as i64 * HOUR_MS)
                    .collect(),
                open: prices.clone(),
                high: prices.clone(),
                low: prices.clone(),
                close: prices,
                volume: vec![1000.0; count],
                ..DataFrame::empty()
            },
        );
        rules.insert(
            pair.clone(),
            QuantityRule::new(
                Some(fixture.quantity_step),
                Some(fixture.min_quantity),
                Some(instrument.min_notional),
            )
            .unwrap(),
        );
        pairs.push(pair.clone());
    }
    let entry = StrategyConfig::new(
        strategy.name().into(),
        serde_json::Value::Null,
        pairs.clone(),
        1.0,
        strategy.name().into(),
    )
    .with_param_schedule(
        rotation_leverage
            .map(|leverage| ParamScheduleEntry {
                start_ms: decision_times[0] + HOUR_MS,
                end_ms: last_decision + HOUR_MS,
                params: serde_json::json!({ "custom_leverage": leverage }),
            })
            .into_iter()
            .collect(),
    );
    let config = BacktestConfig::single(
        strategy.name().into(),
        serde_json::Value::Null,
        pairs,
        "1h".into(),
        fixture.start_ms,
        last_decision + HOUR_MS,
        case.capital,
        0.0,
        case.slippage,
        false,
    );
    let result = Backtester::new(config)
        .with_quantity_rules(rules)
        .with_quantity_rule_history(
            history
                .iter()
                .map(|(pair, entries)| {
                    let entries = entries
                        .iter()
                        .map(|entry| {
                            let rule = QuantityRule::new(
                                Some(entry.quantity_step),
                                Some(entry.min_quantity),
                                Some(entry.min_notional),
                            );
                            (fixture.start_ms + entry.effective_hour * HOUR_MS, rule.unwrap())
                        })
                        .collect();
                    (pair.clone(), entries)
                })
                .collect(),
        )
        .run_with_analyzed_data(&[(&strategy, &entry)], &[frames])
        .expect("replay the portfolio");
    assert_eq!(*strategy.decisions.lock().unwrap(), decision_times);
    // The realized cash is observable. The portfolio budget and rejected plans
    // are private to the native loop, so assert the accepted quantities on fills.
    assert_eq!(result.equity_curve[0].capital, case.capital);
    let mut orders: Vec<_> = result
        .trades
        .iter()
        .flat_map(|trade| {
            trade
                .orders
                .iter()
                .filter(|order| order.tag.as_deref() == Some("portfolio_rebalance"))
                .map(move |order| (trade, order))
        })
        .collect();
    orders.sort_by_key(|(_, order)| order.order_id);
    let mut plans: BTreeMap<_, Vec<OrderPlan>> = decision_times
        .into_iter()
        .map(|time| (time, Vec::new()))
        .collect();
    for (trade, order) in orders {
        let reducing = matches!(order.effect, OrderEffect::Close | OrderEffect::Reduce);
        // Native order.side labels position increases "buy" and decreases "sell".
        // Derive the actual transaction direction from the position and effect.
        let side = if reducing {
            match trade.side {
                PositionSide::Long => "sell",
                PositionSide::Short => "buy",
            }
        } else {
            entry_side(trade.side)
        };
        assert_eq!(order.fees, 0.0);
        assert_eq!(order.requested_price, fixture.price);
        let sign = if side == "buy" { 1.0 } else { -1.0 };
        assert!((order.price - fixture.price * (1.0 + sign * case.slippage)).abs() < 1e-10);
        plans
            .get_mut(&order.timestamp)
            .expect("order at decision time")
            .push((trade.pair.clone(), side.into(), order.amount, reducing));
    }
    plans
}

#[test]
fn portfolio_decision_replay() {
    let fixture: Fixture = serde_json::from_str(include_str!(
        "../../../tests/fixtures/portfolio-decision-replay.json"
    ))
    .expect("valid portfolio replay fixture");
    let decision = fixture.start_ms + fixture.decision_hour as i64 * HOUR_MS;
    let mut policies = ["before", "after"].to_vec();
    for case in &fixture.cases {
        let label = format!("{case:?}");
        let mut plans = replay(&fixture, case, &BTreeMap::new());
        let initial = plans.remove(&decision).unwrap();
        let expected: Vec<_> = fixture
            .expected_target
            .iter()
            .zip(&case.backtest)
            .filter_map(|((pair, side, _), amount)| {
                Some((pair.clone(), side.clone(), (*amount)?, false))
            })
            .collect();
        if case.backtest.contains(&None) && initial.is_empty() {
            policies.retain(|&policy| policy == "before");
        } else {
            assert_eq!(initial, expected, "{label}");
            if case.backtest.contains(&None) {
                policies.retain(|&policy| policy == "after");
            }
        }
        if case.rotate {
            let rotation = decision + fixture.interval_hours as i64 * HOUR_MS;
            assert_eq!(
                plans.remove(&rotation).unwrap(),
                fixture.rotation.orders,
                "{label}"
            );
        }
        assert!(plans.is_empty(), "{label}");
    }
    assert!(
        !policies.is_empty(),
        "inconsistent minimum policy across cost cases"
    );
    if let Ok(profile) = std::env::var("OHLRYN_REPLAY_MINIMUM_POLICY") {
        assert_eq!(policies, [profile]);
    }
}

/// The Python twin is `test_rule_history_applies_the_rule_in_force_at_each_order`.
#[test]
fn rule_history_applies_the_rule_in_force_at_each_order() {
    let fixture: Fixture = serde_json::from_str(include_str!(
        "../../../tests/fixtures/portfolio-decision-replay.json"
    ))
    .expect("valid portfolio replay fixture");
    let case = &fixture.rule_history;
    let decision = fixture.start_ms + fixture.decision_hour as i64 * HOUR_MS;
    let rotation = decision + fixture.interval_hours as i64 * HOUR_MS;
    let plans = replay(&fixture, &case.case, &case.history);
    assert_eq!(
        plans,
        BTreeMap::from([(decision, case.orders.clone()), (rotation, case.rotation_orders.clone())])
    );
}

/// The Python twin is `test_held_position_keeps_the_leverage_it_was_opened_at`:
/// BBB's short, opened at 1x, is increased at 1x after the leverage moves to 2x.
#[test]
fn held_position_keeps_the_leverage_it_was_opened_at() {
    let fixture: Fixture = serde_json::from_str(include_str!(
        "../../../tests/fixtures/portfolio-decision-replay.json"
    ))
    .expect("valid portfolio replay fixture");
    let case = &fixture.held_leverage;
    let decision = fixture.start_ms + fixture.decision_hour as i64 * HOUR_MS;
    let rotation = decision + fixture.interval_hours as i64 * HOUR_MS;
    let opened: Vec<_> = fixture
        .expected_target
        .iter()
        .zip(&case.case.backtest)
        .map(|((pair, side, _), amount)| (pair.clone(), side.clone(), amount.unwrap(), false))
        .collect();
    let plans = replay_with(
        &fixture,
        &case.case,
        &BTreeMap::new(),
        Some(&case.rotation),
        Some(case.rotation_leverage),
    );
    assert_eq!(
        plans,
        BTreeMap::from([(decision, opened), (rotation, case.rotation_orders.clone())])
    );
}
