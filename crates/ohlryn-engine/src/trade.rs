use std::collections::HashMap;

use serde::Serialize;

/// Position side
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
pub enum PositionSide {
    Long = 1,
    Short = -1,
}

impl PositionSide {
    pub fn value(&self) -> f64 {
        match self {
            PositionSide::Long => 1.0,
            PositionSide::Short => -1.0,
        }
    }
}

/// Entry target
pub struct EntryTarget {
    pub target_price: f64,
    pub tag: Option<String>,
    /// Custom data for cross-pair ranking (e.g. a cross-sectional ranking strategy).
    /// Passed to EntryCandidate.ranking_data by backtester.
    pub ranking_data: Option<serde_json::Value>,
}

impl EntryTarget {
    /// Create simple entry target without ranking_data
    pub fn simple(target_price: f64, tag: Option<String>) -> Self {
        Self {
            target_price,
            tag,
            ranking_data: None,
        }
    }
}

/// Take-profit request
#[derive(Debug, Clone)]
pub enum TakeProfitResult {
    /// Full-exit price
    FullExit(f64),
    /// Partial exit
    Partial {
        price: f64,
        percent: f64,
        tag: Option<String>,
    },
}

/// SL/TP callback context
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum StopLossTakeProfitContext {
    InitialEntry,
    Update,
    PositionAdjustment,
}

/// Trade record — JSON serialization is compatible with the Python `Trade.to_dict()` format
#[derive(Debug, Clone, Serialize)]
pub struct Trade {
    pub entry_date: i64,       // Unix timestamp (ms) — Python uses an ISO 8601 string
    pub entry_price: f64,
    pub exit_date: Option<i64>,
    pub exit_price: Option<f64>,
    pub side: PositionSide,
    pub stake_amount: f64,
    pub amount: f64,
    pub current_amount: f64,
    pub current_stake_amount: f64,
    pub max_stake_amount: f64,
    pub current_average_price: f64,
    pub leverage: i32,
    pub stop_loss: Option<f64>,
    pub initial_stop_loss: Option<f64>,
    pub take_profit: Option<f64>,
    pub is_open: bool,
    pub pnl: f64,
    pub pnl_pct: f64,
    pub enter_tag: Option<String>,
    pub exit_tag: Option<String>,
    pub pair: String,
    pub strategy_id: Option<String>,
    pub nr_of_successful_entries: i32,
    pub nr_of_successful_exits: i32,
    pub commission: f64,
    pub funding_fee: f64,
    pub slippage: f64,
    pub orders: Vec<Order>,
    /// Per-strategy custom data store (e.g. DCA state tracking)
    pub custom_data: HashMap<String, f64>,
}

/// What a fill did to its position — the canonical `PositionEffect`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum OrderEffect {
    Open,
    Add,
    Reduce,
    Close,
}

/// Order record — one fill, with what the canonical Python `Order` records for it.
#[derive(Debug, Clone, Serialize)]
pub struct Order {
    pub timestamp: i64,
    pub side: String,     // "buy" or "sell"
    /// Fill price, after slippage (the canonical `avg_price`).
    pub price: f64,
    pub amount: f64,
    pub cost: f64,
    pub tag: Option<String>,
    /// Run-wide fill sequence from 1 in execution order — the canonical `order_id`.
    pub order_id: u64,
    pub effect: OrderEffect,
    /// Price the fill was asked at, before slippage (the canonical `price`).
    pub requested_price: f64,
    /// Commission charged on this fill.
    pub fees: f64,
    /// Dollar cost of slippage on this fill.
    pub slippage: f64,
    /// PnL this fill banked against the position's average; zero for open and add.
    pub realized_pnl: f64,
}

/// One funding settlement against an open position. `amount` is signed as a
/// cost: positive paid, negative received.
#[derive(Debug, Clone, Serialize)]
pub struct FundingEvent {
    pub timestamp: i64,
    pub pair: String,
    pub strategy_id: Option<String>,
    pub amount: f64,
}

/// Grid entry level
#[derive(Debug, Clone)]
pub struct GridEntry {
    pub level: i32,
    pub price: f64,
    pub position_side: PositionSide,
    pub stake_amount: f64,
    pub filled: bool,
}

/// Equity point
#[derive(Debug, Clone, Serialize)]
pub struct EquityPoint {
    pub timestamp: i64,
    pub equity: f64,
    pub min_equity: f64,
    pub max_equity: f64,
    pub drawdown: f64,
    /// Realized capital (`current_capital`; excludes unrealized PnL)
    pub capital: f64,
    pub unrealized_pnl: f64,
}

impl Trade {
    /// Compute unrealized PnL
    pub fn calculate_unrealized_pnl(&self, current_price: f64) -> f64 {
        let price_diff = (current_price - self.current_average_price) * self.side.value();
        price_diff * self.current_amount
    }

    /// Compute unrealized PnL percentage (leverage-adjusted; same as the canonical Python engine)
    pub fn calculate_unrealized_pnl_pct(&self, current_price: f64) -> f64 {
        let avg_price = self.current_average_price;
        if avg_price == 0.0 {
            return 0.0;
        }
        (current_price - avg_price) / avg_price * 100.0 * self.side.value() * self.leverage as f64
    }

    /// Total PnL (realized + unrealized)
    pub fn calculate_total_pnl(&self, current_price: f64) -> f64 {
        self.pnl + self.calculate_unrealized_pnl(current_price)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn make_long_trade(entry_price: f64, amount: f64, leverage: i32) -> Trade {
        Trade {
            entry_date: 0,
            entry_price,
            exit_date: None,
            exit_price: None,
            side: PositionSide::Long,
            stake_amount: 100.0,
            amount,
            current_amount: amount,
            current_stake_amount: 100.0,
            max_stake_amount: 100.0,
            current_average_price: entry_price,
            leverage,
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
            orders: Vec::new(),
            custom_data: HashMap::new(),
        }
    }

    #[test]
    fn test_calculate_unrealized_pnl_pct_long_profit() {
        // Long position, price up 10%, 10x leverage → pnl_pct = 100%
        let trade = make_long_trade(100.0, 1.0, 10);
        let pct = trade.calculate_unrealized_pnl_pct(110.0);
        assert!((pct - 100.0).abs() < 1e-8, "expected 100.0, got {pct}");
    }

    #[test]
    fn test_calculate_unrealized_pnl_pct_long_loss() {
        // Long position, price down 5%, 10x leverage → pnl_pct = -50%
        let trade = make_long_trade(100.0, 1.0, 10);
        let pct = trade.calculate_unrealized_pnl_pct(95.0);
        assert!((pct - (-50.0)).abs() < 1e-8, "expected -50.0, got {pct}");
    }

    #[test]
    fn test_calculate_unrealized_pnl_pct_short_profit() {
        // Short position, price down 10%, 10x leverage → pnl_pct = +100%
        let mut trade = make_long_trade(100.0, 1.0, 10);
        trade.side = PositionSide::Short;
        let pct = trade.calculate_unrealized_pnl_pct(90.0);
        assert!((pct - 100.0).abs() < 1e-8, "expected 100.0, got {pct}");
    }

    #[test]
    fn test_custom_data_initialized_empty() {
        // custom_data is initialized as an empty HashMap by default
        let trade = make_long_trade(100.0, 1.0, 1);
        assert!(trade.custom_data.is_empty());
    }
}
