use std::collections::HashMap;

/// Column-based OHLCV data frame
#[derive(Debug, Clone)]
pub struct DataFrame {
    /// Unix timestamps (ms)
    pub timestamps: Vec<i64>,
    pub open: Vec<f64>,
    pub high: Vec<f64>,
    pub low: Vec<f64>,
    pub close: Vec<f64>,
    pub volume: Vec<f64>,
    /// Custom columns for indicators/signals
    pub columns: HashMap<String, Vec<f64>>,
    /// String columns (e.g., enter_tag)
    pub str_columns: HashMap<String, Vec<String>>,
}

impl DataFrame {
    pub fn empty() -> Self {
        Self {
            timestamps: vec![],
            open: vec![],
            high: vec![],
            low: vec![],
            close: vec![],
            volume: vec![],
            columns: HashMap::new(),
            str_columns: HashMap::new(),
        }
    }

    pub fn len(&self) -> usize {
        self.timestamps.len()
    }

    pub fn is_empty(&self) -> bool {
        self.timestamps.is_empty()
    }

    /// Add a custom f64 column
    pub fn add_column(&mut self, name: &str, data: Vec<f64>) {
        assert_eq!(data.len(), self.len(), "Column length mismatch");
        self.columns.insert(name.to_string(), data);
    }

    /// Add a custom string column
    pub fn add_str_column(&mut self, name: &str, data: Vec<String>) {
        assert_eq!(data.len(), self.len(), "Column length mismatch");
        self.str_columns.insert(name.to_string(), data);
    }

    /// Reference an f64 column
    pub fn col(&self, name: &str) -> &[f64] {
        if let Some(v) = self.columns.get(name) {
            return v.as_slice();
        }
        match name {
            "open" => &self.open,
            "high" => &self.high,
            "low" => &self.low,
            "close" => &self.close,
            "volume" => &self.volume,
            _ => panic!("Column '{}' not found", name),
        }
    }

    /// Reference a string column
    pub fn str_col(&self, name: &str) -> &[String] {
        self.str_columns
            .get(name)
            .map(|v| v.as_slice())
            .unwrap_or_else(|| {
                panic!("String column '{}' not found", name)
            })
    }

    /// Slice by date range (start_ms <= ts < end_ms)
    pub fn slice_by_date(&self, start_ms: i64, end_ms: i64) -> DataFrame {
        let mut indices = Vec::new();
        for (i, &ts) in self.timestamps.iter().enumerate() {
            if ts >= start_ms && ts < end_ms {
                indices.push(i);
            }
        }
        self.take_indices(&indices)
    }

    /// The rows whose open time is inside one of the ordered `[first, last]` runs.
    pub fn within(&self, runs: &[[i64; 2]]) -> DataFrame {
        let indices: Vec<usize> = (0..self.len())
            .filter(|&i| crate::session::covers(runs, self.timestamps[i]))
            .collect();
        self.take_indices(&indices)
    }

    /// Extract rows by an index array
    fn take_indices(&self, indices: &[usize]) -> DataFrame {
        let mut df = DataFrame {
            timestamps: indices.iter().map(|&i| self.timestamps[i]).collect(),
            open: indices.iter().map(|&i| self.open[i]).collect(),
            high: indices.iter().map(|&i| self.high[i]).collect(),
            low: indices.iter().map(|&i| self.low[i]).collect(),
            close: indices.iter().map(|&i| self.close[i]).collect(),
            volume: indices.iter().map(|&i| self.volume[i]).collect(),
            columns: HashMap::new(),
            str_columns: HashMap::new(),
        };
        for (name, col) in &self.columns {
            df.columns
                .insert(name.clone(), indices.iter().map(|&i| col[i]).collect());
        }
        for (name, col) in &self.str_columns {
            df.str_columns
                .insert(name.clone(), indices.iter().map(|&i| col[i].clone()).collect());
        }
        df
    }
}

/// Convert a timeframe string to minutes
pub fn timeframe_to_minutes(tf: &str) -> i64 {
    let n: i64 = tf[..tf.len() - 1].parse().unwrap_or(1);
    match tf.chars().last().unwrap_or('m') {
        'm' => n,
        'h' => n * 60,
        'd' => n * 1440,
        'w' => n * 10080,
        'M' => n * 43200,
        _ => n,
    }
}

/// Merge higher-timeframe data into the base timeframe (prevents lookahead bias)
///
/// The canonical Python `merge_informative_pair` (`pd.merge_ordered(...,
/// how="left", fill_method="ffill")` on the shifted date):
/// - an informative row's merge instant is its close, `date + inf - base`;
/// - the row joins only the base candle at exactly that instant, and every
///   later base candle carries the last joined row until the next join; base
///   candles before the first join get NaN;
/// - the merged columns take a `_{timeframe_inf}` suffix.
///
/// Where the base lacks the candle a row would join on (a calendar's closed
/// hours, a gap in the exchange's data) that row is never joined and the older
/// one carries over, as in Python.
pub fn merge_informative_pair(
    base: &mut DataFrame,
    informative: &DataFrame,
    base_tf: &str,
    inf_tf: &str,
) {
    let base_minutes = timeframe_to_minutes(base_tf);
    let inf_minutes = timeframe_to_minutes(inf_tf);

    if inf_minutes < base_minutes {
        panic!("Cannot merge faster timeframe into slower timeframe");
    }

    // Forward shift: informative date + inf_minutes - base_minutes
    let shift_ms = if base_minutes == inf_minutes {
        0i64
    } else {
        (inf_minutes - base_minutes) * 60 * 1000
    };

    // Join each informative row on the base candle at its close instant, and
    // carry the last joined row forward.
    let suffix = format!("_{}", inf_tf);
    let columns_to_merge: Vec<(&str, &[f64])> = vec![
        ("open", &informative.open),
        ("high", &informative.high),
        ("low", &informative.low),
        ("close", &informative.close),
        ("volume", &informative.volume),
    ];
    let mut inf_indices = Vec::with_capacity(base.timestamps.len());
    let mut next = 0;
    let mut joined = None;
    for &time in &base.timestamps {
        while next < informative.timestamps.len() && informative.timestamps[next] + shift_ms < time {
            next += 1;
        }
        if next < informative.timestamps.len() && informative.timestamps[next] + shift_ms == time {
            joined = Some(next);
        }
        inf_indices.push(joined);
    }

    // Merge OHLCV columns
    for (name, col) in &columns_to_merge {
        let merged: Vec<f64> = inf_indices
            .iter()
            .map(|&idx| idx.map(|i| col[i]).unwrap_or(f64::NAN))
            .collect();
        base.add_column(&format!("{}{}", name, suffix), merged);
    }

    // date (timestamp) column — same as the canonical Python merge_informative_pair
    let date_merged: Vec<f64> = inf_indices
        .iter()
        .map(|&idx| idx.map(|i| informative.timestamps[i] as f64).unwrap_or(f64::NAN))
        .collect();
    base.add_column(&format!("date{}", suffix), date_merged);

    // Merge custom f64 columns
    for (name, col) in &informative.columns {
        let merged: Vec<f64> = inf_indices
            .iter()
            .map(|&idx| idx.map(|i| col[i]).unwrap_or(f64::NAN))
            .collect();
        base.add_column(&format!("{}{}", name, suffix), merged);
    }

    // Merge custom string columns
    for (name, col) in &informative.str_columns {
        let merged: Vec<String> = inf_indices
            .iter()
            .map(|&idx| idx.map(|i| col[i].clone()).unwrap_or_default())
            .collect();
        base.add_str_column(&format!("{}{}", name, suffix), merged);
    }
}

/// Funding rate data — timestamps (ms) + rates
#[derive(Debug, Clone)]
pub struct FundingRateData {
    /// Unix timestamps (ms)
    pub timestamps: Vec<i64>,
    pub rates: Vec<f64>,
}

/// Return the sum of funding rates over the (prev_time_ms, current_time_ms] interval
///
/// Assumes timestamps are sorted and uses binary search.
pub fn get_funding_rate(
    data: &FundingRateData,
    prev_time_ms: i64,
    current_time_ms: i64,
) -> f64 {
    if data.timestamps.is_empty() {
        return 0.0;
    }

    // First index strictly greater than prev_time_ms
    let start = data.timestamps.partition_point(|&ts| ts <= prev_time_ms);
    // Last index <= current_time_ms, plus 1
    let end = data.timestamps.partition_point(|&ts| ts <= current_time_ms);

    data.rates[start..end].iter().sum()
}

/// Resample lower-timeframe OHLCV into a higher timeframe
///
/// OHLCV aggregation identical to Python's pandas resample:
/// - open: first open in the interval
/// - high: max high in the interval
/// - low: min low in the interval
/// - close: last close in the interval
/// - volume: sum of volume in the interval
pub fn resample_ohlcv(base_df: &DataFrame, target_tf: &str) -> DataFrame {
    let target_ms = timeframe_to_minutes(target_tf) * 60 * 1000;
    if target_ms <= 0 || base_df.is_empty() {
        return DataFrame {
            timestamps: vec![],
            open: vec![],
            high: vec![],
            low: vec![],
            close: vec![],
            volume: vec![],
            columns: HashMap::new(),
            str_columns: HashMap::new(),
        };
    }

    // Floor each timestamp to the start of its target_tf bucket
    let mut result_ts = Vec::new();
    let mut result_open = Vec::new();
    let mut result_high = Vec::new();
    let mut result_low = Vec::new();
    let mut result_close = Vec::new();
    let mut result_volume = Vec::new();

    let mut group_start: Option<i64> = None;
    let mut g_open = 0.0;
    let mut g_high = f64::NEG_INFINITY;
    let mut g_low = f64::INFINITY;
    let mut g_close = 0.0;
    let mut g_volume = 0.0;

    for i in 0..base_df.len() {
        let ts = base_df.timestamps[i];
        let bucket = (ts / target_ms) * target_ms;

        if group_start.is_none() || group_start.unwrap() != bucket {
            // Finalize the previous group
            if let Some(gs) = group_start {
                result_ts.push(gs);
                result_open.push(g_open);
                result_high.push(g_high);
                result_low.push(g_low);
                result_close.push(g_close);
                result_volume.push(g_volume);
            }
            // Start a new group
            group_start = Some(bucket);
            g_open = base_df.open[i];
            g_high = base_df.high[i];
            g_low = base_df.low[i];
            g_close = base_df.close[i];
            g_volume = base_df.volume[i];
        } else {
            // Accumulate into the existing group
            if base_df.high[i] > g_high {
                g_high = base_df.high[i];
            }
            if base_df.low[i] < g_low {
                g_low = base_df.low[i];
            }
            g_close = base_df.close[i];
            g_volume += base_df.volume[i];
        }
    }

    // Finalize the last group
    if group_start.is_some() {
        result_ts.push(group_start.unwrap());
        result_open.push(g_open);
        result_high.push(g_high);
        result_low.push(g_low);
        result_close.push(g_close);
        result_volume.push(g_volume);
    }

    DataFrame {
        timestamps: result_ts,
        open: result_open,
        high: result_high,
        low: result_low,
        close: result_close,
        volume: result_volume,
        columns: HashMap::new(),
        str_columns: HashMap::new(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn make_df(timestamps: Vec<i64>, close: Vec<f64>) -> DataFrame {
        let n = timestamps.len();
        DataFrame {
            timestamps,
            open: close.clone(),
            high: close.clone(),
            low: close.clone(),
            close,
            volume: vec![100.0; n],
            columns: HashMap::new(),
            str_columns: HashMap::new(),
        }
    }

    #[test]
    fn test_timeframe_to_minutes() {
        assert_eq!(timeframe_to_minutes("15m"), 15);
        assert_eq!(timeframe_to_minutes("1h"), 60);
        assert_eq!(timeframe_to_minutes("4h"), 240);
        assert_eq!(timeframe_to_minutes("1d"), 1440);
    }

    #[test]
    fn test_merge_informative_pair_basic() {
        // 15m data (4 candles = 1 hour)
        let mut base = make_df(
            vec![0, 900_000, 1_800_000, 2_700_000, 3_600_000, 4_500_000, 5_400_000, 6_300_000],
            vec![100.0, 101.0, 102.0, 103.0, 104.0, 105.0, 106.0, 107.0],
        );

        // 1h data
        let inf = make_df(
            vec![0, 3_600_000],
            vec![50.0, 55.0],
        );

        merge_informative_pair(&mut base, &inf, "15m", "1h");

        let close_1h = base.col("close_1h");
        // shift = (60 - 15) * 60 * 1000 = 2_700_000
        // inf[0] date=0 → shifted=2_700_000 → NaN for base[0,1,2], 50.0 from base[3] onward
        // inf[1] date=3_600_000 → shifted=6_300_000 → 55.0 from base[7] onward
        assert!(close_1h[0].is_nan()); // 0 < 2_700_000
        assert!(close_1h[1].is_nan()); // 900_000 < 2_700_000
        assert!(close_1h[2].is_nan()); // 1_800_000 < 2_700_000
        assert_eq!(close_1h[3], 50.0); // 2_700_000 >= 2_700_000
        assert_eq!(close_1h[4], 50.0); // 3_600_000, still inf[0]
        assert_eq!(close_1h[5], 50.0); // 4_500_000, still inf[0]
        assert_eq!(close_1h[6], 50.0); // 5_400_000, still inf[0]
        assert_eq!(close_1h[7], 55.0); // 6_300_000 >= 6_300_000, inf[1]
    }

    #[test]
    fn an_informative_row_never_joins_past_a_missing_closing_candle() {
        // 1h rows close at the :45 candles. The 1:45 candle is missing, so the
        // 1:00 row never joins and the 0:00 row carries on until 2:45 joins.
        let mut base = make_df(
            vec![2_700_000, 3_600_000, 4_500_000, 5_400_000, 7_200_000, 9_900_000],
            vec![1.0; 6],
        );
        let inf = make_df(vec![0, 3_600_000, 7_200_000], vec![50.0, 55.0, 60.0]);

        merge_informative_pair(&mut base, &inf, "15m", "1h");

        assert_eq!(base.col("close_1h"), &[50.0, 50.0, 50.0, 50.0, 50.0, 60.0]);
        assert_eq!(base.col("date_1h")[4], 0.0);
    }

    #[test]
    fn a_joined_row_keeps_its_own_missing_values() {
        // Python carries the last joined *row* forward, NaN values and all: the
        // 4:00 row's missing indicator does not take the 0:00 row's value.
        let h = 3_600_000;
        let mut base = make_df((0..8).map(|i| i * h).collect(), vec![1.0; 8]);
        let mut inf = make_df(vec![0, 4 * h], vec![10.0, 20.0]);
        inf.add_column("sma", vec![5.0, f64::NAN]);

        merge_informative_pair(&mut base, &inf, "1h", "4h");

        let sma = base.col("sma_4h");
        assert!(sma[..3].iter().all(|v| v.is_nan()));
        assert_eq!(&sma[3..7], &[5.0; 4]);
        assert!(sma[7].is_nan());
        assert_eq!(base.col("close_4h")[7], 20.0);
    }

    #[test]
    fn test_slice_by_date() {
        let df = make_df(
            vec![1000, 2000, 3000, 4000, 5000],
            vec![10.0, 20.0, 30.0, 40.0, 50.0],
        );
        let sliced = df.slice_by_date(2000, 4000);
        assert_eq!(sliced.len(), 2);
        assert_eq!(sliced.timestamps, vec![2000, 3000]);
        assert_eq!(sliced.close, vec![20.0, 30.0]);
    }

    #[test]
    fn test_get_funding_rate_basic() {
        // Basic funding rate summation: sum of rates within the (prev, current] interval
        let data = FundingRateData {
            timestamps: vec![1000, 2000, 3000, 4000],
            rates: vec![0.001, 0.002, -0.001, 0.003],
        };

        // (0, 2000] → includes 1000, 2000 → 0.001 + 0.002 = 0.003
        let r = get_funding_rate(&data, 0, 2000);
        assert!((r - 0.003).abs() < 1e-10, "got {}", r);

        // (2000, 3000] → includes 3000 → -0.001
        let r = get_funding_rate(&data, 2000, 3000);
        assert!((r - (-0.001)).abs() < 1e-10, "got {}", r);

        // (1500, 3500] → includes 2000, 3000 → 0.002 + (-0.001) = 0.001
        let r = get_funding_rate(&data, 1500, 3500);
        assert!((r - 0.001).abs() < 1e-10, "got {}", r);
    }

    #[test]
    fn test_get_funding_rate_no_data_in_range() {
        // Returns 0.0 when there is no data in the interval
        let data = FundingRateData {
            timestamps: vec![1000, 2000],
            rates: vec![0.001, 0.002],
        };

        let r = get_funding_rate(&data, 3000, 4000);
        assert_eq!(r, 0.0);
    }

    #[test]
    fn test_get_funding_rate_empty() {
        // Returns 0.0 for empty data
        let data = FundingRateData {
            timestamps: vec![],
            rates: vec![],
        };
        let r = get_funding_rate(&data, 0, 9999);
        assert_eq!(r, 0.0);
    }

    #[test]
    fn test_resample_ohlcv_15m_to_1h() {
        // Resample 4 15-minute candles into 1 hourly candle
        let ms_15m = 15 * 60 * 1000;
        let base_ts = 0i64; // 00:00 UTC
        let df = DataFrame {
            timestamps: vec![
                base_ts,
                base_ts + ms_15m,
                base_ts + ms_15m * 2,
                base_ts + ms_15m * 3,
            ],
            open: vec![100.0, 102.0, 101.0, 103.0],
            high: vec![105.0, 106.0, 104.0, 107.0],
            low: vec![99.0, 101.0, 100.0, 102.0],
            close: vec![102.0, 101.0, 103.0, 106.0],
            volume: vec![10.0, 20.0, 15.0, 25.0],
            columns: HashMap::new(),
            str_columns: HashMap::new(),
        };

        let resampled = resample_ohlcv(&df, "1h");
        assert_eq!(resampled.len(), 1);
        assert_eq!(resampled.open[0], 100.0);     // first open
        assert_eq!(resampled.high[0], 107.0);      // max high
        assert_eq!(resampled.low[0], 99.0);        // min low
        assert_eq!(resampled.close[0], 106.0);     // last close
        assert_eq!(resampled.volume[0], 70.0);     // sum volume
    }

    #[test]
    fn test_resample_ohlcv_multiple_groups() {
        // 8 15-minute candles → 2 hourly candles
        let ms_15m = 15 * 60 * 1000;
        let ms_1h = 60 * 60 * 1000;
        let df = DataFrame {
            timestamps: (0..8).map(|i| i * ms_15m).collect(),
            open: vec![100.0; 8],
            high: vec![110.0, 120.0, 115.0, 105.0, 108.0, 112.0, 109.0, 111.0],
            low: vec![95.0; 8],
            close: vec![105.0; 8],
            volume: vec![10.0; 8],
            columns: HashMap::new(),
            str_columns: HashMap::new(),
        };

        let resampled = resample_ohlcv(&df, "1h");
        assert_eq!(resampled.len(), 2);
        assert_eq!(resampled.timestamps[0], 0);
        assert_eq!(resampled.timestamps[1], ms_1h);
        assert_eq!(resampled.high[0], 120.0);      // max of first 4
        assert_eq!(resampled.high[1], 112.0);      // max of last 4
        assert_eq!(resampled.volume[0], 40.0);     // 4 * 10
        assert_eq!(resampled.volume[1], 40.0);
    }
}
