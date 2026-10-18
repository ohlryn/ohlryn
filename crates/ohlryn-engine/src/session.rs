//! When each trading calendar takes orders, as the caller decided it.
//! The loop has no calendar of its own: the caller evaluates every calendar a
//! run names at every instant the run can reach, and the loop looks the answer
//! up. Holidays, early closes and daylight saving stay in one implementation.

use std::collections::HashMap;

/// The calendar that never closes, which needs no windows.
pub const ALWAYS_OPEN: &str = "always_open";

#[derive(Debug, Clone, Default, serde::Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Sessions {
    /// The calendar an instrument's market candles follow (canonical
    /// `pair_session_map`): marks, liquidations and venue protections.
    pub pairs: HashMap<String, String>,
    /// Per calendar, `[first, last]` runs of consecutive instants at which it
    /// takes orders, over every instant the run reaches.
    pub windows: HashMap<String, Vec<[i64; 2]>>,
}

impl Sessions {
    /// Whether `calendar` takes orders at an instant the caller evaluated.
    pub fn open(&self, calendar: &str, at: i64) -> bool {
        calendar == ALWAYS_OPEN || self.windows.get(calendar).is_some_and(|runs| covers(runs, at))
    }

    pub fn validate(&self, calendars: impl IntoIterator<Item = String>) -> Result<(), String> {
        for (calendar, runs) in &self.windows {
            if !ordered(runs) {
                return Err(format!("order windows of {calendar} must be ordered and disjoint"));
            }
        }
        for calendar in self.pairs.values().cloned().chain(calendars) {
            if calendar != ALWAYS_OPEN && !self.windows.contains_key(&calendar) {
                return Err(format!("no order windows for calendar {calendar}"));
            }
        }
        Ok(())
    }
}

/// `[first, last]` runs, each starting after the previous one ended.
pub fn ordered(runs: &[[i64; 2]]) -> bool {
    runs.iter().all(|[first, last]| first <= last) && runs.windows(2).all(|pair| pair[0][1] < pair[1][0])
}

/// Whether an instant falls inside one of the ordered runs.
pub fn covers(runs: &[[i64; 2]], at: i64) -> bool {
    let after = runs.partition_point(|[first, _]| *first <= at);
    after > 0 && at <= runs[after - 1][1]
}
