/// ATR (Average True Range) — Wilder's smoothing (ta-lib compatible)
pub fn atr(high: &[f64], low: &[f64], close: &[f64], period: usize) -> Vec<f64> {
    let n = high.len();
    let mut result = vec![f64::NAN; n];
    if n < period + 1 {
        return result;
    }

    let tr = true_range(high, low, close);

    // Initial value: simple average of the first `period` TRs (ta-lib compatible)
    let mut sum = 0.0;
    for i in 1..=period {
        sum += tr[i];
    }
    result[period] = sum / period as f64;

    // Wilder's smoothing: ATR[i] = (ATR[i-1] * (period-1) + TR[i]) / period
    for i in (period + 1)..n {
        result[i] = (result[i - 1] * (period - 1) as f64 + tr[i]) / period as f64;
    }

    result
}

/// Compute True Range
pub fn true_range(high: &[f64], low: &[f64], close: &[f64]) -> Vec<f64> {
    let n = high.len();
    let mut tr = vec![0.0; n];
    tr[0] = high[0] - low[0];
    for i in 1..n {
        let hl = high[i] - low[i];
        let hc = (high[i] - close[i - 1]).abs();
        let lc = (low[i] - close[i - 1]).abs();
        tr[i] = hl.max(hc).max(lc);
    }
    tr
}

/// SMA (Simple Moving Average)
pub fn sma(data: &[f64], period: usize) -> Vec<f64> {
    rolling_mean(data, period)
}

/// Rolling Mean (= SMA) — NaN-safe, drift-free.
///
/// pandas rolling(window).mean() compatible:
/// - NaN if the window contains any NaN
/// - Returns exactly that value (or 0) if all window values are the same constant, or 0
///
/// NOTE: the previous implementation used naive incremental add/sub (`sum += new; sum -= old`),
/// which accumulated float drift on the order of 1e-16 even for windows that were entirely
/// zero, causing downstream results to diverge from Python pandas (e.g., the 2022-12-06 FTT
/// RSI case). To match the effect of pandas's rolling.mean using compensated summation, we
/// **recompute directly per window**. This is O(n * period), but since period is small the
/// measured performance impact is negligible.
pub fn rolling_mean(data: &[f64], period: usize) -> Vec<f64> {
    let n = data.len();
    let mut result = vec![f64::NAN; n];
    if period == 0 || n < period {
        return result;
    }
    let pf = period as f64;
    for i in (period - 1)..n {
        let mut sum = 0.0f64;
        let mut has_nan = false;
        for j in (i + 1 - period)..=i {
            let v = data[j];
            if v.is_nan() {
                has_nan = true;
                break;
            }
            sum += v;
        }
        if !has_nan {
            result[i] = sum / pf;
        }
    }
    result
}

/// EMA (Exponential Moving Average)
/// pandas ewm(span=period, adjust=False) compatible
pub fn ema(data: &[f64], period: usize) -> Vec<f64> {
    let n = data.len();
    let mut result = vec![f64::NAN; n];
    if n == 0 {
        return result;
    }

    let alpha = 2.0 / (period + 1) as f64;

    // pandas ewm(adjust=False): starts from the first valid value
    // result[0] = data[0], result[i] = alpha * data[i] + (1 - alpha) * result[i-1]
    result[0] = data[0];
    for i in 1..n {
        if data[i].is_nan() {
            result[i] = result[i - 1];
        } else {
            result[i] = alpha * data[i] + (1.0 - alpha) * result[i - 1];
        }
    }

    result
}

/// EMA on top of another series (e.g., SMA ATR → EMA)
/// Starts the EMA from the first valid value in a series that contains NaNs
pub fn ema_skip_nan(data: &[f64], period: usize) -> Vec<f64> {
    let n = data.len();
    let mut result = vec![f64::NAN; n];
    if n == 0 {
        return result;
    }

    let alpha = 2.0 / (period + 1) as f64;

    let mut started = false;
    for i in 0..n {
        if data[i].is_nan() {
            continue;
        }
        if !started {
            result[i] = data[i];
            started = true;
        } else {
            result[i] = alpha * data[i] + (1.0 - alpha) * result[i - 1];
        }
    }

    // Forward fill between valid points
    for i in 1..n {
        if result[i].is_nan() && !result[i - 1].is_nan() {
            result[i] = result[i - 1];
        }
    }

    result
}

/// Donchian Channel — rolling max/min
pub fn donchian_high(high: &[f64], period: usize) -> Vec<f64> {
    rolling_max(high, period)
}

pub fn donchian_low(low: &[f64], period: usize) -> Vec<f64> {
    rolling_min(low, period)
}

pub fn donchian_mid(high: &[f64], low: &[f64], period: usize) -> Vec<f64> {
    let dh = donchian_high(high, period);
    let dl = donchian_low(low, period);
    dh.iter()
        .zip(dl.iter())
        .map(|(h, l)| {
            if h.is_nan() || l.is_nan() {
                f64::NAN
            } else {
                (h + l) / 2.0
            }
        })
        .collect()
}

/// VWMA (Volume Weighted Moving Average)
/// = rolling_sum(close * volume, period) / rolling_sum(volume, period)
pub fn vwma(close: &[f64], volume: &[f64], period: usize) -> Vec<f64> {
    let vp: Vec<f64> = close.iter().zip(volume.iter()).map(|(c, v)| c * v).collect();
    let vp_sum = rolling_sum(&vp, period);
    let v_sum = rolling_sum(volume, period);

    vp_sum
        .iter()
        .zip(v_sum.iter())
        .map(|(vps, vs)| {
            if vps.is_nan() || vs.is_nan() || *vs == 0.0 {
                f64::NAN
            } else {
                vps / vs
            }
        })
        .collect()
}

/// Rolling sum
pub fn rolling_sum(data: &[f64], period: usize) -> Vec<f64> {
    let n = data.len();
    let mut result = vec![f64::NAN; n];
    if n < period {
        return result;
    }

    let mut sum = 0.0;
    for i in 0..period {
        sum += data[i];
    }
    result[period - 1] = sum;

    for i in period..n {
        sum += data[i] - data[i - period];
        result[i] = sum;
    }

    result
}

/// Shift: push the array back by n (leading entries become NaN)
pub fn shift(data: &[f64], n: usize) -> Vec<f64> {
    let len = data.len();
    let mut result = vec![f64::NAN; len];
    if n < len {
        result[n..].copy_from_slice(&data[..len - n]);
    }
    result
}

/// Rolling max (period-sized window) — O(n) monotonic deque algorithm
pub fn rolling_max(data: &[f64], period: usize) -> Vec<f64> {
    let n = data.len();
    let mut result = vec![f64::NAN; n];
    if n < period {
        return result;
    }

    // Monotonic decreasing deque: front = index of current max
    let mut deque: std::collections::VecDeque<usize> = std::collections::VecDeque::new();

    for i in 0..n {
        // Remove elements outside the window
        while let Some(&front) = deque.front() {
            if front + period <= i {
                deque.pop_front();
            } else {
                break;
            }
        }
        // Remove elements smaller than current (maintain decreasing order)
        while let Some(&back) = deque.back() {
            if data[back] <= data[i] {
                deque.pop_back();
            } else {
                break;
            }
        }
        deque.push_back(i);

        if i >= period - 1 {
            result[i] = data[*deque.front().unwrap()];
        }
    }

    result
}

/// Percentage change over a given period
/// pandas close.pct_change(period) compatible
pub fn pct_change(data: &[f64], period: usize) -> Vec<f64> {
    let n = data.len();
    let mut result = vec![f64::NAN; n];
    for i in period..n {
        if data[i - period] != 0.0 && !data[i - period].is_nan() && !data[i].is_nan() {
            result[i] = (data[i] - data[i - period]) / data[i - period];
        }
    }
    result
}

/// Rolling min (period-sized window) — O(n) monotonic deque algorithm
pub fn rolling_min(data: &[f64], period: usize) -> Vec<f64> {
    let n = data.len();
    let mut result = vec![f64::NAN; n];
    if n < period {
        return result;
    }

    // Monotonic increasing deque: front = index of current min
    let mut deque: std::collections::VecDeque<usize> = std::collections::VecDeque::new();

    for i in 0..n {
        // Remove elements outside the window
        while let Some(&front) = deque.front() {
            if front + period <= i {
                deque.pop_front();
            } else {
                break;
            }
        }
        // Remove elements larger than current (maintain increasing order)
        while let Some(&back) = deque.back() {
            if data[back] >= data[i] {
                deque.pop_back();
            } else {
                break;
            }
        }
        deque.push_back(i);

        if i >= period - 1 {
            result[i] = data[*deque.front().unwrap()];
        }
    }

    result
}

/// RSI (Relative Strength Index) — Wilder's smoothing
/// ta-lib / freqtrade compatible
/// Initial avg_gain/avg_loss via SMA, then Wilder's EMA
/// First valid value at index = period
pub fn rsi(close: &[f64], period: usize) -> Vec<f64> {
    let n = close.len();
    let mut result = vec![f64::NAN; n];
    if n <= period {
        return result;
    }

    // diff: delta[i] = close[i] - close[i-1], delta[0] = NaN
    let mut gain_sum = 0.0;
    let mut loss_sum = 0.0;
    for i in 1..=period {
        let delta = close[i] - close[i - 1];
        if delta > 0.0 {
            gain_sum += delta;
        } else {
            loss_sum += -delta;
        }
    }
    let mut avg_gain = gain_sum / period as f64;
    let mut avg_loss = loss_sum / period as f64;

    let rs = if avg_loss == 0.0 {
        f64::INFINITY
    } else {
        avg_gain / avg_loss
    };
    result[period] = 100.0 - (100.0 / (1.0 + rs));

    for i in (period + 1)..n {
        let delta = close[i] - close[i - 1];
        let gain = if delta > 0.0 { delta } else { 0.0 };
        let loss = if delta < 0.0 { -delta } else { 0.0 };
        avg_gain = (avg_gain * (period - 1) as f64 + gain) / period as f64;
        avg_loss = (avg_loss * (period - 1) as f64 + loss) / period as f64;
        let rs = if avg_loss == 0.0 {
            f64::INFINITY
        } else {
            avg_gain / avg_loss
        };
        result[i] = 100.0 - (100.0 / (1.0 + rs));
    }

    result
}

/// RSI — pandas SMA-only variant
///
/// Python source:
///   delta = close.diff()
///   gain = delta.where(delta > 0, 0.0).rolling(period).mean()
///   loss = (-delta.where(delta < 0, 0.0)).rolling(period).mean()
///   rs = gain / loss
///   rsi = 100 - (100 / (1 + rs))
///
/// Key differences:
/// - delta.where(delta > 0, 0.0): NaN (index 0) replaced with 0.0
/// - rolling(period).mean(): sliding window SMA (not Wilder's)
/// - First valid at index = period - 1 (gain[0]=0.0 so window [0..period-1] is valid)
pub fn rsi_sma(close: &[f64], period: usize) -> Vec<f64> {
    let n = close.len();
    let mut result = vec![f64::NAN; n];
    if n < period {
        return result;
    }

    // gain[i], loss[i]: delta.where(delta>0, 0.0) / (-delta.where(delta<0, 0.0))
    // delta[0] = NaN → where(..., 0.0) → 0.0
    let mut gain = vec![0.0f64; n];
    let mut loss = vec![0.0f64; n];
    for i in 1..n {
        let delta = close[i] - close[i - 1];
        if delta > 0.0 {
            gain[i] = delta;
        } else if delta < 0.0 {
            loss[i] = -delta;
        }
    }

    let avg_gain = rolling_mean(&gain, period);
    let avg_loss = rolling_mean(&loss, period);

    for i in (period - 1)..n {
        let ag = avg_gain[i];
        let al = avg_loss[i];
        if ag.is_nan() || al.is_nan() {
            continue;
        }
        // Python parity: `rs = gain / loss.replace(0, np.nan)` → if loss==0,
        // rs=NaN → rsi=NaN. Because rolling_mean is drift-free, a window that is
        // entirely 0 makes al exactly 0, so this branch fires correctly.
        if al == 0.0 {
            continue;
        }
        let rs = ag / al;
        result[i] = 100.0 - (100.0 / (1.0 + rs));
    }

    result
}

/// Rolling Standard Deviation — ddof=1 (pandas default)
/// pandas close.rolling(period).std() compatible
/// O(n) incremental: tracks running sum and sum-of-squares
pub fn rolling_std(data: &[f64], period: usize) -> Vec<f64> {
    let n = data.len();
    let mut result = vec![f64::NAN; n];
    if period < 2 || n < period {
        return result;
    }

    let pf = period as f64;
    let mut sum = 0.0;
    let mut sum_sq = 0.0;
    let mut nan_count = 0usize;

    // Initialize first window
    for i in 0..period {
        if data[i].is_nan() {
            nan_count += 1;
        } else {
            sum += data[i];
            sum_sq += data[i] * data[i];
        }
    }
    if nan_count == 0 {
        let mean = sum / pf;
        let var = (sum_sq - pf * mean * mean) / (pf - 1.0);
        result[period - 1] = if var > 0.0 { var.sqrt() } else { 0.0 };
    }

    // Slide window
    for i in period..n {
        let new_val = data[i];
        let old_val = data[i - period];
        if new_val.is_nan() {
            nan_count += 1;
        } else {
            sum += new_val;
            sum_sq += new_val * new_val;
        }
        if old_val.is_nan() {
            nan_count -= 1;
        } else {
            sum -= old_val;
            sum_sq -= old_val * old_val;
        }
        if nan_count == 0 {
            let mean = sum / pf;
            let var = (sum_sq - pf * mean * mean) / (pf - 1.0);
            result[i] = if var > 0.0 { var.sqrt() } else { 0.0 };
        }
    }

    result
}

/// Rolling Rank Percentile (0~1)
/// pandas rolling(period).rank(pct=True) compatible
/// Compute percentile rank of current value within window
/// rank(pct=True): ties use average rank, normalized as avg_rank / period (pandas compatible)
pub fn rolling_rank_pct(data: &[f64], period: usize) -> Vec<f64> {
    let n = data.len();
    let mut result = vec![f64::NAN; n];
    if n < period {
        return result;
    }

    for i in (period - 1)..n {
        let window = &data[(i + 1 - period)..=i];
        // NaN check
        if window.iter().any(|v| v.is_nan()) {
            continue;
        }
        let current = data[i];
        // Count values less than current (rank lower bound)
        let below = window.iter().filter(|&&v| v < current).count();
        // Count values equal to current (ties)
        let rank_count = window.iter().filter(|&&v| v == current).count();
        // average rank (1-based): mean of [below+1 .. below+rank_count]
        // = below + (rank_count + 1) / 2.0
        let avg_rank = below as f64 + (rank_count as f64 + 1.0) / 2.0;
        // pct: avg_rank / period — pandas rank(pct=True) compatible
        result[i] = avg_rank / period as f64;
    }

    result
}

/// Cumulative Sum
/// pandas cumsum() compatible — NaN propagation from first NaN
pub fn cumsum(data: &[f64]) -> Vec<f64> {
    let n = data.len();
    let mut result = vec![f64::NAN; n];
    let mut running = 0.0;
    let mut nan_seen = false;
    for i in 0..n {
        if nan_seen || data[i].is_nan() {
            nan_seen = true;
        } else {
            running += data[i];
            result[i] = running;
        }
    }
    result
}

/// VHF (Vertical Horizontal Filter)
/// VHF = |close[n] - close[0]| / sum(|close[i] - close[i-1]|, i=1..n)
/// Python: numerator = abs(close - close.shift(period))
///         denominator = abs(close.diff()).rolling(window=period).sum()
pub fn vhf(close: &[f64], period: usize) -> Vec<f64> {
    let n = close.len();
    let mut result = vec![f64::NAN; n];
    if n <= period {
        return result;
    }

    for i in period..n {
        let numerator = (close[i] - close[i - period]).abs();
        let mut denom = 0.0;
        for j in (i - period + 1)..=i {
            denom += (close[j] - close[j - 1]).abs();
        }
        if denom > 0.0 {
            result[i] = numerator / denom;
        }
    }

    result
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_vhf_trending() {
        // Monotonically rising series — trend is strong so VHF should be > 1.0
        // numerator = |close[n] - close[0]| = period (total movement)
        // denominator = period * 1.0 (rises by 1 each candle) = period
        // VHF = period / period = 1.0 (pure trend)
        let close: Vec<f64> = (0..=10).map(|i| i as f64).collect(); // [0,1,2,...,10]
        let result = vhf(&close, 5);
        // index 5: numerator=|5-0|=5, denom=|1-0|+|2-1|+|3-2|+|4-3|+|5-4|=5 => 1.0
        assert!(result[4].is_nan()); // before period-1 is NaN
        assert!((result[5] - 1.0).abs() < 1e-10);
    }

    #[test]
    fn test_vhf_sideways() {
        // Sideways: 0,1,0,1,0,1 — numerator (total movement) is small, denominator (sum) is large
        let close = vec![0.0, 1.0, 0.0, 1.0, 0.0, 1.0];
        let result = vhf(&close, 4);
        // index 4: close[4]=0, close[0]=0 => numerator=0 => VHF=0
        assert!(!result[4].is_nan());
        assert!((result[4]).abs() < 1e-10); // sideways → close to 0
    }

    #[test]
    fn test_sma_basic() {
        let data = vec![1.0, 2.0, 3.0, 4.0, 5.0];
        let result = sma(&data, 3);
        assert!(result[0].is_nan());
        assert!(result[1].is_nan());
        assert!((result[2] - 2.0).abs() < 1e-10); // (1+2+3)/3
        assert!((result[3] - 3.0).abs() < 1e-10); // (2+3+4)/3
        assert!((result[4] - 4.0).abs() < 1e-10); // (3+4+5)/3
    }

    #[test]
    fn test_ema_pandas_compat() {
        // pandas ewm(span=3, adjust=False) verification
        // alpha = 2/(3+1) = 0.5
        let data = vec![1.0, 2.0, 3.0, 4.0, 5.0];
        let result = ema(&data, 3);

        assert!((result[0] - 1.0).abs() < 1e-10);
        // ema[1] = 0.5*2 + 0.5*1 = 1.5
        assert!((result[1] - 1.5).abs() < 1e-10);
        // ema[2] = 0.5*3 + 0.5*1.5 = 2.25
        assert!((result[2] - 2.25).abs() < 1e-10);
    }

    #[test]
    fn test_atr_basic() {
        let high = vec![10.0, 11.0, 12.0, 13.0, 14.0];
        let low = vec![9.0, 9.5, 10.0, 11.0, 12.0];
        let close = vec![9.5, 10.5, 11.5, 12.5, 13.5];
        let result = atr(&high, &low, &close, 3);

        assert!(result[0].is_nan());
        assert!(result[1].is_nan());
        assert!(result[2].is_nan());
        assert!(!result[3].is_nan());
    }

    #[test]
    fn test_donchian_channel() {
        let high = vec![5.0, 8.0, 6.0, 9.0, 7.0];
        let low = vec![3.0, 4.0, 2.0, 5.0, 3.0];

        let dh = donchian_high(&high, 3);
        let dl = donchian_low(&low, 3);

        assert!(dh[0].is_nan());
        assert!(dh[1].is_nan());
        assert!((dh[2] - 8.0).abs() < 1e-10);
        assert!((dh[3] - 9.0).abs() < 1e-10);
        assert!((dl[2] - 2.0).abs() < 1e-10);
        assert!((dl[3] - 2.0).abs() < 1e-10);
    }

    #[test]
    fn test_vwma() {
        let close = vec![10.0, 20.0, 30.0, 40.0];
        let volume = vec![100.0, 200.0, 300.0, 400.0];
        let result = vwma(&close, &volume, 3);

        assert!(result[0].is_nan());
        assert!(result[1].is_nan());
        // (10*100 + 20*200 + 30*300) / (100+200+300) = 14000/600 = 23.333...
        assert!((result[2] - 23.333333333333332).abs() < 1e-10);
    }

    #[test]
    fn test_shift() {
        let data = vec![1.0, 2.0, 3.0, 4.0, 5.0];
        let result = shift(&data, 2);
        assert!(result[0].is_nan());
        assert!(result[1].is_nan());
        assert_eq!(result[2], 1.0);
        assert_eq!(result[3], 2.0);
        assert_eq!(result[4], 3.0);
    }

    #[test]
    fn test_rolling_sum() {
        let data = vec![1.0, 2.0, 3.0, 4.0, 5.0];
        let result = rolling_sum(&data, 3);
        assert!(result[0].is_nan());
        assert!(result[1].is_nan());
        assert!((result[2] - 6.0).abs() < 1e-10);
        assert!((result[3] - 9.0).abs() < 1e-10);
        assert!((result[4] - 12.0).abs() < 1e-10);
    }

    #[test]
    fn test_pct_change() {
        // period=1: (v[i] - v[i-1]) / v[i-1]
        let data = vec![100.0, 110.0, 99.0, 110.0];
        let result = pct_change(&data, 1);
        assert!(result[0].is_nan());
        assert!((result[1] - 0.1).abs() < 1e-10);   // (110-100)/100 = 0.1
        assert!((result[2] - (-0.1)).abs() < 1e-10); // (99-110)/110 ≈ -0.1
        // period=2
        let result2 = pct_change(&data, 2);
        assert!(result2[0].is_nan());
        assert!(result2[1].is_nan());
        assert!((result2[2] - (-0.01)).abs() < 1e-10); // (99-100)/100 = -0.01
    }

    #[test]
    fn test_true_range() {
        let high = vec![10.0, 12.0];
        let low = vec![8.0, 9.0];
        let close = vec![9.0, 11.0];
        let tr = true_range(&high, &low, &close);
        assert!((tr[0] - 2.0).abs() < 1e-10); // 10-8
        assert!((tr[1] - 3.0).abs() < 1e-10); // max(12-9, |12-9|, |9-9|) = 3
    }

    #[test]
    fn test_rsi_basic() {
        // period=2: first RSI at index 2
        // close = [10, 12, 11, 14, 13]
        // delta = [NaN, 2, -1, 3, -1]
        // initial (period=2): gain_sum=2, loss_sum=1 => avg_gain=1, avg_loss=0.5
        // RSI[2] = 100 - 100/(1 + 2.0) = 66.666...
        let close = vec![10.0, 12.0, 11.0, 14.0, 13.0];
        let result = rsi(&close, 2);
        assert!(result[0].is_nan());
        assert!(result[1].is_nan());
        assert!((result[2] - 66.666_666_666_666_67).abs() < 1e-6);
    }

    #[test]
    fn test_rsi_all_gains() {
        // All gains: RSI=100
        let close = vec![1.0, 2.0, 3.0, 4.0, 5.0];
        let result = rsi(&close, 3);
        assert!((result[3] - 100.0).abs() < 1e-10);
        assert!((result[4] - 100.0).abs() < 1e-10);
    }

    #[test]
    fn test_rsi_all_losses() {
        // All losses: RSI=0
        let close = vec![5.0, 4.0, 3.0, 2.0, 1.0];
        let result = rsi(&close, 3);
        assert!((result[3] - 0.0).abs() < 1e-10);
        assert!((result[4] - 0.0).abs() < 1e-10);
    }

    #[test]
    fn test_rolling_std_basic() {
        // [2, 4, 4, 4, 5, 5, 7, 9] — compare with pandas reference values
        let data = vec![2.0, 4.0, 4.0, 4.0, 5.0, 5.0, 7.0, 9.0];
        let result = rolling_std(&data, 4);
        // Below window size: NaN
        assert!(result[0].is_nan());
        assert!(result[1].is_nan());
        assert!(result[2].is_nan());
        // index 3: [2,4,4,4] mean=3.5, var=((2-3.5)^2+(4-3.5)^2+(4-3.5)^2+(4-3.5)^2)/3
        //        = (2.25+0.25+0.25+0.25)/3 = 3/3 = 1.0, std=1.0
        assert!((result[3] - 1.0).abs() < 1e-10);
        // index 4: [4,4,4,5] mean=4.25, std=0.5
        assert!((result[4] - 0.5).abs() < 1e-10);
    }

    #[test]
    fn test_rolling_std_constant() {
        // Constant series: std=0
        let data = vec![3.0, 3.0, 3.0, 3.0, 3.0];
        let result = rolling_std(&data, 3);
        assert!(result[0].is_nan());
        assert!(result[1].is_nan());
        assert!((result[2] - 0.0).abs() < 1e-10);
    }

    #[test]
    fn test_rolling_rank_pct_basic() {
        // [1, 2, 3, 4, 5] — period=3
        // index 2: window=[1,2,3], current=3 → below=2, count=1 → avg_rank=3.0 → pct=3/3=1.0
        // pandas rolling(3).rank(pct=True) → [NaN, NaN, 1.0, 1.0, 1.0]
        let data = vec![1.0, 2.0, 3.0, 4.0, 5.0];
        let result = rolling_rank_pct(&data, 3);
        assert!(result[0].is_nan());
        assert!(result[1].is_nan());
        assert!((result[2] - 1.0).abs() < 1e-10);
        assert!((result[3] - 1.0).abs() < 1e-10);
        assert!((result[4] - 1.0).abs() < 1e-10);
    }

    #[test]
    fn test_rolling_rank_pct_ties() {
        // [5, 3, 3, 3, 5] — period=4
        // index 3: window=[5,3,3,3], current=3
        //   below=0, count=3 → avg_rank = 0 + (3+1)/2 = 2.0 → pct=2.0/4=0.5
        // index 4: window=[3,3,3,5], current=5
        //   below=3, count=1 → avg_rank = 3 + (1+1)/2 = 4.0 → pct=4.0/4=1.0
        // pandas rolling(4).rank(pct=True) → [NaN, NaN, NaN, 0.5, 1.0]
        let data = vec![5.0, 3.0, 3.0, 3.0, 5.0];
        let result = rolling_rank_pct(&data, 4);
        assert!(result[2].is_nan());
        assert!((result[3] - 0.5).abs() < 1e-10);
        assert!((result[4] - 1.0).abs() < 1e-10);
    }

    #[test]
    fn test_rolling_rank_pct_middle() {
        // [1, 3, 5] — period=3, index 2: window=[1,3,5], current=5 (max value)
        // below=2, count=1 → avg_rank=3.0 → pct=3/3=1.0
        // pandas rolling(3).rank(pct=True) → 1.0
        let data = vec![1.0, 3.0, 5.0];
        let result = rolling_rank_pct(&data, 3);
        assert!((result[2] - 1.0).abs() < 1e-10);

        // [9,5,1] — period=3, index 2: window=[9,5,1], current=1 (min value)
        // below=0, count=1 → avg_rank=1.0 → pct=1/3≈0.333
        // pandas rolling(3).rank(pct=True) → 0.333...
        let data2 = vec![9.0, 5.0, 1.0];
        let result2 = rolling_rank_pct(&data2, 3);
        assert!((result2[2] - 1.0 / 3.0).abs() < 1e-10);

        // [3, 1, 2] — period=3, index 2: window=[3,1,2], current=2
        // below=1, count=1 → avg_rank=2.0 → pct=2/3≈0.666
        // pandas rolling(3).rank(pct=True) → 0.666...
        let data3 = vec![3.0, 1.0, 2.0];
        let result3 = rolling_rank_pct(&data3, 3);
        assert!((result3[2] - 2.0 / 3.0).abs() < 1e-10);
    }

    #[test]
    fn test_cumsum_basic() {
        // Simple cumsum test
        let data = vec![1.0, 2.0, 3.0, 4.0];
        let result = cumsum(&data);
        assert!((result[0] - 1.0).abs() < 1e-10);
        assert!((result[1] - 3.0).abs() < 1e-10);
        assert!((result[2] - 6.0).abs() < 1e-10);
        assert!((result[3] - 10.0).abs() < 1e-10);
    }

    #[test]
    fn test_cumsum_with_negatives() {
        // OBV pattern: mixed positive/negative
        let data = vec![100.0, -50.0, 200.0, -30.0];
        let result = cumsum(&data);
        assert!((result[0] - 100.0).abs() < 1e-10);
        assert!((result[1] - 50.0).abs() < 1e-10);
        assert!((result[2] - 250.0).abs() < 1e-10);
        assert!((result[3] - 220.0).abs() < 1e-10);
    }

    #[test]
    fn test_cumsum_nan_propagation() {
        // NaN propagation after first NaN
        let data = vec![1.0, f64::NAN, 3.0, 4.0];
        let result = cumsum(&data);
        assert!((result[0] - 1.0).abs() < 1e-10);
        assert!(result[1].is_nan());
        assert!(result[2].is_nan());
        assert!(result[3].is_nan());
    }

    #[test]
    fn test_rsi_sma_first_valid_index() {
        // period=14: first valid at index 13 (period-1)
        // Python: delta[0]=NaN→gain[0]=0.0, rolling(14) window [0..13] = 14 values, all valid
        // close = [10,12,11,14,13,15,16,14,17,15,18,19,17,20, ...]
        let close = vec![
            10.0, 12.0, 11.0, 14.0, 13.0, 15.0, 16.0, 14.0, 17.0, 15.0, 18.0, 19.0, 17.0, 20.0,
            18.0, 22.0, 21.0, 23.0, 22.0, 24.0,
        ];
        let result = rsi_sma(&close, 14);

        // index 0~12 are NaN
        for i in 0..13 {
            assert!(result[i].is_nan(), "index {} should be NaN", i);
        }
        // index 13 is valid
        assert!(!result[13].is_nan(), "index 13 should be valid");
        // Python computed value: 69.230769
        assert!(
            (result[13] - 69.230769).abs() < 1e-4,
            "index 13 = {} (expected ~69.23)",
            result[13]
        );
    }

    #[test]
    fn test_rsi_sma_pandas_compat() {
        // Compare with Python values (period=14, 20 data points)
        // delta.where(delta>0, 0.0).rolling(14).mean()
        let close = vec![
            10.0, 12.0, 11.0, 14.0, 13.0, 15.0, 16.0, 14.0, 17.0, 15.0, 18.0, 19.0, 17.0, 20.0,
            18.0, 22.0, 21.0, 23.0, 22.0, 24.0,
        ];
        let result = rsi_sma(&close, 14);

        // Python reference values:
        // index 13: 69.230769
        // index 14: 64.285714
        // index 15: 66.666667
        // index 16: 66.666667
        // index 17: 65.517241
        let expected = vec![
            (13, 69.230769f64),
            (14, 64.285714),
            (15, 66.666667),
            (16, 66.666667),
            (17, 65.517241),
        ];
        for (i, exp) in expected {
            assert!(
                (result[i] - exp).abs() < 1e-4,
                "index {} = {} (expected {})",
                i,
                result[i],
                exp
            );
        }
    }

    #[test]
    fn test_rsi_sma_all_gains() {
        // Python parity: `rs = gain / loss.replace(0, np.nan)` → if loss==0,
        // rs=NaN → rsi=NaN. (default pandas behavior)
        let close = vec![1.0, 2.0, 3.0, 4.0, 5.0, 6.0];
        let result = rsi_sma(&close, 3);
        assert!(result[2].is_nan(), "all gains → loss=0 → NaN (pandas parity)");
        assert!(result[3].is_nan());
    }

    #[test]
    fn test_rsi_sma_all_losses() {
        // All losses: gain=0 → RS=0 → RSI=0
        let close = vec![6.0, 5.0, 4.0, 3.0, 2.0, 1.0];
        let result = rsi_sma(&close, 3);
        // index >= 2: gain=0.0, loss>0 → RS=0 → RSI=0
        // Note: rolling(3) window has gain[0]=0 (delta[0]=NaN→0), gain[1]=0, gain[2]=0
        assert!((result[2] - 0.0).abs() < 1e-10);
    }
}
