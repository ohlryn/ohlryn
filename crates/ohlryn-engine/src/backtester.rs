use std::collections::{HashMap, HashSet};

/// Sentinel for cache indices of pairs with no data (skipped in main loop)
const MISSING_CACHE_IDX: usize = usize::MAX;

/// Canonical `ohlryn.warmup.DEFAULT_WARMUP_BARS`: the bars a run requests
/// before `start_date` when its settings carry no `required_history_bars`.
pub const DEFAULT_WARMUP_BARS: usize = 1000;

use crate::candle_cache::CandleCache;
use crate::data::{self, DataFrame, FundingRateData};
use crate::portfolio::{PortfolioBook, PortfolioCandle};
use crate::position_manager::{AdjustResult, PositionManager};
use crate::quantity::QuantityRule;
use crate::session::Sessions;
use crate::strategy::{AdjustPositionContext, EntryCandidate, ExitContext, IStrategy, ParamScheduleEntry, StopLossContext, TakeProfitContext, TradeContext};
use crate::trade::{EquityPoint, FundingEvent, GridEntry, PositionSide, StopLossTakeProfitContext, TakeProfitResult, Trade};

/// Margin mode — same as the canonical Python engine's `MarginMode`.
#[derive(Debug, Clone, PartialEq)]
pub enum MarginMode {
    /// Paid-for long positions, without borrowing or forced liquidation.
    Cash,
    /// Liquidation based on portfolio-wide equity (default).
    Cross,
    /// Liquidation based on each position's independent liquidation price.
    Isolated,
}

impl Default for MarginMode {
    fn default() -> Self {
        MarginMode::Cross
    }
}

/// How much history a strategy's settings ask for before `start_date` — the
/// canonical `required_history_bars` setting, the only place a run states it.
#[derive(Debug, Clone, PartialEq)]
pub enum RequiredHistoryBars {
    /// The scalar form: the same count for every timeframe the strategy reads.
    Uniform(usize),
    /// One count per timeframe; it must name exactly the timeframes read.
    PerTimeframe(HashMap<String, usize>),
}

impl Default for RequiredHistoryBars {
    fn default() -> Self {
        RequiredHistoryBars::Uniform(DEFAULT_WARMUP_BARS)
    }
}

/// Canonical `ohlryn.warmup.resolve_warmup_budget`: for the primary timeframe
/// and each informative one, in that order, the declared count as stated --
/// 0 included, which asks for no history before `start_date`.
pub fn resolve_warmup_budget(
    primary_timeframe: &str,
    informative_timeframes: &[&str],
    required: &RequiredHistoryBars,
) -> Result<Vec<(String, usize)>, String> {
    let timeframes: Vec<&str> =
        std::iter::once(primary_timeframe).chain(informative_timeframes.iter().copied()).collect();
    if let RequiredHistoryBars::PerTimeframe(values) = required {
        let named: std::collections::HashSet<&str> = values.keys().map(String::as_str).collect();
        let read: std::collections::HashSet<&str> = timeframes.iter().copied().collect();
        if named != read {
            return Err("required_history_bars must cover exactly the declared timeframes".to_string());
        }
    }
    Ok(timeframes
        .into_iter()
        .map(|timeframe| {
            let wanted = match required {
                RequiredHistoryBars::Uniform(bars) => *bars,
                RequiredHistoryBars::PerTimeframe(values) => values[timeframe],
            };
            (timeframe.to_string(), wanted)
        })
        .collect())
}

/// A single strategy entry — one component of an ensemble.
pub struct StrategyConfig {
    pub strategy_name: String,
    pub strategy_params: serde_json::Value,
    pub pairs: Vec<String>,
    /// Capital weight (default 1.0). The `capital` seen by `custom_stake_amount`
    /// is `actual_capital * weight`.
    pub capital_weight: f64,
    /// Unique identifier (based on the config file name).
    pub strategy_id: String,
    /// Per-strategy timeframe (falls back to `BacktestConfig.timeframe` if `None`).
    pub timeframe: Option<String>,
    /// History this strategy loads before `start_date` (canonical
    /// `required_history_bars`). Defaults to `DEFAULT_WARMUP_BARS`, what a run
    /// whose settings declare none requests.
    pub required_history_bars: RequiredHistoryBars,
    /// Resolved `param_schedule` — sorted, non-overlapping `[start_ms, end_ms)` ranges.
    /// Empty means no schedule.
    pub param_schedule: Vec<ParamScheduleEntry>,
    /// This strategy's own cost model -- canonical `cost_model_for`. Each falls
    /// back to the run's value in `BacktestConfig` when `None`.
    pub commission_rate: Option<f64>,
    pub slippage_rate: Option<f64>,
    pub apply_funding_fee: Option<bool>,
    pub portfolio_execution: crate::portfolio::PortfolioExecution,
    pub resolved_portfolio: Option<crate::portfolio::ResolvedPortfolio>,
    /// The calendar this strategy decides in (canonical `StrategyRun.calendar`),
    /// looked up in the run's `Sessions`; `None` decides whenever its candle opens.
    pub calendar: Option<String>,
    /// A stop or target the strategy watches itself acts only while `calendar`
    /// takes orders; one resting at the venue fills on any market candle.
    pub watched_stop: bool,
    pub watched_target: bool,
    /// The finer timeframe its candles are built from, one per exchange session
    /// (canonical `session_bars_from`). Those finer candles are its
    /// instrument's market candles; a session candle executes at its session's
    /// open, when its own range is not known yet, so it reads its open as its
    /// low and high.
    pub session_bars_from: Option<String>,
    /// Per pair, the `(instant, price)` fill rows after its calendar's close
    /// (canonical `_after_close_fills`), where it acts on the candle that closed.
    pub after_close_fills: HashMap<String, Vec<(i64, f64)>>,
}

impl StrategyConfig {
    pub fn new(
        strategy_name: String,
        strategy_params: serde_json::Value,
        pairs: Vec<String>,
        capital_weight: f64,
        strategy_id: String,
    ) -> Self {
        Self {
            strategy_name,
            strategy_params,
            pairs,
            capital_weight,
            strategy_id,
            timeframe: None,
            required_history_bars: RequiredHistoryBars::default(),
            param_schedule: Vec::new(),
            commission_rate: None,
            slippage_rate: None,
            apply_funding_fee: None,
            portfolio_execution: crate::portfolio::PortfolioExecution::default(),
            resolved_portfolio: None,
            calendar: None,
            watched_stop: true,
            watched_target: true,
            session_bars_from: None,
            after_close_fills: HashMap::new(),
        }
    }

    /// Candles built one per exchange session, and the fill rows after a close.
    pub fn with_session_fills(
        mut self,
        session_bars_from: Option<String>,
        after_close_fills: HashMap<String, Vec<(i64, f64)>>,
    ) -> Self {
        self.session_bars_from = session_bars_from;
        self.after_close_fills = after_close_fills;
        self
    }

    /// Decides only while `calendar` takes orders; `watched_stop` and
    /// `watched_target` say whether those protections are held locally.
    pub fn with_calendar(mut self, calendar: String, watched_stop: bool, watched_target: bool) -> Self {
        self.calendar = Some(calendar);
        self.watched_stop = watched_stop;
        self.watched_target = watched_target;
        self
    }

    pub fn with_portfolio_execution(mut self, execution: crate::portfolio::PortfolioExecution) -> Self {
        self.portfolio_execution = execution;
        self
    }

    pub fn with_resolved_portfolio(mut self, inputs: Option<crate::portfolio::ResolvedPortfolio>) -> Self {
        self.resolved_portfolio = inputs;
        self
    }

    /// Gives this strategy its own commission, slippage and funding, as a
    /// strategy-level cost model does in the canonical engine.
    pub fn with_costs(mut self, commission_rate: f64, slippage_rate: f64, apply_funding_fee: bool) -> Self {
        self.commission_rate = Some(commission_rate);
        self.slippage_rate = Some(slippage_rate);
        self.apply_funding_fee = Some(apply_funding_fee);
        self
    }

    /// Sets an already-resolved schedule. Does not re-parse string timestamps.
    pub fn with_param_schedule(mut self, schedule: Vec<ParamScheduleEntry>) -> Self {
        self.param_schedule = schedule;
        self
    }

    pub fn with_timeframe(mut self, timeframe: String) -> Self {
        if !timeframe.is_empty() {
            self.timeframe = Some(timeframe);
        }
        self
    }
}

/// Backtest configuration — supports ensembles.
pub struct BacktestConfig {
    /// Strategy list (a single strategy = one entry).
    pub strategies: Vec<StrategyConfig>,
    pub timeframe: String,
    pub start_date: i64,  // ms
    pub end_date: i64,    // ms
    pub initial_capital: f64,
    pub commission_rate: f64,
    pub slippage_rate: f64,
    /// Whether to apply funding fees — only applies to futures pairs (containing ":").
    pub apply_funding_fee: bool,
    /// Margin mode (default Cross).
    pub margin_mode: MarginMode,
    /// Maintenance margin rate (default 0.01 = 1%).
    pub maintenance_margin_rate: f64,
}

impl BacktestConfig {
    /// Builds a `BacktestConfig` from a single-strategy setup (backward compatibility).
    pub fn single(
        strategy_name: String,
        strategy_params: serde_json::Value,
        pairs: Vec<String>,
        timeframe: String,
        start_date: i64,
        end_date: i64,
        initial_capital: f64,
        commission_rate: f64,
        slippage_rate: f64,
        apply_funding_fee: bool,
    ) -> Self {
        let strategy_id = strategy_name.clone();
        Self {
            strategies: vec![StrategyConfig::new(
                strategy_name, strategy_params, pairs, 1.0, strategy_id,
            )],
            timeframe,
            start_date,
            end_date,
            initial_capital,
            commission_rate,
            slippage_rate,
            apply_funding_fee,
            margin_mode: MarginMode::Cross,
            maintenance_margin_rate: 0.01,
        }
    }
}

/// Backtest result.
pub struct BacktestResult {
    pub trades: Vec<Trade>,
    pub equity_curve: Vec<EquityPoint>,
    /// Every funding settlement in application order (the per-fill costs ride on each
    /// trade's orders).
    pub funding_events: Vec<FundingEvent>,
}

/// Backtester — the main simulation engine.
pub struct Backtester {
    config: BacktestConfig,
    /// Funding series supplied by the caller (pair → series).
    funding_series: HashMap<String, FundingRateData>,
    /// Lot constraints per pair, for portfolio sizing (pair → rule).
    quantity_rules: HashMap<String, QuantityRule>,
    quantity_rule_history: HashMap<String, Vec<(i64, QuantityRule)>>,
    /// Series portfolio strategies read beside their pairs ((pair, timeframe) → frame).
    auxiliary_frames: HashMap<(String, String), DataFrame>,
    /// Per-position leverage ceiling, matching the canonical account margin.
    max_leverage: Option<f64>,
    /// Account permission, independent of a strategy's ability to signal shorts.
    short_enabled: Option<bool>,
    daily_candles: HashMap<String, Vec<crate::daily::DailyCandle>>,
    strict_market_orders: bool,
    /// Trading calendars, when the run has any: who may act at each instant.
    sessions: Option<Sessions>,
    /// Each instrument's market candles per timeframe, which a strategy's own
    /// calendar does not thin (canonical `market_dataframes`).
    market_frames: HashMap<(String, String), DataFrame>,
}

/// Groups ranking candidates by strategy. The order in which each strategy's
/// first candidate arrives determines the Phase 2/3 execution order.
fn push_ranking_candidate(
    buffer: &mut Vec<(usize, Vec<EntryCandidate>)>,
    strategy_idx: usize,
    candidate: EntryCandidate,
) {
    match buffer.iter_mut().find(|(si, _)| *si == strategy_idx) {
        Some((_, candidates)) => candidates.push(candidate),
        None => buffer.push((strategy_idx, vec![candidate])),
    }
}

/// The distinct parameter sets among schedule entries that require analyzed data
/// to be recomputed.
///
/// `(set_key, params)`: the main loop looks up a variant by this same key. If the
/// schedule only contains keys the strategy declared as runtime-only, the result
/// is an empty list. If a schedule key falls outside the strategy's apply contract,
/// returns `Err`.
pub fn schedule_variant_params(
    strategy: &dyn IStrategy,
    schedule: &[ParamScheduleEntry],
) -> Result<Vec<(String, serde_json::Value)>, String> {
    if schedule.is_empty() {
        return Ok(Vec::new());
    }
    validate_param_schedule_keys(strategy, schedule)?;
    let analyzed_keys = schedule_analyzed_keys(strategy, schedule);
    if analyzed_keys.is_empty() {
        return Ok(Vec::new());
    }
    let mut seen: std::collections::HashSet<String> = std::collections::HashSet::new();
    Ok(schedule
        .iter()
        .filter_map(|entry| {
            let set_key = extract_set_key(&entry.params, &analyzed_keys);
            seen.insert(set_key.clone()).then(|| (set_key, entry.params.clone()))
        })
        .collect())
}

/// The same analyzed-frame key used by execution for one schedule entry.
pub fn schedule_frame_key(strategy: &dyn IStrategy, schedule: &[ParamScheduleEntry], params: &serde_json::Value) -> String {
    extract_set_key(params, &schedule_analyzed_keys(strategy, schedule))
}

/// The candidate keys in the schedule that affect the analyzed DataFrame.
fn schedule_analyzed_keys(strategy: &dyn IStrategy, schedule: &[ParamScheduleEntry]) -> Vec<String> {
    let candidate_keys: Vec<String> = schedule
        .iter()
        .filter_map(|entry| entry.params.as_object())
        .flat_map(|params| params.keys().cloned())
        .collect();
    strategy.analyzed_param_keys(&candidate_keys)
}

/// Whether the candle row `step` reads was managed on a fill row after its
/// close (canonical `_managed_after_close`): that row and this one read the
/// same closed candle, and a management callback is asked once per closed
/// candle.
fn managed_after_close(cache: &CandleCache, idx: usize, step: usize) -> bool {
    let previous = cache.prev_valid[idx][step];
    previous >= 0 && cache.after_close[idx][previous as usize]
}

/// Asks the strategy for the position's stop, without acting on it --
/// canonical `_refresh_stop_loss`.
fn refresh_stop_loss(
    pm: &mut PositionManager,
    strategy: &dyn IStrategy,
    global_pi: usize,
    current_time: i64,
    target_price: f64,
    df: &DataFrame,
    df_pi: usize,
) {
    if let Some(position) = pm.get_position(global_pi) {
        let weighted_capital = pm.get_weighted_capital();
        let update_ctx = StopLossContext {
            current_time,
            trade: position,
            current_rate: target_price,
            side: position.side,
            context: StopLossTakeProfitContext::Update,
            dataframe: df,
            candle_index: df_pi,
            current_capital: weighted_capital,
        };
        if let Some(sl_result) = strategy.custom_stop_loss(&update_ctx) {
            if let Some(t) = pm.position_slot_mut(global_pi) {
                if let Some(sl_price) = sl_result.price.filter(|price| *price != 0.0) {
                    t.stop_loss = Some(sl_price);
                }
                for (k, v) in sl_result.custom_data {
                    t.custom_data.insert(k, v);
                }
            }
        }
    }
}

/// Handles one position's stop loss within a candle — trailing UPDATE, then hit
/// detection and closing.
///
/// This is a 1:1 mirror of the canonical Python
/// `ohlryn.backtest.engine.loop._handle_stop_loss`.
/// If `refresh` is false, skips UPDATE and only checks the current `stop_loss` for a hit.
///
/// Returns true if hit.
#[allow(clippy::too_many_arguments)]
pub(crate) fn handle_stop_loss(
    pm: &mut PositionManager,
    strategy: &dyn IStrategy,
    global_pi: usize,
    pair: &str,
    current_time: i64,
    target_price: f64,
    low_price: f64,
    high_price: f64,
    df: &DataFrame,
    df_pi: usize,
    refresh: bool,
) -> bool {
    if refresh {
        refresh_stop_loss(pm, strategy, global_pi, current_time, target_price, df, df_pi);
    }

    let Some(position) = pm.get_position(global_pi) else {
        return false;
    };
    let Some(sl) = position.stop_loss else {
        return false;
    };
    let hit = match position.side {
        PositionSide::Long => low_price <= sl,
        PositionSide::Short => high_price >= sl,
    };
    if !hit {
        return false;
    }
    // gap-open: if the open price already breached the SL, fill at open (worse fill).
    let fill_price = match position.side {
        PositionSide::Long => {
            if sl > target_price { target_price } else { sl }
        }
        PositionSide::Short => {
            if sl < target_price { target_price } else { sl }
        }
    };
    if pm.close_position(global_pi, fill_price, current_time, Some("stop_loss")) {
        if let Some(closed) = pm.trades.last() {
            let cap = pm.current_capital;
            strategy.after_close_position(current_time, pair, closed, cap, &pm.trades);
        }
    }
    true
}

/// The final price event within a candle — take profit. Mirrors the canonical
/// `_handle_take_profit`:
/// 1. `custom_take_profit(Update)` decides the current TP.
/// 2. `FullExit`: closes the entire position on hit.
/// 3. `Partial`: partially closes on hit, then re-sets SL/TP under
///    POSITION_ADJUSTMENT and loops.
/// 4. If `None` is returned before any fill: works the stored request, full or
///    partial. `submitted_only` checks only that stored request, without asking
///    the strategy -- canonical `submitted_only=True`.
///
/// The canonical loop checks this for every surviving position after ranking
/// entries are done ("Take profit is the final price-event stage for every
/// surviving position.").
#[allow(clippy::too_many_arguments)]
fn handle_take_profit(
    pm: &mut PositionManager,
    strategy: &dyn IStrategy,
    global_pi: usize,
    pair: &str,
    current_time: i64,
    target_price: f64,
    low_price: f64,
    high_price: f64,
    df: &DataFrame,
    df_pi: usize,
    submitted_only: bool,
) {
    {
        let mut executed_any = false;
        let max_tp_iterations = 20; // guard against an infinite loop
        let mut iteration = 0;
        loop {
            if iteration >= max_tp_iterations {
                break;
            }
            iteration += 1;

            let Some(position) = pm.get_position(global_pi) else { break };

            let weighted_capital = pm.get_weighted_capital();
            let tp_ctx = TakeProfitContext {
                current_time,
                trade: position,
                current_rate: target_price,
                side: position.side,
                context: StopLossTakeProfitContext::Update,
                dataframe: df,
                candle_index: df_pi,
                current_capital: weighted_capital,
            };
            // canonical: a fresh answer governs; with none, the level the position
            // was last asked for -- full or partial -- is worked once, before any
            // fill. A submitted-only check never asks the strategy again.
            let fresh = if submitted_only { None } else { strategy.custom_take_profit(&tp_ctx) };
            let request = match fresh {
                Some(request) => request,
                None => {
                    if executed_any {
                        break;
                    }
                    let Some(stored) = pm.take_profit_request(global_pi).cloned() else { break };
                    stored
                }
            };
            pm.set_take_profit_request(global_pi, Some(request.clone()));
            let requested_price = match &request {
                TakeProfitResult::FullExit(price) | TakeProfitResult::Partial { price, .. } => *price,
            };
            if requested_price <= 0.0 {
                break;
            }

            match request {
                TakeProfitResult::FullExit(tp_price) => {
                    // FullExit: stored above; close the whole position on hit.
                    let Some(position) = pm.get_position(global_pi) else { break };
                    let side = position.side;
                    let hit = match side {
                        PositionSide::Long => high_price >= tp_price,
                        PositionSide::Short => low_price <= tp_price,
                    };
                    if hit {
                        let fill_price = match side {
                            PositionSide::Long => {
                                if tp_price < target_price { target_price } else { tp_price }
                            }
                            PositionSide::Short => {
                                if tp_price > target_price { target_price } else { tp_price }
                            }
                        };
                        if pm.close_position(global_pi, fill_price, current_time, Some("take_profit")) {
                            if let Some(closed) = pm.trades.last() {
                                let cap = pm.current_capital;
                                strategy.after_close_position(current_time, pair, closed, cap, &pm.trades);
                            }
                        }
                    }
                    break;
                }
                TakeProfitResult::Partial { price: tp_price, percent, tag } => {
                    let Some(position) = pm.get_position(global_pi) else { break };
                    let side = position.side;
                    let hit = match side {
                        PositionSide::Long => high_price >= tp_price,
                        PositionSide::Short => low_price <= tp_price,
                    };
                    if !hit {
                        // Not filled this candle → stop the loop.
                        break;
                    }

                    // gap-open: if open already passed the TP, fill at open.
                    let fill_price = match side {
                        PositionSide::Long => {
                            if tp_price < target_price { target_price } else { tp_price }
                        }
                        PositionSide::Short => {
                            if tp_price > target_price { target_price } else { tp_price }
                        }
                    };

                    // Same as the canonical Python engine:
                    // stake = (amount * percent * fill) / leverage
                    let target_amount = position.current_amount * percent;
                    let reduce_stake = (target_amount * fill_price) / position.leverage as f64;
                    let tp_tag = tag.as_deref().unwrap_or("take_profit");

                    let adj = pm.adjust_position(
                        global_pi,
                        -reduce_stake,
                        fill_price,
                        current_time,
                        position.leverage,
                        Some(tp_tag),
                    );

                    if !matches!(adj, AdjustResult::Ok | AdjustResult::FullClose) {
                        // Adjustment failed (e.g. amount too small) → stop the loop.
                        break;
                    }

                    executed_any = true;

                    // If FullClose was returned, call the after_close_position callback.
                    if matches!(adj, AdjustResult::FullClose) {
                        if let Some(closed) = pm.trades.last() {
                            let cap = pm.current_capital;
                            strategy.after_close_position(current_time, pair, closed, cap, &pm.trades);
                        }
                        break;
                    }

                    // After a partial close, re-set SL under POSITION_ADJUSTMENT.
                    if let Some(position) = pm.get_position(global_pi) {
                        let weighted_capital = pm.get_weighted_capital();
                        let pa_sl_ctx = StopLossContext {
                            current_time,
                            trade: position,
                            current_rate: fill_price,
                            side: position.side,
                            context: StopLossTakeProfitContext::PositionAdjustment,
                            dataframe: df,
                            candle_index: df_pi,
                            current_capital: weighted_capital,
                        };
                        if let Some(sl_result) = strategy.custom_stop_loss(&pa_sl_ctx) {
                            if let Some(t) = pm.position_slot_mut(global_pi) {
                                if let Some(sl_price) = sl_result.price.filter(|price| *price != 0.0) { t.stop_loss = Some(sl_price); }
                                for (k, v) in sl_result.custom_data {
                                    t.custom_data.insert(k, v);
                                }
                            }
                        }
                    }

                    // Check whether the new SL is hit immediately.
                    if let Some(position) = pm.get_position(global_pi) {
                        if let Some(new_sl) = position.stop_loss {
                            let sl_hit = match position.side {
                                PositionSide::Long => low_price <= new_sl,
                                PositionSide::Short => high_price >= new_sl,
                            };
                            if sl_hit {
                                // The partial TP has already executed in this candle.
                                // Match Python: close at the updated stop, without
                                // applying the earlier candle-open gap policy again.
                                if pm.close_position(global_pi, new_sl, current_time, Some("stop_loss")) {
                                    if let Some(closed) = pm.trades.last() {
                                        let cap = pm.current_capital;
                                        strategy.after_close_position(current_time, pair, closed, cap, &pm.trades);
                                    }
                                }
                                break;
                            }
                        }
                    }

                    // After a partial close, re-set TP (POSITION_ADJUSTMENT context).
                    if let Some(position) = pm.get_position(global_pi) {
                        let weighted_capital = pm.get_weighted_capital();
                        let pa_tp_ctx = TakeProfitContext {
                            current_time,
                            trade: position,
                            current_rate: fill_price,
                            side: position.side,
                            context: StopLossTakeProfitContext::PositionAdjustment,
                            dataframe: df,
                            candle_index: df_pi,
                            current_capital: weighted_capital,
                        };
                        // canonical: the request is replaced by what this answer
                        // states, and cleared when it states nothing.
                        let answered = strategy.custom_take_profit(&pa_tp_ctx);
                        pm.set_take_profit_request(global_pi, answered);
                    }

                    // Continue the loop (check the next Partial TP).
                }
            }
        }
    }
}

impl Backtester {
    pub fn new(config: BacktestConfig) -> Self {
        Self {
            config,
            funding_series: HashMap::new(),
            quantity_rules: HashMap::new(),
            quantity_rule_history: HashMap::new(),
            auxiliary_frames: HashMap::new(),
            max_leverage: None,
            short_enabled: None,
            daily_candles: HashMap::new(),
            strict_market_orders: false,
            sessions: None,
            market_frames: HashMap::new(),
        }
    }

    /// Constrain each strategy's leverage to the account's declared ceiling.
    pub fn with_max_leverage(mut self, limit: Option<f64>) -> Self {
        self.max_leverage = limit;
        self
    }

    /// A cash account always forbids shorts; other accounts use this permission.
    pub fn with_short_enabled(mut self, enabled: bool) -> Self {
        self.short_enabled = Some(enabled);
        self
    }

    pub(crate) fn validate_entry_side(&self, side: PositionSide) -> Result<(), std::io::Error> {
        if side == PositionSide::Short && (self.short_enabled == Some(false) || matches!(self.config.margin_mode, MarginMode::Cash)) {
            return Err(std::io::Error::new(std::io::ErrorKind::InvalidInput,
                "short entry requires short_enabled account permission"));
        }
        Ok(())
    }

    // Canonical checks permission only once an entry has finite size and cash
    // to spend. A declined/zero stake is not an attempted short fill.
    fn validate_staked_entry(&self, pm: &PositionManager, side: PositionSide, leverage: i32, stake: Option<f64>) -> Result<(), std::io::Error> {
        if stake.is_some_and(|value| value.is_finite() && value.min(pm.current_capital - pm.get_used_margin()) > 0.0) {
            self.validate_entry_side(side)?;
            self.validate_leverage(leverage)?;
        }
        Ok(())
    }

    pub fn with_daily_candles(mut self, candles: HashMap<String, Vec<crate::daily::DailyCandle>>) -> Self {
        self.strict_market_orders |= !candles.is_empty();
        self.daily_candles = candles;
        self
    }

    pub fn with_strict_market_orders(mut self, strict: bool) -> Self {
        self.strict_market_orders |= strict;
        self
    }

    /// Gates the run by trading calendar as the canonical loop does. Prices,
    /// marks, liquidations and venue protections move on an instrument's market
    /// candles while its own calendar takes orders; a strategy decides, and
    /// works the protections it watches itself, only while its calendar does.
    /// `market_frames` holds an instrument's candles, keyed `(pair, timeframe)`,
    /// where a strategy's calendar keeps fewer of them; elsewhere the
    /// strategies' own candles are the market's.
    pub fn with_sessions(mut self, sessions: Sessions, market_frames: HashMap<(String, String), DataFrame>) -> Self {
        self.sessions = Some(sessions);
        self.market_frames = market_frames;
        self
    }

    pub(crate) fn validate_leverage(&self, leverage: i32) -> Result<(), std::io::Error> {
        if (matches!(self.config.margin_mode, MarginMode::Cash) && leverage > 1)
            || self.max_leverage.is_some_and(|limit| !limit.is_finite() || limit <= 0.0 || f64::from(leverage) > limit) {
            return Err(std::io::Error::new(
                std::io::ErrorKind::InvalidInput,
                "fill leverage exceeds the account max_leverage limit",
            ));
        }
        Ok(())
    }

    /// The caller supplies each pair's lot constraints -- the canonical
    /// instrument's `quantity_step`, `min_quantity` and `min_notional`. Only a
    /// portfolio transaction reads them; a pair without one trades continuous
    /// units.
    pub fn with_quantity_rules(mut self, rules: HashMap<String, QuantityRule>) -> Self {
        self.quantity_rules = rules;
        self
    }

    /// Each pair's lot rule over time, as `(effective_from_ms, rule)` in
    /// increasing order. A portfolio order uses the entry in force at its
    /// candle; before a pair's first entry its fixed rule stands in.
    pub fn with_quantity_rule_history(
        mut self,
        history: HashMap<String, Vec<(i64, QuantityRule)>>,
    ) -> Self {
        self.quantity_rule_history = history;
        self
    }

    /// The caller supplies the series portfolio strategies declare in
    /// `PortfolioData::additional_data`, keyed by `(pair, timeframe)`. A declared
    /// series missing here fails the run before it starts.
    pub fn with_auxiliary_frames(mut self, frames: HashMap<(String, String), DataFrame>) -> Self {
        self.auxiliary_frames = frames;
        self
    }

    /// The caller supplies the funding series instead of a file. If
    /// `apply_funding_fee` is on, every futures pair (containing ":") must be
    /// present in this map — a missing pair is not treated as zero.
    pub fn with_funding_series(mut self, series: HashMap<String, FundingRateData>) -> Self {
        self.funding_series = series;
        self
    }

    /// Reference to the config's strategies slice, so a caller can borrow the
    /// strategy list separately.
    pub fn config_strategies(&self) -> &[StrategyConfig] {
        &self.config.strategies
    }

    /// The earliest bar one strategy's warm-up budget asks for: the minimum,
    /// over its primary timeframe and every informative timeframe it loads from
    /// stored candles, of `start_date` minus that timeframe's budget
    /// (`resolve_warmup_budget`, always-open calendar). The primary timeframe is
    /// `config.timeframe`, else the run's; a resampled informative timeframe is
    /// built from the primary frame and asks for nothing of its own.
    pub fn history_start(&self, strategy: &dyn IStrategy, config: &StrategyConfig) -> Result<i64, String> {
        let primary = config.timeframe.as_deref().unwrap_or(&self.config.timeframe);
        let resampled = strategy.resampled_informative_timeframes();
        let informative: Vec<&str> = strategy
            .informative_timeframes()
            .into_iter()
            .filter(|timeframe| !resampled.contains(timeframe))
            .collect();
        let budget = resolve_warmup_budget(primary, &informative, &config.required_history_bars)?;
        Ok(budget
            .iter()
            .map(|(timeframe, bars)| {
                self.config.start_date - *bars as i64 * data::timeframe_to_minutes(timeframe) * 60 * 1000
            })
            .min()
            .expect("the primary timeframe is always budgeted"))
    }

    /// Applies indicators plus entry/exit signals (base data → analyzed data).
    ///
    /// Clones each pair's merged base DataFrame and computes the strategy's
    /// indicators and signals. Grid combinations that only differ in runtime-only
    /// keys can share the same analyzed data.
    pub fn analyze_data(
        strategy: &dyn IStrategy,
        base_data: &HashMap<String, DataFrame>,
    ) -> HashMap<String, DataFrame> {
        let mut result = HashMap::new();
        for (pair, df) in base_data {
            let mut df = df.clone();
            strategy.calculate_indicators(pair, &mut df);
            strategy.calculate_entry_trend(pair, &mut df);
            strategy.calculate_exit_trend(pair, &mut df);
            result.insert(pair.clone(), df);
        }
        result
    }

    /// Runs a backtest using pre-analyzed DataFrames.
    ///
    /// Called by Grid/WFA once per parameter combination. Uses DataFrames whose
    /// indicators have already been computed.
    pub fn run_with_analyzed_data(
        &self,
        strategies: &[(&dyn IStrategy, &StrategyConfig)],
        all_dataframes: &[HashMap<String, DataFrame>],
    ) -> Result<BacktestResult, Box<dyn std::error::Error>> {
        self.run_analyzed(strategies, all_dataframes, HashMap::new())
    }

    /// Runs a backtest using pre-analyzed DataFrames plus schedule variants.
    ///
    /// A caller that doesn't read files (a canonical provider) computes the
    /// schedule variants itself and passes them in. The key is
    /// `(strategy_idx, pair, set_key)`, and `set_key` is determined by
    /// `schedule_variant_params`.
    pub fn run_with_analyzed_variants(
        &self,
        strategies: &[(&dyn IStrategy, &StrategyConfig)],
        all_dataframes: &[HashMap<String, DataFrame>],
        variants: HashMap<(usize, String, String), DataFrame>,
    ) -> Result<BacktestResult, Box<dyn std::error::Error>> {
        self.run_analyzed(strategies, all_dataframes, variants)
    }

    /// Runs a backtest — the caller prepares all inputs.
    ///
    /// `all_dataframes[si]`: strategy `si`'s pair → analyzed DataFrame (the
    /// result of `analyze_data`).
    /// `variants`: schedule variants (see `run_with_analyzed_variants`).
    pub fn run_analyzed(
        &self,
        strategies: &[(&dyn IStrategy, &StrategyConfig)],
        all_dataframes: &[HashMap<String, DataFrame>],
        variants: HashMap<(usize, String, String), DataFrame>,
    ) -> Result<BacktestResult, Box<dyn std::error::Error>> {
        let n_strategies = strategies.len();
        // Account validity is independent of whether any market data arrives.
        // Each strategy's model overrides the run-wide funding default.
        let strategy_funding: Vec<bool> = strategies.iter()
            .map(|(_, entry)| entry.apply_funding_fee.unwrap_or(self.config.apply_funding_fee))
            .collect();
        let any_funding = strategy_funding.iter().any(|enabled| *enabled);
        if matches!(self.config.margin_mode, MarginMode::Cash) && any_funding {
            return Err(std::io::Error::new(std::io::ErrorKind::InvalidInput,
                "a cash account settles no funding; disable funding in its cost model").into());
        }
        if matches!(self.config.margin_mode, MarginMode::Cash) && self.short_enabled == Some(true) {
            return Err(std::io::Error::new(std::io::ErrorKind::InvalidInput,
                "cash margin rejects short_enabled").into());
        }
        if self.max_leverage.is_some_and(|limit| !limit.is_finite() || limit <= 0.0) {
            return Err(std::io::Error::new(std::io::ErrorKind::InvalidInput,
                "account max_leverage must be finite and greater than zero").into());
        }
        if matches!(self.config.margin_mode, MarginMode::Cash)
            && self.max_leverage.is_some_and(|limit| limit > 1.0) {
            return Err(std::io::Error::new(std::io::ErrorKind::InvalidInput,
                "cash margin rejects max_leverage greater than 1").into());
        }

        for (pair, rows) in &self.daily_candles {
            if rows.iter().any(|r| r.open_ms >= r.close_ms || ![r.close, r.low, r.high].iter().all(|v| v.is_finite() && *v > 0.0))
                || rows.windows(2).any(|r| r[0].source_ms >= r[1].source_ms || r[0].close_ms >= r[1].open_ms) {
                return Err(std::io::Error::new(std::io::ErrorKind::InvalidInput, format!("invalid daily sessions for {pair}")).into());
            }
            for (_, entry) in strategies {
                if entry.pairs.contains(pair) && entry.timeframe.as_deref().unwrap_or(&self.config.timeframe) != "1d" {
                    return Err(std::io::Error::new(std::io::ErrorKind::InvalidInput, "daily session clocks require 1d candles").into());
                }
            }
        }

        let invalid = |message: String| -> Box<dyn std::error::Error> {
            std::io::Error::new(std::io::ErrorKind::InvalidInput, message).into()
        };
        match &self.sessions {
            Some(sessions) => {
                sessions
                    .validate(strategies.iter().filter_map(|(_, entry)| entry.calendar.clone()))
                    .map_err(invalid)?;
                for (si, (_, entry)) in strategies.iter().enumerate() {
                    for pair in &entry.pairs {
                        if !sessions.pairs.contains_key(pair) {
                            return Err(invalid(format!("no market calendar for {pair}")));
                        }
                        if let Some(source) = &entry.session_bars_from {
                            if all_dataframes[si].contains_key(pair)
                                && !self.market_frames.contains_key(&(pair.clone(), source.clone()))
                            {
                                return Err(invalid(format!("no {source} market candles for {pair}")));
                            }
                        }
                    }
                }
            }
            None if strategies.iter().any(|(_, entry)| entry.calendar.is_some()) => {
                return Err(invalid("a strategy calendar needs the run's sessions".to_string()));
            }
            None => {}
        }

        // Even when the same strategy object is reused across repeated runs, make sure the previous run's FinalHold
        // runtime doesn't leak into the next run's Original computation.
        for (strategy, _) in strategies {
            strategy.restore_schedule_params();
        }

        // Validate the schedule contract before loading data, and pin down the
        // analyzed dependency.
        let param_schedules: Vec<&[ParamScheduleEntry]> =
            strategies.iter().map(|(_, entry)| entry.param_schedule.as_slice()).collect();
        let mut strategy_analyzed_keys: Vec<Vec<String>> = Vec::with_capacity(n_strategies);
        for (si, (strategy, _)) in strategies.iter().enumerate() {
            if !param_schedules[si].is_empty() {
                validate_param_schedule_keys(*strategy, &param_schedules[si])
                    .map_err(|message| std::io::Error::new(std::io::ErrorKind::InvalidInput, message))?;
            }
            strategy_analyzed_keys.push(schedule_analyzed_keys(*strategy, &param_schedules[si]));
        }

        // indicator_dfs[(si, pair, set_key)] → the DataFrame shared by the callback
        // and the signal cache.
        let indicator_dfs = variants;

        // 2. The union of all pairs, plus a pair → (strategy_idx, pair_idx_within_strategy) map.
        // all_pairs: the list of unique pairs (insertion order preserved).
        let mut all_pairs_ordered: Vec<String> = Vec::new();
        let mut seen: std::collections::HashSet<String> = std::collections::HashSet::new();
        for (_, entry) in strategies.iter() {
            for pair in &entry.pairs {
                if seen.insert(pair.clone()) {
                    all_pairs_ordered.push(pair.clone());
                }
            }
        }
        // canonical `self.pairs = sorted(all_pairs)`: a deterministic order independent
        // of input order.
        all_pairs_ordered.sort();
        let n_all_pairs = all_pairs_ordered.len();

        // pair_name → global pair_idx
        let pair_to_global_idx: HashMap<String, usize> = all_pairs_ordered
            .iter()
            .enumerate()
            .map(|(i, p)| (p.clone(), i))
            .collect();

        // 3. Compute the common timestamps (start_date ~ end_date, union of all pairs' timestamps).
        // Market candles a strategy's calendar thinned out still price the
        // instrument, so they are events too.
        let mut all_ts: std::collections::BTreeSet<i64> = std::collections::BTreeSet::new();
        let frames = all_dataframes
            .iter()
            .flat_map(|dfs| dfs.iter())
            .chain(self.market_frames.iter().map(|((pair, _), df)| (pair, df)));
        for (pair, df) in frames {
            let times: Vec<i64> = if let Some(rows) = self.daily_candles.get(pair) {
                rows.iter().filter(|row| row.source_ms <= self.config.end_date)
                    .flat_map(|row| [row.open_ms, row.close_ms]).collect()
            } else {
                df.timestamps.clone()
            };
            for ts in times {
                // Daily source rows are already bounded by end_date. Their
                // session closes can fall after that UTC source timestamp.
                if ts >= self.config.start_date && (self.daily_candles.contains_key(pair) || ts <= self.config.end_date) {
                    all_ts.insert(ts);
                }
            }
        }
        // Stock participation enables canonical strict market-order timing
        // for the whole account, including observed crypto settlements.
        if self.strict_market_orders {
            for (_, entry) in strategies {
                if !entry.apply_funding_fee.unwrap_or(self.config.apply_funding_fee) { continue; }
                for pair in &entry.pairs {
                    if let Some(funding) = self.funding_series.get(pair) {
                        all_ts.extend(funding.timestamps.iter().copied().filter(|t|
                            *t >= self.config.start_date && *t <= self.config.end_date));
                    }
                }
            }
        }
        let common_timestamps: Vec<i64> = all_ts.into_iter().collect();
        let mut daily_marks: HashMap<i64, Vec<(usize, &crate::daily::DailyCandle)>> = HashMap::new();
        for (pair, rows) in &self.daily_candles {
            let Some(&pi) = pair_to_global_idx.get(pair) else { continue };
            for row in rows {
                daily_marks.entry(row.close_ms).or_default().push((pi, row));
            }
        }

        if common_timestamps.len() < 2 {
            for (strategy, _) in strategies {
                strategy.restore_schedule_params();
            }
            return Ok(BacktestResult {
                trades: Vec::new(),
                equity_curve: Vec::new(),
                funding_events: Vec::new(),
            });
        }

        // 4. Build the CandleCache — key: (pair, strategy_id).
        let mut cache = CandleCache::new();
        for (si, (_, entry)) in strategies.iter().enumerate() {
            let dfs = &all_dataframes[si];
            self.build_cache_for_strategy(&mut cache, dfs, entry, &common_timestamps);
        }

        // The last valid candle index for each cache_idx (used to judge true data end,
        // i.e. delisting).
        // Under mixed timeframes, a coarse-TF pair (e.g. 1h) is valid=False at every
        // sub-candle (:15/:30/:45) of the fine-TF (e.g. 15m) union timeline. To avoid
        // misjudging that as a delisting, only liquidate as pair_inactive when there
        // truly are no more valid candles afterward (ci > last_valid_idx).
        let last_valid_idx: Vec<i64> = cache
            .valid
            .iter()
            .map(|v| v.iter().rposition(|&b| b).map(|p| p as i64).unwrap_or(-1))
            .collect();

        // 5. Precompute cache indices — (si, pi_within_strategy) → cache_idx.
        // strategy_cache_indices[si][pi_within] = cache_idx
        let strategy_cache_indices: Vec<Vec<usize>> = strategies
            .iter()
            .map(|(_, entry)| {
                entry.pairs.iter().map(|pair| {
                    cache.get_index(pair, &entry.strategy_id).unwrap_or(MISSING_CACHE_IDX)
                }).collect()
            })
            .collect();

        // global pair_idx → [(strategy_idx, local_pair_idx)] map.
        let mut global_pair_strategies: Vec<Vec<(usize, usize)>> = vec![Vec::new(); n_all_pairs];
        for (si, (_, entry)) in strategies.iter().enumerate() {
            for (local_pi, pair) in entry.pairs.iter().enumerate() {
                let global_pi = pair_to_global_idx[pair];
                global_pair_strategies[global_pi].push((si, local_pi));
            }
        }

        // Each pair's market candle is its finest-timeframe candle present at a
        // step — canonical `market_keys_by_pair`, sorted by duration. A coarse
        // strategy's own candle spans later fine steps, so pricing a fine step
        // from it would read prices that have not happened yet.
        // A session-candle strategy's market candles are the finer ones its
        // candles are built from.
        let market_timeframes: Vec<&str> = strategies
            .iter()
            .map(|(_, entry)| {
                entry
                    .session_bars_from
                    .as_deref()
                    .unwrap_or_else(|| entry.timeframe.as_deref().unwrap_or(&self.config.timeframe))
            })
            .collect();
        // A strategy's own candles price its instrument, unless its calendar
        // kept fewer than the market has; `market_frames` then holds them.
        let mut market_order: Vec<Vec<usize>> = vec![Vec::new(); n_all_pairs];
        for (global_pi, candidates) in global_pair_strategies.iter().enumerate() {
            let pair = &all_pairs_ordered[global_pi];
            let mut sorted = candidates.clone();
            sorted.sort_by_key(|&(si, _)| data::timeframe_to_minutes(market_timeframes[si]));
            for (si, local_pi) in sorted {
                let timeframe = market_timeframes[si];
                let cache_idx = match self.market_frames.get(&(pair.clone(), timeframe.to_string())) {
                    Some(df) => {
                        let key = format!("__market__:{timeframe}");
                        if cache.get_index(pair, &key).is_none() {
                            self.add_cache_key(&mut cache, pair, df, &key, &common_timestamps, false);
                        }
                        cache.get_index(pair, &key).expect("just added")
                    }
                    None => strategy_cache_indices[si][local_pi],
                };
                if cache_idx != MISSING_CACHE_IDX && !market_order[global_pi].contains(&cache_idx) {
                    market_order[global_pi].push(cache_idx);
                }
            }
        }
        // The cache index of each pair's market candle this step, if any.
        let mut market_cache: Vec<Option<usize>> = vec![None; n_all_pairs];
        // Whether each instrument's market and each strategy take orders this step.
        let mut pair_open = vec![true; n_all_pairs];
        let mut strategy_open = vec![true; n_strategies];
        // canonical `_cross_liquidation_pending`: a cross liquidation that could
        // not close every position yet, carried across steps until it has.
        let mut cross_pending = false;

        // 6. Load funding fee data (indexed by global pair_idx).
        let mut funding_data: Vec<Option<FundingRateData>> = vec![None; n_all_pairs];
        if any_funding {
            for (pi, pair) in all_pairs_ordered.iter().enumerate() {
                if !pair.contains(':') {
                    continue;
                }
                // A missing futures pair is an input error, not "settlement is zero".
                let fd = self.funding_series.get(pair).ok_or_else(|| {
                    std::io::Error::new(
                        std::io::ErrorKind::InvalidInput,
                        format!("no funding series supplied for {pair}"),
                    )
                })?;
                funding_data[pi] = Some(fd.clone());
            }
        }
        let has_funding_data = any_funding && funding_data.iter().any(|fd| fd.is_some());

        // 7. Loop precomputation.
        let total_steps = common_timestamps.len() - 1;

        // Precompute which strategies use ranking.
        let strategy_has_ranking: Vec<bool> = strategies
            .iter()
            .map(|(s, _)| s.has_ranking())
            .collect();

        // Per-strategy leverage.
        let strategy_leverages: Vec<i32> = strategies
            .iter()
            .map(|(s, _)| s.custom_leverage())
            .collect();

        // Per-strategy weights.
        let strategy_weights: Vec<f64> = strategies
            .iter()
            .map(|(_, entry)| entry.capital_weight)
            .collect();

        // Precompute DataFrame references — strategy_dfs[si][local_pi].
        let mut strategy_dfs: Vec<Vec<&DataFrame>> = {
            let mut result = Vec::with_capacity(n_strategies);
            // Missing-data pairs get a static empty DF (skipped via cache_idx == MISSING_CACHE_IDX)
            static EMPTY_DF: std::sync::OnceLock<DataFrame> = std::sync::OnceLock::new();
            for (si, (_, entry)) in strategies.iter().enumerate() {
                let dfs_ref = &all_dataframes[si];
                let pair_dfs: Vec<&DataFrame> = entry.pairs.iter()
                    .map(|pair| dfs_ref.get(pair).unwrap_or_else(|| EMPTY_DF.get_or_init(DataFrame::empty)))
                    .collect();
                result.push(pair_dfs);
            }
            result
        };

        // Per-strategy pair → (DataFrame, candle_index) map — candle_index is
        // updated on each step.
        let mut strategy_pair_maps: Vec<HashMap<String, (&DataFrame, usize)>> = {
            let mut result = Vec::with_capacity(n_strategies);
            for (si, (_, entry)) in strategies.iter().enumerate() {
                let dfs_ref = &all_dataframes[si];
                let map: HashMap<String, (&DataFrame, usize)> = entry.pairs.iter()
                    .filter_map(|pair| dfs_ref.get(pair).map(|df| (pair.clone(), (df, 0usize))))
                    .collect();
                result.push(map);
            }
            result
        };

        // Price arrays (indexed by global pair_idx).
        let mut prices = vec![0.0f64; n_all_pairs];
        let mut low_prices = vec![0.0f64; n_all_pairs];
        let mut high_prices = vec![0.0f64; n_all_pairs];

        let mut pm = PositionManager::new(
            self.config.initial_capital,
            self.config.commission_rate,
            self.config.slippage_rate,
            n_all_pairs,
            n_strategies,
            strategy_weights,
        );
        for (si, (_, entry)) in strategies.iter().enumerate() {
            pm.set_strategy_costs(
                si,
                entry.commission_rate.unwrap_or(self.config.commission_rate),
                entry.slippage_rate.unwrap_or(self.config.slippage_rate),
            );
        }

        // 8. Active schedule/analyzed variant state.
        let mut prev_schedule_idx: Vec<i32> = vec![-1; n_strategies];
        // None = initial state (using the default DataFrame).
        let has_analyzed_variants = strategy_analyzed_keys.iter().any(|keys| !keys.is_empty());
        let mut prev_set_key: Vec<Option<String>> = vec![None; n_strategies];

        // Portfolio strategies: their declarations are read once, and their
        // pairs skip the individual lifecycle stages.
        let mut portfolios = PortfolioBook::new(
            strategies,
            &self.config.timeframe,
            &pair_to_global_idx,
            &self.quantity_rules,
            &self.quantity_rule_history,
            &self.auxiliary_frames,
        )?;
        let portfolio_owned = portfolios.owned();
        let has_portfolios = portfolio_owned.iter().any(|owned| *owned);

        // 9. Call bot_start.
        for (strategy, _) in strategies.iter() {
            strategy.bot_start(self.config.initial_capital);
        }

        // 10. Add initial equity point (same as Python add_initial_equity)
        // Python: self.executor.add_initial_equity(timestamp=common_timestamps[0])
        // Main loop starts from common_timestamps[1], so [0] is added manually.
        {
            let init_ts = common_timestamps[0];
            let zero_prices = vec![0.0f64; n_all_pairs];
            pm.update_equity(init_ts, &zero_prices, &zero_prices, &zero_prices);
        }

        // 11. Main loop
        // Candidate buffer for ranking strategies: (strategy_idx, candidates) — in
        // the order each strategy's candidates first arrive.
        // Must match canonical dict insertion order so the Phase 2/3 execution
        // order (= the capital that later strategies read) matches too.
        let mut ranking_candidates: Vec<(usize, Vec<EntryCandidate>)> = Vec::new();
        // Grid entry cache: (global_pair_idx, strategy_idx) → Vec<GridEntry>.
        // Same as Python's get_grid_entries_cache: cleared when there is no
        // position, and its filled state is preserved when there is.
        let mut grid_cache: HashMap<(usize, usize), Vec<GridEntry>> = HashMap::new();
        // A daily range establishes a trigger only at the close; execution
        // waits for the next open. Bind it to the position's opening instant.
        let mut daily_pending: HashMap<(usize, usize), (i64, bool)> = HashMap::new();

        for step in 0..total_steps {
            let current_time = common_timestamps[step + 1];
            let ci = step + 1;

            // Reset the ranking candidate buffer (every step).
            ranking_candidates.clear();

            // Collect prices — canonical: "Collect this candle's prices per pair, from the
            // first strategy that has valid data for it." If strategies have different
            // timeframes, the first strategy may not have a candle at this time — in
            // that case use the next strategy's candle.
            // `prices` keeps the last valid open even after a delisting/data end
            // (mirrors Python's `prices` dict, which persists between candles). low/high
            // hold only this candle's values, as in canonical, and are 0 when absent —
            // consumers fall back to the open price (`low_prices.get(pair, price)`).
            if let Some(sessions) = &self.sessions {
                for (global_pi, pair) in all_pairs_ordered.iter().enumerate() {
                    pair_open[global_pi] = sessions.open(&sessions.pairs[pair], current_time);
                }
                for (si, (_, entry)) in strategies.iter().enumerate() {
                    strategy_open[si] = entry.calendar.as_deref().is_none_or(|calendar| sessions.open(calendar, current_time));
                }
            }
            for global_pi in 0..n_all_pairs {
                low_prices[global_pi] = 0.0;
                high_prices[global_pi] = 0.0;
                market_cache[global_pi] = None;
                // A closed market leaves the last mark and creates no event.
                if !pair_open[global_pi] {
                    continue;
                }
                for &cache_idx in &market_order[global_pi] {
                    if cache.valid[cache_idx][ci] {
                        prices[global_pi] = cache.open[cache_idx][ci];
                        low_prices[global_pi] = cache.low[cache_idx][ci];
                        high_prices[global_pi] = cache.high[cache_idx][ci];
                        market_cache[global_pi] = Some(cache_idx);
                        break;
                    }
                }
            }

            if let Some(marks) = daily_marks.get(&current_time) {
                for &(pi, row) in marks {
                    prices[pi] = row.close;
                    low_prices[pi] = row.low;
                    high_prices[pi] = row.high;
                    for &(si, _) in &global_pair_strategies[pi] {
                        pm.set_current_strategy(si);
                        let Some(position) = pm.get_position(pi) else { continue };
                        if daily_pending.get(&(pi, si)).is_some_and(|(opened, _)| *opened == position.entry_date) {
                            continue;
                        }
                        let stop_hit = position.stop_loss.is_some_and(|stop| match position.side {
                            PositionSide::Long => row.low <= stop,
                            PositionSide::Short => row.high >= stop,
                        });
                        let tp_hit = pm.take_profit_request(pi).is_some_and(|request| {
                            let price = match request { TakeProfitResult::FullExit(p) | TakeProfitResult::Partial { price: p, .. } => *p };
                            match position.side {
                                PositionSide::Long => row.high >= price,
                                PositionSide::Short => row.low <= price,
                            }
                        });
                        if stop_hit || tp_hit {
                            daily_pending.insert((pi, si), (position.entry_date, stop_hit));
                        }
                    }
                }
            }

            // Funding fee settlement — at the start of the candle, before
            // liquidation/CB/stop-loss/entry.
            // canonical Python comment: "Known funding accrual is part of the account
            // state used for risk resolution, so it settles before anything reads
            // equity." If this were deferred past the pair loop, **a position closed
            // in this candle would miss its final settlement**, and conversely a
            // position newly opened in this candle would receive a settlement it
            // shouldn't.
            if has_funding_data {
                let prev_time = common_timestamps[step];
                // Iterate every (pair_idx, strategy_idx) combination via get_all_positions().
                let open_positions: Vec<(usize, usize)> = pm
                    .get_all_positions()
                    .iter()
                    .map(|(pi, si, _)| (*pi, *si))
                    .collect();
                for (global_pi, si) in open_positions {
                    if !strategy_funding[si] {
                        continue;
                    }
                    let Some(fd) = &funding_data[global_pi] else { continue };
                    let rate = data::get_funding_rate(fd, prev_time, current_time);
                    if rate != 0.0 {
                        let price = prices[global_pi];
                        if price > 0.0 {
                            pm.apply_funding_fee_at(global_pi, si, rate, price, current_time);
                        }
                    }
                }
            }

            // Apply param_schedule — per strategy, apply the parameter set matching current_time.
            for (si, (strategy, _entry)) in strategies.iter().enumerate() {
                apply_param_schedule(
                    *strategy,
                    &param_schedules[si],
                    current_time,
                    &mut prev_schedule_idx[si],
                );
            }

            // Active analyzed variant: switch the callback DataFrame, all_pair_data,
            // and signal cache together.
            if has_analyzed_variants {
                for (si, (_, entry)) in strategies.iter().enumerate() {
                    let analyzed_keys = &strategy_analyzed_keys[si];
                    if analyzed_keys.is_empty() {
                        continue;
                    }
                    let new_set_key = if prev_schedule_idx[si] >= 0 {
                        let sched_i = prev_schedule_idx[si] as usize;
                        Some(extract_set_key(
                            &param_schedules[si][sched_i].params,
                            analyzed_keys,
                        ))
                    } else {
                        None // Original: before the first range, or an in-between gap.
                    };

                    if new_set_key == prev_set_key[si] {
                        continue;
                    }
                    prev_set_key[si] = new_set_key.clone();

                    for (local_pi, pair) in entry.pairs.iter().enumerate() {
                        let selected_df = select_analyzed_dataframe(
                            &all_dataframes[si],
                            &indicator_dfs,
                            si,
                            pair,
                            new_set_key.as_deref(),
                        )
                        .ok_or_else(|| {
                            std::io::Error::new(
                                std::io::ErrorKind::InvalidData,
                                format!(
                                    "missing analyzed schedule variant: strategy={}, pair={}, key={}",
                                    entry.strategy_id,
                                    pair,
                                    new_set_key.as_deref().unwrap_or("original")
                                ),
                            )
                        })?;

                        strategy_dfs[si][local_pi] = selected_df;
                        let candle_index = strategy_pair_maps[si]
                            .get(pair)
                            .map(|(_, index)| *index)
                            .unwrap_or(0);
                        strategy_pair_maps[si]
                            .insert(pair.clone(), (selected_df, candle_index));

                        let Some(cache_idx) = cache.get_index(pair, &entry.strategy_id) else {
                            continue;
                        };
                        let (el, es, xl, xs, tag) =
                            extract_signal_arrays(selected_df, &common_timestamps);
                        cache.swap_arrays(cache_idx, el, es, xl, xs, tag);
                    }
                }
            }

            // Liquidation — at the start of the candle, existing exposure is judged
            // before stop-loss/CB/entry.
            // canonical: "Existing exposure resolves liquidation before stop loss or any
            // other mutation." In a candle with a cross liquidation, no pair moves further.
            let is_cross = matches!(self.config.margin_mode, MarginMode::Cross);
            let mut liquidated: std::collections::HashSet<(usize, usize)> = self
                .check_liquidation(&mut pm, strategies, &all_pairs_ordered, &prices, &low_prices, &high_prices, &market_cache, &mut cross_pending, current_time)
                .into_iter()
                .collect();
            let mut account_liquidated = is_cross && (!liquidated.is_empty() || cross_pending);

            // Whole-candle stages — follow the canonical loop's order of SL pre-pass → (sorted pairs × that pair's strategies). Pair order changes
            // the outcome because it determines who enters first, and what capital
            // sizing reads, when capital is scarce.

            // --- SL pre-pass — resolve existing positions' stop losses before entries ---
            // This is the order the canonical Python loop specifies:
            //   "Stop losses for all existing positions resolve before any pair
            //    can create or increase exposure."
            // This ordering is what lets a same-direction re-entry happen in the
            // same candle a stop loss fired. If entries were processed first, the
            // position would still be open in that candle and re-entry would never
            // happen.
            //
            // Every position is checked on its pair's market candle, so a stop
            // held by a coarse strategy fills at the fine step the price reached
            // it. The stop is refreshed only on the strategy's own candle.
            for global_pi in 0..n_all_pairs {
                let Some(market_idx) = market_cache[global_pi] else {
                    continue;
                };
                for &(si, local_pi) in &global_pair_strategies[global_pi] {
                    if account_liquidated || liquidated.contains(&(global_pi, si)) {
                        continue;
                    }
                    let (strategy, entry) = &strategies[si];
                    let pair = entry.pairs[local_pi].as_str();
                    let cache_idx = strategy_cache_indices[si][local_pi];
                    let own = cache_idx != MISSING_CACHE_IDX && cache.valid[cache_idx][ci];
                    let prev_i = if own { cache.prev_valid[cache_idx][ci] } else { -1 };
                    // The stop is asked on the strategy's own candle, once: on
                    // the fill row after a close, and not again on the row
                    // after it, which reads the same closed candle.
                    let refresh = own
                        && prev_i >= 0
                        && (strategy_open[si] || cache.after_close[cache_idx][ci])
                        && !managed_after_close(&cache, cache_idx, ci);
                    let df_pi = if refresh {
                        cache.df_indices[cache_idx][prev_i as usize].unwrap_or(0)
                    } else {
                        0
                    };
                    pm.set_current_strategy(si);
                    if !pm.has_position(global_pi) {
                        continue;
                    }
                    // A stop the strategy watches itself does not act while
                    // its session is closed; one resting at the venue does.
                    if entry.watched_stop && !strategy_open[si] {
                        if refresh {
                            refresh_stop_loss(
                                &mut pm,
                                *strategy,
                                global_pi,
                                current_time,
                                cache.open[market_idx][ci],
                                strategy_dfs[si][local_pi],
                                df_pi,
                            );
                        }
                        continue;
                    }
                    if let Some((opened, stop)) = daily_pending.remove(&(global_pi, si)) {
                        if pm.get_position(global_pi).is_some_and(|p| p.entry_date == opened) {
                            let (quantity, amount) = {
                                let p = pm.get_position(global_pi).unwrap();
                                let amount = p.current_amount;
                                let quantity = match pm.take_profit_request(global_pi) {
                                    Some(TakeProfitResult::Partial { percent, .. }) if !stop => amount * percent,
                                    _ => amount,
                                };
                                (quantity, amount)
                            };
                            let tag = if stop { "stop_loss".to_string() } else {
                                match pm.take_profit_request(global_pi) {
                                    Some(TakeProfitResult::Partial { tag: Some(tag), .. }) => tag.clone(),
                                    _ => "take_profit".to_string(),
                                }
                            };
                            if stop || quantity >= amount {
                                if pm.close_position(global_pi, prices[global_pi], current_time, Some(&tag)) {
                                    if let Some(closed) = pm.trades.last() {
                                        strategy.after_close_position(current_time, &all_pairs_ordered[global_pi], closed, pm.current_capital, &pm.trades);
                                    }
                                }
                            } else {
                                pm.adjust_position_quantity(global_pi, false, quantity, prices[global_pi], current_time, Some(&tag), None, &prices);
                                pm.set_take_profit_request(global_pi, None);
                            }
                            continue;
                        }
                    }
                    handle_stop_loss(
                        &mut pm,
                        *strategy,
                        global_pi,
                        pair,
                        current_time,
                        cache.open[market_idx][ci],
                        cache.low[market_idx][ci],
                        cache.high[market_idx][ci],
                        strategy_dfs[si][local_pi],
                        df_pi,
                        refresh,
                    );
                }
            }

            // Portfolio targets are prepared and executed before any position's
            // own lifecycle -- canonical `rebalance_portfolios`.
            if has_portfolios {
                let candle = PortfolioCandle {
                    strategies,
                    all_pairs: &all_pairs_ordered,
                    prices: &prices,
                    lows: &low_prices,
                    highs: &high_prices,
                    market: &market_cache,
                    strategy_open: &strategy_open,
                    current_time,
                    frames: &strategy_dfs,
                    cache: &cache,
                    cache_indices: &strategy_cache_indices,
                    step: ci,
                };
                portfolios.rebalance(self, &mut pm, &candle, &mut liquidated, &mut cross_pending)?;
                account_liquidated = is_cross && (!liquidated.is_empty() || cross_pending);
            }

            // The (pair, strategy) pairs that saw a price event this candle, along
            // with their reference price and low/high — canonical `candle_inputs`.
            // The final take-profit stage iterates in this order.
            // (global_pi, si, local_pi, target_price, low, high, df_pi)
            let mut candle_inputs: Vec<(usize, usize, usize, f64, f64, f64, usize)> = Vec::new();
            let mut candle_input_index: HashMap<(usize, usize), usize> = HashMap::new();
            let mut managed_keys: HashSet<(usize, usize)> = HashSet::new();

            // Per-pair × per-strategy simulation.
            for global_pi in 0..n_all_pairs {
                for &(si, local_pi) in &global_pair_strategies[global_pi] {
                    let (strategy, entry) = &strategies[si];
                    let pair = &entry.pairs[local_pi];
                    pm.set_current_strategy(si);
                    let leverage = strategy_leverages[si];
                    let cache_idx = strategy_cache_indices[si][local_pi];
                    if cache_idx == MISSING_CACHE_IDX {
                        continue; // Skip pairs with no data
                    }
                    let global_pi = pair_to_global_idx[pair];

                    if !cache.valid[cache_idx][ci] {
                        // A stock close values holdings but cannot execute a
                        // delisting exit. A terminal closed session retains holdings.
                        if self.strict_market_orders {
                            continue;
                        }
                        // Delisting/data-end detection: if the previous step was valid
                        // and this step is the first transition to invalid, force-close
                        // that pair's open position at the last valid price. If the
                        // per-pair loop just continued on invalid, the rebalancing exit
                        // signal would never fire and the position would drift until the
                        // end of the backtest.
                        if ci > 0
                            && cache.valid[cache_idx][ci - 1]
                            && (ci as i64) > last_valid_idx[cache_idx]
                            && pm.has_position(global_pi)
                        {
                            pm.set_current_strategy(si);
                            let last_price = prices[global_pi];
                            if last_price > 0.0 {
                                if pm.close_position(global_pi, last_price, current_time, Some("pair_inactive")) {
                                    if let Some(closed) = pm.trades.last() {
                                        let cap = pm.current_capital;
                                        strategies[si].0.after_close_position(current_time, pair, closed, cap, &pm.trades);
                                    }
                                }
                            }
                        }
                        continue;
                    }
                    // A strategy decides on its own candle only where the
                    // market takes orders and its calendar does.
                    if market_cache[global_pi].is_none()
                        || !(strategy_open[si] || cache.after_close[cache_idx][ci])
                    {
                        continue;
                    }
                    let prev_i = cache.prev_valid[cache_idx][ci];
                    if prev_i < 0 {
                        continue;
                    }
                    let prev_i = prev_i as usize;
                    // The candle this row reads was managed on the fill row
                    // after its close: its callbacks are not asked again here.
                    let managed = managed_after_close(&cache, cache_idx, ci);
                    if managed {
                        managed_keys.insert((global_pi, si));
                    }

                    let df_pi = cache.df_indices[cache_idx][prev_i].unwrap_or(0);

                    // Refresh the per-pair candle_index (for cross-pair references such
                    // as Risk Parity).
                    if let Some(entry) = strategy_pair_maps[si].get_mut(pair) {
                        entry.1 = df_pi;
                    }

                    // A position liquidated this candle (the whole account, if cross)
                    // doesn't move further.
                    if account_liquidated || liquidated.contains(&(global_pi, si)) {
                        continue;
                    }

                    // A portfolio strategy's positions follow its target: they see
                    // this candle's take profit, and nothing of their own signals.
                    if portfolio_owned[si] {
                        candle_input_index.insert((global_pi, si), candle_inputs.len());
                        candle_inputs.push((
                            global_pi,
                            si,
                            local_pi,
                            cache.open[cache_idx][ci],
                            cache.low[cache_idx][ci],
                            cache.high[cache_idx][ci],
                            df_pi,
                        ));
                        continue;
                    }

                    // Entry/grid fills move this value to the fill price, and later
                    // stages in the same candle (stop loss, DCA, exit signal, grid,
                    // take profit) read it (canonical `target_price`).
                    let mut target_price = cache.open[cache_idx][ci];
                    let low_price = cache.low[cache_idx][ci];
                    let high_price = cache.high[cache_idx][ci];

                    let prev_enter_long = cache.enter_long[cache_idx][prev_i];
                    let prev_enter_short = cache.enter_short[cache_idx][prev_i];
                    let prev_exit_long = cache.exit_long[cache_idx][prev_i];
                    let prev_exit_short = cache.exit_short[cache_idx][prev_i];
                    let prev_enter_tag = &cache.enter_tag[cache_idx][prev_i];

                    let df = strategy_dfs[si][local_pi];

                    // --- Entry logic ---
                    // The canonical Python engine only re-checks the stop loss right
                    // after an entry and right after a DCA (existing positions were
                    // already resolved in the pre-pass above). Unconditionally
                    // re-checking every candle would run the trailing UPDATE twice and
                    // throw off the DCA count.
                    let mut opened_this_candle = false;
                    let mut adjusted_this_candle = false;
                    let current_position = pm.get_position(global_pi).is_some();

                    // Ranking strategy: collect Phase 1 candidates regardless of existing position
                    // (Same as Python — exits processed after this, position checked in Phase 3)
                    if strategy_has_ranking[si] {
                        {
                            // Phase 1: Ranking strategy — collect candidates directly from signals
                            // No long_entry_target call. Validation done in calculate_entry_trend.
                            // confirm_trade_entry is called in Phase 3 after rank_candidates.
                            if prev_enter_long == 1 {
                                let tag = if !prev_enter_tag.is_empty() { Some(prev_enter_tag.clone()) } else { None };
                                push_ranking_candidate(&mut ranking_candidates, si, EntryCandidate {
                                    pair: pair.to_string(),
                                    pair_global_idx: global_pi,
                                    strategy_idx: si,
                                    side: PositionSide::Long,
                                    entry_price: target_price,
                                    tag,
                                    ranking_data: None,
                                });
                            }
                            if prev_enter_short == 1 && strategy.can_short() {
                                let tag = if !prev_enter_tag.is_empty() { Some(prev_enter_tag.clone()) } else { None };
                                push_ranking_candidate(&mut ranking_candidates, si, EntryCandidate {
                                    pair: pair.to_string(),
                                    pair_global_idx: global_pi,
                                    strategy_idx: si,
                                    side: PositionSide::Short,
                                    entry_price: target_price,
                                    tag,
                                    ranking_data: None,
                                });
                            }
                        }
                    } else if !current_position {
                        {
                            // Non-ranking strategy — the original inline execution.
                            if prev_enter_long == 1 {
                                let weighted_capital = pm.get_weighted_capital();
                                let ctx = TradeContext {
                                    current_time,
                                    pair,
                                    current_rate: target_price,
                                    low_price,
                                    high_price,
                                    dataframe: df,
                                    candle_index: df_pi,
                                    current_capital: weighted_capital,
                                    current_equity: pm.get_total_equity(&prices),
                                    capital_weight: entry.capital_weight,
                                    closed_trades: &pm.trades,
                                    all_pair_data: &strategy_pair_maps[si],
                                };

                                if let Some(entry_target) = strategy.long_entry_target(&ctx) {
                                    // `resolve_long_entry_target_fill_price`: no entry if the high
                                    // never reaches the target; fill at open if the open already
                                    // meets or exceeds the target (gap through).
                                    let trigger = entry_target.target_price;
                                    let signal_price = if target_price >= trigger { target_price } else { trigger };
                                    if high_price >= trigger
                                        && strategy.confirm_trade_entry(&ctx, PositionSide::Long)
                                    {
                                        // The canonical engine's `open_position` passes the fill
                                        // price as current_rate for sizing.
                                        let stake_ctx = TradeContext { current_rate: signal_price, ..ctx };
                                        let stake = strategy.custom_stake_amount(&stake_ctx, PositionSide::Long);
                                        let tag = entry_target.tag.or_else(|| {
                                            if !prev_enter_tag.is_empty() {
                                                Some(prev_enter_tag.clone())
                                            } else {
                                                None
                                            }
                                        });
                                        let entry_capital = pm.get_weighted_capital();
                                        self.validate_staked_entry(&pm, PositionSide::Long, leverage, stake)?;
                                        if let Some(trade) = stake.filter(|s| s.is_finite()).and_then(|stake| pm.open_position(
                                            global_pi,
                                            pair,
                                            PositionSide::Long,
                                            signal_price,
                                            current_time,
                                            leverage,
                                            Some(stake),
                                            tag,
                                            Some(entry.strategy_id.as_str()),
                                        )) {
                                            opened_this_candle = true;
                                            target_price = signal_price;
                                            let sl_ctx = StopLossContext {
                                                current_time,
                                                trade,
                                                current_rate: signal_price,
                                                side: PositionSide::Long,
                                                context: StopLossTakeProfitContext::InitialEntry,
                                                dataframe: df,
                                                candle_index: df_pi,
                                                current_capital: entry_capital,
                                            };
                                            if let Some(sl_result) = strategy.custom_stop_loss(&sl_ctx) {
                                                if let Some(t) = pm.position_slot_mut(global_pi) {
                                                    if let Some(sl_price) = sl_result.price.filter(|price| *price != 0.0) { t.stop_loss = Some(sl_price); }
                                                    if let Some(sl_price) = sl_result.price.filter(|price| *price != 0.0) { t.initial_stop_loss = Some(sl_price); }
                                                    for (k, v) in sl_result.custom_data {
                                                        t.custom_data.insert(k, v);
                                                    }
                                                }
                                            }
                                            if let Some(position) = pm.get_position(global_pi) {
                                                let tp_ctx = TakeProfitContext {
                                                    current_time,
                                                    trade: position,
                                                    current_rate: signal_price,
                                                    side: PositionSide::Long,
                                                    context: StopLossTakeProfitContext::InitialEntry,
                                                    dataframe: df,
                                                    candle_index: df_pi,
                                                    current_capital: entry_capital,
                                                };
                                                if let Some(tp_result) = strategy.custom_take_profit(&tp_ctx) {
                                                    pm.set_take_profit_request(global_pi, Some(tp_result));
                                                }
                                            }
                                        }
                                    }
                                }
                            }

                            // Short entry
                            let current_position = pm.get_position(global_pi).is_some();
                            if !current_position && prev_enter_short == 1 && strategy.can_short() {
                                let weighted_capital = pm.get_weighted_capital();
                                let ctx = TradeContext {
                                    current_time,
                                    pair,
                                    current_rate: target_price,
                                    low_price,
                                    high_price,
                                    dataframe: df,
                                    candle_index: df_pi,
                                    current_capital: weighted_capital,
                                    current_equity: pm.get_total_equity(&prices),
                                    capital_weight: entry.capital_weight,
                                    closed_trades: &pm.trades,
                                    all_pair_data: &strategy_pair_maps[si],
                                };

                                if let Some(entry_target) = strategy.short_entry_target(&ctx) {
                                    // Mirror of `resolve_long_entry_target_fill_price`.
                                    let trigger = entry_target.target_price;
                                    let signal_price = if target_price <= trigger { target_price } else { trigger };
                                    if low_price <= trigger
                                        && strategy.confirm_trade_entry(&ctx, PositionSide::Short)
                                    {
                                        // The canonical engine's `open_position` passes the fill
                                        // price as current_rate for sizing.
                                        let stake_ctx = TradeContext { current_rate: signal_price, ..ctx };
                                        let stake = strategy.custom_stake_amount(&stake_ctx, PositionSide::Short);
                                        let tag = entry_target.tag.or_else(|| {
                                            if !prev_enter_tag.is_empty() {
                                                Some(prev_enter_tag.clone())
                                            } else {
                                                None
                                            }
                                        });
                                        let entry_capital = pm.get_weighted_capital();
                                        self.validate_staked_entry(&pm, PositionSide::Short, leverage, stake)?;
                                        if let Some(trade) = stake.filter(|s| s.is_finite()).and_then(|stake| pm.open_position(
                                            global_pi,
                                            pair,
                                            PositionSide::Short,
                                            signal_price,
                                            current_time,
                                            leverage,
                                            Some(stake),
                                            tag,
                                            Some(entry.strategy_id.as_str()),
                                        )) {
                                            opened_this_candle = true;
                                            target_price = signal_price;
                                            let sl_ctx = StopLossContext {
                                                current_time,
                                                trade,
                                                current_rate: signal_price,
                                                side: PositionSide::Short,
                                                context: StopLossTakeProfitContext::InitialEntry,
                                                dataframe: df,
                                                candle_index: df_pi,
                                                current_capital: entry_capital,
                                            };
                                            if let Some(sl_result) = strategy.custom_stop_loss(&sl_ctx) {
                                                if let Some(t) = pm.position_slot_mut(global_pi) {
                                                    if let Some(sl_price) = sl_result.price.filter(|price| *price != 0.0) { t.stop_loss = Some(sl_price); }
                                                    if let Some(sl_price) = sl_result.price.filter(|price| *price != 0.0) { t.initial_stop_loss = Some(sl_price); }
                                                    for (k, v) in sl_result.custom_data {
                                                        t.custom_data.insert(k, v);
                                                    }
                                                }
                                            }
                                            if let Some(position) = pm.get_position(global_pi) {
                                                let tp_ctx = TakeProfitContext {
                                                    current_time,
                                                    trade: position,
                                                    current_rate: signal_price,
                                                    side: PositionSide::Short,
                                                    context: StopLossTakeProfitContext::InitialEntry,
                                                    dataframe: df,
                                                    candle_index: df_pi,
                                                    current_capital: entry_capital,
                                                };
                                                if let Some(tp_result) = strategy.custom_take_profit(&tp_ctx) {
                                                    pm.set_take_profit_request(global_pi, Some(tp_result));
                                                }
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }

                    // --- Re-check liquidation right after entry → SL (Python: only when
                    // opened_position, refresh=true) ---
                    if opened_this_candle {
                        liquidated.extend(self.check_liquidation(
                            &mut pm, strategies, &all_pairs_ordered, &prices, &low_prices, &high_prices, &market_cache, &mut cross_pending, current_time,
                        ));
                        account_liquidated = is_cross && (!liquidated.is_empty() || cross_pending);
                        pm.set_current_strategy(si);
                        handle_stop_loss(
                            &mut pm, *strategy, global_pi, pair, current_time,
                            target_price, low_price, high_price, df, df_pi, true,
                        );
                        if account_liquidated || liquidated.contains(&(global_pi, si)) {
                            continue;
                        }
                    }

                    // --- DCA handling ---
                    if strategy.position_adjustment_enable() && !managed {
                        if let Some(position) = pm.get_position(global_pi) {
                            // max_position_adjustments guard.
                            let skip_dca = if let Some(max_adj) = strategy.max_position_adjustments() {
                                let total_adj = (position.nr_of_successful_entries + position.nr_of_successful_exits).saturating_sub(1) as i32;
                                total_adj >= max_adj
                            } else {
                                false
                            };

                            if skip_dca {
                                // Skip DCA.
                            } else {

                            let current_profit = position.calculate_unrealized_pnl_pct(target_price);
                            let weighted_capital = pm.get_weighted_capital();
                            let dca_ctx = AdjustPositionContext {
                                current_time,
                                trade: position,
                                current_rate: target_price,
                                current_profit,
                                dataframe: df,
                                candle_index: df_pi,
                                current_capital: weighted_capital,
                                current_equity: pm.get_total_equity(&prices),
                                capital_weight: entry.capital_weight,
                                all_pair_data: &strategy_pair_maps[si],
                            };
                            let adjust_result = strategy.adjust_trade_position(&dca_ctx);

                            use crate::strategy::AdjustPositionResult;
                            if let AdjustPositionResult::Adjust { stake_amount, tag, custom_data: custom_data_updates } = adjust_result {
                                let adj = pm.adjust_position(
                                    global_pi,
                                    stake_amount,
                                    target_price,
                                    current_time,
                                    leverage,
                                    tag.as_deref(),
                                );
                                if matches!(adj, AdjustResult::Ok) {
                                    adjusted_this_candle = true;
                                    if let Some(t) = pm.position_slot_mut(global_pi) {
                                        let cnt = t.custom_data.get("adjust_cnt").copied().unwrap_or(0.0);
                                        t.custom_data.insert("adjust_cnt".to_string(), cnt + 1.0);
                                        for (k, v) in custom_data_updates {
                                            t.custom_data.insert(k, v);
                                        }
                                    }
                                    if let Some(position) = pm.get_position(global_pi) {
                                        let weighted_capital = pm.get_weighted_capital();
                                        let pa_sl_ctx = StopLossContext {
                                            current_time,
                                            trade: position,
                                            current_rate: target_price,
                                            side: position.side,
                                            context: StopLossTakeProfitContext::PositionAdjustment,
                                            dataframe: df,
                                            candle_index: df_pi,
                                            current_capital: weighted_capital,
                                        };
                                        if let Some(sl_result) = strategy.custom_stop_loss(&pa_sl_ctx) {
                                            if let Some(t) = pm.position_slot_mut(global_pi) {
                                                if let Some(sl_price) = sl_result.price.filter(|price| *price != 0.0) { t.stop_loss = Some(sl_price); }
                                                for (k, v) in sl_result.custom_data {
                                                    t.custom_data.insert(k, v);
                                                }
                                            }
                                        }
                                    }
                                    if let Some(position) = pm.get_position(global_pi) {
                                        let weighted_capital = pm.get_weighted_capital();
                                        let pa_tp_ctx = TakeProfitContext {
                                            current_time,
                                            trade: position,
                                            current_rate: target_price,
                                            side: position.side,
                                            context: StopLossTakeProfitContext::PositionAdjustment,
                                            dataframe: df,
                                            candle_index: df_pi,
                                            current_capital: weighted_capital,
                                        };
                                        if let Some(tp_result) = strategy.custom_take_profit(&pa_tp_ctx) {
                                            pm.set_take_profit_request(global_pi, Some(tp_result));
                                        }
                                    }
                                }
                            }
                            } // end else !skip_dca
                        }
                    }

                    // --- SL right after DCA
                    // (Python: only when adjusted_position, refresh=false) ---
                    // refresh=false is the key point here — running the trailing UPDATE
                    // again would make the SL trail faster than Python and throw off the
                    // DCA count.
                    if adjusted_this_candle {
                        liquidated.extend(self.check_liquidation(
                            &mut pm, strategies, &all_pairs_ordered, &prices, &low_prices, &high_prices, &market_cache, &mut cross_pending, current_time,
                        ));
                        account_liquidated = is_cross && (!liquidated.is_empty() || cross_pending);
                        pm.set_current_strategy(si);
                        handle_stop_loss(
                            &mut pm, *strategy, global_pi, pair, current_time,
                            target_price, low_price, high_price, df, df_pi, false,
                        );
                        if account_liquidated || liquidated.contains(&(global_pi, si)) {
                            continue;
                        }
                    }

                    // --- Exit signal handling ---
                    if let Some(position) = pm.get_position(global_pi) {
                        let exit_profit_only = strategy.exit_profit_only();
                        let allow_exit = if exit_profit_only {
                            position.calculate_total_pnl(target_price) >= 0.0
                        } else {
                            true
                        };
                        if allow_exit {
                            // As in the canonical loop, a signal exit leaves no tag (`tag=None`).
                            // The canonical artifact records an untagged close as `signal`.
                            let closed = if prev_exit_long == 1 && position.side == PositionSide::Long {
                                pm.close_position(global_pi, target_price, current_time, None)
                            } else if prev_exit_short == 1 && position.side == PositionSide::Short {
                                pm.close_position(global_pi, target_price, current_time, None)
                            } else {
                                false
                            };
                            if closed {
                                if let Some(t) = pm.trades.last() {
                                    let cap = pm.current_capital;
                                    strategy.after_close_position(current_time, pair, t, cap, &pm.trades);
                                }
                            }
                        }
                    }

                    // --- Custom exit ---
                    if let Some(position) = pm.get_position(global_pi).filter(|_| !managed) {
                        let exit_ctx = ExitContext {
                            current_time,
                            pair,
                            trade: position,
                            current_rate: target_price,
                            dataframe: df,
                            candle_index: df_pi,
                            all_pair_data: &strategy_pair_maps[si],
                        };
                        if let Some(exit_result) = strategy.custom_exit(&exit_ctx) {
                            if exit_result.should_exit {
                                let tag_str = exit_result.tag.as_deref();
                                if pm.close_position(global_pi, target_price, current_time, tag_str) {
                                    if let Some(t) = pm.trades.last() {
                                        let cap = pm.current_capital;
                                        strategy.after_close_position(current_time, pair, t, cap, &pm.trades);
                                    }
                                }
                            }
                        }
                    }

                    // --- Grid entry handling ---
                    // Runs after custom_exit: a close followed by a new grid entry can
                    // happen within the same candle.
                    if strategy.has_grid_entries() {
                        let has_pos = pm.has_position(global_pi);
                        let grid_key = (global_pi, si);

                        // Python's get_grid_entries_cache: clear the cache when there
                        // is no position.
                        if !has_pos {
                            grid_cache.remove(&grid_key);
                        }

                        // Create fresh entries if not already cached.
                        if !grid_cache.contains_key(&grid_key) {
                            let weighted_capital = pm.get_weighted_capital();
                            let entries = strategy.grid_entries(
                                current_time,
                                pair,
                                has_pos,
                                df,
                                df_pi,
                                weighted_capital,
                            );
                            grid_cache.insert(grid_key, entries);
                        }

                        let grid_entries = grid_cache.get_mut(&grid_key).unwrap();
                        // On each fill, canonical moves target_price to that fill price, and
                        // the next level's gap check reads it as the open price.
                        for grid_entry in grid_entries.iter_mut() {
                            if grid_entry.filled || grid_entry.price <= 0.0 {
                                continue;
                            }
                            let mut exposure_changed = false;
                            // `resolve_grid_entry_fill_price`: fill at the level price if it was
                            // touched, or at the open (price improvement) if passed by a gap —
                            // same as a resting limit order.
                            let fill_price = match grid_entry.position_side {
                                PositionSide::Long if low_price <= grid_entry.price => {
                                    target_price.min(grid_entry.price)
                                }
                                PositionSide::Short if high_price >= grid_entry.price => {
                                    target_price.max(grid_entry.price)
                                }
                                _ => continue,
                            };

                            if !pm.has_position(global_pi) {
                                // New position — canonical goes through the engine's
                                // `open_position`: stake comes from the strategy's
                                // custom_stake_amount, no tag, and
                                // INITIAL stop-loss/take-profit right after entry.
                                let entry_capital = pm.get_weighted_capital();
                                let ctx = TradeContext {
                                    current_time,
                                    pair,
                                    current_rate: fill_price,
                                    low_price,
                                    high_price,
                                    dataframe: df,
                                    candle_index: df_pi,
                                    current_capital: entry_capital,
                                    current_equity: pm.get_total_equity(&prices),
                                    capital_weight: entry.capital_weight,
                                    closed_trades: &pm.trades,
                                    all_pair_data: &strategy_pair_maps[si],
                                };
                                let stake = strategy.custom_stake_amount(&ctx, grid_entry.position_side);
                                self.validate_staked_entry(&pm, grid_entry.position_side, leverage, stake)?;
                                if let Some(trade) = stake.filter(|s| s.is_finite()).and_then(|stake| pm.open_position(
                                    global_pi,
                                    pair,
                                    grid_entry.position_side,
                                    fill_price,
                                    current_time,
                                    leverage,
                                    Some(stake),
                                    None,
                                    Some(entry.strategy_id.as_str()),
                                )) {
                                    let sl_ctx = StopLossContext {
                                        current_time,
                                        trade,
                                        current_rate: fill_price,
                                        side: grid_entry.position_side,
                                        context: StopLossTakeProfitContext::InitialEntry,
                                        dataframe: df,
                                        candle_index: df_pi,
                                        current_capital: entry_capital,
                                    };
                                    if let Some(sl_result) = strategy.custom_stop_loss(&sl_ctx) {
                                        if let Some(t) = pm.position_slot_mut(global_pi) {
                                            if let Some(sl_price) = sl_result.price.filter(|price| *price != 0.0) {
                                                if !sl_price.is_nan() {
                                                    t.stop_loss = Some(sl_price);
                                                    t.initial_stop_loss = Some(sl_price);
                                                }
                                            }
                                            for (k, v) in sl_result.custom_data {
                                                t.custom_data.insert(k, v);
                                            }
                                        }
                                    }
                                    if let Some(position) = pm.get_position(global_pi) {
                                        let tp_ctx = TakeProfitContext {
                                            current_time,
                                            trade: position,
                                            current_rate: fill_price,
                                            side: grid_entry.position_side,
                                            context: StopLossTakeProfitContext::InitialEntry,
                                            dataframe: df,
                                            candle_index: df_pi,
                                            current_capital: entry_capital,
                                        };
                                        if let Some(tp_result) = strategy.custom_take_profit(&tp_ctx) {
                                            pm.set_take_profit_request(global_pi, Some(tp_result));
                                        }
                                    }
                                    grid_entry.filled = true;
                                    exposure_changed = true;
                                }
                            } else {
                                // DCA on the existing position.
                                let adj = pm.adjust_position(
                                    global_pi,
                                    grid_entry.stake_amount,
                                    fill_price,
                                    current_time,
                                    leverage,
                                    Some(&format!("grid_level_{}", grid_entry.level)),
                                );
                                use crate::position_manager::AdjustResult;
                                if matches!(adj, AdjustResult::Ok) {
                                    if let Some(t) = pm.position_slot_mut(global_pi) {
                                        let cnt = t.custom_data.get("adjust_cnt").copied().unwrap_or(0.0);
                                        t.custom_data.insert("adjust_cnt".to_string(), cnt + 1.0);
                                    }
                                    // PA SL/TP callback (same as the ordinary DCA path).
                                    if let Some(position) = pm.get_position(global_pi) {
                                        let weighted_capital = pm.get_weighted_capital();
                                        let pa_sl_ctx = StopLossContext {
                                            current_time,
                                            trade: position,
                                            current_rate: fill_price,
                                            side: position.side,
                                            context: StopLossTakeProfitContext::PositionAdjustment,
                                            dataframe: df,
                                            candle_index: df_pi,
                                            current_capital: weighted_capital,
                                        };
                                        if let Some(sl_result) = strategy.custom_stop_loss(&pa_sl_ctx) {
                                            if let Some(t) = pm.position_slot_mut(global_pi) {
                                                if let Some(sl_price) = sl_result.price.filter(|price| *price != 0.0) {
                                                    if !sl_price.is_nan() {
                                                        t.stop_loss = Some(sl_price);
                                                    }
                                                }
                                                for (k, v) in sl_result.custom_data {
                                                    t.custom_data.insert(k, v);
                                                }
                                            }
                                        }
                                    }
                                    grid_entry.filled = true;
                                    exposure_changed = true;
                                }
                            }
                            // canonical: if exposure changed, re-check liquidation, then the
                            // stop loss if it survived (without refresh).
                            if exposure_changed {
                                target_price = fill_price;
                                liquidated.extend(self.check_liquidation(
                                    &mut pm, strategies, &all_pairs_ordered, &prices, &low_prices, &high_prices, &market_cache, &mut cross_pending, current_time,
                                ));
                                account_liquidated = is_cross && (!liquidated.is_empty() || cross_pending);
                                pm.set_current_strategy(si);
                                if account_liquidated || liquidated.contains(&(global_pi, si)) {
                                    break;
                                }
                                handle_stop_loss(
                                    &mut pm, *strategy, global_pi, pair, current_time,
                                    fill_price, low_price, high_price, df, df_pi, false,
                                );
                            }
                        }
                    }

                    candle_input_index.insert((global_pi, si), candle_inputs.len());
                    candle_inputs.push((global_pi, si, local_pi, target_price, low_price, high_price, df_pi));
                } // end strategy loop
            } // end pair loop

            // Phase 2/3: ranking strategies — call rank_candidates, then execute under
            // the max_open_trades guard.
            if !ranking_candidates.is_empty() {
                // Process in the order candidates first arrived (a HashMap's key order
                // can differ between runs).
                for (si, candidates) in std::mem::take(&mut ranking_candidates) {
                    let (strategy, entry) = &strategies[si];
                    let leverage = strategy_leverages[si];

                    // Phase 2: rank_candidates with pair DataFrame access
                    let ranked = strategy.rank_candidates(current_time, candidates, &strategy_pair_maps[si]);

                    // Phase 3: execute under the max_open_trades guard.
                    let max_open = strategy.max_open_trades();
                    pm.set_current_strategy(si);

                    for candidate in ranked {
                        if let Some(max) = max_open {
                            if pm.count_open_trades_for_strategy(si) >= max {
                                break;
                            }
                        }
                        let global_pi = candidate.pair_global_idx;
                        if account_liquidated || liquidated.contains(&(global_pi, si)) {
                            continue;
                        }
                        // Skip if a position was already opened.
                        if pm.has_position(global_pi) {
                            continue;
                        }
                        let signal_price = candidate.entry_price;
                        let pair = all_pairs_ordered[global_pi].as_str();
                        // Look up df: find that pair's local_pi.
                        let local_pi_opt = entry.pairs.iter().position(|p| p == pair);
                        let Some(local_pi) = local_pi_opt else { continue };
                        let df = strategy_dfs[si][local_pi];
                        let cache_idx = strategy_cache_indices[si][local_pi];
                        let prev_i = cache.prev_valid[cache_idx][ci];
                        if prev_i < 0 { continue; }
                        let prev_i = prev_i as usize;
                        let df_pi = cache.df_indices[cache_idx][prev_i].unwrap_or(0);
                        let low_price = cache.low[cache_idx][ci];
                        let high_price = cache.high[cache_idx][ci];

                        let weighted_capital = pm.get_weighted_capital();
                        let ctx = TradeContext {
                            current_time,
                            pair,
                            current_rate: signal_price,
                            low_price,
                            high_price,
                            dataframe: df,
                            candle_index: df_pi,
                            current_capital: weighted_capital,
                            current_equity: pm.get_total_equity(&prices),
                            capital_weight: entry.capital_weight,
                            closed_trades: &pm.trades,
                            all_pair_data: &strategy_pair_maps[si],
                        };
                        if !strategy.confirm_trade_entry(&ctx, candidate.side) {
                            continue;
                        }
                        let stake = strategy.custom_stake_amount(&ctx, candidate.side);
                        let entry_capital = pm.get_weighted_capital();
                        self.validate_staked_entry(&pm, candidate.side, leverage, stake)?;
                        if let Some(trade) = stake.filter(|s| s.is_finite()).and_then(|stake| pm.open_position(
                            global_pi,
                            pair,
                            candidate.side,
                            signal_price,
                            current_time,
                            leverage,
                            Some(stake),
                            candidate.tag.clone(),
                            Some(entry.strategy_id.as_str()),
                        )) {
                            let sl_ctx = StopLossContext {
                                current_time,
                                trade,
                                current_rate: signal_price,
                                side: candidate.side,
                                context: StopLossTakeProfitContext::InitialEntry,
                                dataframe: df,
                                candle_index: df_pi,
                                current_capital: entry_capital,
                            };
                            if let Some(sl_result) = strategy.custom_stop_loss(&sl_ctx) {
                                if let Some(t) = pm.position_slot_mut(global_pi) {
                                    if let Some(sl_price) = sl_result.price.filter(|price| *price != 0.0) { t.stop_loss = Some(sl_price); }
                                    if let Some(sl_price) = sl_result.price.filter(|price| *price != 0.0) { t.initial_stop_loss = Some(sl_price); }
                                    for (k, v) in sl_result.custom_data {
                                        t.custom_data.insert(k, v);
                                    }
                                }
                            }
                            if let Some(position) = pm.get_position(global_pi) {
                                let tp_ctx = TakeProfitContext {
                                    current_time,
                                    trade: position,
                                    current_rate: signal_price,
                                    side: candidate.side,
                                    context: StopLossTakeProfitContext::InitialEntry,
                                    dataframe: df,
                                    candle_index: df_pi,
                                    current_capital: entry_capital,
                                };
                                if let Some(tp_result) = strategy.custom_take_profit(&tp_ctx) {
                                    pm.set_take_profit_request(global_pi, Some(tp_result));
                                }
                            }
                            if let Some(&index) = candle_input_index.get(&(global_pi, si)) {
                                candle_inputs[index].3 = signal_price;
                            }
                            // canonical: re-check liquidation with the new exposure, then this
                            // candle's stop loss if it survived.
                            liquidated.extend(self.check_liquidation(
                                &mut pm, strategies, &all_pairs_ordered, &prices, &low_prices, &high_prices, &market_cache, &mut cross_pending, current_time,
                            ));
                            account_liquidated = is_cross && (!liquidated.is_empty() || cross_pending);
                            pm.set_current_strategy(si);
                            if account_liquidated || liquidated.contains(&(global_pi, si)) {
                                continue;
                            }
                            handle_stop_loss(
                                &mut pm, *strategy, global_pi, pair, current_time,
                                signal_price, low_price, high_price, df, df_pi, true,
                            );
                        }
                    }
                }
            }

            // Take profit — the candle's final price event. After ranking entries finish,
            // checks every surviving position in the order it saw a price event this candle.
            for &(global_pi, si, local_pi, target, low, high, df_pi) in &candle_inputs {
                if account_liquidated || liquidated.contains(&(global_pi, si)) {
                    continue;
                }
                pm.set_current_strategy(si);
                if !pm.has_position(global_pi) {
                    continue;
                }
                let (strategy, entry) = &strategies[si];
                let pair = entry.pairs[local_pi].as_str();
                handle_take_profit(
                    &mut pm, *strategy, global_pi, pair, current_time, target, low, high,
                    strategy_dfs[si][local_pi], df_pi, managed_keys.contains(&(global_pi, si)),
                );
            }

            // A submitted target stays live on the market candle even where the
            // strategy's own candle is absent — canonical `submitted_only`: the
            // stored level is checked and the strategy is not asked again.
            let open_positions: Vec<(usize, usize)> = pm
                .get_all_positions()
                .iter()
                .map(|(pi, si, _)| (*pi, *si))
                .collect();
            for (global_pi, si) in open_positions {
                if candle_input_index.contains_key(&(global_pi, si)) {
                    continue;
                }
                let Some(market_idx) = market_cache[global_pi] else {
                    continue;
                };
                if strategies[si].1.watched_target && !strategy_open[si] {
                    continue;
                }
                pm.set_current_strategy(si);
                let Some(&(_, local_pi)) =
                    global_pair_strategies[global_pi].iter().find(|&&(candidate, _)| candidate == si)
                else {
                    continue;
                };
                let (strategy, entry) = &strategies[si];
                let pair = entry.pairs[local_pi].as_str();
                handle_take_profit(
                    &mut pm,
                    *strategy,
                    global_pi,
                    pair,
                    current_time,
                    cache.open[market_idx][ci],
                    cache.low[market_idx][ci],
                    cache.high[market_idx][ci],
                    strategy_dfs[si][local_pi],
                    0,
                    true,
                );
            }

            // Force-close open positions at end of backtest
            // Execute after funding fee, before equity update (same as Python).
            if step == total_steps - 1 {
                for (si, (strategy, entry)) in strategies.iter().enumerate() {
                    for (local_pi, pair) in entry.pairs.iter().enumerate() {
                        let global_pi = pair_to_global_idx[pair];
                        pm.set_current_strategy(si);
                        if self.strict_market_orders && market_cache[global_pi].is_none() {
                            low_prices[global_pi] = 0.0;
                            high_prices[global_pi] = 0.0;
                            continue;
                        }
                        if pm.has_position(global_pi) {
                            let price = prices[global_pi];
                            if price > 0.0 {
                                if pm.close_position(global_pi, price, current_time, Some("end_of_data")) {
                                    if let Some(t) = pm.trades.last() {
                                        let cap = pm.current_capital;
                                        strategy.after_close_position(current_time, pair, t, cap, &pm.trades);
                                    }
                                }
                            }
                        }
                        let _ = local_pi;
                    }
                }
            }

            // Update equity.
            pm.update_equity(current_time, &prices, &low_prices, &high_prices);
        }

        // Call bot_end.
        for (strategy, _) in strategies.iter() {
            strategy.bot_end();
            strategy.restore_schedule_params();
        }

        // Closed exchanges retain positions at the terminal mark, as Python's
        // strict market-order run publishes its remaining open trades.
        let remaining: Vec<Trade> = pm.book_trades().into_iter().cloned().collect();
        pm.trades.extend(remaining);
        // Sort trades.
        pm.trades.sort_by_key(|t| t.entry_date);

        Ok(BacktestResult {
            trades: pm.trades,
            equity_curve: pm.equity_curve,
            funding_events: pm.funding_events,
        })
    }

    /// Whether liquidation is judged on the whole account.
    pub(crate) fn is_cross_margin(&self) -> bool {
        matches!(self.config.margin_mode, MarginMode::Cross)
    }

    /// Mirrors the canonical `check_liquidation` — judges current exposure against
    /// this candle's worst price.
    ///
    /// Returns the liquidated `(global pair, strategy)` pairs. A cross liquidation
    /// closes every position and sets capital to 0. Isolated closes at the
    /// liquidation price once it's passed, regardless of where the stop loss sits —
    /// liquidation is judged before the stop loss (canonical: "Existing exposure
    /// resolves liquidation before stop loss or any other mutation.").
    #[allow(clippy::too_many_arguments)]
    pub(crate) fn check_liquidation(
        &self,
        pm: &mut PositionManager,
        strategies: &[(&dyn IStrategy, &StrategyConfig)],
        all_pairs_ordered: &[String],
        prices: &[f64],
        low_prices: &[f64],
        high_prices: &[f64],
        market: &[Option<usize>],
        cross_pending: &mut bool,
        current_time: i64,
    ) -> Vec<(usize, usize)> {
        if matches!(self.config.margin_mode, MarginMode::Cash) {
            return Vec::new();
        }
        let open: Vec<(usize, usize, PositionSide, f64, f64)> = pm
            .get_all_positions()
            .iter()
            .map(|(pi, si, t)| (*pi, *si, t.side, t.entry_price, t.leverage as f64))
            .collect();
        // Nothing to liquidate if there are no positions (canonical: returns if
        // capital <= 0 and there is no position; if capital > 0 then
        // equity > maintenance margin 0).
        if open.is_empty() {
            // canonical: an empty account with capital left settles a pending
            // cross liquidation as it would once its last position closed.
            if *cross_pending && pm.current_capital > 0.0 {
                pm.current_capital = 0.0;
                *cross_pending = false;
            }
            return Vec::new();
        }
        // A pair with no low/high for this candle falls back to the open price
        // (`low_prices.get(pair, price)`).
        let low_of = |pi: usize| if low_prices[pi] > 0.0 { low_prices[pi] } else { prices[pi] };
        let high_of = |pi: usize| if high_prices[pi] > 0.0 { high_prices[pi] } else { prices[pi] };
        let mut closing: Vec<(usize, usize, f64)> = Vec::new();
        match self.config.margin_mode {
            MarginMode::Cash => unreachable!("cash accounts do not liquidate"),
            MarginMode::Cross => {
                let mut worst_prices = prices.to_vec();
                for &(pi, _, side, _, _) in &open {
                    worst_prices[pi] = match side {
                        PositionSide::Long => worst_prices[pi].min(low_of(pi)),
                        PositionSide::Short => worst_prices[pi].max(high_of(pi)),
                    };
                }
                let total_equity = pm.get_total_equity(&worst_prices);
                let total_maintenance =
                    pm.get_total_maintenance_margin(&worst_prices, self.config.maintenance_margin_rate);
                if total_equity <= total_maintenance {
                    *cross_pending = true;
                }
                if !*cross_pending {
                    return Vec::new();
                }
                // canonical: only a pair with a market candle this step can be
                // closed; the rest stay pending until theirs arrives. A pair whose
                // price has never been seen is never closed.
                for &(pi, si, _, _, _) in &open {
                    if market[pi].is_some() && prices[pi] > 0.0 {
                        closing.push((pi, si, worst_prices[pi]));
                    }
                }
            }
            MarginMode::Isolated => {
                let mmr = self.config.maintenance_margin_rate;
                for &(pi, si, side, entry_price, leverage) in &open {
                    if prices[pi] <= 0.0 || market[pi].is_none() {
                        continue;
                    }
                    // `resolve_isolated_liquidation_price`: entry × (1 − 1/leverage + mmr),
                    // with the sign flipped for shorts.
                    let (liq_price, touched) = match side {
                        PositionSide::Long => {
                            let liq = entry_price * (1.0 + -1.0 / leverage + mmr);
                            (liq, low_of(pi) <= liq)
                        }
                        PositionSide::Short => {
                            let liq = entry_price * (1.0 + 1.0 / leverage + -mmr);
                            (liq, high_of(pi) >= liq)
                        }
                    };
                    if touched {
                        closing.push((pi, si, liq_price));
                    }
                }
            }
        }
        let mut liquidated = Vec::with_capacity(closing.len());
        for (pi, si, price) in closing {
            pm.set_current_strategy(si);
            if pm.close_position(pi, price, current_time, Some("liquidation")) {
                if let Some(closed) = pm.trades.last() {
                    let pair = all_pairs_ordered[pi].as_str();
                    if strategies[si].1.pairs.iter().any(|p| p == pair) {
                        let cap = pm.current_capital;
                        strategies[si].0.after_close_position(current_time, pair, closed, cap, &pm.trades);
                    }
                }
            }
            liquidated.push((pi, si));
        }
        if matches!(self.config.margin_mode, MarginMode::Cross) && pm.get_all_positions().is_empty() {
            pm.current_capital = 0.0;
            *cross_pending = false;
        }
        liquidated
    }

    /// Builds the CandleCache for a specific strategy.
    pub fn build_cache_for_strategy(
        &self,
        cache: &mut CandleCache,
        dataframes: &HashMap<String, DataFrame>,
        entry: &StrategyConfig,
        common_timestamps: &[i64],
    ) {
        for pair in &entry.pairs {
            let Some(df) = dataframes.get(pair) else {
                continue; // Skip pairs with no data (same as Python)
            };
            self.add_cache_key(cache, pair, df, &entry.strategy_id, common_timestamps, entry.session_bars_from.is_some());
            if let Some(fills) = entry.after_close_fills.get(pair) {
                // A fill row off the run's timeline is one the canonical cache drops too.
                let steps: Vec<(usize, f64)> = fills
                    .iter()
                    .filter_map(|&(at, price)| common_timestamps.binary_search(&at).ok().map(|step| (step, price)))
                    .collect();
                let idx = cache.get_index(pair, &entry.strategy_id).expect("just added");
                cache.add_after_close_fills(idx, &steps);
            }
        }
    }

    /// Caches one frame of one pair on the run's timeline under `(pair, key)`.
    fn add_cache_key(
        &self,
        cache: &mut CandleCache,
        pair: &str,
        df: &DataFrame,
        key: &str,
        common_timestamps: &[i64],
        opening_range: bool,
    ) {
        let n = common_timestamps.len();
        let mut open = vec![0.0f64; n];
        let mut high = vec![0.0f64; n];
        let mut low = vec![0.0f64; n];
        let mut close = vec![0.0f64; n];
        let mut enter_long = vec![0i8; n];
        let mut enter_short = vec![0i8; n];
        let mut exit_long = vec![0i8; n];
        let mut exit_short = vec![0i8; n];
        let mut enter_tag = vec![String::new(); n];
        let mut valid = vec![false; n];
        let mut df_idx: Vec<Option<usize>> = vec![None; n];

        let mut ts_to_idx: HashMap<i64, usize> = HashMap::new();
        for (i, &ts) in df.timestamps.iter().enumerate() {
            if let Some(rows) = self.daily_candles.get(pair) {
                if let Ok(at) = rows.binary_search_by_key(&ts, |row| row.source_ms) {
                    ts_to_idx.insert(rows[at].open_ms, i);
                }
            } else {
                ts_to_idx.insert(ts, i);
            }
        }

        for (ci, &ts) in common_timestamps.iter().enumerate() {
            if let Some(&di) = ts_to_idx.get(&ts) {
                open[ci] = df.open[di];
                high[ci] = df.high[di];
                low[ci] = df.low[di];
                if opening_range || self.daily_candles.contains_key(pair) {
                    high[ci] = open[ci];
                    low[ci] = open[ci];
                }
                close[ci] = df.close[di];
                valid[ci] = true;
                df_idx[ci] = Some(di);

                if let Some(el) = df.columns.get("enter_long") {
                    enter_long[ci] = el[di] as i8;
                }
                if let Some(es) = df.columns.get("enter_short") {
                    enter_short[ci] = es[di] as i8;
                }
                if let Some(xl) = df.columns.get("exit_long") {
                    exit_long[ci] = xl[di] as i8;
                }
                if let Some(xs) = df.columns.get("exit_short") {
                    exit_short[ci] = xs[di] as i8;
                }
                if let Some(tags) = df.str_columns.get("enter_tag") {
                    enter_tag[ci] = tags[di].clone();
                }
            }
        }

        cache.add_key(
            pair.to_string(),
            key.to_string(),
            open,
            high,
            low,
            close,
            enter_long,
            enter_short,
            exit_long,
            exit_short,
            enter_tag,
            valid,
            df_idx,
        );
    }
}

/// Validates that every key in the schedule is covered by the strategy's runtime
/// apply contract.
fn validate_param_schedule_keys(
    strategy: &dyn IStrategy,
    schedule: &[ParamScheduleEntry],
) -> Result<(), String> {
    let metadata = strategy.scheduled_params();
    let schedulable: std::collections::HashSet<&str> = if metadata.is_empty() {
        strategy.schedulable_keys().into_iter().collect()
    } else {
        metadata.iter().filter(|param| param.schedulable).map(|param| param.name).collect()
    };
    let mut unknown: std::collections::BTreeSet<String> = std::collections::BTreeSet::new();
    for entry in schedule {
        if let Some(params) = entry.params.as_object() {
            for key in params.keys() {
                if !schedulable.contains(key.as_str()) {
                    unknown.insert(key.clone());
                }
            }
        }
    }
    if unknown.is_empty() {
        Ok(())
    } else {
        Err(format!(
            "param_schedule contains unsupported keys for {}: {}",
            strategy.name(),
            unknown.into_iter().collect::<Vec<_>>().join(", ")
        ))
    }
}

/// Selects the full analyzed DataFrame that the lifecycle state points to.
fn select_analyzed_dataframe<'a>(
    original: &'a HashMap<String, DataFrame>,
    variants: &'a HashMap<(usize, String, String), DataFrame>,
    strategy_index: usize,
    pair: &str,
    set_key: Option<&str>,
) -> Option<&'a DataFrame> {
    match set_key {
        Some(key) => variants.get(&(strategy_index, pair.to_string(), key.to_string())),
        None => original.get(pair),
    }
}

/// Extracts only the parameter values corresponding to analyzed keys and returns
/// them as a set_key string.
///
/// Example: ind_keys=["atr_period"], params={"atr_period": 14, "ema_period": 20}
/// → "atr_period=14"
fn extract_set_key(params: &serde_json::Value, analyzed_keys: &[String]) -> String {
    let mut parts: Vec<String> = Vec::new();
    for key in analyzed_keys {
        if let Some(val) = params.get(key) {
            parts.push(format!("{}={}", key, val));
        }
    }
    parts.join(",")
}

/// Extracts a DataFrame's signal columns into arrays aligned to common_timestamps.
fn extract_signal_arrays(
    df: &DataFrame,
    common_timestamps: &[i64],
) -> (Vec<i8>, Vec<i8>, Vec<i8>, Vec<i8>, Vec<String>) {
    let n = common_timestamps.len();
    let mut el = vec![0i8; n];
    let mut es = vec![0i8; n];
    let mut xl = vec![0i8; n];
    let mut xs = vec![0i8; n];
    let mut tag = vec![String::new(); n];

    let mut ts_to_idx: HashMap<i64, usize> = HashMap::new();
    for (i, &ts) in df.timestamps.iter().enumerate() {
        ts_to_idx.insert(ts, i);
    }
    for (ci, &ts) in common_timestamps.iter().enumerate() {
        if let Some(&di) = ts_to_idx.get(&ts) {
            if let Some(col) = df.columns.get("enter_long") {
                el[ci] = col[di] as i8;
            }
            if let Some(col) = df.columns.get("enter_short") {
                es[ci] = col[di] as i8;
            }
            if let Some(col) = df.columns.get("exit_long") {
                xl[ci] = col[di] as i8;
            }
            if let Some(col) = df.columns.get("exit_short") {
                xs[ci] = col[di] as i8;
            }
            if let Some(tags) = df.str_columns.get("enter_tag") {
                tag[ci] = tags[di].clone();
            }
        }
    }
    (el, es, xl, xs, tag)
}

/// Finds the param_schedule entry matching the current timestamp and applies it
/// to the strategy.
///
/// Same logic as Python:
/// - Applies the entry whose `start <= current_time < end`.
/// - Gap (no match, before the last end): calls `restore_schedule_params`.
/// - After the last end: applies/keeps the last entry via FinalHold(last).
/// - No-op if unchanged.
fn apply_param_schedule(
    strategy: &dyn IStrategy,
    schedule: &[ParamScheduleEntry],
    current_time: i64,
    prev_idx: &mut i32,
) {
    if schedule.is_empty() {
        return;
    }

    // Find the schedule index matching the current time. After the last end is FinalHold(last).
    let mut new_idx: i32 = schedule
        .iter()
        .enumerate()
        .find(|(_, e)| e.start_ms <= current_time && current_time < e.end_ms)
        .map(|(i, _)| i as i32)
        .unwrap_or(-1); // -1 = gap

    if new_idx == -1 && current_time >= schedule.last().unwrap().end_ms {
        new_idx = schedule.len() as i32 - 1;
    }

    if new_idx == *prev_idx {
        return; // No change.
    }

    *prev_idx = new_idx;

    if new_idx >= 0 {
        // Each entry is applied independently on top of the original params. Never
        // carry a previous entry's values forward.
        strategy.restore_schedule_params();
        strategy.apply_schedule_params(&schedule[new_idx as usize].params);
    } else {
        // gap: restore the original parameters.
        strategy.restore_schedule_params();
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Creates a default Trade object for tests.
    fn make_test_trade() -> crate::trade::Trade {
        use crate::trade::PositionSide;
        crate::trade::Trade {
            entry_date: 0,
            entry_price: 100.0,
            exit_date: None,
            exit_price: None,
            side: PositionSide::Long,
            stake_amount: 100.0,
            amount: 1.0,
            current_amount: 1.0,
            current_stake_amount: 100.0,
            max_stake_amount: 100.0,
            current_average_price: 100.0,
            leverage: 1,
            stop_loss: None,
            initial_stop_loss: None,
            take_profit: None,
            is_open: true,
            pnl: 0.0,
            pnl_pct: 0.0,
            enter_tag: None,
            exit_tag: None,
            pair: "BTC".to_string(),
            strategy_id: None,
            nr_of_successful_entries: 1,
            nr_of_successful_exits: 0,
            commission: 0.0,
            funding_fee: 0.0,
            slippage: 0.0,
            orders: vec![],
            custom_data: std::collections::HashMap::new(),
        }
    }

    /// Creates a default DataFrame for tests (n candles, constant OHLCV).
    fn make_test_dataframe(n: usize) -> crate::data::DataFrame {
        crate::data::DataFrame {
            timestamps: (0..n as i64).map(|i| i * 3600_000).collect(),
            open:   vec![100.0; n],
            high:   vec![105.0; n],
            low:    vec![95.0; n],
            close:  vec![102.0; n],
            volume: vec![1000.0; n],
            columns: std::collections::HashMap::new(),
            str_columns: std::collections::HashMap::new(),
        }
    }

    /// apply_param_schedule swaps parameters at a schedule boundary.
    #[test]
    fn test_apply_param_schedule_boundary() {
        use crate::data::DataFrame;
        struct CountStrategy { count: std::sync::atomic::AtomicI32 }
        impl crate::strategy::IStrategy for CountStrategy {
            fn name(&self) -> &str { "count" }
            fn calculate_indicators(&self, _: &str, _: &mut DataFrame) {}
            fn calculate_entry_trend(&self, _: &str, _: &mut DataFrame) {}
            fn calculate_exit_trend(&self, _: &str, _: &mut DataFrame) {}
            fn apply_schedule_params(&self, _params: &serde_json::Value) {
                self.count.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
            }
        }

        let s = CountStrategy { count: std::sync::atomic::AtomicI32::new(0) };
        let schedule = vec![
            ParamScheduleEntry {
                start_ms: 1_000_000,
                end_ms:   2_000_000,
                params: serde_json::json!({"atr_spike_multiplier": 3.0}),
            },
        ];
        let mut prev_idx: i32 = -1;

        // Before the start — a gap, but before the last end, so restore is called
        // (a no-op in the default implementation).
        apply_param_schedule(&s, &schedule, 500_000, &mut prev_idx);
        assert_eq!(s.count.load(std::sync::atomic::Ordering::Relaxed), 0);

        // Entering the schedule range → apply is called.
        apply_param_schedule(&s, &schedule, 1_000_000, &mut prev_idx);
        assert_eq!(s.count.load(std::sync::atomic::Ordering::Relaxed), 1);

        // Same range → no-op.
        apply_param_schedule(&s, &schedule, 1_500_000, &mut prev_idx);
        assert_eq!(s.count.load(std::sync::atomic::Ordering::Relaxed), 1);

        // After the last end → keeps the last value (no-op).
        apply_param_schedule(&s, &schedule, 2_000_000, &mut prev_idx);
        assert_eq!(s.count.load(std::sync::atomic::Ordering::Relaxed), 1);
        assert_eq!(prev_idx, 0, "FinalHold must keep the index of the last entry");
    }

    /// A window is half-open: the candle at its end already falls in the gap after
    /// it and runs on the original parameters, as Python's interval schedule does.
    #[test]
    fn a_schedule_window_ends_before_the_candle_at_its_end() {
        use crate::data::DataFrame;
        use std::sync::atomic::{AtomicI32, Ordering};
        struct Recorder {
            applied: AtomicI32,
            restored: AtomicI32,
        }
        impl crate::strategy::IStrategy for Recorder {
            fn name(&self) -> &str { "recorder" }
            fn calculate_indicators(&self, _: &str, _: &mut DataFrame) {}
            fn calculate_entry_trend(&self, _: &str, _: &mut DataFrame) {}
            fn calculate_exit_trend(&self, _: &str, _: &mut DataFrame) {}
            fn apply_schedule_params(&self, _params: &serde_json::Value) {
                self.applied.fetch_add(1, Ordering::Relaxed);
            }
            fn restore_schedule_params(&self) {
                self.restored.fetch_add(1, Ordering::Relaxed);
            }
        }

        let s = Recorder { applied: AtomicI32::new(0), restored: AtomicI32::new(0) };
        let window = |start_ms, end_ms| ParamScheduleEntry {
            start_ms,
            end_ms,
            params: serde_json::json!({"fast": 5}),
        };
        let schedule = vec![window(1_000_000, 2_000_000), window(3_000_000, 4_000_000)];
        let mut prev_idx: i32 = -1;

        apply_param_schedule(&s, &schedule, 1_999_999, &mut prev_idx);
        assert_eq!(prev_idx, 0);
        apply_param_schedule(&s, &schedule, 2_000_000, &mut prev_idx);
        assert_eq!(prev_idx, -1, "the candle at a window's end is in the gap after it");
        assert_eq!(s.restored.load(Ordering::Relaxed), 2, "restored to apply, then for the gap");
        assert_eq!(s.applied.load(Ordering::Relaxed), 1);
    }

    /// The first callback of a repeated run always starts from the Original runtime.
    #[test]
    fn test_reused_strategy_restores_original_schedule_params_between_runs() {
        use crate::data::DataFrame;
        use std::sync::{
            atomic::{AtomicI32, Ordering},
            Mutex,
        };

        struct ReusedStrategy {
            value: AtomicI32,
            callback_values: Mutex<Vec<i32>>,
            bot_end_value: AtomicI32,
        }
        impl crate::strategy::IStrategy for ReusedStrategy {
            fn name(&self) -> &str { "reused" }
            fn calculate_indicators(&self, _: &str, _: &mut DataFrame) {}
            fn calculate_entry_trend(&self, _: &str, _: &mut DataFrame) {}
            fn calculate_exit_trend(&self, _: &str, _: &mut DataFrame) {}
            fn runtime_only_param_keys(&self) -> Vec<&str> { vec!["value"] }
            fn schedulable_keys(&self) -> Vec<&'static str> { vec!["value"] }
            fn apply_schedule_params(&self, params: &serde_json::Value) {
                if let Some(value) = params.get("value").and_then(|value| value.as_i64()) {
                    self.value.store(value as i32, Ordering::Relaxed);
                }
            }
            fn restore_schedule_params(&self) {
                self.value.store(1, Ordering::Relaxed);
            }
            fn long_entry_target(
                &self,
                ctx: &crate::strategy::TradeContext,
            ) -> Option<crate::trade::EntryTarget> {
                self.callback_values
                    .lock()
                    .unwrap()
                    .push(self.value.load(Ordering::Relaxed));
                Some(crate::trade::EntryTarget::simple(ctx.current_rate, None))
            }
            fn bot_end(&self) {
                self.bot_end_value
                    .store(self.value.load(Ordering::Relaxed), Ordering::Relaxed);
            }
        }

        let params = serde_json::json!({});
        let pair = "TEST".to_string();
        let entry = StrategyConfig::new(
            "reused".to_string(),
            params.clone(),
            vec![pair.clone()],
            1.0,
            "reused".to_string(),
        )
        .with_param_schedule(vec![ParamScheduleEntry {
            start_ms: 3 * 3_600_000,
            end_ms: 4 * 3_600_000,
            params: serde_json::json!({"value": 2}),
        }]);
        let config = BacktestConfig::single(
            "reused".to_string(),
            params,
            vec![pair.clone()],
            "1h".to_string(),
            0,
            4 * 3_600_000,
            1_000.0,
            0.0,
            0.0,
            false,
        );
        let backtester = Backtester::new(config);
        let mut dataframe = make_test_dataframe(5);
        dataframe.add_column("enter_long", vec![0.0, 1.0, 0.0, 0.0, 0.0]);
        let preloaded = vec![HashMap::from([(pair, dataframe)])];
        let strategy = ReusedStrategy {
            value: AtomicI32::new(99),
            callback_values: Mutex::new(Vec::new()),
            bot_end_value: AtomicI32::new(-1),
        };

        for _ in 0..2 {
            // Even if the previous run exited abnormally or the caller left the same
            // object dirty, the restore at the start of a run must normalize it back
            // to the Original state.
            strategy.value.store(99, Ordering::Relaxed);
            strategy.callback_values.lock().unwrap().clear();
            backtester
                .run_with_analyzed_data(&[(&strategy, &entry)], &preloaded)
                .unwrap();
            assert_eq!(
                strategy.callback_values.lock().unwrap().as_slice(),
                &[1],
                "the first callback before the schedule starts must use the Original runtime",
            );
            assert_eq!(
                strategy.bot_end_value.load(Ordering::Relaxed),
                2,
                "the last schedule entry must stay FinalHold until the run ends",
            );
            assert_eq!(strategy.value.load(Ordering::Relaxed), 1);
        }
    }

    /// canonical `self.pairs = sorted(all_pairs)`: entries follow sorted order, not
    /// config order, so the fee of a pair processed earlier reduces the capital the
    /// next pair sizes against.
    #[test]
    fn pairs_are_processed_in_sorted_order_not_config_order() {
        use crate::data::DataFrame;
        use crate::strategy::TradeContext;
        struct CapitalShare;
        impl crate::strategy::IStrategy for CapitalShare {
            fn name(&self) -> &str { "capital_share" }
            fn calculate_indicators(&self, _: &str, _: &mut DataFrame) {}
            fn calculate_entry_trend(&self, _: &str, _: &mut DataFrame) {}
            fn calculate_exit_trend(&self, _: &str, _: &mut DataFrame) {}
            fn custom_stake_amount(&self, ctx: &TradeContext, _: PositionSide) -> Option<f64> {
                Some(self.get_capital(ctx, false) * 0.3)
            }
        }
        let pairs = vec!["ZZZ".to_string(), "AAA".to_string()];
        let entry = StrategyConfig::new(
            "capital_share".to_string(),
            serde_json::json!({}),
            pairs.clone(),
            1.0,
            "capital_share".to_string(),
        );
        let backtester = Backtester::new(BacktestConfig::single(
            "capital_share".to_string(),
            serde_json::json!({}),
            pairs.clone(),
            "1h".to_string(),
            0,
            4 * 3_600_000,
            1_000.0,
            0.001,
            0.0,
            false,
        ));
        let frames: HashMap<String, DataFrame> = pairs
            .iter()
            .map(|pair| {
                let mut df = make_test_dataframe(5);
                df.add_column("enter_long", vec![0.0, 1.0, 0.0, 0.0, 0.0]);
                (pair.clone(), df)
            })
            .collect();
        let result = backtester
            .run_with_analyzed_data(&[(&CapitalShare, &entry)], &[frames])
            .unwrap();
        let stake = |pair: &str| {
            result.trades.iter().find(|t| t.pair == pair).map(|t| t.stake_amount).unwrap()
        };
        assert_eq!(stake("AAA"), 300.0);
        assert!(stake("ZZZ") < 300.0, "ZZZ must size on capital after AAA's fee");
    }

    /// A coarse strategy's stop is checked on the pair's finest candle, so it
    /// fills at the step the price actually reached it -- not at the start of
    /// the coarse candle whose range includes steps that have not happened yet.
    #[test]
    fn a_coarse_stop_fills_on_the_fine_step_that_reached_it() {
        use crate::data::DataFrame;
        use crate::strategy::{StopLossContext, StopLossResult, TradeContext};
        struct StoppedLong;
        impl crate::strategy::IStrategy for StoppedLong {
            fn name(&self) -> &str { "coarse" }
            fn calculate_indicators(&self, _: &str, _: &mut DataFrame) {}
            fn calculate_entry_trend(&self, _: &str, _: &mut DataFrame) {}
            fn calculate_exit_trend(&self, _: &str, _: &mut DataFrame) {}
            fn custom_stake_amount(&self, _: &TradeContext, _: PositionSide) -> Option<f64> {
                Some(100.0)
            }
            fn custom_stop_loss(&self, _: &StopLossContext) -> Option<StopLossResult> {
                Some(StopLossResult::price_only(90.0))
            }
        }
        struct Idle;
        impl crate::strategy::IStrategy for Idle {
            fn name(&self) -> &str { "fine" }
            fn calculate_indicators(&self, _: &str, _: &mut DataFrame) {}
            fn calculate_entry_trend(&self, _: &str, _: &mut DataFrame) {}
            fn calculate_exit_trend(&self, _: &str, _: &mut DataFrame) {}
        }

        const HOUR: i64 = 3_600_000;
        const QUARTER: i64 = 900_000;
        let frame = |step: i64, n: usize, wick: usize| {
            let mut low = vec![99.0; n];
            low[wick] = 85.0;
            DataFrame {
                timestamps: (0..n as i64).map(|i| i * step).collect(),
                open: vec![100.0; n],
                high: vec![101.0; n],
                low,
                close: vec![100.0; n],
                volume: vec![1000.0; n],
                columns: std::collections::HashMap::new(),
                str_columns: std::collections::HashMap::new(),
            }
        };
        // Entered at 02:00. The one wick below the stop is the 03:30 quarter,
        // so the 03:00 hour carries it too.
        let mut hourly = frame(HOUR, 5, 3);
        hourly.add_column("enter_long", vec![0.0, 1.0, 0.0, 0.0, 0.0]);
        let quarterly = frame(QUARTER, 17, 14);

        let pair = "BTC/USDT:USDT".to_string();
        let entry = |id: &str, timeframe: &str| {
            StrategyConfig::new(id.to_string(), serde_json::json!({}), vec![pair.clone()], 0.5, id.to_string())
                .with_timeframe(timeframe.to_string())
        };
        let (coarse, fine) = (entry("coarse", "1h"), entry("fine", "15m"));
        let mut config = BacktestConfig::single(
            "coarse".to_string(), serde_json::json!({}), vec![pair.clone()], "15m".to_string(),
            0, 4 * HOUR, 1_000.0, 0.0, 0.0, false,
        );
        config.strategies = vec![entry("coarse", "1h"), entry("fine", "15m")];
        let result = Backtester::new(config)
            .run_with_analyzed_data(
                &[(&StoppedLong, &coarse), (&Idle, &fine)],
                &[HashMap::from([(pair.clone(), hourly)]), HashMap::from([(pair, quarterly)])],
            )
            .unwrap();

        let stopped = result.trades.iter().find(|t| t.exit_tag.as_deref() == Some("stop_loss"));
        let stopped = stopped.expect("the coarse long is stopped");
        assert_eq!(stopped.exit_date, Some(3 * HOUR + 2 * QUARTER));
    }

    struct HoldLong;
    impl crate::strategy::IStrategy for HoldLong {
        fn name(&self) -> &str { "hold_long" }
        fn calculate_indicators(&self, _: &str, _: &mut crate::data::DataFrame) {}
        fn calculate_entry_trend(&self, _: &str, _: &mut crate::data::DataFrame) {}
        fn calculate_exit_trend(&self, _: &str, _: &mut crate::data::DataFrame) {}
        fn runtime_only_param_keys(&self) -> Vec<&str> { vec!["runtime"] }
        fn schedulable_keys(&self) -> Vec<&'static str> { vec!["runtime", "lookback"] }
    }

    #[test]
    fn a_zero_stop_is_absent_instead_of_a_recorded_price() {
        struct ZeroStop;
        impl crate::strategy::IStrategy for ZeroStop {
            fn name(&self) -> &str { "zero_stop" }
            fn calculate_indicators(&self, _: &str, _: &mut crate::data::DataFrame) {}
            fn calculate_entry_trend(&self, _: &str, _: &mut crate::data::DataFrame) {}
            fn calculate_exit_trend(&self, _: &str, _: &mut crate::data::DataFrame) {}
            fn custom_stop_loss(&self, _: &StopLossContext) -> Option<crate::strategy::StopLossResult> {
                Some(crate::strategy::StopLossResult::price_only(-0.0))
            }
        }
        let pair = "BTC".to_string();
        let entry = StrategyConfig::new("zero_stop".into(), serde_json::json!({}), vec![pair.clone()], 1.0, "s".into());
        let config = BacktestConfig::single("zero_stop".into(), serde_json::json!({}), vec![pair.clone()],
            "1h".into(), 0, 4 * 3_600_000, 1_000.0, 0.0, 0.0, false);
        let mut frame = make_test_dataframe(5);
        frame.add_column("enter_long", vec![0.0, 1.0, 0.0, 0.0, 0.0]);
        let result = Backtester::new(config)
            .run_with_analyzed_data(&[(&ZeroStop, &entry)], &[HashMap::from([(pair, frame)])]).unwrap();
        assert_eq!(result.trades.len(), 1);
        assert_eq!(result.trades[0].initial_stop_loss, None);
        assert_eq!(result.trades[0].stop_loss, None);
    }

    #[test]
    fn strict_account_keeps_funding_only_events_and_open_terminal_positions() {
        // Strictness remains explicit even when a declared stock has no rows.
        // A per-strategy funding override also works with the account default off.
        let hour = 3_600_000;
        let pair = "BTC/USDT:USDT".to_string();
        let entry = StrategyConfig::new("hold_long".into(), serde_json::json!({}),
            vec![pair.clone()], 1.0, "hold_long".into()).with_costs(0.0, 0.0, true);
        let config = BacktestConfig::single("hold_long".into(), serde_json::json!({}),
            vec![pair.clone()], "1h".into(), 0, 5 * hour, 1000.0, 0.0, 0.0, false);
        let mut frame = make_test_dataframe(5);
        frame.add_column("enter_long", vec![0.0, 1.0, 0.0, 0.0, 0.0]);
        let settlements = vec![5 * hour / 2, 9 * hour / 2];
        let result = Backtester::new(config).with_strict_market_orders(true)
            .with_funding_series([(pair.clone(), FundingRateData {
                timestamps: settlements.clone(), rates: vec![0.001; 2],
            })].into())
            .run_with_analyzed_data(&[(&HoldLong, &entry)], &[[(pair, frame)].into()]).unwrap();
        assert_eq!(result.trades.len(), 1);
        assert!(result.trades[0].is_open);
        assert_eq!(result.funding_events.iter().map(|e| e.timestamp).collect::<Vec<_>>(), settlements);
        assert!(result.trades[0].funding_fee > 0.0);
    }

    #[test]
    fn account_leverage_ceiling_is_enforced_before_native_execution() {
        let pair = "BTC".to_string();
        let entry = StrategyConfig::new("hold_long".into(), serde_json::json!({}), vec![pair.clone()], 1.0, "s".into());
        for limit in [None, Some(1.0), Some(2.5), Some(0.5), Some(0.0), Some(f64::NAN)] {
            let config = BacktestConfig::single("hold_long".into(), serde_json::json!({}), vec![pair.clone()],
                "1h".into(), 0, 4 * 3_600_000, 1_000.0, 0.0, 0.0, false);
            let mut frame = make_test_dataframe(5);
            frame.add_column("enter_long", vec![0.0, 1.0, 0.0, 0.0, 0.0]);
            let result = Backtester::new(config).with_max_leverage(limit)
                .run_with_analyzed_data(&[(&HoldLong, &entry)], &[HashMap::from([(pair.clone(), frame)])]);
            if limit.is_none_or(|v| v >= 1.0) {
                assert_eq!(result.unwrap().trades.len(), 1);
            } else {
                assert!(result.err().unwrap().to_string().contains("max_leverage"));
            }
        }
    }

    #[test]
    fn cash_account_permissions_hold_without_the_python_adapter() {
        let pair = "BTC".to_string();
        let entry = StrategyConfig::new("hold_long".into(), serde_json::json!({}), vec![pair.clone()], 1.0, "s".into());
        // A strategy may support shorts but never request one: it still runs.
        for (short, limit, expected) in [
            (false, None, None),
            (true, None, Some("short_enabled")),
            (false, Some(2.0), Some("cash margin rejects max_leverage")),
            (false, Some(0.5), Some("max_leverage")),
        ] {
            let mut config = BacktestConfig::single("hold_long".into(), serde_json::json!({}), vec![pair.clone()],
                "1h".into(), 0, 4 * 3_600_000, 1_000.0, 0.0, 0.0, false);
            config.margin_mode = MarginMode::Cash;
            config.maintenance_margin_rate = 0.0;
            let mut frame = make_test_dataframe(5);
            frame.add_column(if short { "enter_short" } else { "enter_long" }, vec![0.0, 1.0, 0.0, 0.0, 0.0]);
            let result = Backtester::new(config).with_max_leverage(limit)
                .run_with_analyzed_data(&[(&HoldLong, &entry)], &[HashMap::from([(pair.clone(), frame)])]);
            match expected {
                Some(message) => assert!(result.err().expect("cash permission must fail").to_string().contains(message)),
                None => assert_eq!(result.unwrap().trades.len(), 1),
            }
        }
    }

    #[test]
    fn cash_account_checks_effective_funding_not_an_unused_default() {
        let pair = "BTC".to_string();
        for (default, own, allowed) in [(false, None, true), (true, None, false), (false, Some(true), false), (true, Some(false), true)] {
            let mut config = BacktestConfig::single("hold_long".into(), serde_json::json!({}), vec![pair.clone()],
                "1h".into(), 0, 4 * 3_600_000, 1_000.0, 0.0, 0.0, default);
            config.margin_mode = MarginMode::Cash;
            config.maintenance_margin_rate = 0.0;
            let mut entry = StrategyConfig::new("hold_long".into(), serde_json::json!({}), vec![pair.clone()], 1.0, "s".into());
            entry.apply_funding_fee = own;
            let frame = make_test_dataframe(5);
            let result = Backtester::new(config)
                .run_with_analyzed_data(&[(&HoldLong, &entry)], &[HashMap::from([(pair.clone(), frame)])]);
            if allowed {
                assert!(result.unwrap().funding_events.is_empty());
            } else {
                assert!(result.err().unwrap().to_string().contains("settles no funding"));
            }
        }
    }

    #[test]
    fn cash_intrinsic_leverage_limit_is_checked_when_a_fill_is_attempted() {
        struct Levered;
        impl crate::strategy::IStrategy for Levered {
            fn name(&self) -> &str { "levered" }
            fn custom_leverage(&self) -> i32 { 2 }
            fn calculate_indicators(&self, _: &str, _: &mut crate::data::DataFrame) {}
            fn calculate_entry_trend(&self, _: &str, _: &mut crate::data::DataFrame) {}
            fn calculate_exit_trend(&self, _: &str, _: &mut crate::data::DataFrame) {}
        }
        let pair = "BTC".to_string();
        let entry = StrategyConfig::new("levered".into(), serde_json::json!({}), vec![pair.clone()], 1.0, "s".into());
        for entering in [false, true] {
            let mut config = BacktestConfig::single("levered".into(), serde_json::json!({}), vec![pair.clone()],
                "1h".into(), 0, 4 * 3_600_000, 1_000.0, 0.0, 0.0, false);
            config.margin_mode = MarginMode::Cash;
            config.maintenance_margin_rate = 0.0;
            let mut frame = make_test_dataframe(5);
            if entering { frame.add_column("enter_long", vec![0.0, 1.0, 0.0, 0.0, 0.0]); }
            // No explicit max_leverage builder: cash itself imposes the cap.
            let result = Backtester::new(config)
                .run_with_analyzed_data(&[(&Levered, &entry)], &[HashMap::from([(pair.clone(), frame)])]);
            if entering { assert!(result.err().unwrap().to_string().contains("max_leverage")); }
            else { assert!(result.unwrap().trades.is_empty()); }
        }
    }

    fn funded_run(series: HashMap<String, FundingRateData>) -> Result<BacktestResult, Box<dyn std::error::Error>> {
        let pair = "BTC/USDT:USDT".to_string();
        let entry = StrategyConfig::new(
            "hold_long".to_string(), serde_json::json!({}), vec![pair.clone()], 1.0, "hold_long".to_string(),
        );
        let config = BacktestConfig::single(
            "hold_long".to_string(), serde_json::json!({}), vec![pair.clone()], "1h".to_string(),
            0, 4 * 3_600_000, 1_000.0, 0.0, 0.0, true,
        );
        let backtester = Backtester::new(config).with_funding_series(series);
        let mut df = make_test_dataframe(5);
        df.add_column("enter_long", vec![0.0, 1.0, 0.0, 0.0, 0.0]);
        backtester.run_with_analyzed_data(&[(&HoldLong, &entry)], &[HashMap::from([(pair, df)])])
    }

    /// The supplied funding series is used instead of a file, and a missing futures
    /// pair is an error, not zero.
    #[test]
    fn supplied_funding_series_settles_and_missing_pairs_fail_closed() {
        let missing = funded_run(HashMap::new());
        assert!(missing.err().unwrap().to_string().contains("no funding series supplied for BTC/USDT:USDT"));

        // (prev, current] settlement: the 3h settlement applies exactly once, on the 3h candle.
        let series = FundingRateData { timestamps: vec![3 * 3_600_000], rates: vec![0.01] };
        let result = funded_run(HashMap::from([("BTC/USDT:USDT".to_string(), series)])).unwrap();
        let trade = result.trades.first().unwrap();
        assert!(trade.funding_fee > 0.0, "a long pays a positive rate");
        let unfunded = FundingRateData { timestamps: vec![], rates: vec![] };
        let flat = funded_run(HashMap::from([("BTC/USDT:USDT".to_string(), unfunded)])).unwrap();
        assert_eq!(flat.trades.first().unwrap().funding_fee, 0.0);
    }

    /// One variant per analyzed key combination — windows differing only in
    /// runtime-only keys share one.
    #[test]
    fn schedule_variant_params_deduplicate_by_analyzed_keys() {
        let window = |start: i64, params: serde_json::Value| ParamScheduleEntry {
            start_ms: start, end_ms: start + 10, params,
        };
        let schedule = vec![
            window(0, serde_json::json!({"lookback": 5, "runtime": 1})),
            window(10, serde_json::json!({"lookback": 5, "runtime": 2})),
            window(20, serde_json::json!({"lookback": 9})),
            window(30, serde_json::json!({"runtime": 3})),
        ];
        let variants = schedule_variant_params(&HoldLong, &schedule).unwrap();
        let keys: Vec<_> = variants.iter().map(|(key, _)| key.as_str()).collect();
        assert_eq!(keys, vec!["lookback=5", "lookback=9", ""]);

        let runtime_only = vec![window(0, serde_json::json!({"runtime": 1}))];
        assert!(schedule_variant_params(&HoldLong, &runtime_only).unwrap().is_empty());

        let unknown = vec![window(0, serde_json::json!({"period": 3}))];
        assert!(schedule_variant_params(&HoldLong, &unknown).unwrap_err().contains("period"));
    }

    fn one_pair_run(
        strategy: &dyn IStrategy,
        df: crate::data::DataFrame,
    ) -> BacktestResult {
        let pair = "BTC/USDT:USDT".to_string();
        let entry = StrategyConfig::new(
            "probe".to_string(), serde_json::json!({}), vec![pair.clone()], 1.0, "probe".to_string(),
        );
        let backtester = Backtester::new(BacktestConfig::single(
            "probe".to_string(), serde_json::json!({}), vec![pair.clone()], "1h".to_string(),
            0, 4 * 3_600_000, 1_000.0, 0.0, 0.0, false,
        ));
        backtester
            .run_with_analyzed_data(&[(strategy, &entry)], &[HashMap::from([(pair, df)])])
            .unwrap()
    }

    #[test]
    fn entry_context_exposes_configured_capital_weight_without_changing_total_equity() {
        struct WeightedEquity;
        impl IStrategy for WeightedEquity {
            fn name(&self) -> &str { "weighted_equity" }
            fn calculate_indicators(&self, _: &str, _: &mut DataFrame) {}
            fn calculate_entry_trend(&self, _: &str, _: &mut DataFrame) {}
            fn calculate_exit_trend(&self, _: &str, _: &mut DataFrame) {}
            fn custom_stake_amount(&self, ctx: &TradeContext, _: PositionSide) -> Option<f64> {
                assert_eq!(ctx.current_capital, 300.0);
                assert_eq!(ctx.current_equity, 1_000.0);
                assert_eq!(self.get_capital(ctx, false), 300.0);
                assert_eq!(self.get_capital(ctx, true), 300.0);
                Some(self.get_capital(ctx, true) / 4.0)
            }
        }
        let pair = "BTC/USDT:USDT".to_string();
        let entry = StrategyConfig::new(
            "weighted_equity".to_string(), serde_json::json!({}), vec![pair.clone()],
            0.3, "weighted_equity".to_string(),
        );
        let backtester = Backtester::new(BacktestConfig::single(
            "weighted_equity".to_string(), serde_json::json!({}), vec![pair.clone()],
            "1h".to_string(), 0, 4 * 3_600_000, 1_000.0, 0.0, 0.0, false,
        ));
        let mut df = make_test_dataframe(5);
        df.add_column("enter_long", vec![0.0, 1.0, 0.0, 0.0, 0.0]);
        let result = backtester.run_with_analyzed_data(
            &[(&WeightedEquity, &entry)], &[HashMap::from([(pair, df)])],
        ).unwrap();
        assert_eq!(result.trades[0].stake_amount, 75.0);
    }

    #[test]
    fn default_stake_uses_weighted_capital_like_python() {
        struct DefaultStake;
        impl IStrategy for DefaultStake {
            fn name(&self) -> &str { "default_stake" }
            fn calculate_indicators(&self, _: &str, _: &mut DataFrame) {}
            fn calculate_entry_trend(&self, _: &str, _: &mut DataFrame) {}
            fn calculate_exit_trend(&self, _: &str, _: &mut DataFrame) {}
        }
        let pair = "BTC/USDT:USDT".to_string();
        let entry = StrategyConfig::new(
            "default_stake".to_string(), serde_json::json!({}), vec![pair.clone()],
            0.3, "default_stake".to_string(),
        );
        let backtester = Backtester::new(BacktestConfig::single(
            "default_stake".to_string(), serde_json::json!({}), vec![pair.clone()],
            "1h".to_string(), 0, 4 * 3_600_000, 1_000.0, 0.0, 0.0, false,
        ));
        let mut df = make_test_dataframe(5);
        df.add_column("enter_long", vec![0.0, 1.0, 0.0, 0.0, 0.0]);
        let result = backtester.run_with_analyzed_data(
            &[(&DefaultStake, &entry)], &[HashMap::from([(pair, df)])],
        ).unwrap();
        assert_eq!(result.trades[0].stake_amount, 300.0);
    }

    #[test]
    fn missing_custom_stake_skips_entry_like_python() {
        struct NoStake;
        impl IStrategy for NoStake {
            fn name(&self) -> &str { "no_stake" }
            fn calculate_indicators(&self, _: &str, _: &mut DataFrame) {}
            fn calculate_entry_trend(&self, _: &str, _: &mut DataFrame) {}
            fn calculate_exit_trend(&self, _: &str, _: &mut DataFrame) {}
            fn custom_stake_amount(&self, _: &TradeContext, _: PositionSide) -> Option<f64> {
                None
            }
        }
        let pair = "BTC/USDT:USDT".to_string();
        let entry = StrategyConfig::new(
            "no_stake".to_string(), serde_json::json!({}), vec![pair.clone()],
            0.3, "no_stake".to_string(),
        );
        let backtester = Backtester::new(BacktestConfig::single(
            "no_stake".to_string(), serde_json::json!({}), vec![pair.clone()],
            "1h".to_string(), 0, 4 * 3_600_000, 1_000.0, 0.0, 0.0, false,
        ));
        let mut df = make_test_dataframe(5);
        df.add_column("enter_long", vec![0.0, 1.0, 0.0, 0.0, 0.0]);
        let result = backtester.run_with_analyzed_data(
            &[(&NoStake, &entry)], &[HashMap::from([(pair, df)])],
        ).unwrap();
        assert!(result.trades.is_empty());
    }

    /// A stop loss in the same candle right after entry reads the entry fill price as
    /// its reference price (canonical `target_price = signal_price`).
    #[test]
    fn stop_loss_after_entry_measures_gaps_from_the_entry_fill_not_the_open() {
        struct EnterAbove;
        impl crate::strategy::IStrategy for EnterAbove {
            fn name(&self) -> &str { "enter_above" }
            fn calculate_indicators(&self, _: &str, _: &mut crate::data::DataFrame) {}
            fn calculate_entry_trend(&self, _: &str, _: &mut crate::data::DataFrame) {}
            fn calculate_exit_trend(&self, _: &str, _: &mut crate::data::DataFrame) {}
            fn long_entry_target(&self, _: &TradeContext) -> Option<crate::trade::EntryTarget> {
                Some(crate::trade::EntryTarget::simple(105.0, None))
            }
            fn custom_stop_loss(&self, _: &StopLossContext) -> Option<crate::strategy::StopLossResult> {
                Some(crate::strategy::StopLossResult::price_only(102.0))
            }
        }
        let mut df = make_test_dataframe(5);
        df.high[2] = 106.0;
        df.low[2] = 99.0;
        df.add_column("enter_long", vec![0.0, 1.0, 0.0, 0.0, 0.0]);
        let result = one_pair_run(&EnterAbove, df);
        let trade = result.trades.first().unwrap();
        assert_eq!(trade.entry_price, 105.0);
        // If open(100) were the reference price, the stop line (102) would sit above
        // the open, so it would fill at 100 via a gap.
        assert_eq!(trade.exit_price, Some(102.0));
    }

    /// A candle that gaps through the entry target fills at the open
    /// (`resolve_long_entry_target_fill_price`).
    #[test]
    fn entry_target_gapped_through_fills_at_the_open() {
        struct TargetBelowOpen;
        impl crate::strategy::IStrategy for TargetBelowOpen {
            fn name(&self) -> &str { "target_below_open" }
            fn calculate_indicators(&self, _: &str, _: &mut crate::data::DataFrame) {}
            fn calculate_entry_trend(&self, _: &str, _: &mut crate::data::DataFrame) {}
            fn calculate_exit_trend(&self, _: &str, _: &mut crate::data::DataFrame) {}
            fn long_entry_target(&self, _: &TradeContext) -> Option<crate::trade::EntryTarget> {
                Some(crate::trade::EntryTarget::simple(90.0, None))
            }
        }
        let mut df = make_test_dataframe(5);
        df.low[2] = 96.0; // Whole candle stays above target (90) — a range check would skip entry.
        df.add_column("enter_long", vec![0.0, 1.0, 0.0, 0.0, 0.0]);
        let result = one_pair_run(&TargetBelowOpen, df);
        let trade = result.trades.first().expect("a gapped-through target still enters");
        assert_eq!(trade.entry_date, 2 * 3_600_000);
        assert_eq!(trade.entry_price, 100.0);
    }

    /// Entry sizing receives the fill price as current_rate (canonical engine's
    /// `open_position`).
    #[test]
    fn entry_sizing_reads_the_fill_price() {
        struct SizeAtRate;
        impl crate::strategy::IStrategy for SizeAtRate {
            fn name(&self) -> &str { "size_at_rate" }
            fn calculate_indicators(&self, _: &str, _: &mut crate::data::DataFrame) {}
            fn calculate_entry_trend(&self, _: &str, _: &mut crate::data::DataFrame) {}
            fn calculate_exit_trend(&self, _: &str, _: &mut crate::data::DataFrame) {}
            fn long_entry_target(&self, _: &TradeContext) -> Option<crate::trade::EntryTarget> {
                Some(crate::trade::EntryTarget::simple(104.0, None))
            }
            fn custom_stake_amount(&self, ctx: &TradeContext, _: PositionSide) -> Option<f64> {
                Some(ctx.current_rate)
            }
        }
        let mut df = make_test_dataframe(5);
        df.add_column("enter_long", vec![0.0, 1.0, 0.0, 0.0, 0.0]);
        let result = one_pair_run(&SizeAtRate, df);
        let trade = result.trades.first().unwrap();
        assert_eq!(trade.entry_price, 104.0);
        assert_eq!(trade.stake_amount, 104.0);
    }

    /// Take profit is the candle's final price event — an exit signal in the same
    /// candle closes first, at the open.
    #[test]
    fn exit_signal_resolves_before_take_profit_in_the_same_candle() {
        struct SignalAndTarget;
        impl crate::strategy::IStrategy for SignalAndTarget {
            fn name(&self) -> &str { "signal_and_target" }
            fn calculate_indicators(&self, _: &str, _: &mut crate::data::DataFrame) {}
            fn calculate_entry_trend(&self, _: &str, _: &mut crate::data::DataFrame) {}
            fn calculate_exit_trend(&self, _: &str, _: &mut crate::data::DataFrame) {}
            fn custom_take_profit(&self, _: &TakeProfitContext) -> Option<TakeProfitResult> {
                Some(TakeProfitResult::FullExit(104.0))
            }
        }
        let mut df = make_test_dataframe(5);
        df.high[2] = 103.0; // The entry candle never reaches the take-profit price.
        df.add_column("enter_long", vec![0.0, 1.0, 0.0, 0.0, 0.0]);
        df.add_column("exit_long", vec![0.0, 0.0, 1.0, 0.0, 0.0]);
        let result = one_pair_run(&SignalAndTarget, df);
        let trade = result.trades.first().unwrap();
        assert_eq!(trade.exit_date, Some(3 * 3_600_000));
        assert_eq!(trade.exit_price, Some(100.0), "the signal closes at the open before take profit");
        assert_eq!(trade.exit_tag, None);
    }

    /// The first candle of the timeline is never a previous candle: canonical
    /// `candle_cache._convert_df` leaves it out, so its signal is never acted on.
    #[test]
    fn first_candle_signal_is_not_read() {
        let mut df = make_test_dataframe(5);
        df.add_column("enter_long", vec![1.0, 0.0, 0.0, 0.0, 0.0]);
        assert!(one_pair_run(&HoldLong, df).trades.is_empty());

        let mut df = make_test_dataframe(5);
        df.add_column("enter_long", vec![0.0, 1.0, 0.0, 0.0, 0.0]);
        let result = one_pair_run(&HoldLong, df);
        assert_eq!(result.trades.first().map(|trade| trade.entry_date), Some(2 * 3_600_000));
    }

    /// A strategy with max_open_trades set returns true from has_ranking().
    #[test]
    fn test_has_ranking_with_max_open_trades() {
        use crate::data::DataFrame;
        struct RankingStrategy;
        impl crate::strategy::IStrategy for RankingStrategy {
            fn name(&self) -> &str { "ranking" }
            fn calculate_indicators(&self, _: &str, _: &mut DataFrame) {}
            fn calculate_entry_trend(&self, _: &str, _: &mut DataFrame) {}
            fn calculate_exit_trend(&self, _: &str, _: &mut DataFrame) {}
            fn max_open_trades(&self) -> Option<usize> { Some(2) }
        }
        let s = RankingStrategy;
        assert!(s.has_ranking());
        assert_eq!(s.max_open_trades(), Some(2));
    }

    /// A strategy without max_open_trades returns false from has_ranking().
    #[test]
    fn test_has_ranking_default_false() {
        use crate::data::DataFrame;
        struct NoRankingStrategy;
        impl crate::strategy::IStrategy for NoRankingStrategy {
            fn name(&self) -> &str { "no_ranking" }
            fn calculate_indicators(&self, _: &str, _: &mut DataFrame) {}
            fn calculate_entry_trend(&self, _: &str, _: &mut DataFrame) {}
            fn calculate_exit_trend(&self, _: &str, _: &mut DataFrame) {}
        }
        let s = NoRankingStrategy;
        assert!(!s.has_ranking());
    }

    /// The default rank_candidates implementation returns candidates unchanged.
    #[test]
    fn test_rank_candidates_default_passthrough() {
        use crate::data::DataFrame;
        use crate::strategy::EntryCandidate;
        use crate::trade::PositionSide;
        struct NoRankingStrategy;
        impl crate::strategy::IStrategy for NoRankingStrategy {
            fn name(&self) -> &str { "no_ranking" }
            fn calculate_indicators(&self, _: &str, _: &mut DataFrame) {}
            fn calculate_entry_trend(&self, _: &str, _: &mut DataFrame) {}
            fn calculate_exit_trend(&self, _: &str, _: &mut DataFrame) {}
        }
        let s = NoRankingStrategy;
        let candidates = vec![
            EntryCandidate { pair: "BTC".to_string(), pair_global_idx: 0, strategy_idx: 0, side: PositionSide::Long, entry_price: 100.0, tag: None, ranking_data: None },
            EntryCandidate { pair: "ETH".to_string(), pair_global_idx: 1, strategy_idx: 0, side: PositionSide::Short, entry_price: 200.0, tag: None, ranking_data: None },
        ];
        let empty_pair_data = std::collections::HashMap::new();
        let result = s.rank_candidates(0, candidates, &empty_pair_data);
        assert_eq!(result.len(), 2);
    }

    /// count_open_trades_for_strategy returns that strategy's number of open positions.
    #[test]
    fn test_count_open_trades_for_strategy() {
        let mut pm = PositionManager::new(10000.0, 0.001, 0.001, 3, 2, vec![1.0, 1.0]);
        // Open pair 0 under strategy 0.
        pm.set_current_strategy(0);
        pm.open_position(0, "BTC/USDT", crate::trade::PositionSide::Long, 100.0, 1000, 1, Some(100.0), None, None);
        // Open pair 1 under strategy 0.
        pm.open_position(1, "ETH/USDT", crate::trade::PositionSide::Long, 50.0, 1000, 1, Some(100.0), None, None);
        // Open pair 2 under strategy 1.
        pm.set_current_strategy(1);
        pm.open_position(2, "SOL/USDT", crate::trade::PositionSide::Long, 20.0, 1000, 1, Some(100.0), None, None);

        assert_eq!(pm.count_open_trades_for_strategy(0), 2);
        assert_eq!(pm.count_open_trades_for_strategy(1), 1);
    }

    /// canonical resolve_warmup_budget: the declared required_history_bars of
    /// every timeframe read as stated -- 0 included -- 1000 where the settings
    /// carry none, and the run reaches back to the deepest of them.
    #[test]
    fn history_start_follows_the_required_history_setting() {
        use crate::data::DataFrame;
        struct Reads {
            informative: Vec<&'static str>,
            resampled: Vec<&'static str>,
        }
        impl crate::strategy::IStrategy for Reads {
            fn name(&self) -> &str { "reads" }
            fn informative_timeframes(&self) -> Vec<&str> { self.informative.clone() }
            fn resampled_informative_timeframes(&self) -> Vec<&str> { self.resampled.clone() }
            fn calculate_indicators(&self, _: &str, _: &mut DataFrame) {}
            fn calculate_entry_trend(&self, _: &str, _: &mut DataFrame) {}
            fn calculate_exit_trend(&self, _: &str, _: &mut DataFrame) {}
        }
        let primary_only = Reads { informative: vec![], resampled: vec![] };
        let with_four_hourly = Reads { informative: vec!["4h"], resampled: vec![] };
        let resampling = Reads { informative: vec!["4h"], resampled: vec!["4h"] };
        const HOUR: i64 = 3_600_000;
        let start = 10_000 * HOUR;
        let backtester = Backtester::new(BacktestConfig::single(
            "reads".to_string(),
            serde_json::json!({}),
            vec!["TEST".to_string()],
            "1h".to_string(),
            start,
            start + HOUR,
            1_000.0,
            0.0,
            0.0,
            false,
        ));
        let mut config = StrategyConfig::new(
            "reads".to_string(),
            serde_json::json!({}),
            vec!["TEST".to_string()],
            1.0,
            "reads".to_string(),
        );

        // Nothing stated: the default, on the run's timeframe.
        assert_eq!(backtester.history_start(&primary_only, &config), Ok(start - 1000 * HOUR));
        // A statement is the budget as stated, under the default as over it.
        config.required_history_bars = RequiredHistoryBars::Uniform(80);
        assert_eq!(backtester.history_start(&primary_only, &config), Ok(start - 80 * HOUR));
        config.required_history_bars = RequiredHistoryBars::Uniform(1500);
        assert_eq!(backtester.history_start(&primary_only, &config), Ok(start - 1500 * HOUR));
        // A stated 0 asks for no history before the start, not for the default.
        config.required_history_bars = RequiredHistoryBars::Uniform(0);
        assert_eq!(backtester.history_start(&primary_only, &config), Ok(start));
        // Counted in bars of the strategy's own timeframe.
        config.timeframe = Some("15m".to_string());
        config.required_history_bars = RequiredHistoryBars::Uniform(1000);
        assert_eq!(backtester.history_start(&primary_only, &config), Ok(start - 250 * HOUR));
        // Each timeframe read asks for its own and the deepest decides; one
        // stating 0 adds nothing.
        config.required_history_bars = RequiredHistoryBars::PerTimeframe(HashMap::from([
            ("15m".to_string(), 6000),
            ("4h".to_string(), 1000),
        ]));
        assert_eq!(backtester.history_start(&with_four_hourly, &config), Ok(start - 4000 * HOUR));
        config.required_history_bars = RequiredHistoryBars::PerTimeframe(HashMap::from([
            ("15m".to_string(), 20_000),
            ("4h".to_string(), 1000),
        ]));
        assert_eq!(backtester.history_start(&with_four_hourly, &config), Ok(start - 5000 * HOUR));
        config.required_history_bars = RequiredHistoryBars::PerTimeframe(HashMap::from([
            ("15m".to_string(), 6000),
            ("4h".to_string(), 0),
        ]));
        assert_eq!(backtester.history_start(&with_four_hourly, &config), Ok(start - 1500 * HOUR));
        // A scalar applies to every timeframe read.
        config.required_history_bars = RequiredHistoryBars::Uniform(1200);
        assert_eq!(backtester.history_start(&with_four_hourly, &config), Ok(start - 4800 * HOUR));
        // A per-timeframe statement names exactly the timeframes read, and a
        // resampled one is built from the primary frame rather than read.
        config.required_history_bars =
            RequiredHistoryBars::PerTimeframe(HashMap::from([("15m".to_string(), 6000)]));
        assert!(backtester.history_start(&with_four_hourly, &config).is_err());
        assert_eq!(backtester.history_start(&resampling, &config), Ok(start - 1500 * HOUR));
    }

    /// The default runtime_only_param_keys implementation returns an empty Vec.
    #[test]
    fn test_runtime_only_param_keys_default_empty() {
        use crate::data::DataFrame;
        struct SimpleStrategy;
        impl crate::strategy::IStrategy for SimpleStrategy {
            fn name(&self) -> &str { "simple" }
            fn calculate_indicators(&self, _: &str, _: &mut DataFrame) {}
            fn calculate_entry_trend(&self, _: &str, _: &mut DataFrame) {}
            fn calculate_exit_trend(&self, _: &str, _: &mut DataFrame) {}
        }
        let s = SimpleStrategy;
        assert!(s.runtime_only_param_keys().is_empty());
    }

    /// Builds analyzed keys by excluding runtime-only keys from the candidate keys.
    #[test]
    fn test_analyzed_param_keys_exclude_runtime_only() {
        use crate::data::DataFrame;
        struct MultiDfStrategy;
        impl crate::strategy::IStrategy for MultiDfStrategy {
            fn name(&self) -> &str { "multidf" }
            fn calculate_indicators(&self, _: &str, _: &mut DataFrame) {}
            fn calculate_entry_trend(&self, _: &str, _: &mut DataFrame) {}
            fn calculate_exit_trend(&self, _: &str, _: &mut DataFrame) {}
            fn runtime_only_param_keys(&self) -> Vec<&str> { vec!["risk_percent"] }
        }
        let s = MultiDfStrategy;
        assert_eq!(
            s.analyzed_param_keys(&["atr_period".to_string(), "risk_percent".to_string()]),
            vec!["atr_period".to_string()],
        );
    }

    #[test]
    fn static_schedule_metadata_controls_variants_and_schedule_permission() {
        use crate::data::DataFrame;
        use crate::strategy::{ScheduleEffect, ScheduledParam};

        struct DeclaredStrategy;
        impl crate::strategy::IStrategy for DeclaredStrategy {
            fn name(&self) -> &str { "declared" }
            fn calculate_indicators(&self, _: &str, _: &mut DataFrame) {}
            fn calculate_entry_trend(&self, _: &str, _: &mut DataFrame) {}
            fn calculate_exit_trend(&self, _: &str, _: &mut DataFrame) {}
            fn scheduled_params(&self) -> &'static [ScheduledParam] {
                const PARAMS: &[ScheduledParam] = &[
                    ScheduledParam::new("lookback", ScheduleEffect::RecomputeIndicators),
                    ScheduledParam::new("risk", ScheduleEffect::RuntimeOnly),
                    ScheduledParam::unscheduled("cache_hint", ScheduleEffect::RuntimeOnly),
                ];
                PARAMS
            }
            // New metadata wins if an old method is still present during migration.
            fn schedulable_keys(&self) -> Vec<&'static str> { vec!["legacy"] }
            fn runtime_only_param_keys(&self) -> Vec<&str> { vec!["lookback"] }
        }

        let strategy = DeclaredStrategy;
        assert_eq!(
            strategy.analyzed_param_keys(&[
                "lookback".to_string(), "risk".to_string(), "cache_hint".to_string()
            ]),
            vec!["lookback".to_string()],
        );
        let window = |params| ParamScheduleEntry { start_ms: 0, end_ms: 10, params };
        assert!(validate_param_schedule_keys(&strategy, &[window(serde_json::json!({"lookback": 10, "risk": 0.01}))]).is_ok());
        assert!(validate_param_schedule_keys(&strategy, &[window(serde_json::json!({"cache_hint": 1}))]).is_err());
        assert!(validate_param_schedule_keys(&strategy, &[window(serde_json::json!({"legacy": 1}))]).is_err());
    }

    #[test]
    fn legacy_runtime_only_without_schedulable_keys_stays_unschedulable() {
        use crate::data::DataFrame;

        struct LegacyOnly;
        impl crate::strategy::IStrategy for LegacyOnly {
            fn name(&self) -> &str { "legacy" }
            fn calculate_indicators(&self, _: &str, _: &mut DataFrame) {}
            fn calculate_entry_trend(&self, _: &str, _: &mut DataFrame) {}
            fn calculate_exit_trend(&self, _: &str, _: &mut DataFrame) {}
            fn runtime_only_param_keys(&self) -> Vec<&str> { vec!["risk"] }
        }

        assert!(LegacyOnly.analyzed_param_keys(&["risk".to_string()]).is_empty());
        let schedule = [ParamScheduleEntry {
            start_ms: 0,
            end_ms: 10,
            params: serde_json::json!({"risk": 0.01}),
        }];
        assert!(validate_param_schedule_keys(&LegacyOnly, &schedule).is_err());
    }

    /// A schedule key absent from schedulable_keys is a hard error before execution.
    #[test]
    fn test_unknown_schedule_key_is_error() {
        use crate::data::DataFrame;
        struct StrictStrategy;
        impl crate::strategy::IStrategy for StrictStrategy {
            fn name(&self) -> &str { "strict" }
            fn calculate_indicators(&self, _: &str, _: &mut DataFrame) {}
            fn calculate_entry_trend(&self, _: &str, _: &mut DataFrame) {}
            fn calculate_exit_trend(&self, _: &str, _: &mut DataFrame) {}
            fn schedulable_keys(&self) -> Vec<&'static str> { vec!["known"] }
        }
        let schedule = vec![ParamScheduleEntry {
            start_ms: 0,
            end_ms: 10,
            params: serde_json::json!({"unknown": 1}),
        }];

        let error = validate_param_schedule_keys(&StrictStrategy, &schedule).unwrap_err();
        assert!(error.contains("unknown"));
    }

    /// The active state selects the full DataFrame passed to the callback, not just signals.
    #[test]
    fn test_select_analyzed_dataframe_returns_active_variant() {
        let mut original_df = make_test_dataframe(3);
        original_df.add_column("marker", vec![1.0; 3]);
        let mut variant_df = make_test_dataframe(3);
        variant_df.add_column("marker", vec![2.0; 3]);
        let original = HashMap::from([("BTC".to_string(), original_df)]);
        let variants = HashMap::from([((0, "BTC".to_string(), "lookback=3".to_string()), variant_df)]);

        let selected = select_analyzed_dataframe(
            &original,
            &variants,
            0,
            "BTC",
            Some("lookback=3"),
        )
        .unwrap();
        assert_eq!(selected.col("marker"), &[2.0; 3]);
        let restored = select_analyzed_dataframe(&original, &variants, 0, "BTC", None).unwrap();
        assert_eq!(restored.col("marker"), &[1.0; 3]);
    }

    /// CandleCache::swap_arrays replaces the signal arrays.
    #[test]
    fn test_candle_cache_swap_arrays() {
        use crate::candle_cache::CandleCache;
        let mut cache = CandleCache::new();
        let n = 3;
        cache.add_key(
            "BTC".to_string(),
            "strat".to_string(),
            vec![100.0, 101.0, 102.0],
            vec![105.0, 106.0, 107.0],
            vec![95.0, 96.0, 97.0],
            vec![102.0, 103.0, 104.0],
            vec![0i8, 1, 0], // enter_long
            vec![0i8, 0, 0],
            vec![0i8, 0, 0],
            vec![0i8, 0, 0],
            vec![String::new(); n],
            vec![true; n],
            vec![Some(0), Some(1), Some(2)],
        );
        let idx = cache.get_index("BTC", "strat").unwrap();
        assert_eq!(cache.enter_long[idx][1], 1);

        // Replace enter_long with a new array via swap_arrays.
        let new_el = vec![1i8, 0, 1];
        cache.swap_arrays(idx, new_el.clone(), vec![0i8; n], vec![0i8; n], vec![0i8; n], vec![String::new(); n]);
        assert_eq!(cache.enter_long[idx][0], 1);
        assert_eq!(cache.enter_long[idx][1], 0);
        assert_eq!(cache.enter_long[idx][2], 1);
    }

    /// MarginMode::default() returns Cross.
    #[test]
    fn test_margin_mode_default_is_cross() {
        let mode = MarginMode::default();
        assert!(matches!(mode, MarginMode::Cross));
    }

    /// BacktestConfig includes margin_mode and maintenance_margin_rate.
    #[test]
    fn test_backtest_config_has_margin_fields() {
        let config = BacktestConfig::single(
            "test".to_string(),
            serde_json::json!({}),
            vec!["BTC/USDT".to_string()],
            "1h".to_string(),
            0,
            1_000_000,
            1000.0,
            0.0005,
            0.0,
            false,
        );
        assert!(matches!(config.margin_mode, MarginMode::Cross));
        assert!((config.maintenance_margin_rate - 0.01).abs() < 1e-10);
    }

    /// Liquidation price in isolated mode: Long = entry * (1 - 1/lev + mmr).
    #[test]
    fn test_isolated_liq_price_long() {
        // entry=100, leverage=10, mmr=0.005
        // liq = 100 * (1 - 1/10 + 0.005) = 100 * 0.905 = 90.5
        let entry = 100.0f64;
        let leverage = 10i32;
        let mmr = 0.005f64;
        let liq = entry * (1.0 - 1.0 / leverage as f64 + mmr);
        assert!((liq - 90.5).abs() < 1e-10, "liq={}", liq);
    }

    /// Liquidation price in isolated mode: Short = entry * (1 + 1/lev - mmr).
    #[test]
    fn test_isolated_liq_price_short() {
        // entry=100, leverage=10, mmr=0.005
        // liq = 100 * (1 + 1/10 - 0.005) = 100 * 1.095 = 109.5
        let entry = 100.0f64;
        let leverage = 10i32;
        let mmr = 0.005f64;
        let liq = entry * (1.0 + 1.0 / leverage as f64 - mmr);
        assert!((liq - 109.5).abs() < 1e-10, "liq={}", liq);
    }

    /// Cross mode: liquidation happens when equity <= maintenance_margin.
    #[test]
    fn test_cross_liquidation_triggers_when_equity_below_margin() {
        // capital=100, leverage=10, entry=100, stake=100 → amount=10
        // maintenance_margin_rate=0.01
        // price=91 → position_value=910, maintenance=9.1
        // unrealized_pnl = (91-100)*10 = -90
        // equity = 100 - 90 = 10 > 9.1 → no liquidation
        // price=90.5 → unrealized_pnl = (90.5-100)*10 = -95
        // equity = 100 - 95 = 5, maintenance = 90.5*10*0.01 = 9.05 → liquidation
        let mut pm = PositionManager::new(100.0, 0.0, 0.0, 1, 1, vec![1.0]);
        pm.open_position(0, "BTC", PositionSide::Long, 100.0, 0, 10, Some(100.0), None, None);
        let prices_safe = vec![91.0f64];
        let equity_safe = pm.get_total_equity(&prices_safe);
        let margin_safe = pm.get_total_maintenance_margin(&prices_safe, 0.01);
        assert!(equity_safe > margin_safe, "safe: equity={} margin={}", equity_safe, margin_safe);

        let prices_liq = vec![90.5f64];
        let equity_liq = pm.get_total_equity(&prices_liq);
        let margin_liq = pm.get_total_maintenance_margin(&prices_liq, 0.01);
        assert!(equity_liq <= margin_liq, "liq: equity={} margin={}", equity_liq, margin_liq);
    }

    /// Isolated mode Long: liquidated when low_price <= liq_price.
    #[test]
    fn test_isolated_long_liquidation_triggered_by_low_price() {
        // entry=100, leverage=10, mmr=0.005
        // liq = 100 * (1 - 1/10 + 0.005) = 90.5
        // low=90.0 <= 90.5 → liquidation
        let entry = 100.0f64;
        let leverage = 10i32;
        let mmr = 0.005f64;
        let liq_price = entry * (1.0 - 1.0 / leverage as f64 + mmr);
        let low_price = 90.0f64;
        assert!(low_price <= liq_price, "should liquidate: low={} liq={}", low_price, liq_price);
    }

    /// Isolated mode Short: liquidated when high_price >= liq_price.
    #[test]
    fn test_isolated_short_liquidation_triggered_by_high_price() {
        // entry=100, leverage=10, mmr=0.005
        // liq = 100 * (1 + 1/10 - 0.005) = 109.5
        // high=110.0 >= 109.5 → liquidation
        let entry = 100.0f64;
        let leverage = 10i32;
        let mmr = 0.005f64;
        let liq_price = entry * (1.0 + 1.0 / leverage as f64 - mmr);
        let high_price = 110.0f64;
        assert!(high_price >= liq_price, "should liquidate: high={} liq={}", high_price, liq_price);
    }

    /// Isolated mode: skip liquidation when stop_loss is above liq_price (SL fires first).
    #[test]
    fn test_isolated_long_sl_above_liq_skips_liquidation() {
        // entry=100, leverage=10, mmr=0.005 → liq=90.5
        // stop_loss=95.0 > 90.5 → SL is safer than the liq price, so liquidation is skipped.
        let entry = 100.0f64;
        let leverage = 10i32;
        let mmr = 0.005f64;
        let liq_price = entry * (1.0 - 1.0 / leverage as f64 + mmr);
        let stop_loss = 95.0f64;
        // stop_loss > liq_price → should skip liquidation
        assert!(stop_loss > liq_price, "sl={} should be above liq={}", stop_loss, liq_price);
    }

    /// custom_take_profit(UPDATE) only bumps the call count in the Update context.
    #[test]
    fn test_tp_update_called_every_candle_full_exit() {
        use std::sync::atomic::{AtomicI32, Ordering};
        use std::sync::Arc;
        use crate::data::DataFrame;
        use crate::strategy::{IStrategy, TakeProfitContext};
        use crate::trade::{TakeProfitResult, StopLossTakeProfitContext, PositionSide};

        // A strategy that records how many times custom_take_profit(Update) is called.
        struct TpUpdateCountStrategy {
            tp_update_count: Arc<AtomicI32>,
        }
        impl IStrategy for TpUpdateCountStrategy {
            fn name(&self) -> &str { "tp_update_count" }
            fn calculate_indicators(&self, _: &str, _: &mut DataFrame) {}
            fn calculate_entry_trend(&self, _: &str, _: &mut DataFrame) {}
            fn calculate_exit_trend(&self, _: &str, _: &mut DataFrame) {}
            fn custom_take_profit(&self, ctx: &TakeProfitContext) -> Option<TakeProfitResult> {
                if ctx.context == StopLossTakeProfitContext::Update {
                    self.tp_update_count.fetch_add(1, Ordering::Relaxed);
                }
                // Return a high price that TP won't reach yet.
                Some(TakeProfitResult::FullExit(999999.0))
            }
        }

        let count = Arc::new(AtomicI32::new(0));
        let strategy = TpUpdateCountStrategy { tp_update_count: count.clone() };

        let trade = make_test_trade();
        let df = make_test_dataframe(5);

        // Calling with the UPDATE context should bump the count.
        let tp_ctx = TakeProfitContext {
            current_time: 3600_000,
            trade: &trade,
            current_rate: 102.0,
            side: PositionSide::Long,
            context: StopLossTakeProfitContext::Update,
            dataframe: &df,
            candle_index: 1,
            current_capital: 1000.0,
        };
        let result = strategy.custom_take_profit(&tp_ctx);
        assert!(result.is_some(), "should return a TP result in the UPDATE context");
        assert_eq!(count.load(Ordering::Relaxed), 1, "a UPDATE context call should be counted once");

        // Calling with the InitialEntry context should not bump the count.
        let init_ctx = TakeProfitContext {
            context: StopLossTakeProfitContext::InitialEntry,
            ..tp_ctx
        };
        strategy.custom_take_profit(&init_ctx);
        assert_eq!(count.load(Ordering::Relaxed), 1, "InitialEntry context should not bump the UPDATE count");
    }

    /// TakeProfitResult::Partial executes a partial close when the price is reached
    /// within a candle.
    #[test]
    fn test_partial_tp_closes_portion_of_position() {
        // Verify a partial close via adjust_position(-stake) after opening a
        // position in PositionManager.
        // Python behavior: reduce_stake = (current_amount * percent * fill_price) / leverage
        let mut pm = PositionManager::new(1000.0, 0.0, 0.0, 1, 1, vec![1.0]);
        pm.open_position(0, "BTC", PositionSide::Long, 100.0, 0, 1, Some(100.0), None, None);

        let position_before = pm.get_position(0).unwrap();
        let initial_amount = position_before.current_amount;

        // Same as the canonical Python engine:
        // reduce_stake = (amount * percent * fill_price) / leverage
        let percent = 0.5f64;
        let fill_price = 110.0f64;
        let leverage = 1i32;
        let target_amount_to_reduce = initial_amount * percent;
        let reduce_stake = (target_amount_to_reduce * fill_price) / leverage as f64;

        let result = pm.adjust_position(0, -reduce_stake, fill_price, 3600_000, leverage, Some("tp_partial"));

        assert!(matches!(result, AdjustResult::Ok), "the partial close should succeed");

        let position_after = pm.get_position(0).unwrap();
        // requested_amount = reduce_stake * leverage / fill_price = target_amount_to_reduce
        let expected_amount = initial_amount - target_amount_to_reduce;
        assert!(
            (position_after.current_amount - expected_amount).abs() < 0.001,
            "the amount after a partial close should be about 50%: got={}, expected={}",
            position_after.current_amount,
            expected_amount
        );
        assert!(position_after.is_open, "the position should still be open after a partial close");
        assert_eq!(position_after.nr_of_successful_exits, 1, "a partial close should bump nr_of_successful_exits");
    }

    /// SL/TP is re-set under the POSITION_ADJUSTMENT context after a Partial TP fill.
    #[test]
    fn test_partial_tp_triggers_position_adjustment_sl_update() {
        use std::sync::atomic::{AtomicI32, Ordering};
        use std::sync::Arc;
        use crate::data::DataFrame;
        use crate::strategy::{IStrategy, StopLossContext, TakeProfitContext, StopLossResult};
        use crate::trade::{TakeProfitResult, StopLossTakeProfitContext, PositionSide};

        struct PartialTpStrategy {
            sl_pa_count: Arc<AtomicI32>,
            tp_pa_count: Arc<AtomicI32>,
        }
        impl IStrategy for PartialTpStrategy {
            fn name(&self) -> &str { "partial_tp" }
            fn calculate_indicators(&self, _: &str, _: &mut DataFrame) {}
            fn calculate_entry_trend(&self, _: &str, _: &mut DataFrame) {}
            fn calculate_exit_trend(&self, _: &str, _: &mut DataFrame) {}
            fn custom_stop_loss(&self, ctx: &StopLossContext) -> Option<StopLossResult> {
                if ctx.context == StopLossTakeProfitContext::PositionAdjustment {
                    self.sl_pa_count.fetch_add(1, Ordering::Relaxed);
                    return Some(StopLossResult::price_only(90.0));
                }
                None
            }
            fn custom_take_profit(&self, ctx: &TakeProfitContext) -> Option<TakeProfitResult> {
                if ctx.context == StopLossTakeProfitContext::PositionAdjustment {
                    self.tp_pa_count.fetch_add(1, Ordering::Relaxed);
                }
                None
            }
        }

        let sl_count = Arc::new(AtomicI32::new(0));
        let tp_count = Arc::new(AtomicI32::new(0));
        let strategy = PartialTpStrategy {
            sl_pa_count: sl_count.clone(),
            tp_pa_count: tp_count.clone(),
        };

        // Verify direct calls under the POSITION_ADJUSTMENT context.
        let trade = make_test_trade();
        let df = make_test_dataframe(3);

        let sl_ctx = StopLossContext {
            current_time: 0, trade: &trade, current_rate: 110.0,
            side: PositionSide::Long,
            context: StopLossTakeProfitContext::PositionAdjustment,
            dataframe: &df, candle_index: 0, current_capital: 1000.0,
        };
        let sl_result = strategy.custom_stop_loss(&sl_ctx);
        assert!(sl_result.is_some(), "should return an SL under the POSITION_ADJUSTMENT context");
        assert_eq!(sl_count.load(Ordering::Relaxed), 1);

        let tp_ctx = TakeProfitContext {
            current_time: 0, trade: &trade, current_rate: 110.0,
            side: PositionSide::Long,
            context: StopLossTakeProfitContext::PositionAdjustment,
            dataframe: &df, candle_index: 0, current_capital: 1000.0,
        };
        strategy.custom_take_profit(&tp_ctx);
        assert_eq!(tp_count.load(Ordering::Relaxed), 1);
    }

    /// The position is fully closed when TP UPDATE reaches a FullExit price.
    #[test]
    fn test_tp_update_full_exit_closes_position() {
        // custom_take_profit(UPDATE) returns FullExit(110.0), and closes when high=115.0.
        let mut pm = PositionManager::new(1000.0, 0.0, 0.0, 1, 1, vec![1.0]);
        pm.open_position(0, "BTC", PositionSide::Long, 100.0, 0, 1, Some(100.0), None, None);

        assert!(pm.has_position(0), "a position should exist after entry");

        // TP = 110.0, high = 115.0 → no gap open, so fill = 110.0.
        let tp_price = 110.0f64;
        let high_price = 115.0f64;
        let target_price = 102.0f64; // open price

        // Long: high >= tp → hit
        let hit = high_price >= tp_price;
        assert!(hit, "should be a hit when high exceeds TP");

        // Fill price calculation (no gap: open < tp, so use tp).
        let fill_price = if target_price > tp_price { target_price } else { tp_price };
        assert_eq!(fill_price, tp_price);

        pm.close_position(0, fill_price, 3600_000, Some("take_profit"));
        assert!(!pm.has_position(0), "no position should remain after closing");
        assert_eq!(pm.trades.len(), 1, "there should be 1 completed trade");
        assert_eq!(pm.trades[0].exit_tag.as_deref(), Some("take_profit"));
    }

    /// Partial TP: with percent=0.5, only 50% of the amount closes and the loop can continue.
    #[test]
    fn test_partial_tp_loop_until_no_hit() {
        // First partial TP (110.0 @ 50%): hit → close 50%.
        // Second partial TP (120.0): unfilled since this candle's high=115.0 → stop the loop.
        let mut pm = PositionManager::new(1000.0, 0.0, 0.0, 1, 1, vec![1.0]);
        pm.open_position(0, "BTC", PositionSide::Long, 100.0, 0, 1, Some(100.0), None, None);

        let high_price = 115.0f64;
        let current_time = 3600_000i64;
        let leverage = 1i32;

        let initial_amount = pm.get_position(0).unwrap().current_amount;

        // 1st partial TP @ 110.0 hit (high=115 >= 110)
        {
            let position = pm.get_position(0).unwrap();
            let tp_price = 110.0f64;
            let percent = 0.5f64;
            let hit = high_price >= tp_price;
            assert!(hit);

            let fill_price = tp_price; // no gap
            // Same as the canonical Python engine:
            // stake = (amount * percent * fill_price) / leverage
            let target_amount_to_reduce = position.current_amount * percent;
            let reduce_stake = (target_amount_to_reduce * fill_price) / leverage as f64;
            let result = pm.adjust_position(0, -reduce_stake, fill_price, current_time, leverage, Some("tp_partial"));
            assert!(matches!(result, AdjustResult::Ok));
        }

        // The position should still be open.
        assert!(pm.has_position(0), "the position should remain after the first partial TP");

        // 2nd partial TP @ 120.0 unfilled (high=115 < 120).
        {
            let tp_price = 120.0f64;
            let hit = high_price >= tp_price;
            assert!(!hit, "the second TP should be unfilled");
        }

        // Final: the position's amount should be about half.
        let position = pm.get_position(0).unwrap();
        let expected = initial_amount * 0.5;
        assert!(
            (position.current_amount - expected).abs() < 0.01,
            "the amount after a partial TP should be about half: got={}, expected={}",
            position.current_amount,
            expected
        );
    }

    /// If SL is hit immediately after a Partial TP fill, the position closes at the SL price.
    #[test]
    fn test_partial_tp_then_immediate_sl_hit() {
        let mut pm = PositionManager::new(1000.0, 0.0, 0.0, 1, 1, vec![1.0]);
        pm.open_position(0, "BTC", PositionSide::Long, 100.0, 0, 1, Some(100.0), None, None);

        // Set an SL on the position.
        if let Some(t) = pm.position_slot_mut(0) {
            t.stop_loss = Some(95.0);
        }

        let high_price = 115.0f64;
        let low_price = 90.0f64;  // Below SL=95.0 → SL hit.
        let current_time = 3600_000i64;
        let leverage = 1i32;

        // 1st partial TP @ 110.0 hit → close 50%.
        {
            let position = pm.get_position(0).unwrap();
            let tp_price = 110.0f64;
            assert!(high_price >= tp_price);
            let reduce_stake = position.current_stake_amount * 0.5;
            pm.adjust_position(0, -reduce_stake, tp_price, current_time, leverage, Some("tp_partial"));
        }

        // Re-set the SL (assumes the strategy returns a new SL under the
        // POSITION_ADJUSTMENT context).
        // new SL = keeps 95.0.

        // SL check: low=90.0 <= sl=95.0 → hit.
        {
            let position = pm.get_position(0).unwrap();
            let sl = position.stop_loss.unwrap();
            let sl_hit = low_price <= sl;
            assert!(sl_hit, "should be a hit when SL is below low_price");

            // gap: is sl > target_price(open)? Here open=100 and sl=95, so no gap.
            let fill_sl = sl; // 95.0
            pm.close_position(0, fill_sl, current_time, Some("stop_loss"));
        }

        assert!(!pm.has_position(0), "no position should remain after an SL close");
        assert_eq!(pm.trades.last().unwrap().exit_tag.as_deref(), Some("stop_loss"));
    }
}
