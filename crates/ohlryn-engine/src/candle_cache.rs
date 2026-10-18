use std::collections::HashMap;

/// Candle cache — column-based arrays for the simulation loop.
/// Rust counterpart of the canonical Python `CandleCache`.
pub struct CandleCache {
    /// (pair, strategy_id) -> array index
    pub keys: Vec<(String, String)>,
    /// OHLC arrays (key index -> Vec<f64>)
    pub open: Vec<Vec<f64>>,
    pub high: Vec<Vec<f64>>,
    pub low: Vec<Vec<f64>>,
    pub close: Vec<Vec<f64>>,
    /// Signal arrays
    pub enter_long: Vec<Vec<i8>>,
    pub enter_short: Vec<Vec<i8>>,
    pub exit_long: Vec<Vec<i8>>,
    pub exit_short: Vec<Vec<i8>>,
    pub enter_tag: Vec<Vec<String>>,
    /// Validity mask
    pub valid: Vec<Vec<bool>>,
    /// Previous valid index (-1 if none)
    pub prev_valid: Vec<Vec<i32>>,
    /// cache index -> original DataFrame row index mapping
    pub df_indices: Vec<Vec<Option<usize>>>,
    /// Fill rows after a calendar's close (canonical `after_close`), where the
    /// strategy acts although its calendar takes no orders.
    pub after_close: Vec<Vec<bool>>,
    /// key -> index mapping (single String in "pair\0strategy_id" format)
    key_index: HashMap<String, usize>,
}

/// The previous valid step of each step. As in the canonical
/// `candle_cache._convert_df`, index 0 is never visited as the "current candle",
/// so it is excluded from the candidates — the first step has no earlier
/// candle to read a signal from.
fn previous_valid(valid: &[bool]) -> Vec<i32> {
    let mut previous = vec![-1i32; valid.len()];
    let mut last_valid: i32 = -1;
    for i in 1..valid.len() {
        previous[i] = last_valid;
        if valid[i] {
            last_valid = i as i32;
        }
    }
    previous
}

/// Combine two strings into one for use as a HashMap key (single allocation).
fn make_key(pair: &str, strategy_id: &str) -> String {
    let mut key = String::with_capacity(pair.len() + 1 + strategy_id.len());
    key.push_str(pair);
    key.push('\0');
    key.push_str(strategy_id);
    key
}

impl CandleCache {
    pub fn new() -> Self {
        Self {
            keys: Vec::new(),
            open: Vec::new(),
            high: Vec::new(),
            low: Vec::new(),
            close: Vec::new(),
            enter_long: Vec::new(),
            enter_short: Vec::new(),
            exit_long: Vec::new(),
            exit_short: Vec::new(),
            enter_tag: Vec::new(),
            valid: Vec::new(),
            prev_valid: Vec::new(),
            df_indices: Vec::new(),
            after_close: Vec::new(),
            key_index: HashMap::new(),
        }
    }

    /// Return the index for a key (allocation-free lookup).
    pub fn get_index(&self, pair: &str, strategy_id: &str) -> Option<usize> {
        self.key_index.get(&make_key(pair, strategy_id)).copied()
    }

    /// Register a new key and append its data.
    pub fn add_key(
        &mut self,
        pair: String,
        strategy_id: String,
        open: Vec<f64>,
        high: Vec<f64>,
        low: Vec<f64>,
        close: Vec<f64>,
        el: Vec<i8>,
        es: Vec<i8>,
        xl: Vec<i8>,
        xs: Vec<i8>,
        tag: Vec<String>,
        valid: Vec<bool>,
        df_idx: Vec<Option<usize>>,
    ) {
        let n = open.len();
        let idx = self.keys.len();
        self.key_index.insert(make_key(&pair, &strategy_id), idx);
        self.keys.push((pair, strategy_id));
        self.open.push(open);
        self.high.push(high);
        self.low.push(low);
        self.close.push(close);
        self.enter_long.push(el);
        self.enter_short.push(es);
        self.exit_long.push(xl);
        self.exit_short.push(xs);
        self.enter_tag.push(tag);

        self.prev_valid.push(previous_valid(&valid));
        self.valid.push(valid);
        self.df_indices.push(df_idx);
        self.after_close.push(vec![false; n]);
    }

    /// Add fill rows after a calendar's close (canonical `_after_close_fills`):
    /// at each `(step, price)` the row opens at the market candle's price,
    /// carries no signal of its own and reads the candle before it.
    pub fn add_after_close_fills(&mut self, idx: usize, fills: &[(usize, f64)]) {
        for &(step, price) in fills {
            let before = (0..step).rev().find(|&i| self.valid[idx][i]);
            self.open[idx][step] = price;
            self.high[idx][step] = price;
            self.low[idx][step] = price;
            self.close[idx][step] = price;
            self.enter_long[idx][step] = 0;
            self.enter_short[idx][step] = 0;
            self.exit_long[idx][step] = 0;
            self.exit_short[idx][step] = 0;
            self.enter_tag[idx][step] = String::new();
            self.valid[idx][step] = true;
            self.after_close[idx][step] = true;
            self.df_indices[idx][step] = before.and_then(|i| self.df_indices[idx][i]);
        }
        self.prev_valid[idx] = previous_valid(&self.valid[idx]);
    }

    /// Replace only the signal arrays for an existing cache_key_idx.
    ///
    /// Used when switching analyzed-schedule variants: swap in the signals computed
    /// from a new param set. OHLC, valid, prev_valid, and df_indices are unchanged.
    pub fn swap_arrays(
        &mut self,
        cache_idx: usize,
        enter_long: Vec<i8>,
        enter_short: Vec<i8>,
        exit_long: Vec<i8>,
        exit_short: Vec<i8>,
        enter_tag: Vec<String>,
    ) {
        self.enter_long[cache_idx] = enter_long;
        self.enter_short[cache_idx] = enter_short;
        self.exit_long[cache_idx] = exit_long;
        self.exit_short[cache_idx] = exit_short;
        self.enter_tag[cache_idx] = enter_tag;
    }
}
