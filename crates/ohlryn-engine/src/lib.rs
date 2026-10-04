pub mod strategy;
pub mod trade;
pub mod indicators;
pub mod candle_cache;
pub mod position_manager;
pub mod backtester;
pub mod data;
pub mod risk_manager;
pub mod quantity;
pub mod portfolio;

/// The candle-loop rules this crate implements, as one integer.
///
/// `ohlryn.backtest.backends.ENGINE_CONTRACT` names the same rules on the
/// Python side. It rises only when those rules change -- when the Python
/// parity fixture this crate replays changes -- and not with either package
/// version. A provider declares this value as its `engine_contract`, and
/// Ohlryn refuses to load a provider whose number differs from its own.
pub const ENGINE_CONTRACT: u32 = 1;
