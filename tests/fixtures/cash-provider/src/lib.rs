//! Deterministic account probes; the Python halves live beside this crate.
use ohlryn_provider::{Param, Strategy};
use ohlryn_provider::ohlryn_engine::{
    data::DataFrame,
    portfolio::{PortfolioContext, PortfolioData, PortfolioWeight, RebalanceSchedule, TargetDecision},
    strategy::{AdjustPositionContext, AdjustPositionResult, IStrategy, TradeContext},
    trade::PositionSide,
};

pub const STRATEGIES: &[Strategy] = &[
    Strategy::new("CashSignals", |p| Box::new(Probe::new(false, p))).parameters(PARAMETERS),
    Strategy::new("CashPortfolio", |p| Box::new(Probe::new(true, p))).parameters(PARAMETERS),
];
const PARAMETERS: &[Param] = &[Param::boolean("short"), Param::number("stake"), Param::number("add"), Param::positive_int("custom_leverage")];
const DAY: i64 = 86_400_000;
const EPOCH: i64 = 1_767_225_600_000; // 2026-01-01 UTC.

struct Probe { portfolio: bool, short: bool, stake: f64, add: f64, leverage: i32 }
impl Probe {
    fn new(portfolio: bool, p: &serde_json::Value) -> Self {
        Self { portfolio, short: p["short"].as_bool().unwrap_or(false), stake: p["stake"].as_f64().unwrap_or(400.0), add: p["add"].as_f64().unwrap_or(0.0),
            leverage: p["custom_leverage"].as_i64().unwrap_or(1) as i32 }
    }
}
impl IStrategy for Probe {
    fn name(&self) -> &str { if self.portfolio { "CashPortfolio" } else { "CashSignals" } }
    // Capability is true even when this particular run only requests longs.
    fn can_short(&self) -> bool { true }
    fn custom_leverage(&self) -> i32 { self.leverage }
    fn calculate_indicators(&self, _: &str, _: &mut DataFrame) {}
    fn calculate_entry_trend(&self, _: &str, df: &mut DataFrame) {
        let values = df.timestamps.iter().map(|t| if ((t - EPOCH) / DAY) % 4 == 0 { 1.0 } else { 0.0 }).collect();
        df.add_column(if self.short { "enter_short" } else { "enter_long" }, values);
    }
    fn calculate_exit_trend(&self, _: &str, df: &mut DataFrame) {
        let values = df.timestamps.iter().map(|t| if ((t - EPOCH) / DAY) % 4 == 2 { 1.0 } else { 0.0 }).collect();
        df.add_column(if self.short { "exit_short" } else { "exit_long" }, values);
    }
    fn custom_stake_amount(&self, _: &TradeContext, _: PositionSide) -> Option<f64> { Some(self.stake) }
    fn position_adjustment_enable(&self) -> bool { true }
    fn max_position_adjustments(&self) -> Option<i32> { Some(1) }
    fn adjust_trade_position(&self, ctx: &AdjustPositionContext) -> AdjustPositionResult {
        if self.add > 0.0 && ctx.current_profit < -1.0 {
            AdjustPositionResult::Adjust { stake_amount: self.add, tag: None, custom_data: vec![] }
        } else { AdjustPositionResult::None }
    }
    fn portfolio_rebalance_enable(&self) -> bool { self.portfolio }
    fn portfolio_schedule(&self) -> Option<RebalanceSchedule> { Some(RebalanceSchedule::new(EPOCH, DAY)) }
    fn portfolio_data(&self) -> PortfolioData { PortfolioData { history_bars: 2, min_history_bars: 2, ..PortfolioData::default() } }
    fn compute_portfolio_target(&self, ctx: &PortfolioContext) -> TargetDecision {
        let cycle = ((ctx.data_through - EPOCH) / DAY) % 4;
        if cycle == 3 { return TargetDecision::cash(); }
        let mut pairs: Vec<&str> = ctx.price_data.iter().map(|p| p.pair).collect();
        pairs.sort_unstable();
        let first = if cycle == 2 { 0.2 } else { 0.7 };
        TargetDecision::Allocate { weights: pairs.iter().enumerate().map(|(i, pair)| PortfolioWeight {
            pair: pair.to_string(), side: if self.short { PositionSide::Short } else { PositionSide::Long },
            weight: if i == 0 { first } else { 0.8 - first },
        }).collect(), cash_weight: 0.2 }
    }
}
