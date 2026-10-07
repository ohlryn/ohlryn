//! The Python extension `ohlryn provider build` compiles around a strategy crate.
//!
//! `ohlryn.backtest.native_provider` is its only caller: it asks the catalog
//! what each strategy declares, then hands over a resolved run as JSON and
//! one-dimensional columns.
use std::collections::BTreeMap;
use std::sync::OnceLock;

use pyo3::{
    buffer::{Element, PyBuffer},
    exceptions::{PyRuntimeError, PyValueError},
    prelude::*,
    types::PyBytes,
};

use crate::run::{self, CandleInput, Candles, FundingInput, SeriesInput};
use crate::{Catalog, Strategy};

static CATALOG: OnceLock<Catalog> = OnceLock::new();

fn catalog() -> PyResult<&'static Catalog> {
    CATALOG
        .get()
        .ok_or_else(|| PyRuntimeError::new_err("the provider module has no strategy catalog"))
}

fn strategy(name: &str) -> PyResult<&'static Strategy> {
    catalog()?.get(name).map_err(PyValueError::new_err)
}

fn instance(name: &str, parameters: &str) -> PyResult<Box<dyn ohlryn_engine::strategy::IStrategy>> {
    let params =
        serde_json::from_str(parameters).map_err(|e| PyValueError::new_err(format!("{e}")))?;
    catalog()?
        .create(name, &params)
        .map_err(PyValueError::new_err)
}

fn raise(error: run::Error) -> PyErr {
    match error {
        run::Error::Input(message) => PyValueError::new_err(message),
        run::Error::Run(message) => PyRuntimeError::new_err(message),
    }
}

/// Registers the provider functions on the extension module.
///
/// `strategies` is the strategy crate's catalog, `source_sha256` the digest of
/// the strategy sources this build compiled, and `ohlryn_build` the Ohlryn
/// whose crates it compiled (`git:<commit>` or `source:<digest>`), which
/// Ohlryn compares with the one loading the provider.
pub fn export(
    m: &Bound<'_, PyModule>,
    strategies: &'static [Strategy],
    source_sha256: &'static str,
    ohlryn_build: &'static str,
) -> PyResult<()> {
    let built = Catalog::new(strategies).map_err(PyValueError::new_err)?;
    if CATALOG.set(built).is_err() {
        return Err(PyRuntimeError::new_err(
            "the provider module was initialized twice",
        ));
    }
    m.add("SOURCE_SHA256", source_sha256)?;
    m.add("OHLRYN_BUILD", ohlryn_build)?;
    m.add_function(wrap_pyfunction!(native_catalog, m)?)?;
    m.add_function(wrap_pyfunction!(native_parameters, m)?)?;
    m.add_function(wrap_pyfunction!(native_auxiliary_series, m)?)?;
    m.add_function(wrap_pyfunction!(native_timeframes, m)?)?;
    m.add_function(wrap_pyfunction!(native_informative_timeframes, m)?)?;
    m.add_function(wrap_pyfunction!(native_resampled_timeframes, m)?)?;
    m.add_function(wrap_pyfunction!(native_schedulable_keys, m)?)?;
    m.add_function(wrap_pyfunction!(native_can_short, m)?)?;
    m.add_function(wrap_pyfunction!(native_portfolio_rebalance_enable, m)?)?;
    m.add_function(wrap_pyfunction!(run_resolved, m)?)?;
    m.add_function(wrap_pyfunction!(analyze_resolved, m)?)?;
    m.add_function(wrap_pyfunction!(run_resolved_with_charts, m)?)?;
    m.add_function(wrap_pyfunction!(run_resolved_variants, m)?)?;
    Ok(())
}

#[pyfunction]
fn native_catalog() -> PyResult<Vec<&'static str>> {
    Ok(catalog()?.names())
}

/// `(key, kind, choices)` for every parameter the strategy declares.
#[pyfunction]
fn native_parameters(name: &str) -> PyResult<Vec<(&'static str, &'static str, Vec<&'static str>)>> {
    Ok(strategy(name)?
        .parameters
        .iter()
        .map(|param| (param.key, param.kind.label(), param.kind.choices().to_vec()))
        .collect())
}

#[pyfunction]
fn native_auxiliary_series(name: &str) -> PyResult<Vec<&'static str>> {
    Ok(strategy(name)?.auxiliary_series.to_vec())
}

#[pyfunction]
fn native_timeframes(name: &str) -> PyResult<Option<Vec<&'static str>>> {
    Ok(strategy(name)?
        .timeframes
        .map(|timeframes| timeframes.to_vec()))
}

#[pyfunction]
fn native_informative_timeframes(name: &str, parameters: &str) -> PyResult<Vec<String>> {
    Ok(instance(name, parameters)?
        .informative_timeframes()
        .iter()
        .map(|s| s.to_string())
        .collect())
}

#[pyfunction]
fn native_resampled_timeframes(name: &str, parameters: &str) -> PyResult<Vec<String>> {
    Ok(instance(name, parameters)?
        .resampled_informative_timeframes()
        .iter()
        .map(|s| s.to_string())
        .collect())
}

#[pyfunction]
fn native_schedulable_keys(name: &str, parameters: &str) -> PyResult<Vec<String>> {
    Ok(instance(name, parameters)?
        .schedulable_keys()
        .iter()
        .map(|s| s.to_string())
        .collect())
}

#[pyfunction]
fn native_can_short(name: &str, parameters: &str) -> PyResult<bool> {
    Ok(instance(name, parameters)?.can_short())
}

#[pyfunction]
fn native_portfolio_rebalance_enable(name: &str, parameters: &str) -> PyResult<bool> {
    Ok(instance(name, parameters)?.portfolio_rebalance_enable())
}

fn column<T: Element + Copy>(
    py: Python<'_>,
    buffer: &PyBuffer<T>,
    label: &str,
) -> PyResult<Vec<T>> {
    if buffer.dimensions() != 1 {
        return Err(PyValueError::new_err(format!(
            "{label} must be a one-dimensional column"
        )));
    }
    // PyO3 checks the element kind and size but reads the bytes in native order: a `>f8`
    // column would decode as other numbers without an error, so the byte order is checked here.
    let foreign = match buffer.format().to_bytes().first() {
        Some(b'>') | Some(b'!') => cfg!(target_endian = "little"),
        Some(b'<') => cfg!(target_endian = "big"),
        _ => false,
    };
    if foreign {
        return Err(PyValueError::new_err(format!(
            "{label} must be in native byte order"
        )));
    }
    buffer.to_vec(py)
}

/// `(entry index, instrument, informative timeframe or None for the base,
/// open-time ms, open, high, low, close, volume)`.
type CandleColumns = (
    usize,
    String,
    Option<String>,
    PyBuffer<i64>,
    PyBuffer<f64>,
    PyBuffer<f64>,
    PyBuffer<f64>,
    PyBuffer<f64>,
    PyBuffer<f64>,
);

/// `(instrument, settlement ms, rate)`.
type FundingColumns = (String, PyBuffer<i64>, PyBuffer<f64>);

/// `(entry index, instrument, series name, ms, value)`.
type SeriesColumns = (usize, String, String, PyBuffer<i64>, PyBuffer<f64>);

type Inputs = (Vec<CandleInput>, Vec<FundingInput>, Vec<SeriesInput>);

fn inputs(
    py: Python<'_>,
    candles: Vec<CandleColumns>,
    funding: Vec<FundingColumns>,
    series: Vec<SeriesColumns>,
) -> PyResult<Inputs> {
    let candles = candles
        .into_iter()
        .map(
            |(entry, pair, timeframe, timestamps, open, high, low, close, volume)| {
                let label = format!("{pair} {}", timeframe.as_deref().unwrap_or("base"));
                Ok(CandleInput {
                    entry,
                    candles: Candles {
                        timestamps: column(py, &timestamps, &label)?,
                        open: column(py, &open, &label)?,
                        high: column(py, &high, &label)?,
                        low: column(py, &low, &label)?,
                        close: column(py, &close, &label)?,
                        volume: column(py, &volume, &label)?,
                    },
                    pair,
                    timeframe,
                })
            },
        )
        .collect::<PyResult<_>>()?;
    let funding = funding
        .into_iter()
        .map(|(pair, timestamps, rates)| {
            let label = format!("{pair} funding");
            Ok(FundingInput {
                timestamps: column(py, &timestamps, &label)?,
                rates: column(py, &rates, &label)?,
                pair,
            })
        })
        .collect::<PyResult<_>>()?;
    let series = series
        .into_iter()
        .map(|(entry, pair, name, timestamps, values)| {
            let label = format!("{pair} {name}");
            Ok(SeriesInput {
                entry,
                timestamps: column(py, &timestamps, &label)?,
                values: column(py, &values, &label)?,
                pair,
                name,
            })
        })
        .collect::<PyResult<_>>()?;
    Ok((candles, funding, series))
}

/// One run: trades JSON (each with its fills), packed equity, per-instrument
/// input digests and funding settlements JSON.
#[pyfunction]
fn run_resolved(
    py: Python<'_>,
    resolved_json: &str,
    candles: Vec<CandleColumns>,
    funding: Vec<FundingColumns>,
    series: Vec<SeriesColumns>,
) -> PyResult<(String, Py<PyBytes>, BTreeMap<String, String>, String)> {
    let catalog = catalog()?;
    let (candles, funding, series) = inputs(py, candles, funding, series)?;
    let output =
        run::run_resolved(catalog, resolved_json, candles, funding, series).map_err(raise)?;
    Ok((
        output.trades,
        PyBytes::new(py, &output.equity).unbind(),
        output.data_fingerprints,
        output.funding_events,
    ))
}

/// Research variants: each variant's trades JSON, their equity packed in
/// variant order, and each variant's equity length.
#[pyfunction]
fn run_resolved_variants(
    py: Python<'_>,
    resolved_json: &str,
    candles: Vec<CandleColumns>,
    funding: Vec<FundingColumns>,
    series: Vec<SeriesColumns>,
) -> PyResult<(Vec<String>, Py<PyBytes>, Vec<usize>)> {
    let catalog = catalog()?;
    let (candles, funding, series) = inputs(py, candles, funding, series)?;
    let output = py
        .allow_threads(|| {
            run::run_resolved_variants(catalog, resolved_json, candles, funding, series)
        })
        .map_err(raise)?;
    Ok((
        output.trades,
        PyBytes::new(py, &output.equity).unbind(),
        output.lengths,
    ))
}

fn packed_analysis(py: Python<'_>, output: run::AnalysisOutput) -> PyResult<(String, Py<PyBytes>)> {
    let mut packed = Vec::new();
    let mut frames = Vec::new();
    for frame in output.frames {
        let names: Vec<_> = frame.columns.keys().cloned().collect();
        frames.push(
            serde_json::json!({"strategy_id":frame.strategy_id,"pair":frame.pair,
            "timeframe":frame.timeframe,"row_count":frame.timestamps.len(),"fields":names}),
        );
        for time in frame.timestamps {
            packed.extend_from_slice(&time.to_le_bytes());
        }
        for values in frame.columns.values() {
            for value in values {
                packed.extend_from_slice(&value.to_bits().to_le_bytes());
            }
        }
    }
    let metadata =
        serde_json::json!({"frames":frames,"data_fingerprints":output.data_fingerprints});
    Ok((metadata.to_string(), PyBytes::new(py, &packed).unbind()))
}

/// Exactly the production analysis path, without trading or account simulation.
#[pyfunction]
fn analyze_resolved(
    py: Python<'_>,
    resolved_json: &str,
    candles: Vec<CandleColumns>,
    series: Vec<SeriesColumns>,
    requested_json: &str,
) -> PyResult<(String, Py<PyBytes>)> {
    let requested =
        serde_json::from_str(requested_json).map_err(|e| PyValueError::new_err(format!("{e}")))?;
    let (candles, _, series) = inputs(py, candles, Vec::new(), series)?;
    let catalog = catalog()?;
    let output = py
        .allow_threads(|| {
            run::analyze_resolved(catalog, resolved_json, candles, series, &requested)
        })
        .map_err(raise)?;
    packed_analysis(py, output)
}

#[pyfunction]
fn run_resolved_with_charts(
    py: Python<'_>,
    resolved_json: &str,
    candles: Vec<CandleColumns>,
    funding: Vec<FundingColumns>,
    series: Vec<SeriesColumns>,
    requested_json: &str,
) -> PyResult<(
    String,
    Py<PyBytes>,
    BTreeMap<String, String>,
    String,
    String,
    Py<PyBytes>,
)> {
    let requested =
        serde_json::from_str(requested_json).map_err(|e| PyValueError::new_err(format!("{e}")))?;
    let (candles, funding, series) = inputs(py, candles, funding, series)?;
    let output = run::run_resolved_with_charts(
        catalog()?,
        resolved_json,
        candles,
        funding,
        series,
        &requested,
    )
    .map_err(raise)?;
    let (metadata, packed) = packed_analysis(
        py,
        output.analysis.unwrap_or(run::AnalysisOutput {
            frames: Vec::new(),
            data_fingerprints: output.data_fingerprints.clone(),
        }),
    )?;
    Ok((
        output.trades,
        PyBytes::new(py, &output.equity).unbind(),
        output.data_fingerprints,
        output.funding_events,
        metadata,
        packed,
    ))
}
