use std::collections::HashMap;

use crate::data::DataFrame;
use crate::portfolio::{PortfolioContext, PortfolioData, RebalanceSchedule, TargetDecision};
use crate::trade::{
    EntryTarget, GridEntry, PositionSide, StopLossTakeProfitContext, TakeProfitResult, Trade,
};

/// Entry candidate for cross-pair ranking
#[derive(Debug, Clone)]
pub struct EntryCandidate {
    /// Pair name (e.g. "BTC/USDT:USDT")
    pub pair: String,
    /// Global pair index
    pub pair_global_idx: usize,
    /// Strategy index
    pub strategy_idx: usize,
    pub side: PositionSide,
    pub entry_price: f64,
    pub tag: Option<String>,
    /// Custom data for ranking (e.g. score)
    pub ranking_data: Option<serde_json::Value>,
}

/// A param_schedule entry — the parameter set to apply during a specific period
#[derive(Debug, Clone)]
pub struct ParamScheduleEntry {
    /// Start time (ms, inclusive)
    pub start_ms: i64,
    /// End time (ms, exclusive)
    pub end_ms: i64,
    /// Parameters to apply (key → JSON value)
    pub params: serde_json::Value,
}

/// Whether a parameter change requires a new analyzed DataFrame.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ScheduleEffect {
    RuntimeOnly,
    RecomputeIndicators,
}

/// Static scheduling declaration; independent from the parameter's current value.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ScheduledParam {
    pub name: &'static str,
    pub effect: ScheduleEffect,
    pub schedulable: bool,
}

impl ScheduledParam {
    pub const fn new(name: &'static str, effect: ScheduleEffect) -> Self {
        Self { name, effect, schedulable: true }
    }

    /// A WFA/grid optimization key that a dated param_schedule may not move.
    pub const fn unscheduled(name: &'static str, effect: ScheduleEffect) -> Self {
        Self { name, effect, schedulable: false }
    }
}

/// Candle/position context passed to strategy callbacks
pub struct TradeContext<'a> {
    pub current_time: i64,
    pub pair: &'a str,
    pub current_rate: f64,
    pub low_price: f64,
    pub high_price: f64,
    pub dataframe: &'a DataFrame,
    pub candle_index: usize,
    pub current_capital: f64,
    /// Mark-price total equity = current_capital + sum of unrealized PnL
    /// (`PositionManager::get_total_equity`). In a single-strategy backtest this
    /// matches Python's `get_equity()` exactly. In an ensemble (multiple strategies),
    /// this is not just this strategy's unrealized PnL — it mixes in the **sum of
    /// unrealized PnL across every strategy the PM holds**. Python's
    /// `EnsemblePositionManager.get_equity` isolates by strategy_id, but Rust's
    /// `get_total_equity` does not.
    pub current_equity: f64,
    /// This strategy's configured share of the account. `current_capital` is
    /// already weighted and `current_equity` is not; size against
    /// `IStrategy::get_capital` rather than combining them.
    pub capital_weight: f64,
    /// Closed trade history (used in things like win_rate_ratio)
    pub closed_trades: &'a [Trade],
    /// All pairs for the current strategy (pair → (DataFrame, candle_index)).
    /// Used for cross-pair calculations such as Risk Parity. candle_index is each
    /// pair's current prev_valid.
    pub all_pair_data: &'a std::collections::HashMap<String, (&'a DataFrame, usize)>,
}

/// Stop-loss callback context
pub struct StopLossContext<'a> {
    pub current_time: i64,
    pub trade: &'a Trade,
    pub current_rate: f64,
    pub side: PositionSide,
    pub context: StopLossTakeProfitContext,
    pub dataframe: &'a DataFrame,
    pub candle_index: usize,
    pub current_capital: f64,
}

/// Take-profit callback context
pub struct TakeProfitContext<'a> {
    pub current_time: i64,
    pub trade: &'a Trade,
    pub current_rate: f64,
    pub side: PositionSide,
    pub context: StopLossTakeProfitContext,
    pub dataframe: &'a DataFrame,
    pub candle_index: usize,
    pub current_capital: f64,
}

/// Exit callback context
pub struct ExitContext<'a> {
    pub current_time: i64,
    pub pair: &'a str,
    pub trade: &'a Trade,
    pub current_rate: f64,
    pub dataframe: &'a DataFrame,
    pub candle_index: usize,
    /// All pairs for the current strategy (pair → (DataFrame, candle_index)). Same
    /// purpose as `TradeContext` — used when a cross-sectional strategy recomputes
    /// its selection on demand.
    pub all_pair_data: &'a std::collections::HashMap<String, (&'a DataFrame, usize)>,
}

/// Exit result
pub struct ExitResult {
    pub should_exit: bool,
    pub tag: Option<String>,
}

/// Stop-loss return value — price plus an optional custom_data update
pub struct StopLossResult {
    /// Stop-loss price. None means no SL change (only custom_data is applied)
    pub price: Option<f64>,
    /// Key-value pairs to merge into trade.custom_data
    pub custom_data: Vec<(String, f64)>,
}

impl StopLossResult {
    pub fn price_only(price: f64) -> Self {
        Self { price: Some(price), custom_data: vec![] }
    }

    pub fn with_data(price: f64, data: Vec<(String, f64)>) -> Self {
        Self { price: Some(price), custom_data: data }
    }

    /// Apply only custom_data, without changing the SL
    pub fn data_only(data: Vec<(String, f64)>) -> Self {
        Self { price: None, custom_data: data }
    }
}

/// DCA (position adjustment) callback context
pub struct AdjustPositionContext<'a> {
    pub current_time: i64,
    pub trade: &'a Trade,
    pub current_rate: f64,
    /// Unrealized PnL percentage (leverage-adjusted, %)
    pub current_profit: f64,
    pub dataframe: &'a DataFrame,
    pub candle_index: usize,
    pub current_capital: f64,
    /// Same definition as `TradeContext.current_equity`. A resize target sized
    /// on mark-price equity asks `IStrategy::get_capital(ctx, true)`, which
    /// weights it.
    pub current_equity: f64,
    /// Same definition as `TradeContext.capital_weight`.
    pub capital_weight: f64,
    /// Same as `TradeContext.all_pair_data` — used when a cross-sectional strategy
    /// calls rank_candidates on demand to get this cycle's selection.
    pub all_pair_data: &'a std::collections::HashMap<String, (&'a DataFrame, usize)>,
}

/// The capital figures a callback context carries, for `IStrategy::get_capital`.
///
/// Implemented by every context a strategy sizes from, so entries and position
/// adjustments ask for capital the same way.
pub trait CapitalContext {
    /// This strategy's realized capital, already weighted.
    fn weighted_capital(&self) -> f64;
    /// The whole account's mark-price equity, before any weight.
    fn account_equity(&self) -> f64;
    /// This strategy's configured share of the account.
    fn capital_weight(&self) -> f64;
}

impl CapitalContext for TradeContext<'_> {
    fn weighted_capital(&self) -> f64 {
        self.current_capital
    }
    fn account_equity(&self) -> f64 {
        self.current_equity
    }
    fn capital_weight(&self) -> f64 {
        self.capital_weight
    }
}

impl CapitalContext for AdjustPositionContext<'_> {
    fn weighted_capital(&self) -> f64 {
        self.current_capital
    }
    fn account_equity(&self) -> f64 {
        self.current_equity
    }
    fn capital_weight(&self) -> f64 {
        self.capital_weight
    }
}

/// DCA result
pub enum AdjustPositionResult {
    /// No adjustment
    None,
    /// Adjustment: stake_amount > 0 = increase, < 0 = decrease (partial close)
    Adjust {
        stake_amount: f64,
        tag: Option<String>,
        /// Key-value pairs to merge into trade.custom_data after the adjustment
        custom_data: Vec<(String, f64)>,
    },
}

/// Strategy interface — Rust counterpart of the Python `ohlryn.strategy.IStrategy`
pub trait IStrategy: Send + Sync {
    fn name(&self) -> &str;
    fn can_short(&self) -> bool {
        true
    }
    fn custom_leverage(&self) -> i32 {
        1
    }
    fn position_adjustment_enable(&self) -> bool {
        false
    }
    fn exit_profit_only(&self) -> bool {
        false
    }
    fn max_position_adjustments(&self) -> Option<i32> {
        None
    }

    /// Compute indicators
    fn calculate_indicators(&self, pair: &str, df: &mut DataFrame);
    /// Entry signal
    fn calculate_entry_trend(&self, pair: &str, df: &mut DataFrame);
    /// Exit signal
    fn calculate_exit_trend(&self, pair: &str, df: &mut DataFrame);

    /// Entry target price. Default: current_rate (open price), matching Python IStrategy.
    /// Override only when intra-candle target price is needed (e.g., limit orders in live trading).
    fn long_entry_target(&self, ctx: &TradeContext) -> Option<EntryTarget> {
        Some(EntryTarget::simple(ctx.current_rate, None))
    }
    fn short_entry_target(&self, ctx: &TradeContext) -> Option<EntryTarget> {
        Some(EntryTarget::simple(ctx.current_rate, None))
    }

    /// Confirm trade entry
    fn confirm_trade_entry(&self, _ctx: &TradeContext, _side: PositionSide) -> bool {
        true
    }

    /// Strategy-weighted capital, matching Python's `get_capital(include_unrealized=...)`:
    /// realized capital, or the whole account's mark-price equity, times this
    /// strategy's weight. Takes an entry's `TradeContext` or an adjustment's
    /// `AdjustPositionContext`.
    fn get_capital(&self, ctx: &dyn CapitalContext, include_unrealized: bool) -> f64 {
        if include_unrealized {
            ctx.account_equity() * ctx.capital_weight()
        } else {
            ctx.weighted_capital()
        }
    }

    /// Stake amount
    fn custom_stake_amount(&self, ctx: &TradeContext, _side: PositionSide) -> Option<f64> {
        Some(self.get_capital(ctx, false))
    }

    /// Stop loss — returns SL price and custom_data together via StopLossResult
    fn custom_stop_loss(&self, _ctx: &StopLossContext) -> Option<StopLossResult> {
        None
    }

    /// Take profit
    fn custom_take_profit(&self, _ctx: &TakeProfitContext) -> Option<TakeProfitResult> {
        None
    }

    /// Custom exit
    fn custom_exit(&self, _ctx: &ExitContext) -> Option<ExitResult> {
        None
    }

    /// Position adjustment (DCA) — called every candle when position_adjustment_enable = true
    fn adjust_trade_position(&self, _ctx: &AdjustPositionContext) -> AdjustPositionResult {
        AdjustPositionResult::None
    }

    /// Callback after closing a position — used for post-processing such as ATH updates
    fn after_close_position(
        &self,
        _current_time: i64,
        _pair: &str,
        _trade: &Trade,
        _current_capital: f64,
        _closed_trades: &[Trade],
    ) {
    }

    /// Simulation-start callback — used for things like ATH initialization
    fn bot_start(&self, _initial_capital: f64) {}

    /// Simulation-end callback
    fn bot_end(&self) {}

    /// List of informative timeframes the strategy needs
    /// Returns Vec of timeframe strings (e.g., ["1h", "4h"])
    fn informative_timeframes(&self) -> Vec<&str> {
        vec![]
    }

    /// Informative timeframes built by resampling the base frame rather than loading
    /// stored candles.
    ///
    /// Declare this only when the counterpart Python strategy resamples its own base
    /// frame directly (e.g. a grid strategy's grid timeframe). The canonical provider
    /// never reads stored candles for this timeframe even if a file exists, and it
    /// fails if stored candles are missing for a timeframe that isn't declared.
    fn resampled_informative_timeframes(&self) -> Vec<&str> {
        vec![]
    }

    /// Compute indicators on each informative DataFrame
    /// Called after loading the informative data, before merging into base DataFrame
    fn calculate_informative_indicators(&self, _pair: &str, _timeframe: &str, _df: &mut crate::data::DataFrame) {}

    /// Maximum number of concurrently open positions (None = unlimited)
    /// If Some(N), has_ranking() becomes true and the cross-pair ranking flow runs.
    fn max_open_trades(&self) -> Option<usize> {
        None
    }

    /// Whether cross-pair ranking is used. The default follows `max_open_trades`; a
    /// strategy that ranks without an open-trade budget overrides this too, since
    /// Rust cannot see that `rank_candidates` was overridden the way Python does.
    fn has_ranking(&self) -> bool {
        self.max_open_trades().is_some()
    }

    /// Sort/filter entry candidates.
    ///
    /// The default implementation returns them unchanged, in the same order.
    /// The backtester applies `max_open_trades` after this method returns.
    /// `pair_data` holds (DataFrame, candle_index) references for all of the
    /// strategy's pairs.
    fn rank_candidates(
        &self,
        _current_time: i64,
        candidates: Vec<EntryCandidate>,
        _pair_data: &HashMap<String, (&crate::data::DataFrame, usize)>,
    ) -> Vec<EntryCandidate> {
        candidates
    }

    /// One static declaration for schedule permission and analysis effect.
    /// Existing strategies may keep overriding the two legacy methods instead.
    fn scheduled_params(&self) -> &'static [ScheduledParam] {
        &[]
    }

    /// Parameters that are runtime-callback-only and don't affect the analyzed
    /// DataFrame/signals.
    ///
    /// By default, a schedule/grid/WFA candidate key triggers recomputation of the
    /// analyzed data. Declare a key here, for a performance optimization, only after
    /// confirming it has no effect on the computed results.
    fn runtime_only_param_keys(&self) -> Vec<&str> {
        self.scheduled_params()
            .iter()
            .filter(|param| param.effect == ScheduleEffect::RuntimeOnly)
            .map(|param| param.name)
            .collect()
    }

    /// Candidate keys minus runtime-only keys, sorted and deduplicated into analyzed dependency keys.
    fn analyzed_param_keys(&self, candidate_keys: &[String]) -> Vec<String> {
        let metadata = self.scheduled_params();
        let legacy_runtime_only: std::collections::HashSet<&str> = if metadata.is_empty() {
            self.runtime_only_param_keys().into_iter().collect()
        } else {
            std::collections::HashSet::new()
        };
        let mut result: Vec<String> = candidate_keys
            .iter()
            .filter(|key| {
                if metadata.is_empty() {
                    !legacy_runtime_only.contains(key.as_str())
                } else {
                    !metadata.iter().any(|param| {
                        param.name == key.as_str() && param.effect == ScheduleEffect::RuntimeOnly
                    })
                }
            })
            .cloned()
            .collect();
        result.sort();
        result.dedup();
        result
    }

    /// Whether this strategy uses grid entries
    fn has_grid_entries(&self) -> bool {
        false
    }

    /// List of parameter keys this strategy can handle from param_schedule.
    /// When loading a schedule, unhandled keys are rejected with a hard error
    /// before execution.
    fn schedulable_keys(&self) -> Vec<&'static str> {
        self.scheduled_params()
            .iter()
            .filter(|param| param.schedulable)
            .map(|param| param.name)
            .collect()
    }

    /// Apply param_schedule.
    ///
    /// `params`: the parameter map to apply (JSON object).
    /// The strategy updates its internal state (RuntimeParams) from params.
    /// The default implementation is a no-op — only strategies that use
    /// param_schedule implement this.
    fn apply_schedule_params(&self, _params: &serde_json::Value) {}

    /// Restore the original parameters during a gap outside of param_schedule.
    ///
    /// The default implementation is a no-op — only strategies that use
    /// param_schedule implement this.
    fn restore_schedule_params(&self) {}

    /// Whether this strategy holds a portfolio target instead of trading its
    /// pairs' own signals -- canonical `portfolio_rebalance_enable`. When true,
    /// the loop runs the portfolio stage for it every candle (see
    /// `crate::portfolio`) and its pairs skip the entry, addition, exit-signal,
    /// custom-exit, grid and ranking stages. It must then declare
    /// `portfolio_schedule` and answer `compute_portfolio_target`.
    fn portfolio_rebalance_enable(&self) -> bool {
        false
    }

    /// When the portfolio rebalances -- canonical `PortfolioStrategy.schedule`
    /// for an `IntervalSchedule`. Read once, when the run starts.
    fn portfolio_schedule(&self) -> Option<RebalanceSchedule> {
        None
    }

    /// The history and slots a portfolio decision reads -- canonical
    /// `PortfolioStrategy.data`. Read once, when the run starts.
    fn portfolio_data(&self) -> PortfolioData {
        PortfolioData::default()
    }

    /// One cycle's target -- canonical `PortfolioStrategy.compute_target`.
    ///
    /// Asked once per cycle, on the first candle at or after its boundary that
    /// the strategy's history can decide. State a strategy carries from cycle
    /// to cycle is its own to keep; nothing is restored for it.
    fn compute_portfolio_target(&self, _ctx: &PortfolioContext) -> TargetDecision {
        TargetDecision::Unavailable("strategy does not compute portfolio targets".to_string())
    }

    /// Return the list of grid entries for the current candle
    ///
    /// - `has_position`: whether a position is currently held (true → DCA, false →
    ///   new entry)
    /// - `df`: the base-timeframe DataFrame (including informatives)
    /// - `candle_index`: the previous candle's index (prev_i)
    ///
    /// Among the returned entries, those where
    /// `low_price <= entry.price <= high_price && !entry.filled` are executed by
    /// the backtester.
    fn grid_entries(
        &self,
        _current_time: i64,
        _pair: &str,
        _has_position: bool,
        _df: &DataFrame,
        _candle_index: usize,
        _current_capital: f64,
    ) -> Vec<GridEntry> {
        vec![]
    }
}
