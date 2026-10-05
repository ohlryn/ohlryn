//! The guide's moving-average crossover, ported to Rust for the `rust` provider.
//!
//! `examples/guide-walkthrough/workspace/strategies/crossover.py` is the
//! reference: `CrossoverStrategy` is long while a fast average of the close sits
//! above a slow one, entering on the candle the fast average crosses up and
//! exiting on the candle it crosses back, with a fixed stake.
//! `OpenInterestCrossoverStrategy` enters only while open interest is building.
//! Everything else -- loading candles, the schedule windows, running the loop,
//! the run artifact -- is Ohlryn's.
use std::sync::Mutex;

use ohlryn_provider::ohlryn_engine::{
    data::DataFrame,
    indicators,
    strategy::{IStrategy, ScheduleEffect, ScheduledParam, TradeContext},
    trade::PositionSide,
};
use ohlryn_provider::{Param, Strategy};

/// What the provider runs, by Python class name. Ohlryn refuses any configured
/// parameter not declared here, or one of another shape.
pub const STRATEGIES: &[Strategy] = &[
    Strategy::new("CrossoverStrategy", crossover).parameters(PARAMETERS),
    Strategy::new("OpenInterestCrossoverStrategy", open_interest_crossover)
        .parameters(PARAMETERS)
        .auxiliary_series(&["open_interest"]),
];

const PARAMETERS: &[Param] =
    &[Param::positive_int("fast"), Param::positive_int("slow"), Param::number("stake_amount")];

fn crossover(params: &serde_json::Value) -> Box<dyn IStrategy> {
    Box::new(Crossover::new("CrossoverStrategy", false, params))
}

fn open_interest_crossover(params: &serde_json::Value) -> Box<dyn IStrategy> {
    Box::new(Crossover::new("OpenInterestCrossoverStrategy", true, params))
}

#[derive(Clone, Copy)]
struct Params {
    fast: usize,
    slow: usize,
    stake_amount: f64,
}

impl Params {
    fn update(&mut self, params: &serde_json::Value) {
        if let Some(v) = params.get("fast").and_then(|v| v.as_u64()) {
            self.fast = v as usize;
        }
        if let Some(v) = params.get("slow").and_then(|v| v.as_u64()) {
            self.slow = v as usize;
        }
        if let Some(v) = params.get("stake_amount").and_then(|v| v.as_f64()) {
            self.stake_amount = v;
        }
    }
}

struct Crossover {
    name: &'static str,
    /// Entries also require building open interest.
    open_interest: bool,
    original: Params,
    /// The values in force; a parameter schedule moves all three.
    runtime: Mutex<Params>,
}

impl Crossover {
    fn new(name: &'static str, open_interest: bool, params: &serde_json::Value) -> Self {
        let mut original = Params { fast: 10, slow: 40, stake_amount: 2_000.0 };
        original.update(params);
        Self { name, open_interest, original, runtime: Mutex::new(original) }
    }

    fn params(&self) -> Params {
        *self.runtime.lock().unwrap()
    }
}

/// `pd.Series.shift(1, fill_value=False)` of a boolean column held as 1.0/0.0.
fn previous(values: &[f64], i: usize) -> bool {
    i > 0 && values[i - 1] == 1.0
}

impl IStrategy for Crossover {
    fn name(&self) -> &str {
        self.name
    }

    fn can_short(&self) -> bool {
        false
    }

    fn calculate_indicators(&self, _pair: &str, df: &mut DataFrame) {
        let params = self.params();
        let fast_ma = indicators::rolling_mean(&df.close, params.fast);
        let slow_ma = indicators::rolling_mean(&df.close, params.slow);
        // A NaN average compares false: not above.
        let above = fast_ma.iter().zip(&slow_ma).map(|(f, s)| if f > s { 1.0 } else { 0.0 }).collect();
        df.add_column("fast_ma", fast_ma);
        df.add_column("slow_ma", slow_ma);
        df.add_column("above", above);
        if self.open_interest {
            // Ohlryn joins the declared series onto the candles by date, NaN where it has none.
            let oi = df.col("open_interest");
            let building = (0..oi.len()).map(|i| if i > 0 && oi[i] > oi[i - 1] { 1.0 } else { 0.0 }).collect();
            df.add_column("oi_building", building);
        }
    }

    fn calculate_entry_trend(&self, _pair: &str, df: &mut DataFrame) {
        let above = df.col("above");
        let building = self.open_interest.then(|| df.col("oi_building"));
        let enter_long = (0..above.len())
            .map(|i| {
                let crossed_up = above[i] == 1.0 && !previous(above, i);
                let allowed = building.is_none_or(|building| building[i] == 1.0);
                if crossed_up && allowed { 1.0 } else { 0.0 }
            })
            .collect();
        df.add_column("enter_long", enter_long);
    }

    fn calculate_exit_trend(&self, _pair: &str, df: &mut DataFrame) {
        let above = df.col("above");
        let exit_long =
            (0..above.len()).map(|i| if above[i] != 1.0 && previous(above, i) { 1.0 } else { 0.0 }).collect();
        df.add_column("exit_long", exit_long);
    }

    fn custom_stake_amount(&self, _ctx: &TradeContext, _side: PositionSide) -> Option<f64> {
        Some(self.params().stake_amount)
    }

    fn scheduled_params(&self) -> &'static [ScheduledParam] {
        // The Python annotations: `fast` and `slow` recompute indicators, the stake does not.
        const PARAMS: &[ScheduledParam] = &[
            ScheduledParam::new("fast", ScheduleEffect::RecomputeIndicators),
            ScheduledParam::new("slow", ScheduleEffect::RecomputeIndicators),
            ScheduledParam::new("stake_amount", ScheduleEffect::RuntimeOnly),
        ];
        PARAMS
    }

    fn apply_schedule_params(&self, params: &serde_json::Value) {
        self.runtime.lock().unwrap().update(params);
    }

    fn restore_schedule_params(&self) {
        *self.runtime.lock().unwrap() = self.original;
    }
}
