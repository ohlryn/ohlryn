//! Daily stock dates, their executable opens, and their valuation-only closes.
//! The caller resolves exchange sessions with the canonical calendar. Original
//! frame timestamps remain intact for indicators, callbacks and input receipts.

#[derive(Debug, Clone, serde::Deserialize)]
#[serde(deny_unknown_fields)]
pub struct DailyCandle {
    pub source_ms: i64,
    pub open_ms: i64,
    pub close_ms: i64,
    pub close: f64,
    pub low: f64,
    pub high: f64,
}
