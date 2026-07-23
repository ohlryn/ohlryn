# Indicator Reference

Import indicators from the module that owns the public surface:

```python
import ohlryn.indicators as indicators

result = indicators.rsi(ohlcv, window_size=14)
```

The package root does not re-export these functions. Every function accepts a
`pandas.DataFrame`, preserves its index, and returns a `pandas.Series` or
`pandas.DataFrame` without mutating the input. The module defines no uniform
validation or error hierarchy; missing columns and invalid parameters retain
their underlying pandas or NumPy behavior. Exact exception types are not part
of the public contract. Warm-up rows remain causal: unavailable values are
`NaN` (or `pd.NA` for Supertrend's nullable trend state), never values filled
backward from future rows.

The tables list the zero-based first-valid position for the default arguments.
A comma-separated value applies to the return columns in their documented
order. Exponentially weighted indicators may validly start at position `0`.

## Moving Averages and Volatility

| Callable and parameters | Required columns | Return | Default first valid |
| --- | --- | --- | --- |
| `atr(dataframe, window=14)` | `high`, `low`, `close` | Series | 13 |
| `sma(dataframe, window=10)` | `close` | Series | 9 |
| `ema(dataframe, window=10)` | `close` | Series | 0 |
| `wma(dataframe, window=10)` | `close` | Series | 9 |
| `hma(dataframe, window=10)` | `close` | Series; Alan Hull's three-stage WMA | 11 |
| `t3(dataframe, period=10, vfactor=0.7)` | `close` | Series | 54 |
| `vwma(dataframe, window=10)` | `close`, `volume` | Series | 9 |
| `smma(dataframe, window=10)` | `close` | Series | 0 |
| `tema(dataframe, window=10)` | `close` | Series | 0 |
| `dema(dataframe, window=10)` | `close` | Series | 0 |
| `zlema(dataframe, window=10)` | `close` | Series | 4 |
| `kama(dataframe, period=10, fast_sc=2, slow_sc=30)` | `close` | Series | 10 |
| `natr(dataframe, period=14)` | `high`, `low`, `close` | Series | 14 |
| `alma(dataframe, window=10, offset=0.85, sigma=6)` | `close` | Series | 9 |
| `trima(dataframe, window=10)` | `close` | Series | 10 |
| `swma(dataframe, window=10)` | `close` | Series | 9 |
| `sinma(dataframe, window=10)` | `close` | Series | 9 |
| `rma(dataframe, window=10)` | `close` | Series | 0 |
| `pwma(dataframe, window=10)` | `close` | Series | 9 |
| `linreg(dataframe, window=10)` | `close` | Series | 9 |
| `fwma(dataframe, window=10)` | `close` | Series | 9 |
| `bollinger_bands(dataframe, window=20, std_dev=2)` | `close` | DataFrame: `upper_band`, `lower_band` | 19, 19 |
| `fibonacci_bollinger_bands(dataframe, length=200, mult=3.0)` | `high`, `low`, `close`, `volume` | DataFrame: six upper bands, six lower bands, `hlc3`, `basis`, `dev` | bands 199; `hlc3` 0 |

## Trend and Direction

| Callable and parameters | Required columns | Return | Default first valid |
| --- | --- | --- | --- |
| `chop(dataframe, period=14, atr_period=1, ln=False, scalar=100)` | `high`, `low`, `close` | Series | 13 |
| `directional_indicators(dataframe, period=14)` | `high`, `low`, `close` | DataFrame: `plus_di`, `minus_di` | 13, 13 |
| `supertrend(dataframe, window=10, multiplier=3.0)` | `high`, `low`, `close` | DataFrame: `up_band`, `dn_band`, nullable `in_uptrend`, `supertrend` | 9, 9, 9, 9 |
| `toss_std_ev_all(dataframe, window=30, std1=0.5, std2=1.0, std3=1.5)` | `close` | DataFrame: `lower1`, `upper1`, `lower2`, `upper2`, `lower3`, `upper3` | 29 for all |
| `vhf(dataframe, period=120)` | `high`, `low`, `close` | Series | 120 |
| `cti(dataframe, length=12)` | `close` | Series; NumPy Pearson correlation against time | 11 |
| `adx(dataframe, period=14)` | `high`, `low`, `close` | DataFrame: `adx`, `+di`, `-di`; Wilder smoothing | 27, 14, 14 |
| `ker(dataframe, period=14)` | `close` | Series | 14 |

`adx` follows the TA-Lib/Wilder causal lookback: DI values begin at `period`
and ADX begins at `2 * period - 1`. At or before `period` rows, all three
columns are NaN; after that, DI may be available while ADX continues its longer
warm-up. Every prefix returns an aligned frame. `supertrend` starts only when
ATR is available and never adds an `atr` column to the caller's frame.

## Momentum and Oscillators

| Callable and parameters | Required columns | Return | Default first valid |
| --- | --- | --- | --- |
| `macd(dataframe, fast_period=12, slow_period=26, signal_period=9)` | `close` | DataFrame: `macd`, `signal`, `histogram` | 0, 0, 0 |
| `rsi(dataframe, window_size=14)` | `close` | Series | 13 |
| `stochastic(dataframe, k_period=14, d_period=3, smooth_k=1, stoch_type="fast")` | `high`, `low`, `close` | DataFrame; fast, slow, full, or all `%K`/`%D` variants | fast: 13, 15 |
| `awesome_oscillator(dataframe, fast_period=5, slow_period=34)` | `high`, `low` | Series | 33 |
| `bear_power(dataframe, period=13)` | `low`, `close` | Series | 0 |
| `ultimate_oscillator(dataframe, period1=7, period2=14, period3=28, weight1=4, weight2=2, weight3=1)` | `high`, `low`, `close` | Series | 27 |
| `mom(dataframe, period=10)` | `close` | Series | 10 |
| `mpi(dataframe, volume_period=14, price_period=14)` | `close`, `volume` | Series; smoothed volume-weighted price pressure | 26 |
| `williams_percent_range(dataframe, window=14)` | `high`, `low`, `close` | Series | 13 |
| `simple_stochastic_oscillator(dataframe, window=14)` | `high`, `low`, `close` | Series | 13 |
| `traditional_stochastic_oscillator(dataframe, k_period=14, d_period=3, smooth_k=1)` | `high`, `low`, `close` | DataFrame: `%K`, `%D` | 13, 15 |
| `kdj(dataframe, length=9, signal=3)` | `high`, `low`, `close` | DataFrame: `k`, `d`, `j` | 8, 8, 8 |
| `know_sure_thing(dataframe, roc1=10, roc2=15, roc3=20, roc4=30, sma1=10, sma2=10, sma3=10, sma4=15, signal=9)` | `close` | DataFrame: `kst`, `kst_signal` | 44, 52 |
| `pgo(dataframe, length=14)` | `high`, `low`, `close` | Series | 13 |
| `ppo(dataframe, fast_period=12, slow_period=26, signal_period=9, scalar=100, mamode="sma")` | `close` | DataFrame: `ppo`, `signal`, `histogram`; `mamode` is `sma` or `ema` | 25, 25, 25 |
| `psl(dataframe, length=12, scalar=100, drift=1)` | `close`; optional `open` selects open-to-close direction | Series | 11 |
| `qqe(dataframe, length=14, smooth=5, factor=4.236, mamode="ema", drift=1)` | `close` | DataFrame: `qqe`, `rsi`, `rsi_ma`, `upperband`, `lowerband`, `trend` | 14, 13, 13, 14, 14, 0 |
| `roc(dataframe, length=10, scalar=100)` | `close` | Series | 10 |
| `rsx(dataframe, length=14)` | `close` | Series | 13 |
| `rvgi(dataframe, length=14, swma_length=4)` | `open`, `high`, `low`, `close` | DataFrame: `rvgi`, `signal` | 16, 19 |
| `slope(dataframe, length=1, as_angle=False, to_degrees=False)` | `close` | Series; price slope or optional angle | 1 |

`mpi` applies `volume_period` to relative volume and `price_period` to the
pressure smoothing stage. This makes both public parameters effective.

## Volume

| Callable and parameters | Required columns | Return | Default first valid |
| --- | --- | --- | --- |
| `efi(dataframe, window=13, mamode="ema", drift=1)` | `close`, `volume` | Series; `mamode="sma"` selects rolling smoothing, otherwise EMA | 1 |
| `svapo(dataframe, window=8, cutoff=1, dev_h=1.5, dev_l=1.3, stdevper=100)` | `open`, `high`, `low`, `close`, `volume` | DataFrame: `svapo`, `svapo_upper`, `svapo_lower` | 47, 146, 146 |
| `pvo(dataframe, fast_period=12, slow_period=26, signal_period=9, scalar=100)` | `volume` | DataFrame: `pvo`, `signal`, `histogram` | 0, 0, 0 |

## Behavior Baseline

The default-call contract is locked against a deterministic 600-row OHLCV
fixture. It records return kind, columns, dtypes, first-valid positions, and a
rounded numerical digest for every public callable. The reference migration
baseline is vector-backtester commit
`d3bdbdd024a0c0b7cfd4be95082815f93d76f0d6`.

The approved behavior corrections relative to that baseline are:

- `hma`: restore Alan Hull's three-stage weighted-moving-average formula.
- `mpi`: make `price_period` control the final pressure smoothing.
- `supertrend`: remove input mutation and future-dependent warm-up backfill.
- `adx`: use Wilder/TA-Lib warm-up and smoothing semantics.

`cti` preserves Pearson-r behavior with a NumPy implementation and does not
introduce SciPy as a runtime dependency.
