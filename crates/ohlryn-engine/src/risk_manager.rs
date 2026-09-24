//! The risk-state service a run may be given.
//!
//! This is the engine-facing half of the Python `ohlryn.strategy.services.RiskManager`
//! protocol: the two questions the candle loop asks. How the answers are reached —
//! reference runs, drawdown thresholds, cool-downs — belongs to whoever supplies the
//! service, so the loop fixes only the questions and when they are asked.

/// Per-strategy exposure gate consulted by [`crate::backtester::Backtester`].
///
/// `current_time` is the candle open in epoch milliseconds, the same clock every
/// other loop callback receives.
pub trait RiskManager {
    /// Whether every open position of this strategy must be flattened on this candle.
    ///
    /// Asked once per (pair, strategy) at the start of the candle, after liquidation
    /// and before any stop loss. The loop closes at the candle open with tag
    /// `cb_close`.
    fn should_close_positions(&self, strategy_id: &str, current_time: i64) -> bool;

    /// Multiplier applied to the stake of a signalled or ranked entry.
    ///
    /// Asked when such an entry is being considered, not once per candle, and zero
    /// refuses it. A grid level filling against a resting ladder and an addition to a
    /// position already open are unscaled.
    fn get_entry_scale(&self, strategy_id: &str, current_time: i64) -> f64;
}
