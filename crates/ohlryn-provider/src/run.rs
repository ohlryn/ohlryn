//! A resolved Ohlryn run on `ohlryn-engine`, without Python types.
//!
//! The Python adapter resolves the run and loads every candle the canonical
//! loop would; this module only assembles those inputs the way the Python
//! engine does and runs them. Small settings arrive as JSON text, bulk numbers
//! as columns, and equity leaves as packed little-endian columns
//! (`pack_equity`), since a run has as many equity points as bars.
use std::collections::{BTreeMap, HashMap};
use std::sync::Arc;

use ohlryn_engine::{
    backtester::{
        BacktestConfig, Backtester, MarginMode, StrategyConfig, schedule_frame_key,
        schedule_variant_params,
    },
    data::{self, DataFrame, FundingRateData},
    quantity::QuantityRule,
    session::{Sessions, ordered},
    strategy::{IStrategy, ParamScheduleEntry},
    trade::EquityPoint,
};
use rayon::prelude::*;
use serde::Deserialize;
use sha2::{Digest, Sha256};

use crate::Catalog;

/// Why a run did not produce a result: bad input (`Input`), or the loop failed (`Run`).
#[derive(Debug, PartialEq)]
pub enum Error {
    Input(String),
    Run(String),
}

impl Error {
    fn input(message: impl Into<String>) -> Self {
        Self::Input(message.into())
    }
}

type Result<T> = std::result::Result<T, Error>;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Entry {
    class_name: String,
    id: String,
    instrument_ids: Vec<String>,
    timeframe: String,
    #[serde(default)]
    informative_timeframes: Vec<String>,
    parameters: serde_json::Value,
    capital_weight: f64,
    /// Half-open windows `[start_ms, end_ms)` Ohlryn validated; empty without a schedule.
    schedule: Vec<ScheduleWindow>,
    /// The strategy's own cost model (canonical `cost_model_for`).
    costs: EntryCosts,
    #[serde(default)]
    portfolio_execution: ohlryn_engine::portfolio::PortfolioExecution,
    #[serde(default)]
    resolved_portfolio: Option<ohlryn_engine::portfolio::ResolvedPortfolio>,
    /// The calendar the strategy decides in, looked up in the run's `sessions`.
    #[serde(default)]
    calendar: Option<String>,
    /// Whether the strategy holds its stop and target itself (`local`), so they
    /// act only while its calendar takes orders.
    #[serde(default = "held_locally")]
    watched_stop: bool,
    #[serde(default = "held_locally")]
    watched_target: bool,
    /// Per instrument, `[first, last]` runs of the base candles the strategy's
    /// calendar keeps (canonical `filter_calendar_overlaps`). The rest still
    /// price the instrument; the strategy neither reads nor decides on them.
    #[serde(default)]
    session_bars: HashMap<String, Vec<[i64; 2]>>,
    /// The finer timeframe the base candles were built from, one per session.
    /// Its candles arrive in the informative slot and price the instrument;
    /// the strategy does not read them.
    #[serde(default)]
    session_bars_from: Option<String>,
    /// Per instrument, `[instant, price]` fill rows after the calendar's close.
    #[serde(default)]
    after_close_fills: HashMap<String, Vec<(i64, f64)>>,
}

fn held_locally() -> bool {
    true
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct EntryCosts {
    commission_rate: f64,
    slippage_rate: f64,
    funding_enabled: bool,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ScheduleWindow {
    start_ms: i64,
    end_ms: i64,
    params: serde_json::Map<String, serde_json::Value>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ResolvedRun {
    entries: Vec<Entry>,
    start_ms: i64,
    end_ms: i64,
    initial_cash: f64,
    commission_rate: f64,
    slippage_rate: f64,
    margin_policy: String,
    #[serde(default)]
    max_leverage: Option<f64>,
    // Old margin payloads omit this permission. None preserves their policy
    // default: margin permits shorts, cash forbids them.
    #[serde(default)]
    short_enabled: Option<bool>,
    #[serde(default)]
    daily_candles: HashMap<String, Vec<ohlryn_engine::daily::DailyCandle>>,
    #[serde(default)]
    strict_market_orders: bool,
    #[serde(default)]
    sessions: Option<Sessions>,
    maintenance_margin_rate: f64,
    funding_enabled: bool,
    /// `[quantity_step, min_quantity, min_notional]` per instrument that has any;
    /// the portfolio stage sizes by them (Python `InstrumentSpec`).
    #[serde(default)]
    quantity_rules: BTreeMap<String, [Option<f64>; 3]>,
    /// `[effective_from_ms, quantity_step, min_quantity, min_notional]` entries
    /// per instrument with a rule history (Python `InstrumentSpec.rule_history`).
    #[serde(default)]
    quantity_rule_history: BTreeMap<String, Vec<RuleHistoryEntry>>,
}

/// `[effective_from_ms, quantity_step, min_quantity, min_notional]`.
type RuleHistoryEntry = (i64, Option<f64>, Option<f64>, Option<f64>);

/// Parameter variants of a document's one strategy on one input.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ResolvedVariants {
    run: ResolvedRun,
    /// Each variant's complete strategy parameters, validated and narrowed by Ohlryn.
    variants: Vec<serde_json::Map<String, serde_json::Value>>,
}

/// One candle column set: open-time milliseconds and OHLCV, all the same length.
pub struct Candles {
    pub timestamps: Vec<i64>,
    pub open: Vec<f64>,
    pub high: Vec<f64>,
    pub low: Vec<f64>,
    pub close: Vec<f64>,
    pub volume: Vec<f64>,
}

impl Candles {
    fn into_frame(self) -> Result<DataFrame> {
        let n = self.timestamps.len();
        let values = [&self.open, &self.high, &self.low, &self.close, &self.volume];
        if n == 0
            || values.iter().any(|x| x.len() != n)
            || self.timestamps.windows(2).any(|w| w[0] >= w[1])
        {
            return Err(Error::input(
                "candles require equal-length columns and increasing timestamps",
            ));
        }
        if values.iter().any(|x| x.iter().any(|v| !v.is_finite())) {
            return Err(Error::input("candles require finite prices and volumes"));
        }
        Ok(DataFrame {
            timestamps: self.timestamps,
            open: self.open,
            high: self.high,
            low: self.low,
            close: self.close,
            volume: self.volume,
            columns: HashMap::new(),
            str_columns: HashMap::new(),
        })
    }
}

/// Candles of one strategy entry's instrument: the base timeframe when
/// `timeframe` is `None`, else that informative timeframe.
pub struct CandleInput {
    pub entry: usize,
    pub pair: String,
    pub timeframe: Option<String>,
    pub candles: Candles,
}

/// One funding series. Settlement instants are rounded up to milliseconds by
/// the caller, so the `(prev, current]` settlement window gives the canonical
/// nanosecond answer.
pub struct FundingInput {
    pub pair: String,
    pub timestamps: Vec<i64>,
    pub rates: Vec<f64>,
}

/// One declared auxiliary series of a strategy entry's instrument, at candle instants.
pub struct SeriesInput {
    pub entry: usize,
    pub pair: String,
    pub name: String,
    pub timestamps: Vec<i64>,
    pub values: Vec<f64>,
}

struct Series {
    timestamps: Vec<i64>,
    values: Vec<f64>,
}

struct EntryCandles {
    base: Candles,
    informative: BTreeMap<String, Candles>,
}

/// One run's result: trades and funding settlements as JSON, equity packed,
/// and a digest of each instrument's analyzed inputs.
pub struct RunOutput {
    pub trades: String,
    pub equity: Vec<u8>,
    pub data_fingerprints: BTreeMap<String, String>,
    pub funding_events: String,
    pub analysis: Option<AnalysisOutput>,
}

/// Every variant's trades as JSON, their equity packed one after another, and
/// each variant's number of equity points.
pub struct VariantsOutput {
    pub trades: Vec<String>,
    pub equity: Vec<u8>,
    pub lengths: Vec<usize>,
}

fn series_inputs(
    entries: usize,
    columns: Vec<SeriesInput>,
) -> Result<Vec<HashMap<String, BTreeMap<String, Series>>>> {
    let mut inputs: Vec<HashMap<String, BTreeMap<String, Series>>> =
        (0..entries).map(|_| HashMap::new()).collect();
    for input in columns {
        let label = format!("{} {}", input.pair, input.name);
        let series = Series {
            timestamps: input.timestamps,
            values: input.values,
        };
        if series.timestamps.len() != series.values.len()
            || series.timestamps.windows(2).any(|w| w[0] >= w[1])
        {
            return Err(Error::input(format!(
                "{label} requires equal lengths and increasing timestamps"
            )));
        }
        let slot = inputs
            .get_mut(input.entry)
            .ok_or_else(|| Error::input(format!("series for unknown entry {}", input.entry)))?
            .entry(input.pair)
            .or_default();
        if slot.insert(input.name, series).is_some() {
            return Err(Error::input(format!("duplicate series {label}")));
        }
    }
    Ok(inputs)
}

/// Joins a strategy's declared series onto its base candles, each as a column of
/// its name: Python `rows.merge(series[["date", name]], on="date", how="left")`
/// -- the value at the candle's own instant, NaN where the series has none.
fn attach_series(
    frame: &mut DataFrame,
    declared: &[&str],
    pair: &str,
    mut supplied: BTreeMap<String, Series>,
) -> Result<()> {
    for name in declared {
        let series = supplied
            .remove(*name)
            .ok_or_else(|| Error::input(format!("no {name} series for {pair}")))?;
        let mut next = 0;
        let mut joined = Vec::with_capacity(frame.timestamps.len());
        for &time in &frame.timestamps {
            while next < series.timestamps.len() && series.timestamps[next] < time {
                next += 1;
            }
            let matched = next < series.timestamps.len() && series.timestamps[next] == time;
            joined.push(if matched {
                series.values[next]
            } else {
                f64::NAN
            });
        }
        frame.add_column(name, joined);
    }
    if !supplied.is_empty() {
        return Err(Error::input(format!("unused series for {pair}")));
    }
    Ok(())
}

fn candle_inputs(
    entries: usize,
    columns: Vec<CandleInput>,
) -> Result<Vec<HashMap<String, EntryCandles>>> {
    type Partial = (Option<Candles>, BTreeMap<String, Candles>);
    let mut partial: Vec<HashMap<String, Partial>> = (0..entries).map(|_| HashMap::new()).collect();
    for input in columns {
        let label = format!(
            "{} {}",
            input.pair,
            input.timeframe.as_deref().unwrap_or("base")
        );
        let slot = partial
            .get_mut(input.entry)
            .ok_or_else(|| Error::input(format!("candles for unknown entry {}", input.entry)))?
            .entry(input.pair)
            .or_default();
        let duplicate = match input.timeframe {
            None => slot.0.replace(input.candles).is_some(),
            Some(tf) => slot.1.insert(tf, input.candles).is_some(),
        };
        if duplicate {
            return Err(Error::input(format!("duplicate candles for {label}")));
        }
    }
    partial
        .into_iter()
        .map(|pairs| {
            pairs
                .into_iter()
                .map(|(pair, (base, informative))| {
                    let base =
                        base.ok_or_else(|| Error::input(format!("no base candles for {pair}")))?;
                    Ok((pair, EntryCandles { base, informative }))
                })
                .collect()
        })
        .collect()
}

fn require_informative_declaration(
    strategy: &dyn IStrategy,
    primary: &str,
    configured: &[String],
) -> Result<()> {
    let resampled = strategy.resampled_informative_timeframes();
    for tf in strategy.informative_timeframes() {
        if tf != primary && !resampled.contains(&tf) && !configured.iter().any(|value| value == tf)
        {
            return Err(Error::input(format!(
                "undeclared informative timeframe {tf}; add it to informative_timeframes"
            )));
        }
    }
    Ok(())
}

/// The base frame with every informative timeframe the strategy reads,
/// computed with the strategy's current parameters and joined.
///
/// The base run and every schedule variant are built from the same inputs by
/// this one procedure. A timeframe the strategy declares in
/// `resampled_informative_timeframes` is resampled from this run's base rather
/// than read from storage, as its Python counterpart resamples its own frame.
fn merged_frame(
    strategy: &dyn IStrategy,
    pair: &str,
    timeframe: &str,
    base: &DataFrame,
    informative: &BTreeMap<String, DataFrame>,
) -> Result<DataFrame> {
    let mut frame = base.clone();
    let mut timeframes: Vec<String> = informative.keys().cloned().collect();
    for tf in strategy.resampled_informative_timeframes() {
        if !timeframes.iter().any(|value| value == tf) {
            timeframes.push(tf.to_string());
        }
    }
    if strategy.informative_timeframes().contains(&timeframe) {
        timeframes.push(timeframe.to_string());
    }
    for tf in &timeframes {
        let tf = tf.as_str();
        let mut inf = if tf == timeframe {
            base.clone()
        } else if strategy.resampled_informative_timeframes().contains(&tf) {
            data::resample_ohlcv(base, tf)
        } else {
            informative
                .get(tf)
                .ok_or_else(|| Error::input(format!("no informative candles for {pair} {tf}")))?
                .clone()
        };
        strategy.calculate_informative_indicators(pair, tf, &mut inf);
        data::merge_informative_pair(&mut frame, &inf, timeframe, tf);
    }
    Ok(frame)
}

fn quantity_rules_of(
    rules: &BTreeMap<String, [Option<f64>; 3]>,
) -> Result<HashMap<String, QuantityRule>> {
    rules
        .iter()
        .map(|(pair, [step, min_quantity, min_notional])| {
            QuantityRule::new(*step, *min_quantity, *min_notional)
                .map(|rule| (pair.clone(), rule))
                .map_err(|error| Error::input(format!("quantity rule for {pair}: {error:?}")))
        })
        .collect()
}

fn quantity_rule_history_of(
    history: &BTreeMap<String, Vec<RuleHistoryEntry>>,
) -> Result<HashMap<String, Vec<(i64, QuantityRule)>>> {
    history
        .iter()
        .map(|(pair, entries)| {
            if entries.windows(2).any(|pair| pair[0].0 >= pair[1].0) {
                return Err(Error::input(format!(
                    "quantity rule history for {pair} is not in increasing effective order"
                )));
            }
            entries
                .iter()
                .map(|(effective, step, min_quantity, min_notional)| {
                    QuantityRule::new(*step, *min_quantity, *min_notional)
                        .map(|rule| (*effective, rule))
                        .map_err(|error| {
                            Error::input(format!("quantity rule history for {pair}: {error:?}"))
                        })
                })
                .collect::<Result<Vec<_>>>()
                .map(|entries| (pair.clone(), entries))
        })
        .collect()
}

/// Digest of a frame exactly as it is analyzed and run: informative columns
/// included, ordered by name, NaNs by their IEEE bits.
fn frame_digest(df: &DataFrame) -> Vec<u8> {
    let mut hash = Sha256::new();
    hash.update(b"ohlryn.native.frame.v1\0");
    for time in &df.timestamps {
        hash.update(time.to_le_bytes());
    }
    let mut columns: BTreeMap<&str, &[f64]> = BTreeMap::from([
        ("open", df.open.as_slice()),
        ("high", df.high.as_slice()),
        ("low", df.low.as_slice()),
        ("close", df.close.as_slice()),
        ("volume", df.volume.as_slice()),
    ]);
    for (key, values) in &df.columns {
        columns.insert(key, values);
    }
    for (key, values) in columns {
        hash.update(key.as_bytes());
        hash.update([0]);
        for value in values {
            hash.update(value.to_bits().to_le_bytes());
        }
    }
    for (key, values) in df.str_columns.iter().collect::<BTreeMap<_, _>>() {
        hash.update(key.as_bytes());
        hash.update([0]);
        for value in values {
            hash.update(value.as_bytes());
            hash.update([0]);
        }
    }
    hash.finalize().to_vec()
}

fn margin_mode_of(policy: &str) -> Result<MarginMode> {
    match policy {
        "cash" => Ok(MarginMode::Cash),
        "cross" => Ok(MarginMode::Cross),
        "isolated" => Ok(MarginMode::Isolated),
        other => Err(Error::input(format!("unsupported margin {other}"))),
    }
}

fn funding_series_of(
    enabled: bool,
    funding: Vec<FundingInput>,
) -> Result<HashMap<String, FundingRateData>> {
    if !enabled && !funding.is_empty() {
        return Err(Error::input(
            "funding series supplied for a run without funding",
        ));
    }
    let mut funding_series = HashMap::new();
    for FundingInput {
        pair,
        timestamps,
        rates,
    } in funding
    {
        if timestamps.len() != rates.len() || timestamps.windows(2).any(|w| w[0] > w[1]) {
            return Err(Error::input(format!(
                "funding series for {pair} requires equal lengths and ordered timestamps"
            )));
        }
        if rates.iter().any(|rate| !rate.is_finite()) {
            return Err(Error::input(format!(
                "funding series for {pair} contains non-finite rates"
            )));
        }
        if funding_series
            .insert(pair.clone(), FundingRateData { timestamps, rates })
            .is_some()
        {
            return Err(Error::input(format!("duplicate funding series for {pair}")));
        }
    }
    Ok(funding_series)
}

fn backtester(
    run: &ResolvedRun,
    strategies: Vec<StrategyConfig>,
    timeframe: String,
    markets: MarketFrames,
) -> Result<Backtester> {
    let mut backtester = Backtester::new(BacktestConfig {
        timeframe,
        strategies,
        start_date: run.start_ms,
        end_date: run.end_ms,
        initial_capital: run.initial_cash,
        commission_rate: run.commission_rate,
        slippage_rate: run.slippage_rate,
        margin_mode: margin_mode_of(&run.margin_policy)?,
        maintenance_margin_rate: run.maintenance_margin_rate,
        apply_funding_fee: run.funding_enabled,
    })
    .with_quantity_rules(quantity_rules_of(&run.quantity_rules)?)
    .with_quantity_rule_history(quantity_rule_history_of(&run.quantity_rule_history)?)
    .with_daily_candles(run.daily_candles.clone())
    .with_strict_market_orders(run.strict_market_orders)
    .with_max_leverage(run.max_leverage);
    if let Some(enabled) = run.short_enabled {
        backtester = backtester.with_short_enabled(enabled);
    }
    Ok(match &run.sessions {
        Some(sessions) => backtester.with_sessions(sessions.clone(), markets),
        None => backtester,
    })
}

type RawFrames = Vec<(String, DataFrame, BTreeMap<String, DataFrame>)>;

/// Each instrument's market candles per timeframe, keyed `(pair, timeframe)`.
type MarketFrames = HashMap<(String, String), DataFrame>;

/// The base candles a strategy reads: those its calendar keeps (`runs`), or
/// all of them. Where it keeps fewer, the whole frame is recorded in `markets`
/// as the instrument's market candles.
fn session_frame(
    base: DataFrame,
    pair: &str,
    timeframe: &str,
    runs: Option<&Vec<[i64; 2]>>,
    markets: Option<&mut MarketFrames>,
) -> Result<DataFrame> {
    let Some(runs) = runs else {
        return Ok(base);
    };
    if !ordered(runs) {
        return Err(Error::input(format!(
            "session bars of {pair} must be ordered and disjoint"
        )));
    }
    let kept = base.within(runs);
    if let Some(markets) = markets {
        record_market(markets, pair, timeframe, base)?;
    }
    Ok(kept)
}

/// The finer candles session candles were built from, taken out of the
/// informative slot they travel in: the instrument's market candles, recorded
/// in `markets` under their own timeframe.
fn session_source(
    supplied: &mut BTreeMap<String, Candles>,
    source: Option<&str>,
    pair: &str,
    markets: Option<&mut MarketFrames>,
) -> Result<Option<Vec<u8>>> {
    let Some(source) = source else {
        return Ok(None);
    };
    let market = supplied
        .remove(source)
        .ok_or_else(|| Error::input(format!("no {source} candles for {pair}")))?
        .into_frame()?;
    let digest = frame_digest(&market);
    if let Some(markets) = markets {
        record_market(markets, pair, source, market)?;
    }
    Ok(Some(digest))
}

/// Record an instrument's market candles at one timeframe; every strategy that
/// sends them must send the same candles.
fn record_market(
    markets: &mut MarketFrames,
    pair: &str,
    timeframe: &str,
    frame: DataFrame,
) -> Result<()> {
    let key = (pair.to_string(), timeframe.to_string());
    match markets.get(&key) {
        Some(known)
            if known.timestamps != frame.timestamps
                || known.open != frame.open
                || known.high != frame.high
                || known.low != frame.low
                || known.close != frame.close =>
        {
            Err(Error::input(format!(
                "conflicting {timeframe} market candles for {pair}"
            )))
        }
        Some(_) => Ok(()),
        None => {
            markets.insert(key, frame);
            Ok(())
        }
    }
}

#[allow(clippy::too_many_arguments)]
fn prepare_raw(
    strategy: &dyn IStrategy,
    entry: &StrategyConfig,
    configured: &[String],
    declared: &[&str],
    bars: &HashMap<String, Vec<[i64; 2]>>,
    source: Option<&str>,
    mut markets: Option<&mut MarketFrames>,
    mut candles: HashMap<String, EntryCandles>,
    mut series: HashMap<String, BTreeMap<String, Series>>,
) -> Result<(RawFrames, Vec<(String, String, Vec<u8>)>)> {
    let timeframe = entry
        .timeframe
        .as_deref()
        .expect("every entry has a timeframe");
    let mut fingerprints = Vec::new();
    require_informative_declaration(strategy, timeframe, configured)?;
    // Raw candles are kept so that every schedule variant is rebuilt from the same input.
    let mut raw: RawFrames = Vec::new();
    for pair in &entry.pairs {
        let input = candles
            .remove(pair)
            .ok_or_else(|| Error::input(format!("no candles for {pair}")))?;
        let mut base = input.base.into_frame()?;
        // Joined before the digest, which then covers the series columns too.
        attach_series(
            &mut base,
            declared,
            pair,
            series.remove(pair).unwrap_or_default(),
        )?;
        let mut input_hash = Sha256::new();
        input_hash.update(frame_digest(&base));
        let mut informative = BTreeMap::new();
        let mut supplied = input.informative;
        if let Some(digest) = session_source(&mut supplied, source, pair, markets.as_deref_mut())? {
            input_hash.update(b"session-source\0");
            input_hash.update(digest);
        }
        let resampled = strategy.resampled_informative_timeframes();
        let mut timeframes = configured.to_vec();
        for tf in &resampled {
            if !timeframes.iter().any(|value| value == tf) {
                timeframes.push(tf.to_string());
            }
        }
        for tf in &timeframes {
            let tf = tf.as_str();
            input_hash.update(tf.as_bytes());
            input_hash.update([0]);
            if !configured.iter().any(|configured| configured == tf) {
                // Internal-only resamples have no stored input. A timeframe
                // also declared in config must be read and hashed below.
                input_hash.update(b"resampled-from-base");
                continue;
            }
            let inf = supplied
                .remove(tf)
                .ok_or_else(|| Error::input(format!("no informative candles for {pair} {tf}")))?
                .into_frame()?;
            input_hash.update(frame_digest(&inf));
            informative.insert(tf.to_string(), inf);
        }
        if !supplied.is_empty() {
            return Err(Error::input("unused informative frames"));
        }
        fingerprints.push((
            pair.clone(),
            format!("{}:{timeframe}", entry.strategy_id),
            input_hash.finalize().to_vec(),
        ));
        let base = session_frame(
            base,
            pair,
            timeframe,
            bars.get(pair),
            markets.as_deref_mut(),
        )?;
        raw.push((pair.clone(), base, informative));
    }
    if !candles.is_empty() || !series.is_empty() {
        return Err(Error::input("unused instruments or series"));
    }
    Ok((raw, fingerprints))
}

fn analyzed_frames(
    strategy: &dyn IStrategy,
    raw: &RawFrames,
    timeframe: &str,
) -> Result<HashMap<String, DataFrame>> {
    let mut frames = HashMap::new();
    for (pair, base, informative) in raw {
        frames.insert(
            pair.clone(),
            merged_frame(strategy, pair, timeframe, base, informative)?,
        );
    }
    Ok(Backtester::analyze_data(strategy, &frames))
}

fn strategy_configs(run: &ResolvedRun) -> Vec<StrategyConfig> {
    run.entries
        .iter()
        .map(|entry| {
            let config = StrategyConfig::new(
                entry.class_name.clone(),
                entry.parameters.clone(),
                entry.instrument_ids.clone(),
                entry.capital_weight,
                entry.id.clone(),
            )
            .with_timeframe(entry.timeframe.clone())
            .with_portfolio_execution(entry.portfolio_execution)
            .with_resolved_portfolio(entry.resolved_portfolio.clone())
            .with_param_schedule(
                entry
                    .schedule
                    .iter()
                    .map(|w| ParamScheduleEntry {
                        start_ms: w.start_ms,
                        end_ms: w.end_ms,
                        params: serde_json::Value::Object(w.params.clone()),
                    })
                    .collect(),
            )
            .with_costs(
                entry.costs.commission_rate,
                entry.costs.slippage_rate,
                entry.costs.funding_enabled,
            );
            with_calendar(config, entry)
        })
        .collect()
}

/// The entry's calendar, protection placement, session candles and fills after
/// the close.
fn with_calendar(config: StrategyConfig, entry: &Entry) -> StrategyConfig {
    let config = config.with_session_fills(
        entry.session_bars_from.clone(),
        entry.after_close_fills.clone(),
    );
    match &entry.calendar {
        Some(calendar) => {
            config.with_calendar(calendar.clone(), entry.watched_stop, entry.watched_target)
        }
        None => config,
    }
}

fn numeric_column<'a>(frame: &'a DataFrame, name: &str) -> Option<&'a [f64]> {
    match name {
        "open" => Some(&frame.open),
        "high" => Some(&frame.high),
        "low" => Some(&frame.low),
        "close" => Some(&frame.close),
        "volume" => Some(&frame.volume),
        _ => frame.columns.get(name).map(Vec::as_slice),
    }
}

pub struct AnalysisFrame {
    pub strategy_id: String,
    pub pair: String,
    pub timeframe: String,
    pub timestamps: Vec<i64>,
    pub columns: BTreeMap<String, Vec<f64>>,
}

pub struct AnalysisOutput {
    pub frames: Vec<AnalysisFrame>,
    pub data_fingerprints: BTreeMap<String, String>,
}

fn input_fingerprints(
    fingerprints: BTreeMap<String, Vec<(String, Vec<u8>)>>,
) -> BTreeMap<String, String> {
    fingerprints
        .into_iter()
        .map(|(pair, mut inputs)| {
            inputs.sort();
            let mut hash = Sha256::new();
            hash.update(b"ohlryn.native.inputs.v1\0");
            for (label, digest) in inputs {
                hash.update(label.as_bytes());
                hash.update([0]);
                hash.update(digest);
            }
            (pair, format!("{:x}", hash.finalize()))
        })
        .collect()
}

fn extract_chart_frame(
    strategy: &dyn IStrategy,
    entry: &StrategyConfig,
    pair: &str,
    baseline: &DataFrame,
    variants: &HashMap<&str, &DataFrame>,
    requested: &[String],
) -> Result<AnalysisFrame> {
    let mut columns = BTreeMap::new();
    for name in requested {
        if numeric_column(baseline, name).is_none()
            && !variants
                .values()
                .any(|df| numeric_column(df, name).is_some())
        {
            continue;
        }
        let mut values = numeric_column(baseline, name)
            .map(<[f64]>::to_vec)
            .unwrap_or_else(|| vec![f64::NAN; baseline.len()]);
        if !variants.is_empty() {
            for (i, time) in baseline.timestamps.iter().enumerate() {
                let window = entry
                    .param_schedule
                    .iter()
                    .find(|w| w.start_ms <= *time && *time < w.end_ms)
                    .or_else(|| entry.param_schedule.last().filter(|w| *time >= w.end_ms));
                if let Some(window) = window {
                    let key = schedule_frame_key(strategy, &entry.param_schedule, &window.params);
                    if let Some(variant) = variants.get(key.as_str()) {
                        if variant.timestamps != baseline.timestamps {
                            return Err(Error::input("analysis variant changed candle timestamps"));
                        }
                        values[i] = numeric_column(variant, name)
                            .map(|v| v[i])
                            .unwrap_or(f64::NAN);
                    }
                }
            }
        }
        columns.insert(name.clone(), values);
    }
    Ok(AnalysisFrame {
        strategy_id: entry.strategy_id.clone(),
        pair: pair.into(),
        timeframe: entry.timeframe.clone().unwrap(),
        timestamps: baseline.timestamps.clone(),
        columns,
    })
}

/// Analysis only: the production merge/indicator/schedule path, no simulation.
pub fn analyze_resolved(
    catalog: &Catalog,
    resolved_json: &str,
    candles: Vec<CandleInput>,
    series: Vec<SeriesInput>,
    requested: &BTreeMap<String, Vec<String>>,
) -> Result<AnalysisOutput> {
    let run: ResolvedRun =
        serde_json::from_str(resolved_json).map_err(|e| Error::input(e.to_string()))?;
    let entries = strategy_configs(&run);
    let inputs = candle_inputs(entries.len(), candles)?;
    let mut series = series_inputs(entries.len(), series)?;
    let mut frames = Vec::new();
    let mut fingerprints: BTreeMap<String, Vec<(String, Vec<u8>)>> = BTreeMap::new();
    for (index, (entry, candles)) in entries.iter().zip(inputs).enumerate() {
        let strategy = catalog
            .create(
                &run.entries[index].class_name,
                &run.entries[index].parameters,
            )
            .map_err(Error::Input)?;
        let declared = catalog
            .get(&run.entries[index].class_name)
            .map_err(Error::Input)?
            .auxiliary_series;
        let (raw, receipts) = prepare_raw(
            strategy.as_ref(),
            entry,
            &run.entries[index].informative_timeframes,
            declared,
            &run.entries[index].session_bars,
            run.entries[index].session_bars_from.as_deref(),
            None,
            candles,
            std::mem::take(&mut series[index]),
        )?;
        for (pair, label, digest) in receipts {
            fingerprints.entry(pair).or_default().push((label, digest));
        }
        let timeframe = entry.timeframe.as_deref().unwrap();
        let scheduled = schedule_variant_params(strategy.as_ref(), &entry.param_schedule)
            .map_err(Error::Input)?;
        strategy.restore_schedule_params();
        let original = analyzed_frames(strategy.as_ref(), &raw, timeframe)?;
        let mut variants = HashMap::new();
        for (key, params) in scheduled {
            strategy.restore_schedule_params();
            strategy.apply_schedule_params(&params);
            variants.insert(key, analyzed_frames(strategy.as_ref(), &raw, timeframe)?);
        }
        strategy.restore_schedule_params();
        for (pair, baseline) in original {
            let selected: HashMap<&str, &DataFrame> = variants
                .iter()
                .filter_map(|(key, pairs)| pairs.get(&pair).map(|df| (key.as_str(), df)))
                .collect();
            frames.push(extract_chart_frame(
                strategy.as_ref(),
                entry,
                &pair,
                &baseline,
                &selected,
                requested
                    .get(&entry.strategy_id)
                    .map(Vec::as_slice)
                    .unwrap_or(&[]),
            )?);
        }
    }
    Ok(AnalysisOutput {
        frames,
        data_fingerprints: input_fingerprints(fingerprints),
    })
}

/// One resolved run.
pub fn run_resolved(
    catalog: &Catalog,
    resolved_json: &str,
    candles: Vec<CandleInput>,
    funding: Vec<FundingInput>,
    series: Vec<SeriesInput>,
) -> Result<RunOutput> {
    run_resolved_with_charts(
        catalog,
        resolved_json,
        candles,
        funding,
        series,
        &BTreeMap::new(),
    )
}

pub fn run_resolved_with_charts(
    catalog: &Catalog,
    resolved_json: &str,
    candles: Vec<CandleInput>,
    funding: Vec<FundingInput>,
    series: Vec<SeriesInput>,
    requested: &BTreeMap<String, Vec<String>>,
) -> Result<RunOutput> {
    let run: ResolvedRun =
        serde_json::from_str(resolved_json).map_err(|error| Error::input(error.to_string()))?;
    margin_mode_of(&run.margin_policy)?;
    if run.entries.is_empty() {
        return Err(Error::input("no strategy entries"));
    }
    let funding_series = funding_series_of(run.funding_enabled, funding)?;
    let inputs = candle_inputs(run.entries.len(), candles)?;
    let mut series = series_inputs(run.entries.len(), series)?;
    let entries = strategy_configs(&run);
    let strategies: Vec<_> = entries
        .iter()
        .map(|entry| {
            catalog
                .create(&entry.strategy_name, &entry.strategy_params)
                .map_err(Error::Input)
        })
        .collect::<Result<_>>()?;
    let declared_series: Vec<&[&str]> = entries
        .iter()
        .map(|entry| {
            catalog
                .get(&entry.strategy_name)
                .map(|strategy| strategy.auxiliary_series)
                .map_err(Error::Input)
        })
        .collect::<Result<_>>()?;
    let mut fingerprints: BTreeMap<String, Vec<(String, Vec<u8>)>> = BTreeMap::new();
    let mut markets = run.sessions.as_ref().map(|_| MarketFrames::new());
    let mut raws = Vec::with_capacity(entries.len());
    for (si, ((strategy, entry), candles)) in
        strategies.iter().zip(&entries).zip(inputs).enumerate()
    {
        let (raw, receipts) = prepare_raw(
            strategy.as_ref(),
            entry,
            &run.entries[si].informative_timeframes,
            declared_series[si],
            &run.entries[si].session_bars,
            run.entries[si].session_bars_from.as_deref(),
            markets.as_mut(),
            candles,
            std::mem::take(&mut series[si]),
        )?;
        for (pair, label, digest) in receipts {
            fingerprints.entry(pair).or_default().push((label, digest));
        }
        raws.push(raw);
    }
    let timeframe = entries[0]
        .timeframe
        .clone()
        .expect("every entry has a timeframe");
    let backtester = backtester(&run, entries, timeframe, markets.unwrap_or_default())?
        .with_funding_series(funding_series);
    let strategy_pairs: Vec<_> = strategies
        .iter()
        .zip(backtester.config_strategies())
        .map(|(strategy, entry)| (strategy.as_ref(), entry))
        .collect();
    let mut analyzed: Vec<HashMap<String, DataFrame>> = Vec::new();
    let mut variants: HashMap<(usize, String, String), DataFrame> = HashMap::new();
    for (si, ((strategy, entry), raw)) in strategy_pairs.iter().zip(&raws).enumerate() {
        let timeframe = entry
            .timeframe
            .as_deref()
            .expect("every entry has a timeframe");
        let build = |strategy: &dyn IStrategy| analyzed_frames(strategy, raw, timeframe);
        let scheduled =
            schedule_variant_params(*strategy, &entry.param_schedule).map_err(Error::Input)?;
        strategy.restore_schedule_params();
        analyzed.push(build(*strategy)?);
        for (set_key, params) in scheduled {
            strategy.restore_schedule_params();
            strategy.apply_schedule_params(&params);
            for (pair, frame) in build(*strategy)? {
                variants.insert((si, pair, set_key.clone()), frame);
            }
        }
        strategy.restore_schedule_params();
    }
    let mut chart_frames = Vec::new();
    if !requested.is_empty() {
        for (si, (strategy, entry)) in strategy_pairs.iter().enumerate() {
            for (pair, baseline) in &analyzed[si] {
                let selected: HashMap<&str, &DataFrame> = variants
                    .iter()
                    .filter_map(|((index, p, key), df)| {
                        (*index == si && p == pair).then_some((key.as_str(), df))
                    })
                    .collect();
                chart_frames.push(extract_chart_frame(
                    *strategy,
                    entry,
                    pair,
                    baseline,
                    &selected,
                    requested
                        .get(&entry.strategy_id)
                        .map(Vec::as_slice)
                        .unwrap_or(&[]),
                )?);
            }
        }
    }
    let result = backtester
        .run_with_analyzed_variants(&strategy_pairs, &analyzed, variants)
        .map_err(|error| Error::Run(error.to_string()))?;
    let data_fingerprints = input_fingerprints(fingerprints);
    let analysis = if requested.is_empty() {
        None
    } else {
        Some(AnalysisOutput {
            frames: chart_frames,
            data_fingerprints: data_fingerprints.clone(),
        })
    };
    let mut equity = Vec::new();
    pack_equity(&result.equity_curve, &mut equity);
    Ok(RunOutput {
        trades: serde_json::to_string(&result.trades)
            .map_err(|error| Error::Run(error.to_string()))?,
        equity,
        data_fingerprints,
        funding_events: serde_json::to_string(&result.funding_events)
            .map_err(|error| Error::Run(error.to_string()))?,
        analysis,
    })
}

/// Columns of packed equity, in order: timestamp (ms, exact as f64), equity,
/// min_equity, max_equity, capital, unrealized_pnl -- each as many values as bars.
pub const EQUITY_COLUMNS: usize = 6;

/// A run has an equity point per bar (250k for 15m over the whole history), a
/// research batch that many per variant: as text that is tens to hundreds of
/// MB, so the points leave as little-endian f64 columns.
pub fn pack_equity(points: &[EquityPoint], out: &mut Vec<u8>) {
    let columns: [&dyn Fn(&EquityPoint) -> f64; EQUITY_COLUMNS] = [
        &|p| p.timestamp as f64,
        &|p| p.equity,
        &|p| p.min_equity,
        &|p| p.max_equity,
        &|p| p.capital,
        &|p| p.unrealized_pnl,
    ];
    for column in columns {
        for point in points {
            out.extend_from_slice(&column(point).to_le_bytes());
        }
    }
}

/// The key variants that share analyzed data are grouped by: the values of the
/// parameters that reach it.
fn analyzed_key(params: &serde_json::Map<String, serde_json::Value>, keys: &[String]) -> String {
    keys.iter()
        .map(|key| {
            format!(
                "{key}={}",
                params.get(key).map(|v| v.to_string()).unwrap_or_default()
            )
        })
        .collect::<Vec<_>>()
        .join(",")
}

/// Research variants (grid and WFA combinations) on one resolved input.
///
/// Candles are read once; variants whose parameters agree on every key the
/// strategy says reaches its analyzed data (`IStrategy::analyzed_param_keys`)
/// share indicator and signal frames, and the variants run in parallel. One
/// variant's result equals `run_resolved` with those parameters: both take the
/// same `merged_frame`, `analyze_data` and analyzed run. Variants have no
/// schedule; a research variant runs fixed parameters over the whole window.
/// The work runs off the caller's thread; `allow_threads` is the caller's.
pub fn run_resolved_variants(
    catalog: &Catalog,
    resolved_json: &str,
    candles: Vec<CandleInput>,
    funding: Vec<FundingInput>,
    series: Vec<SeriesInput>,
) -> Result<VariantsOutput> {
    let input: ResolvedVariants =
        serde_json::from_str(resolved_json).map_err(|error| Error::input(error.to_string()))?;
    let mut run = input.run;
    if run.entries.len() != 1 {
        return Err(Error::input("research variants vary exactly one strategy"));
    }
    if input.variants.is_empty() {
        return Err(Error::input("no variants"));
    }
    margin_mode_of(&run.margin_policy)?;
    let funding_series = funding_series_of(run.funding_enabled, funding)?;
    let mut candles = candle_inputs(1, candles)?.remove(0);
    let mut series = series_inputs(1, series)?.remove(0);
    let entry = run.entries.remove(0);
    if !entry.schedule.is_empty() {
        return Err(Error::input(
            "research variants run without a parameter schedule",
        ));
    }
    let declared = catalog.get(&entry.class_name).map_err(Error::Input)?;
    let create = |params: &serde_json::Map<String, serde_json::Value>| {
        catalog.create(
            &entry.class_name,
            &serde_json::Value::Object(params.clone()),
        )
    };
    let representative = create(&input.variants[0]).map_err(Error::Input)?;
    require_informative_declaration(
        representative.as_ref(),
        &entry.timeframe,
        &entry.informative_timeframes,
    )?;
    let informative_timeframes = entry.informative_timeframes.clone();
    let resampled: Vec<String> = representative
        .resampled_informative_timeframes()
        .iter()
        .map(|s| s.to_string())
        .collect();

    let mut raw: RawFrames = Vec::new();
    let mut markets = run.sessions.as_ref().map(|_| MarketFrames::new());
    for pair in &entry.instrument_ids {
        let input = candles
            .remove(pair)
            .ok_or_else(|| Error::input(format!("no candles for {pair}")))?;
        let mut base = input.base.into_frame()?;
        attach_series(
            &mut base,
            declared.auxiliary_series,
            pair,
            series.remove(pair).unwrap_or_default(),
        )?;
        let mut supplied = input.informative;
        session_source(
            &mut supplied,
            entry.session_bars_from.as_deref(),
            pair,
            markets.as_mut(),
        )?;
        let mut informative = BTreeMap::new();
        for tf in &informative_timeframes {
            let inf = supplied
                .remove(tf)
                .ok_or_else(|| Error::input(format!("no informative candles for {pair} {tf}")))?
                .into_frame()?;
            informative.insert(tf.clone(), inf);
        }
        if !supplied.is_empty() {
            return Err(Error::input("unused informative frames"));
        }
        let base = session_frame(
            base,
            pair,
            &entry.timeframe,
            entry.session_bars.get(pair),
            markets.as_mut(),
        )?;
        raw.push((pair.clone(), base, informative));
    }
    if !candles.is_empty() || !series.is_empty() {
        return Err(Error::input("unused instruments or series"));
    }

    // Only keys whose values differ between variants can split the analyzed data.
    let first = &input.variants[0];
    let mut candidates: Vec<String> = input
        .variants
        .iter()
        .flat_map(|params| params.keys())
        .filter(|key| {
            input
                .variants
                .iter()
                .any(|params| params.get(*key) != first.get(*key))
        })
        .cloned()
        .collect();
    candidates.sort();
    candidates.dedup();
    let analyzed_keys = representative.analyzed_param_keys(&candidates);

    let timeframe = entry.timeframe.clone();
    let base_config = StrategyConfig::new(
        entry.class_name.clone(),
        serde_json::Value::Object(first.clone()),
        entry.instrument_ids.clone(),
        entry.capital_weight,
        entry.id.clone(),
    )
    .with_timeframe(timeframe.clone())
    .with_costs(
        entry.costs.commission_rate,
        entry.costs.slippage_rate,
        entry.costs.funding_enabled,
    );
    let base_config = with_calendar(base_config, &entry);
    let backtester = backtester(
        &run,
        vec![base_config],
        timeframe.clone(),
        markets.unwrap_or_default(),
    )?
    .with_funding_series(funding_series);

    let variants = input.variants;
    let mut groups: BTreeMap<String, &serde_json::Map<String, serde_json::Value>> = BTreeMap::new();
    for params in &variants {
        groups
            .entry(analyzed_key(params, &analyzed_keys))
            .or_insert(params);
    }
    let analyzed: HashMap<String, Arc<Vec<HashMap<String, DataFrame>>>> = groups
        .into_par_iter()
        .map(|(key, params)| {
            let strategy = create(params)?;
            if strategy.informative_timeframes().iter().any(|tf| {
                *tf != timeframe.as_str()
                    && !informative_timeframes
                        .iter()
                        .any(|configured| configured == tf)
                    && !resampled.iter().any(|derived| derived == tf)
            }) {
                return Err("variants require undeclared informative timeframes".to_string());
            }
            let mut frames = HashMap::new();
            for (pair, base, informative) in &raw {
                let frame = merged_frame(strategy.as_ref(), pair, &timeframe, base, informative)
                    .map_err(|error| match error {
                        Error::Input(message) | Error::Run(message) => message,
                    })?;
                frames.insert(pair.clone(), frame);
            }
            Ok((
                key,
                Arc::new(vec![Backtester::analyze_data(strategy.as_ref(), &frames)]),
            ))
        })
        .collect::<std::result::Result<_, String>>()
        .map_err(Error::Run)?;
    let results: Vec<(String, Vec<EquityPoint>)> = variants
        .par_iter()
        .map(|params| {
            let strategy = create(params)?;
            let config = StrategyConfig::new(
                entry.class_name.clone(),
                serde_json::Value::Object(params.clone()),
                entry.instrument_ids.clone(),
                entry.capital_weight,
                entry.id.clone(),
            )
            .with_timeframe(timeframe.clone());
            let shared = &analyzed[&analyzed_key(params, &analyzed_keys)];
            let result = backtester
                .run_with_analyzed_data(&[(strategy.as_ref(), &config)], shared)
                .map_err(|error| error.to_string())?;
            let trades =
                serde_json::to_string(&result.trades).map_err(|error| error.to_string())?;
            Ok((trades, result.equity_curve))
        })
        .collect::<std::result::Result<_, String>>()
        .map_err(Error::Run)?;
    let mut output = VariantsOutput {
        trades: Vec::with_capacity(results.len()),
        equity: Vec::new(),
        lengths: Vec::with_capacity(results.len()),
    };
    for (trades, points) in results {
        output.trades.push(trades);
        output.lengths.push(points.len());
        pack_equity(&points, &mut output.equity);
    }
    Ok(output)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn frame(timestamps: &[i64], close: &[f64]) -> DataFrame {
        DataFrame {
            timestamps: timestamps.to_vec(),
            open: close.to_vec(),
            high: close.to_vec(),
            low: close.to_vec(),
            close: close.to_vec(),
            volume: vec![1.0; close.len()],
            columns: HashMap::new(),
            str_columns: HashMap::new(),
        }
    }

    #[test]
    fn quantity_rule_history_reads_the_python_entries_in_effective_order() {
        let history: BTreeMap<String, Vec<RuleHistoryEntry>> =
            serde_json::from_str(r#"{"A/USDT": [[1000, 0.1, null, 5.0], [2000, 1.0, 1.0, null]]}"#)
                .unwrap();
        let rules = quantity_rule_history_of(&history).unwrap();
        assert_eq!(
            rules["A/USDT"],
            [
                (1000, QuantityRule::new(Some(0.1), None, Some(5.0)).unwrap()),
                (2000, QuantityRule::new(Some(1.0), Some(1.0), None).unwrap()),
            ]
        );
        let unordered = BTreeMap::from([(
            "A/USDT".to_string(),
            vec![(2000, None, None, None), (1000, None, None, None)],
        )]);
        assert!(quantity_rule_history_of(&unordered).is_err());
    }

    #[test]
    fn native_price_receipt_contract() {
        let mut base = frame(&[1767225600000, 1767312000000], &[10.0, 20.0]);
        base.volume = vec![10.0, 20.0];
        let input = Sha256::digest(frame_digest(&base));
        let mut hash = Sha256::new();
        hash.update(b"ohlryn.native.inputs.v1\0");
        hash.update(b"alpha:1d\0");
        hash.update(input);
        assert_eq!(
            format!("{:x}", hash.finalize()),
            "0ce5c4c59bd49e45e287608b79db75e2b8960d063dc25c6a382a7e33d2dcc497"
        );
    }

    #[test]
    fn report_analysis_returns_real_columns_without_running_a_backtest() {
        struct Overlay;
        impl IStrategy for Overlay {
            fn name(&self) -> &str {
                "Overlay"
            }
            fn calculate_indicators(&self, _pair: &str, frame: &mut DataFrame) {
                frame.add_column("double", frame.close.iter().map(|v| v * 2.0).collect());
            }
            fn calculate_entry_trend(&self, _pair: &str, _frame: &mut DataFrame) {}
            fn calculate_exit_trend(&self, _pair: &str, _frame: &mut DataFrame) {}
        }
        static STRATS: &[crate::Strategy] =
            &[crate::Strategy::new("Overlay", |_| Box::new(Overlay))];
        let catalog = Catalog::new(STRATS).unwrap();
        let settings = serde_json::json!({
            "entries":[{"id":"alpha","class_name":"Overlay","instrument_ids":["X"],"timeframe":"1h",
                        "parameters":{},"capital_weight":1.0,"schedule":[],
                        "costs":{"commission_rate":0.0,"slippage_rate":0.0,"funding_enabled":false}}],
            "start_ms":0,"end_ms":2*H,"initial_cash":1000.0,"commission_rate":0.0,"slippage_rate":0.0,
            "margin_policy":"cross","maintenance_margin_rate":0.0,"funding_enabled":false
        });
        let data = CandleInput {
            entry: 0,
            pair: "X".into(),
            timeframe: None,
            candles: Candles {
                timestamps: vec![0, H, 2 * H],
                open: vec![1.0, 2.0, 3.0],
                high: vec![1.0, 2.0, 3.0],
                low: vec![1.0, 2.0, 3.0],
                close: vec![1.0, 2.0, 3.0],
                volume: vec![1.0; 3],
            },
        };
        let output = analyze_resolved(
            &catalog,
            &settings.to_string(),
            vec![data],
            Vec::new(),
            &BTreeMap::from([("alpha".into(), vec!["double".into()])]),
        )
        .unwrap();
        assert_eq!(output.frames[0].columns["double"], vec![2.0, 4.0, 6.0]);
    }

    const H: i64 = 3_600_000;

    #[test]
    fn a_declared_series_joins_at_the_candles_own_instant() {
        let mut base = frame(&[0, H, 2 * H], &[1.0; 3]);
        let supplied = BTreeMap::from([(
            "open_interest".to_string(),
            Series {
                timestamps: vec![H, 3 * H],
                values: vec![5.0, 7.0],
            },
        )]);
        attach_series(&mut base, &["open_interest"], "X", supplied).unwrap();
        let joined = &base.columns["open_interest"];
        assert!(joined[0].is_nan() && joined[2].is_nan());
        assert_eq!(joined[1], 5.0);
    }

    #[test]
    fn a_series_the_strategy_did_not_declare_is_refused() {
        let mut base = frame(&[0], &[1.0]);
        let supplied = BTreeMap::from([(
            "funding".to_string(),
            Series {
                timestamps: vec![0],
                values: vec![1.0],
            },
        )]);
        assert_eq!(
            attach_series(&mut base, &[], "X", supplied),
            Err(Error::input("unused series for X"))
        );
    }

    #[test]
    fn equity_leaves_as_little_endian_columns() {
        let point = |timestamp, equity| EquityPoint {
            timestamp,
            equity,
            min_equity: equity - 1.0,
            max_equity: equity + 1.0,
            drawdown: 0.0,
            capital: equity,
            unrealized_pnl: 0.0,
        };
        let mut out = Vec::new();
        pack_equity(&[point(1, 10.0), point(2, 20.0)], &mut out);
        let values: Vec<f64> = out
            .chunks(8)
            .map(|chunk| f64::from_le_bytes(chunk.try_into().unwrap()))
            .collect();
        assert_eq!(
            values,
            [
                1.0, 2.0, 10.0, 20.0, 9.0, 19.0, 11.0, 21.0, 10.0, 20.0, 0.0, 0.0
            ]
        );
    }

    #[test]
    fn candles_must_be_finite_and_increasing() {
        let candles = |timestamps: Vec<i64>, close: f64| Candles {
            timestamps,
            open: vec![1.0, 1.0],
            high: vec![1.0, 1.0],
            low: vec![1.0, 1.0],
            close: vec![1.0, close],
            volume: vec![1.0, 1.0],
        };
        assert!(candles(vec![0, 0], 1.0).into_frame().is_err());
        assert!(candles(vec![0, 1], f64::NAN).into_frame().is_err());
        assert!(candles(vec![0, 1], 1.0).into_frame().is_ok());
    }
}
