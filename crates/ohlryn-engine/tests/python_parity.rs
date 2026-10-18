//! Replays the Python engine's parity scenarios through the Rust candle loop.
//!
//! `tests/fixtures/python_parity.json` is written by `tests/_rust_engine_parity.py`
//! in the repository root: each scenario carries its candles, funding series, the
//! strategy rules and the trades, fills, funding settlements and equity bars the
//! Python engine produced. The
//! strategy below applies the same rules, so any difference is the loop's. A run
//! holding a portfolio target gets the portfolio strategy below instead, deciding
//! each cycle by the same rule as its Python half.
//!
//! The Python suite reruns the same scenarios against the file, so the file cannot
//! go stale without one side failing.

use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::Mutex;

use ohlryn_engine::backtester::{
    resolve_warmup_budget, schedule_variant_params, BacktestConfig, BacktestResult, Backtester, MarginMode,
    RequiredHistoryBars, StrategyConfig,
};
use ohlryn_engine::data::{merge_informative_pair, DataFrame, FundingRateData};
use ohlryn_engine::portfolio::{PortfolioContext, PortfolioData, PortfolioWeight, RebalanceSchedule, TargetDecision};
use ohlryn_engine::quantity::QuantityRule;
use ohlryn_engine::strategy::{
    AdjustPositionContext, AdjustPositionResult, EntryCandidate, ExitContext, ExitResult, IStrategy, ParamScheduleEntry, ScheduleEffect,
    ScheduledParam, StopLossContext, StopLossResult, TakeProfitContext, TradeContext,
};
use ohlryn_engine::trade::{
    FundingEvent, GridEntry, Order, PositionSide, StopLossTakeProfitContext, TakeProfitResult, Trade,
};
use serde_json::Value;

const SIGNALS: [&str; 4] = ["enter_long", "enter_short", "exit_long", "exit_short"];
const REL_TOLERANCE: f64 = 1e-9;
const ABS_TOLERANCE: f64 = 1e-9;

fn fixture() -> Value {
    let path = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/python_parity.json");
    let text = std::fs::read_to_string(&path)
        .unwrap_or_else(|error| panic!("cannot read {}: {error}", path.display()));
    serde_json::from_str(&text).expect("the parity fixture is JSON")
}

struct Rules {
    leverage: i32,
    stake_fraction: f64,
    stop_fraction: f64,
    trailing_fraction: Option<f64>,
    take_profit_fraction: Option<f64>,
    add_below_profit: Option<f64>,
    add_stake: f64,
    add_capital_fraction: Option<f64>,
    add_capital_unrealized: bool,
    max_additions: Option<i32>,
    max_open_trades: Option<usize>,
    take_profit_percent: Option<f64>,
    partial_stop_fraction: Option<f64>,
    signal_lag: usize,
    grid_fractions: Vec<f64>,
    grid_stake: f64,
    informative: Option<String>,
    stake_by_bar: bool,
    exit_above_profit: Option<f64>,
    moving_take_profit_fraction: Option<f64>,
}

impl Rules {
    fn from_fixture(rules: &Value) -> Self {
        Self {
            leverage: rules["leverage"].as_i64().unwrap() as i32,
            stake_fraction: rules["stake_fraction"].as_f64().unwrap(),
            stop_fraction: rules["stop_fraction"].as_f64().unwrap(),
            trailing_fraction: rules["trailing_fraction"].as_f64(),
            take_profit_fraction: rules["take_profit_fraction"].as_f64(),
            add_below_profit: rules["add_below_profit"].as_f64(),
            add_stake: rules["add_stake"].as_f64().unwrap(),
            add_capital_fraction: rules["add_capital_fraction"].as_f64(),
            add_capital_unrealized: rules["add_capital_unrealized"].as_bool().unwrap_or(false),
            max_additions: rules["max_additions"].as_i64().map(|value| value as i32),
            max_open_trades: rules["max_open_trades"].as_u64().map(|value| value as usize),
            take_profit_percent: rules["take_profit_percent"].as_f64(),
            partial_stop_fraction: rules["partial_stop_fraction"].as_f64(),
            signal_lag: rules["signal_lag"].as_u64().unwrap() as usize,
            grid_fractions: floats(&rules["grid_fractions"]),
            grid_stake: rules["grid_stake"].as_f64().unwrap(),
            informative: rules["informative"].as_str().map(str::to_string),
            stake_by_bar: rules["stake_by_bar"].as_bool().unwrap_or(false),
            exit_above_profit: rules["exit_above_profit"].as_f64(),
            moving_take_profit_fraction: rules["moving_take_profit_fraction"].as_f64(),
        }
    }
}

/// What a parameter schedule moves: a runtime-only stake and an indicator lag.
#[derive(Clone, Copy)]
struct Scheduled {
    stake_fraction: f64,
    signal_lag: usize,
}

impl Scheduled {
    fn update(&mut self, params: &Value) {
        if let Some(value) = params.get("stake_fraction").and_then(Value::as_f64) {
            self.stake_fraction = value;
        }
        if let Some(value) = params.get("signal_lag").and_then(Value::as_u64) {
            self.signal_lag = value as usize;
        }
    }
}

/// The Rust half of the Python `ParityStrategy`: signals come with the candles,
/// every other decision is one of the fixed rules.
struct ParityStrategy {
    rules: Rules,
    original: Scheduled,
    /// The values in force; a parameter schedule moves them.
    runtime: Mutex<Scheduled>,
}

impl ParityStrategy {
    fn new(rules: Rules) -> Self {
        let original = Scheduled { stake_fraction: rules.stake_fraction, signal_lag: rules.signal_lag };
        Self { rules, original, runtime: Mutex::new(original) }
    }

    fn scheduled(&self) -> Scheduled {
        *self.runtime.lock().unwrap()
    }
}

/// `pd.Series.shift(lag, fill_value=0)` of a drawn signal column.
fn lagged(values: &[f64], lag: usize) -> Vec<f64> {
    (0..values.len()).map(|i| if i >= lag { values[i - lag] } else { 0.0 }).collect()
}

fn side_sign(side: PositionSide) -> f64 {
    match side {
        PositionSide::Long => 1.0,
        PositionSide::Short => -1.0,
    }
}

impl IStrategy for ParityStrategy {
    fn name(&self) -> &str {
        "parity"
    }
    fn custom_leverage(&self) -> i32 {
        self.rules.leverage
    }
    fn position_adjustment_enable(&self) -> bool {
        self.rules.add_below_profit.is_some()
    }
    fn max_position_adjustments(&self) -> Option<i32> {
        self.rules.max_additions
    }
    fn max_open_trades(&self) -> Option<usize> {
        self.rules.max_open_trades
    }
    fn informative_timeframes(&self) -> Vec<&str> {
        self.rules.informative.iter().map(String::as_str).collect()
    }
    fn calculate_indicators(&self, _pair: &str, _df: &mut DataFrame) {}

    fn calculate_entry_trend(&self, _pair: &str, df: &mut DataFrame) {
        let lag = self.scheduled().signal_lag;
        let mut long = lagged(df.col("raw_enter_long"), lag);
        let mut short = lagged(df.col("raw_enter_short"), lag);
        if let Some(informative) = &self.rules.informative {
            // A NaN close or open compares false: no entry before the first join.
            let close = df.col(&format!("close_{informative}"));
            let open = df.col(&format!("open_{informative}"));
            for i in 0..long.len() {
                if !(close[i] > open[i]) {
                    long[i] = 0.0;
                }
                if !(close[i] < open[i]) {
                    short[i] = 0.0;
                }
            }
        }
        df.add_column("enter_long", long);
        df.add_column("enter_short", short);
    }

    fn calculate_exit_trend(&self, _pair: &str, df: &mut DataFrame) {
        let long = df.col("raw_exit_long").to_vec();
        let short = df.col("raw_exit_short").to_vec();
        df.add_column("exit_long", long);
        df.add_column("exit_short", short);
    }

    fn custom_stake_amount(&self, ctx: &TradeContext, _side: PositionSide) -> Option<f64> {
        let mut stake = self.get_capital(ctx, false) * self.scheduled().stake_fraction;
        if self.rules.stake_by_bar {
            // The last candle closed when it enters, as the Python data view shows it.
            stake *= ctx.dataframe.close[ctx.candle_index] / ctx.dataframe.open[ctx.candle_index];
        }
        Some(stake)
    }

    fn scheduled_params(&self) -> &'static [ScheduledParam] {
        const PARAMS: &[ScheduledParam] = &[
            ScheduledParam::new("stake_fraction", ScheduleEffect::RuntimeOnly),
            ScheduledParam::new("signal_lag", ScheduleEffect::RecomputeIndicators),
        ];
        PARAMS
    }

    fn apply_schedule_params(&self, params: &Value) {
        self.runtime.lock().unwrap().update(params);
    }

    fn restore_schedule_params(&self) {
        *self.runtime.lock().unwrap() = self.original;
    }

    fn has_grid_entries(&self) -> bool {
        !self.rules.grid_fractions.is_empty()
    }

    fn grid_entries(
        &self,
        _current_time: i64,
        _pair: &str,
        _has_position: bool,
        df: &DataFrame,
        candle_index: usize,
        _current_capital: f64,
    ) -> Vec<GridEntry> {
        let close = df.close[candle_index];
        self.rules
            .grid_fractions
            .iter()
            .enumerate()
            .map(|(index, fraction)| GridEntry {
                level: index as i32 + 1,
                price: close * (1.0 - fraction),
                position_side: PositionSide::Long,
                stake_amount: self.rules.grid_stake,
                filled: false,
            })
            .collect()
    }

    fn custom_stop_loss(&self, ctx: &StopLossContext) -> Option<StopLossResult> {
        let sign = side_sign(ctx.side);
        match ctx.context {
            StopLossTakeProfitContext::InitialEntry => Some(StopLossResult::price_only(
                ctx.trade.entry_price * (1.0 - sign * self.rules.stop_fraction),
            )),
            StopLossTakeProfitContext::Update => {
                let fraction = self.rules.trailing_fraction?;
                let trail = ctx.current_rate * (1.0 - sign * fraction);
                let stop = match ctx.trade.stop_loss {
                    None => trail,
                    Some(stop) if sign > 0.0 => stop.max(trail),
                    Some(stop) => stop.min(trail),
                };
                Some(StopLossResult::price_only(stop))
            }
            StopLossTakeProfitContext::PositionAdjustment => Some(StopLossResult::price_only(
                ctx.trade.entry_price * (1.0 + sign * self.rules.partial_stop_fraction?),
            )),
        }
    }

    fn custom_take_profit(&self, ctx: &TakeProfitContext) -> Option<TakeProfitResult> {
        let sign = side_sign(ctx.side);
        if ctx.context == StopLossTakeProfitContext::Update {
            let fraction = self.rules.moving_take_profit_fraction?;
            return Some(TakeProfitResult::FullExit(ctx.current_rate * (1.0 + sign * fraction)));
        }
        if ctx.context != StopLossTakeProfitContext::InitialEntry {
            return None;
        }
        let fraction = self.rules.take_profit_fraction?;
        let price = ctx.trade.entry_price * (1.0 + sign * fraction);
        Some(match self.rules.take_profit_percent {
            None => TakeProfitResult::FullExit(price),
            Some(percent) => TakeProfitResult::Partial { price, percent, tag: None },
        })
    }

    fn custom_exit(&self, ctx: &ExitContext) -> Option<ExitResult> {
        let threshold = self.rules.exit_above_profit?;
        Some(ExitResult {
            should_exit: ctx.trade.calculate_unrealized_pnl_pct(ctx.current_rate) > threshold,
            tag: None,
        })
    }

    fn adjust_trade_position(&self, ctx: &AdjustPositionContext) -> AdjustPositionResult {
        match self.rules.add_below_profit {
            Some(threshold) if ctx.current_profit < threshold => AdjustPositionResult::Adjust {
                stake_amount: match self.rules.add_capital_fraction {
                    Some(fraction) => self.get_capital(ctx, self.rules.add_capital_unrealized) * fraction,
                    None => self.rules.add_stake,
                },
                tag: None,
                custom_data: Vec::new(),
            },
            _ => AdjustPositionResult::None,
        }
    }

    fn rank_candidates(
        &self,
        _current_time: i64,
        mut candidates: Vec<EntryCandidate>,
        _pair_data: &HashMap<String, (&DataFrame, usize)>,
    ) -> Vec<EntryCandidate> {
        // Python's `sorted(..., reverse=True)` is stable, and so is this.
        candidates.sort_by(|left, right| right.pair.cmp(&left.pair));
        candidates
    }
}

/// The Rust half of the Python `PortfolioRules`.
struct PortfolioRules {
    leverage: i32,
    interval_ms: i64,
    anchor_ms: i64,
    history_bars: usize,
    min_history_bars: usize,
    long_count: usize,
    short_count: usize,
    cash_weight: f64,
    stop_fraction: Option<f64>,
    unavailable_cycles: Vec<i64>,
    keep_cycles: Vec<i64>,
    cash_cycles: Vec<i64>,
    declare_slots: bool,
}

const HOUR_MS: i64 = 3_600_000;

impl PortfolioRules {
    fn from_fixture(rules: &Value, epoch_ms: i64) -> Self {
        let count = |key: &str| rules[key].as_u64().unwrap() as usize;
        Self {
            leverage: rules["leverage"].as_i64().unwrap() as i32,
            interval_ms: rules["interval_hours"].as_i64().unwrap() * HOUR_MS,
            anchor_ms: epoch_ms + rules["anchor_hours"].as_i64().unwrap() * HOUR_MS,
            history_bars: count("history_bars"),
            min_history_bars: count("min_history_bars"),
            long_count: count("long_count"),
            short_count: count("short_count"),
            cash_weight: rules["cash_weight"].as_f64().unwrap(),
            stop_fraction: rules["stop_fraction"].as_f64(),
            unavailable_cycles: integers(&rules["unavailable_cycles"]),
            keep_cycles: integers(&rules["keep_cycles"]),
            cash_cycles: integers(&rules["cash_cycles"]),
            declare_slots: rules["declare_slots"].as_bool().unwrap(),
        }
    }
}

/// The Rust half of the Python `PortfolioParityStrategy`: each cycle ranks the
/// pairs by the move across the closes it is shown.
struct PortfolioParityStrategy {
    rules: PortfolioRules,
}

impl IStrategy for PortfolioParityStrategy {
    fn name(&self) -> &str {
        "portfolio-parity"
    }
    fn custom_leverage(&self) -> i32 {
        self.rules.leverage
    }
    fn calculate_indicators(&self, _pair: &str, _df: &mut DataFrame) {}
    fn calculate_entry_trend(&self, _pair: &str, _df: &mut DataFrame) {}
    fn calculate_exit_trend(&self, _pair: &str, _df: &mut DataFrame) {}

    fn portfolio_rebalance_enable(&self) -> bool {
        true
    }
    fn portfolio_schedule(&self) -> Option<RebalanceSchedule> {
        Some(RebalanceSchedule::new(self.rules.anchor_ms, self.rules.interval_ms))
    }
    fn portfolio_data(&self) -> PortfolioData {
        PortfolioData {
            history_bars: self.rules.history_bars,
            min_history_bars: self.rules.min_history_bars,
            long_count: self.rules.declare_slots.then_some(self.rules.long_count),
            short_count: self.rules.declare_slots.then_some(self.rules.short_count),
            ..PortfolioData::default()
        }
    }

    fn compute_portfolio_target(&self, ctx: &PortfolioContext) -> TargetDecision {
        let rules = &self.rules;
        let cycle = (ctx.data_through - rules.anchor_ms).div_euclid(rules.interval_ms);
        if rules.unavailable_cycles.contains(&cycle) {
            return TargetDecision::Unavailable("scripted".to_string());
        }
        if rules.keep_cycles.contains(&cycle) {
            return TargetDecision::Keep;
        }
        if rules.cash_cycles.contains(&cycle) {
            return TargetDecision::cash();
        }
        let mut moves: Vec<(&str, f64)> = ctx
            .price_data
            .iter()
            .filter(|window| window.len() >= 2)
            .map(|window| {
                let closes = &window.frame.close;
                (window.pair, closes[window.stop - 1] / closes[window.start] - 1.0)
            })
            .collect();
        if moves.len() < rules.long_count + rules.short_count {
            return TargetDecision::Unavailable("too few pairs".to_string());
        }
        moves.sort_by(|left, right| (-left.1).partial_cmp(&-right.1).unwrap().then_with(|| left.0.cmp(right.0)));
        let chosen: Vec<(&str, f64, PositionSide)> = moves
            .iter()
            .take(rules.long_count)
            .map(|&(pair, change)| (pair, change, PositionSide::Long))
            .chain(moves.iter().rev().take(rules.short_count).map(|&(pair, change)| (pair, change, PositionSide::Short)))
            .collect();
        let raws: Vec<f64> = chosen.iter().map(|(_, change, _)| 1.0 + 10.0 * change.abs()).collect();
        let total = raws.iter().fold(0.0, |sum, raw| sum + raw);
        TargetDecision::Allocate {
            weights: chosen
                .iter()
                .zip(&raws)
                .map(|(&(pair, _, side), raw)| PortfolioWeight {
                    pair: pair.to_string(),
                    side,
                    weight: (1.0 - rules.cash_weight) * raw / total,
                })
                .collect(),
            cash_weight: rules.cash_weight,
        }
    }

    fn custom_stop_loss(&self, ctx: &StopLossContext) -> Option<StopLossResult> {
        let fraction = self.rules.stop_fraction?;
        if ctx.context != StopLossTakeProfitContext::InitialEntry {
            return None;
        }
        Some(StopLossResult::price_only(ctx.trade.entry_price * (1.0 - side_sign(ctx.side) * fraction)))
    }
}

fn floats(value: &Value) -> Vec<f64> {
    value.as_array().unwrap().iter().map(|item| item.as_f64().unwrap()).collect()
}

fn integers(value: &Value) -> Vec<i64> {
    value.as_array().unwrap().iter().map(|item| item.as_i64().unwrap()).collect()
}

fn candles(columns: &Value) -> DataFrame {
    let mut frame = DataFrame::empty();
    frame.timestamps = integers(&columns["date"]);
    frame.open = floats(&columns["open"]);
    frame.high = floats(&columns["high"]);
    frame.low = floats(&columns["low"]);
    frame.close = floats(&columns["close"]);
    frame.volume = floats(&columns["volume"]);
    frame
}

/// A pair's candles with the drawn signals as `raw_*` columns; a portfolio
/// strategy, which reads no signals, gets them as the loop's own columns.
fn dataframe(columns: &Value, signals: &Value, raw: bool) -> DataFrame {
    let mut frame = candles(columns);
    for signal in SIGNALS {
        let name = if raw { format!("raw_{signal}") } else { signal.to_string() };
        frame.add_column(&name, floats(&signals[signal]));
    }
    frame
}

fn run(scenario: &Value, with_sessions: bool) -> BacktestResult {
    let config = &scenario["config"];
    let margin_mode = match config["margin_mode"].as_str().unwrap() {
        "cash" => MarginMode::Cash,
        "cross" => MarginMode::Cross,
        "isolated" => MarginMode::Isolated,
        other => panic!("unknown margin mode {other}"),
    };
    let backtest_config = BacktestConfig {
        strategies: Vec::new(),
        timeframe: config["timeframe"].as_str().unwrap().to_string(),
        start_date: config["start_ms"].as_i64().unwrap(),
        end_date: config["end_ms"].as_i64().unwrap(),
        initial_capital: config["initial_capital"].as_f64().unwrap(),
        commission_rate: config["commission_rate"].as_f64().unwrap(),
        slippage_rate: config["slippage_rate"].as_f64().unwrap(),
        apply_funding_fee: config["apply_funding_fee"].as_bool().unwrap(),
        margin_mode,
        maintenance_margin_rate: config["maintenance_margin_rate"].as_f64().unwrap(),
    };
    let funding: HashMap<String, FundingRateData> = scenario["funding"]
        .as_object()
        .unwrap()
        .iter()
        .map(|(pair, series)| {
            (
                pair.clone(),
                FundingRateData {
                    timestamps: integers(&series["date"]),
                    rates: floats(&series["funding_rate"]),
                },
            )
        })
        .collect();
    // One strategy per run, each on its own timeframe's candles with its own
    // signals, in the order the Python engine was given them.
    let runs = config["strategies"].as_array().unwrap();
    let epoch_ms = config["start_ms"].as_i64().unwrap();
    let mut entries = Vec::new();
    let mut strategies: Vec<Box<dyn IStrategy>> = Vec::new();
    let mut frames = Vec::new();
    // A pair's candles where a strategy's calendar keeps fewer of them.
    let mut market_frames: HashMap<(String, String), DataFrame> = HashMap::new();
    for run in runs {
        let strategy_id = run["strategy_id"].as_str().unwrap().to_string();
        let timeframe = run["timeframe"].as_str().unwrap().to_string();
        let pairs = strings(&run["pairs"]);
        let signal_rules = run["portfolio"].is_null();
        let informative = run["rules"]["informative"].as_str();
        frames.push(
            pairs
                .iter()
                .map(|pair| {
                    let columns = &scenario["candles"][timeframe.as_str()][pair.as_str()];
                    let signals = &scenario["signals"][strategy_id.as_str()][pair.as_str()];
                    let mut frame = dataframe(columns, signals, signal_rules);
                    if let Some(informative) = informative {
                        // The join a provider makes before analysis; Python's strategy
                        // makes it in `calculate_indicators` with the same helper.
                        let rows = candles(&scenario["candles"][informative][pair.as_str()]);
                        merge_informative_pair(&mut frame, &rows, &timeframe, informative);
                    }
                    // The candles the strategy's calendar keeps, and the market's
                    // beside them, as a provider sends them.
                    if let Some(runs) = run["session_bars"].get(pair.as_str()) {
                        let runs: Vec<[i64; 2]> = serde_json::from_value(runs.clone()).unwrap();
                        frame = frame.within(&runs);
                        market_frames.insert((pair.clone(), timeframe.clone()), candles(columns));
                    }
                    // Session candles are priced on the finer candles they were built from.
                    if let Some(source) = run["session_bars_from"].as_str() {
                        let rows = candles(&scenario["candles"][source][pair.as_str()]);
                        market_frames.insert((pair.clone(), source.to_string()), rows);
                    }
                    (pair.clone(), frame)
                })
                .collect::<HashMap<String, DataFrame>>(),
        );
        let schedule: Vec<ParamScheduleEntry> = run["schedule"]
            .as_array()
            .unwrap()
            .iter()
            .map(|window| ParamScheduleEntry {
                start_ms: window["start_ms"].as_i64().unwrap(),
                end_ms: window["end_ms"].as_i64().unwrap(),
                params: window["params"].clone(),
            })
            .collect();
        let mut entry = StrategyConfig::new(
            "parity".to_string(),
            serde_json::json!({}),
            pairs,
            run["capital_weight"].as_f64().unwrap(),
            strategy_id,
        )
        .with_timeframe(timeframe)
        .with_param_schedule(schedule);
        if let Some(fills) = run.get("after_close_fills") {
            let source = run["session_bars_from"].as_str().map(str::to_string);
            entry = entry.with_session_fills(source, serde_json::from_value(fills.clone()).unwrap());
        }
        if let Some(calendar) = run["calendar"].as_str() {
            entry = entry.with_calendar(
                calendar.to_string(),
                run["watched_stop"].as_bool().unwrap(),
                run["watched_target"].as_bool().unwrap(),
            );
        }
        entry.portfolio_execution = ohlryn_engine::portfolio::PortfolioExecution {
            include_unrealized: run["portfolio"]["capital_basis"].as_str() != Some("realized"),
            limit_ceiling_bps: run["portfolio"]["limit_ceiling_bps"].as_f64(),
        };
        let costs = &run["costs"];
        if !costs.is_null() {
            entry = entry.with_costs(
                costs["commission_rate"].as_f64().unwrap(),
                costs["slippage_rate"].as_f64().unwrap(),
                costs["apply_funding_fee"].as_bool().unwrap(),
            );
        }
        entries.push(entry);
        strategies.push(match &run["portfolio"] {
            Value::Null => Box::new(ParityStrategy::new(Rules::from_fixture(&run["rules"]))),
            rules => Box::new(PortfolioParityStrategy { rules: PortfolioRules::from_fixture(rules, epoch_ms) }),
        });
    }
    let pairing: Vec<(&dyn IStrategy, &StrategyConfig)> = strategies
        .iter()
        .zip(&entries)
        .map(|(strategy, entry)| (strategy.as_ref(), entry))
        .collect();
    let quantity_rules: HashMap<String, QuantityRule> = config["instruments"]
        .as_object()
        .unwrap()
        .iter()
        .map(|(pair, rule)| {
            let rule = QuantityRule::new(
                rule["quantity_step"].as_f64(),
                rule["min_quantity"].as_f64(),
                rule["min_notional"].as_f64(),
            )
            .expect("the fixture declares valid lot constraints");
            (pair.clone(), rule)
        })
        .collect();
    // Analyze each strategy's frames, and every schedule variant the way a
    // provider does: once per distinct set of analyzed-data parameters.
    let mut analyzed = Vec::new();
    let mut variants: HashMap<(usize, String, String), DataFrame> = HashMap::new();
    for (si, ((strategy, entry), raw)) in pairing.iter().zip(&frames).enumerate() {
        let scheduled = schedule_variant_params(*strategy, &entry.param_schedule).expect("a valid schedule");
        strategy.restore_schedule_params();
        analyzed.push(Backtester::analyze_data(*strategy, raw));
        for (set_key, params) in scheduled {
            strategy.restore_schedule_params();
            strategy.apply_schedule_params(&params);
            for (pair, frame) in Backtester::analyze_data(*strategy, raw) {
                variants.insert((si, pair, set_key.clone()), frame);
            }
        }
        strategy.restore_schedule_params();
    }
    let mut backtester = Backtester::new(backtest_config)
        .with_daily_candles(serde_json::from_value(config.get("daily_candles").cloned().unwrap_or(serde_json::json!({}))).unwrap())
        .with_funding_series(funding)
        .with_quantity_rules(quantity_rules);
    if with_sessions {
        let sessions = &config["sessions"];
        backtester = backtester
            .with_sessions(serde_json::from_value(sessions.clone()).unwrap(), market_frames)
            .with_strict_market_orders(config["strict_market_orders"].as_bool().unwrap());
    }
    backtester.run_analyzed(&pairing, &analyzed, variants).expect("the scenario runs")
}

fn project_trade(trade: &Trade, fields: &[String], open_only: &[String]) -> serde_json::Map<String, Value> {
    let mut record = serde_json::Map::new();
    for field in fields {
        if open_only.contains(field) && !trade.is_open {
            continue;
        }
        let value = match field.as_str() {
            "pair" => Value::from(trade.pair.clone()),
            "strategy_id" => Value::from(trade.strategy_id.clone()),
            "side" => Value::from(match trade.side {
                PositionSide::Long => "long",
                PositionSide::Short => "short",
            }),
            "entry_date" => Value::from(trade.entry_date),
            "exit_date" => Value::from(trade.exit_date),
            "entry_price" => Value::from(trade.entry_price),
            "exit_price" => Value::from(trade.exit_price),
            "stake_amount" => Value::from(trade.stake_amount),
            "amount" => Value::from(trade.amount),
            "current_amount" => Value::from(trade.current_amount),
            "current_stake_amount" => Value::from(trade.current_stake_amount),
            "current_average_price" => Value::from(trade.current_average_price),
            "initial_stop_loss" => Value::from(trade.initial_stop_loss),
            "pnl" => Value::from(trade.pnl),
            "pnl_pct" => Value::from(trade.pnl_pct),
            "fees" => Value::from(trade.commission),
            "slippage" => Value::from(trade.slippage),
            "funding_fee" => Value::from(trade.funding_fee),
            "is_open" => Value::from(trade.is_open),
            "nr_of_successful_entries" => Value::from(trade.nr_of_successful_entries),
            "exit_tag" => Value::from(trade.exit_tag.clone()),
            other => panic!("the fixture names a trade field this test does not project: {other}"),
        };
        record.insert(field.clone(), value);
    }
    record
}

fn project_order(trade: &Trade, order: &Order, fields: &[String]) -> serde_json::Map<String, Value> {
    let mut record = serde_json::Map::new();
    for field in fields {
        let value = match field.as_str() {
            "order_id" => Value::from(order.order_id),
            "pair" => Value::from(trade.pair.clone()),
            "effect" => serde_json::to_value(order.effect).unwrap(),
            "timestamp" => Value::from(order.timestamp),
            "requested_price" => Value::from(order.requested_price),
            "fill_price" => Value::from(order.price),
            "amount" => Value::from(order.amount),
            "fees" => Value::from(order.fees),
            "slippage" => Value::from(order.slippage),
            "realized_pnl" => Value::from(order.realized_pnl),
            other => panic!("the fixture names an order field this test does not project: {other}"),
        };
        record.insert(field.clone(), value);
    }
    record
}

fn project_funding(event: &FundingEvent, fields: &[String]) -> serde_json::Map<String, Value> {
    let mut record = serde_json::Map::new();
    for field in fields {
        let value = match field.as_str() {
            "timestamp" => Value::from(event.timestamp),
            "pair" => Value::from(event.pair.clone()),
            "strategy_id" => Value::from(event.strategy_id.clone()),
            "amount" => Value::from(event.amount),
            other => panic!("the fixture names a funding field this test does not project: {other}"),
        };
        record.insert(field.clone(), value);
    }
    record
}

fn close_enough(expected: &Value, actual: &Value) -> bool {
    match (expected.as_f64(), actual.as_f64()) {
        (Some(left), Some(right)) if !(expected.is_boolean() || actual.is_boolean()) => {
            (left - right).abs() <= ABS_TOLERANCE.max(REL_TOLERANCE * left.abs().max(right.abs()))
        }
        _ => expected == actual,
    }
}

/// The first record whose fields differ, with every differing field.
fn first_difference(expected: &[Value], actual: &[serde_json::Map<String, Value>]) -> Option<String> {
    if expected.len() != actual.len() {
        return Some(format!("{} expected records, {} produced", expected.len(), actual.len()));
    }
    for (index, (want, got)) in expected.iter().zip(actual).enumerate() {
        let want = want.as_object().unwrap();
        let mut keys: Vec<&String> = want.keys().chain(got.keys()).collect();
        keys.sort();
        keys.dedup();
        let differing: Vec<String> = keys
            .into_iter()
            .filter_map(|key| {
                let left = want.get(key).unwrap_or(&Value::Null);
                let right = got.get(key).unwrap_or(&Value::Null);
                (!close_enough(left, right)).then(|| format!("{key}: python {left} rust {right}"))
            })
            .collect();
        if !differing.is_empty() {
            return Some(format!("[{index}] {}", differing.join("; ")));
        }
    }
    None
}

fn strings(value: &Value) -> Vec<String> {
    value.as_array().unwrap().iter().map(|item| item.as_str().unwrap().to_string()).collect()
}

#[test]
fn rust_loop_reproduces_every_python_trade_and_equity_bar() {
    let fixture = fixture();
    assert_eq!(fixture["version"], 8, "the fixture format changed; update this test with it");
    let trade_fields = strings(&fixture["trade_fields"]);
    let open_only = strings(&fixture["open_only_trade_fields"]);
    let equity_fields = strings(&fixture["equity_fields"]);
    let order_fields = strings(&fixture["order_fields"]);
    let funding_fields = strings(&fixture["funding_fields"]);
    let scenarios = fixture["scenarios"].as_array().unwrap();
    assert!(!scenarios.is_empty());

    let mut failures = Vec::new();
    // A provider gates every run by its sessions, so a scenario without a
    // calendar of its own must land on the same records either way.
    let replays = scenarios.iter().flat_map(|scenario| {
        let gated = scenario["config"]["gated"].as_bool().unwrap();
        [(scenario, true), (scenario, false)].into_iter().filter(move |(_, sessions)| *sessions || !gated)
    });
    for (scenario, with_sessions) in replays {
        let name = format!(
            "{}{}",
            scenario["name"].as_str().unwrap(),
            if with_sessions { " (sessions)" } else { "" }
        );
        let expected = &scenario["expected"];
        assert!(
            !expected["trades"].as_array().unwrap().is_empty(),
            "{name}: a scenario without trades guards nothing"
        );
        let result = run(scenario, with_sessions);

        let trades: Vec<_> = result
            .trades
            .iter()
            .map(|trade| project_trade(trade, &trade_fields, &open_only))
            .collect();
        if let Some(difference) = first_difference(expected["trades"].as_array().unwrap(), &trades) {
            failures.push(format!("{name} trades: {difference}"));
        }

        let mut fills: Vec<(&Trade, &Order)> =
            result.trades.iter().flat_map(|trade| trade.orders.iter().map(move |order| (trade, order))).collect();
        fills.sort_by_key(|(_, order)| order.order_id);
        let orders: Vec<_> = fills.iter().map(|(trade, order)| project_order(trade, order, &order_fields)).collect();
        if let Some(difference) = first_difference(expected["orders"].as_array().unwrap(), &orders) {
            failures.push(format!("{name} orders: {difference}"));
        }

        let mut settlements: Vec<&FundingEvent> = result.funding_events.iter().collect();
        settlements.sort_by(|left, right| {
            (left.timestamp, &left.pair, &left.strategy_id).cmp(&(right.timestamp, &right.pair, &right.strategy_id))
        });
        let funding: Vec<_> = settlements.iter().map(|event| project_funding(event, &funding_fields)).collect();
        if let Some(difference) = first_difference(expected["funding"].as_array().unwrap(), &funding) {
            failures.push(format!("{name} funding: {difference}"));
        }

        let equity: Vec<_> = result
            .equity_curve
            .iter()
            .map(|point| {
                let mut record = serde_json::Map::new();
                record.insert("timestamp".into(), Value::from(point.timestamp));
                for field in &equity_fields {
                    let value = match field.as_str() {
                        "equity" => point.equity,
                        "capital" => point.capital,
                        "min_equity" => point.min_equity,
                        other => panic!("the fixture names an equity field this test does not project: {other}"),
                    };
                    record.insert(field.clone(), Value::from(value));
                }
                record
            })
            .collect();
        if let Some(difference) = first_difference(expected["equity"].as_array().unwrap(), &equity) {
            failures.push(format!("{name} equity: {difference}"));
        }
    }
    assert!(failures.is_empty(), "Rust diverges from the Python engine:\n{}", failures.join("\n"));
}

/// Reads what a history case says it reads, and decides nothing.
struct ReadsHistoryOnly {
    informative: Vec<String>,
}

impl IStrategy for ReadsHistoryOnly {
    fn name(&self) -> &str {
        "reads-history-only"
    }
    fn informative_timeframes(&self) -> Vec<&str> {
        self.informative.iter().map(String::as_str).collect()
    }
    fn calculate_indicators(&self, _pair: &str, _df: &mut DataFrame) {}
    fn calculate_entry_trend(&self, _pair: &str, _df: &mut DataFrame) {}
    fn calculate_exit_trend(&self, _pair: &str, _df: &mut DataFrame) {}
}

#[test]
fn history_start_is_the_python_engines_for_every_budget_case() {
    let fixture = fixture();
    assert_eq!(fixture["version"], 8, "the fixture format changed; update this test with it");
    let cases = fixture["history_cases"].as_array().unwrap();
    assert!(!cases.is_empty());

    let mut failures = Vec::new();
    for case in cases {
        let name = case["name"].as_str().unwrap();
        let timeframe = case["timeframe"].as_str().unwrap();
        let informative = strings(&case["informative_timeframes"]);
        let required = match &case["required_history_bars"] {
            Value::Object(values) => RequiredHistoryBars::PerTimeframe(
                values.iter().map(|(key, bars)| (key.clone(), bars.as_u64().unwrap() as usize)).collect(),
            ),
            // The settings carry none.
            Value::Null => RequiredHistoryBars::default(),
            bars => RequiredHistoryBars::Uniform(bars.as_u64().unwrap() as usize),
        };
        let start = case["start_ms"].as_i64().unwrap();
        let backtester = Backtester::new(BacktestConfig::single(
            "reads-history-only".to_string(),
            serde_json::json!({}),
            vec!["AAA/USDT:USDT".to_string()],
            timeframe.to_string(),
            start,
            start + 86_400_000,
            10_000.0,
            0.0,
            0.0,
            false,
        ));
        let mut config = StrategyConfig::new(
            "reads-history-only".to_string(),
            serde_json::json!({}),
            vec!["AAA/USDT:USDT".to_string()],
            1.0,
            "parity".to_string(),
        );
        config.required_history_bars = required;
        let strategy = ReadsHistoryOnly { informative: informative.clone() };

        let informative: Vec<&str> = informative.iter().map(String::as_str).collect();
        let budget: Vec<Value> = resolve_warmup_budget(timeframe, &informative, &config.required_history_bars)
            .unwrap()
            .into_iter()
            .map(|(timeframe, bars)| serde_json::json!([timeframe, bars]))
            .collect();
        if Value::from(budget.clone()) != case["expected"]["budget"] {
            failures.push(format!("{name} budget: python {} rust {:?}", case["expected"]["budget"], budget));
        }
        let expected = case["expected"]["history_start_ms"].as_i64().unwrap();
        match backtester.history_start(&strategy, &config) {
            Ok(earliest) if earliest == expected => {}
            other => failures.push(format!("{name} history_start: python {expected} rust {other:?}")),
        }
    }
    assert!(failures.is_empty(), "Rust budgets history unlike the Python engine:\n{}", failures.join("\n"));
}
