---
title: "Indicators"
section: "Configuration and data"
purpose: "Look up inputs and outputs for an indicator."
---

# Indicator Reference

Import indicators from the module that owns the public surface:

```python
import ohlryn.indicators as indicators

result = indicators.rsi(ohlcv, length=14)
```

The package root does not re-export these functions. Every function accepts a
`pandas.DataFrame`, preserves its index, and returns a `pandas.Series` or
`pandas.DataFrame` without mutating the input. The module defines no uniform
validation or error hierarchy; missing columns and invalid parameters retain
their underlying pandas or NumPy behavior. Exact exception types are not part
of the public contract. Warm-up rows remain causal: unavailable values are
`NaN` (or `pd.NA` for Supertrend's nullable trend state), never values filled
backward from future rows.

## Naming Rules

The public surface follows four rules, and they hold without exception.

- **Callables** are the industry-canonical abbreviation where that abbreviation
  *is* the name (`rsi`, `macd`, `adx`, `atr`), and full `snake_case` otherwise
  (`bollinger_bands`, `awesome_oscillator`). Names are singular and carry no
  qualifier that does not distinguish anything.
- **Lookback parameters** are always `length`. Where an indicator takes more
  than one, each is qualified by its role (`fast_length`, `signal_length`,
  `k_length`, `atr_length`) or, where the reference literature numbers them, by
  position (`roc_length_1`, `length_2`). Band-width parameters are always
  `multiplier`, qualified the same way (`upper_multiplier`, `multiplier_2`).
- **Return columns** are valid Python identifiers in `snake_case`, so every
  column is reachable through `.itertuples()`, `.query()`, and attribute
  access. Corridors are `upper`/`lower`, stochastic lines are `k`/`d`, a
  smoothed second line is `signal`, and the directional pair is
  `plus_di`/`minus_di`.
- **A returned Series is named after its callable.** `atr(frame).name` is
  `"atr"`, never the source column it was derived from, so concatenating a
  result onto the caller's frame cannot collide with `close`.

The tables list the zero-based first-valid position for the default arguments.
A comma-separated value applies to the return columns in their documented
order. Exponentially weighted indicators may validly start at position `0`.

## Categories

Indicators are grouped by what they measure and what scale they return on,
because that is what decides how a result is consumed -- whether it can be
plotted against price, compared across instruments, or used as a gate.

| Category | Scale | Count |
| --- | --- | --- |
| [Trend Smoothing](#trend-smoothing) | Price overlay | 21 |
| [Bands and Channels](#bands-and-channels) | Price overlay | 5 |
| [Price Transforms](#price-transforms) | Price overlay | 5 |
| [Volatility](#volatility) | Price units / percent | 10 |
| [Directional State](#directional-state) | Discrete / percent | 6 |
| [Regime and Trend Strength](#regime-and-trend-strength) | Unitless, non-directional | 12 |
| [Momentum and Oscillators](#momentum-and-oscillators) | Own scale | 30 |
| [Volume and Flow](#volume-and-flow) | Own scale | 13 |

## Trend Smoothing

Price-scale overlays. Each one answers *where is price, smoothed*, and differs only in how it weights the window.

| Callable and parameters | Required columns | Return | Default first valid |
| --- | --- | --- | --- |
| `sma(dataframe, length=10)` | `close` | Series | 9 |
| `ema(dataframe, length=10)` | `close` | Series | 0 |
| `wma(dataframe, length=10)` | `close` | Series | 9 |
| `hma(dataframe, length=10)` | `close` | Series; Alan Hull's three-stage WMA | 11 |
| `t3(dataframe, length=10, vfactor=0.7)` | `close` | Series | 54 |
| `vwma(dataframe, length=10)` | `close`, `volume` | Series | 9 |
| `smma(dataframe, length=10)` | `close` | Series | 0 |
| `tema(dataframe, length=10)` | `close` | Series | 0 |
| `dema(dataframe, length=10)` | `close` | Series | 0 |
| `zlema(dataframe, length=10)` | `close` | Series | 4 |
| `kama(dataframe, length=10, fast_length=2, slow_length=30)` | `close` | Series | 10 |
| `alma(dataframe, length=10, offset=0.85, sigma=6)` | `close` | Series | 9 |
| `trima(dataframe, length=10)` | `close` | Series | 9 |
| `swma(dataframe, length=10)` | `close` | Series | 9 |
| `sinma(dataframe, length=10)` | `close` | Series | 9 |
| `rma(dataframe, length=10)` | `close` | Series | 0 |
| `pwma(dataframe, length=10)` | `close` | Series | 9 |
| `linreg(dataframe, length=10)` | `close` | Series | 9 |
| `fwma(dataframe, length=10)` | `close` | Series | 9 |
| `tsf(dataframe, length=14)` | `close` | Series | 13 |
| `vwap(dataframe)` | `high`, `low`, `close`, `volume` | Series; running, not session-anchored | 0 |

## Bands and Channels

Price-scale overlays that return a corridor rather than a line. Every band column is `upper*`/`lower*`.

| Callable and parameters | Required columns | Return | Default first valid |
| --- | --- | --- | --- |
| `bollinger_bands(dataframe, length=20, multiplier=2)` | `close` | DataFrame: `upper`, `middle`, `lower` | 19, 19, 19 |
| `keltner(dataframe, length=20, atr_length=10, multiplier=2.0)` | `high`, `low`, `close` | DataFrame: `upper`, `middle`, `lower`; width from average true range | 10, 0, 10 |
| `donchian(dataframe, length=20)` | `high`, `low` | DataFrame: `upper`, `middle`, `lower`; the window's own extremes | 19, 19, 19 |
| `fibonacci_bollinger_bands(dataframe, length=200, multiplier=3.0)` | `high`, `low`, `close`, `volume` | DataFrame: `upper_236`, `upper_382`, `upper_500`, `upper_618`, `upper_764`, `upper_1000`, `lower_236`, `lower_382`, `lower_500`, `lower_618`, `lower_764`, `lower_1000`, `hlc3`, `basis`, `deviation` | 199, 199, 199, 199, 199, 199, 199, 199, 199, 199, 199, 199, 0, 199, 199 |
| `linreg_channel(dataframe, length=30, multiplier_1=0.5, multiplier_2=1.0, multiplier_3=1.5)` | `close` | DataFrame: `upper_1`, `lower_1`, `upper_2`, `lower_2`, `upper_3`, `lower_3` | 29, 29, 29, 29, 29, 29 |

## Price Transforms

One bar reduced to a single representative price, or recast as a smoothed candle. No window, so no warm-up.

| Callable and parameters | Required columns | Return | Default first valid |
| --- | --- | --- | --- |
| `hl2(dataframe)` | `high`, `low` | Series | 0 |
| `hlc3(dataframe)` | `high`, `low`, `close` | Series | 0 |
| `hlcc4(dataframe)` | `high`, `low`, `close` | Series | 0 |
| `ohlc4(dataframe)` | `open`, `high`, `low`, `close` | Series | 0 |
| `heikin_ashi(dataframe)` | `open`, `high`, `low`, `close` | DataFrame: `ha_open`, `ha_high`, `ha_low`, `ha_close`; candles smoothed against their own previous body | 0, 0, 0, 0 |

## Volatility

Movement size, with no direction. `atr` is in price units; `natr` is the same idea as a percentage of price.

| Callable and parameters | Required columns | Return | Default first valid |
| --- | --- | --- | --- |
| `atr(dataframe, length=14)` | `high`, `low`, `close` | Series; Wilder smoothing | 14 |
| `natr(dataframe, length=14)` | `high`, `low`, `close` | Series; `atr` as a percentage of close | 14 |
| `adr(dataframe, length=14)` | `high`, `low` | Series | 13 |
| `cvi(dataframe, length=10, roc_length=10)` | `high`, `low` | Series | 10 |
| `mass_index(dataframe, fast_length=9, slow_length=25)` | `high`, `low` | Series | 24 |
| `rvi(dataframe, length=14, stdev_length=10)` | `close` | Series; relative volatility index, not `rvgi` | 22 |
| `stdev(dataframe, length=5, multiplier=1.0)` | `close` | Series | 4 |
| `variance(dataframe, length=5, multiplier=1.0)` | `close` | Series | 4 |
| `avgdev(dataframe, length=14)` | `close` | Series | 13 |
| `bandwidth(dataframe, length=20, multiplier=2.0)` | `close` | Series; band span against the basis | 19 |

## Directional State

Which way the market is committed. These carry state: `supertrend` flips, `adx`/`dmi` rank the two directions against each other.

| Callable and parameters | Required columns | Return | Default first valid |
| --- | --- | --- | --- |
| `adx(dataframe, length=14)` | `high`, `low`, `close` | DataFrame: `adx`, `plus_di`, `minus_di`; Wilder smoothing | 27, 14, 14 |
| `adxr(dataframe, length=14)` | `high`, `low`, `close` | Series | 40 |
| `dmi(dataframe, length=14)` | `high`, `low`, `close` | DataFrame: `plus_di`, `minus_di`; Wilder smoothing; the pair `adx` reports | 14, 14 |
| `supertrend(dataframe, length=10, multiplier=3.0)` | `high`, `low`, `close` | DataFrame: `upper`, `lower`, `in_uptrend`, `supertrend` | 10, 10, 10, 10 |
| `aroon(dataframe, length=14)` | `high`, `low` | DataFrame: `aroon_down`, `aroon_up` | 14, 14 |
| `vortex(dataframe, length=14)` | `high`, `low`, `close` | DataFrame: `plus_vi`, `minus_vi` | 14, 14 |

## Regime and Trend Strength

Unitless and non-directional: how *trending* the market is, not which way. Useful as a gate on a directional rule rather than as a signal.

| Callable and parameters | Required columns | Return | Default first valid |
| --- | --- | --- | --- |
| `chop(dataframe, length=14, atr_length=1, ln=False, scalar=100)` | `high`, `low`, `close` | Series | 14 |
| `vhf(dataframe, length=28)` | `high`, `low`, `close` | Series | 28 |
| `cti(dataframe, length=12)` | `close` | Series; NumPy Pearson correlation against time | 11 |
| `ker(dataframe, length=14)` | `close` | Series | 14 |
| `squeeze(dataframe, length=20, bollinger_multiplier=2.0, keltner_multiplier=1.5, atr_length=10)` | `high`, `low`, `close` | DataFrame: `momentum`, `squeezed`, `released`; `squeezed` and `released` are nullable and never both true | 38, 19, 19 |
| `correlation(dataframe, length=30)` | `high`, `low` | Series | 29 |
| `beta(dataframe, length=5)` | `high`, `low` | Series; the low's sensitivity to the high | 5 |
| `percent_rank(dataframe, length=100)` | `close` | Series | 100 |
| `percentile(dataframe, length=30, percent=50.0)` | `close` | Series; nearest-rank | 29 |
| `linreg_slope(dataframe, length=14)` | `close` | Series | 13 |
| `linreg_angle(dataframe, length=14, to_degrees=True)` | `close` | Series | 13 |
| `linreg_intercept(dataframe, length=14)` | `close` | Series | 13 |

## Momentum and Oscillators

Own-scale readings of speed, position in range, or the gap between two smoothings.

| Callable and parameters | Required columns | Return | Default first valid |
| --- | --- | --- | --- |
| `macd(dataframe, fast_length=12, slow_length=26, signal_length=9)` | `close` | DataFrame: `macd`, `signal`, `histogram` | 0, 0, 0 |
| `rsi(dataframe, length=14)` | `close` | Series | 14 |
| `stochastic(dataframe, k_length=14, d_length=3, smooth_k=1, stoch_type='fast')` | `high`, `low`, `close` | DataFrame: `fast_k`, `fast_d`; fast, slow, full, or all `k`/`d` variants | 13, 15 |
| `stochastic_k(dataframe, length=14)` | `high`, `low`, `close` | Series | 13 |
| `stochastic_kd(dataframe, k_length=14, d_length=3, smooth_k=1)` | `high`, `low`, `close` | DataFrame: `k`, `d` | 13, 15 |
| `stochastic_rsi(dataframe, length=14, k_length=5, d_length=3)` | `close` | DataFrame: `k`, `d` | 18, 20 |
| `kdj(dataframe, length=9, signal_length=3)` | `high`, `low`, `close` | DataFrame: `k`, `d`, `j` | 8, 8, 8 |
| `awesome_oscillator(dataframe, fast_length=5, slow_length=34)` | `high`, `low` | Series | 33 |
| `bear_power(dataframe, length=13)` | `low`, `close` | Series | 0 |
| `bull_power(dataframe, length=13)` | `high`, `close` | Series; the other half of Elder's pair | 0 |
| `ultimate_oscillator(dataframe, length_1=7, length_2=14, length_3=28, weight_1=4, weight_2=2, weight_3=1)` | `high`, `low`, `close` | Series | 28 |
| `momentum(dataframe, length=10)` | `close` | Series | 10 |
| `roc(dataframe, length=10, scalar=100)` | `close` | Series | 10 |
| `slope(dataframe, length=1, as_angle=False, to_degrees=False)` | `close` | Series; price slope or optional angle | 1 |
| `williams_percent_range(dataframe, length=14)` | `high`, `low`, `close` | Series | 13 |
| `percent_b(dataframe, length=20, multiplier=2.0)` | `close` | Series; 0 and 1 are the bands; price may sit outside | 19 |
| `zscore(dataframe, length=20)` | `close` | Series; deviations from the mean; `pgo`'s sibling | 19 |
| `kst(dataframe, roc_length_1=10, roc_length_2=15, roc_length_3=20, roc_length_4=30, sma_length_1=10, sma_length_2=10, sma_length_3=10, sma_length_4=15, signal_length=9)` | `close` | DataFrame: `kst`, `signal` | 44, 52 |
| `pgo(dataframe, length=14)` | `high`, `low`, `close` | Series | 13 |
| `ppo(dataframe, fast_length=12, slow_length=26, signal_length=9, scalar=100, mamode='ema')` | `close` | DataFrame: `ppo`, `signal`, `histogram`; `mamode` is `ema` or `sma` | 0, 0, 0 |
| `psl(dataframe, length=12, scalar=100, drift=1)` | `close` | Series | 12 |
| `qqe(dataframe, length=14, smooth_length=5, factor=4.236, mamode='ema', drift=1)` | `close` | DataFrame: `qqe`, `rsi`, `rsi_ma`, `upper`, `lower`, `trend` | 15, 14, 14, 15, 15, 15 |
| `rsx(dataframe, length=14)` | `close` | Series | 26 |
| `rvgi(dataframe, length=14, swma_length=4)` | `open`, `high`, `low`, `close` | DataFrame: `rvgi`, `signal` | 16, 19 |
| `cci(dataframe, length=14)` | `high`, `low`, `close` | Series | 13 |
| `cmo(dataframe, length=14)` | `close` | Series | 14 |
| `trix(dataframe, length=30)` | `close` | Series | 1 |
| `tsi(dataframe, long_length=25, short_length=13)` | `close` | Series | 1 |
| `dpo(dataframe, length=20)` | `close` | Series | 19 |
| `bop(dataframe)` | `open`, `high`, `low`, `close` | Series | 0 |

## Volume and Flow

Indicators whose input is volume, or price weighted by it.

| Callable and parameters | Required columns | Return | Default first valid |
| --- | --- | --- | --- |
| `efi(dataframe, length=13, mamode='ema', drift=1)` | `close`, `volume` | Series; `mamode="sma"` selects rolling smoothing, otherwise EMA | 1 |
| `mpi(dataframe, volume_length=14, price_length=14)` | `close`, `volume` | Series; smoothed volume-weighted price pressure | 26 |
| `pvo(dataframe, fast_length=12, slow_length=26, signal_length=9, scalar=100)` | `volume` | DataFrame: `pvo`, `signal`, `histogram` | 0, 0, 0 |
| `svapo(dataframe, length=8, cutoff=1, upper_multiplier=1.5, lower_multiplier=1.3, stdev_length=100)` | `open`, `high`, `low`, `close`, `volume` | DataFrame: `svapo`, `upper`, `lower` | 45, 144, 144 |
| `obv(dataframe)` | `close`, `volume` | Series | 0 |
| `ad(dataframe)` | `high`, `low`, `close`, `volume` | Series | 0 |
| `chaikin_oscillator(dataframe, fast_length=3, slow_length=10)` | `high`, `low`, `close`, `volume` | Series | 0 |
| `cmf(dataframe, length=20)` | `high`, `low`, `close`, `volume` | Series | 19 |
| `mfi(dataframe, length=14)` | `high`, `low`, `close`, `volume` | Series | 14 |
| `pvt(dataframe)` | `close`, `volume` | Series | 0 |
| `nvi(dataframe)` | `close`, `volume` | Series | 0 |
| `pvi(dataframe)` | `close`, `volume` | Series | 0 |
| `rvol(dataframe, length=20)` | `volume` | Series | 20 |

`adx` follows the TA-Lib/Wilder causal lookback: DI values begin at `length`
and ADX begins at `2 * length - 1`. `dmi` returns that same pair, so the module
has one directional answer rather than two. `supertrend` starts only when ATR
is available and never adds an `atr` column to the caller's frame.

`atr` is Wilder-smoothed true range and `natr` is `100 * atr / close`, so the
two agree by construction. True range needs a previous close, so the first bar
has none and every reading built on it starts one bar later than the bar count
alone suggests.

`mpi` applies `volume_length` to relative volume and `price_length` to the
pressure smoothing stage. This makes both public parameters effective.

Two readings answer a degenerate input differently from the rest. `wma` stops
at the first missing close and stays stopped, where every other weighted mean
resumes once the gap leaves its window; `hma` inherits that through the two
`wma` stages it is built from. `natr` is undefined at a close of zero rather
than zero, because a reading measured against price has no value where price
has none.

`stochastic` separates its three modes by how much it smooths %K: `fast` does
not smooth, `slow` uses three bars, and `full` uses `smooth_k`. `rsi` and `kdj`
report `NaN` rather than `0` on a bar with no movement, because no movement is
the absence of a reading rather than an extreme one.

## Behavior Baseline

The default-call contract is locked against a deterministic 600-row OHLCV
fixture. It records return kind, columns, dtypes, first-valid positions, and a
rounded numerical digest for every public callable.

Thirty callables still match the legacy baseline. Twenty-five diverge,
because they were moved onto the definition their name carries -- Wilder
smoothing where the reference literature says Wilder, the population deviation
where charting platforms use it, weights that do not drop the bar being
reported on. The fixture lists both sets under `scope`.

| Corrected | What changed |
| --- | --- |
| `atr`, `natr` | Wilder-smoothed true range; `natr` is now `100 * atr / close`. |
| `rsi` | Wilder smoothing rather than a rolling mean; undefined on a flat series. |
| `dmi` | Wilder smoothing, and the same pair `adx` reports. |
| `bollinger_bands` | Population deviation, and the basis is returned as `middle`. |
| `fibonacci_bollinger_bands` | Population deviation. |
| `swma`, `sinma`, `pwma` | Weights that give every bar in the window weight. `swma(frame, 3)` was exactly `close.shift(1)`. |
| `trima` | The two-stage average TA-Lib defines for an even window. |
| `hma` | `round(sqrt(length))` for the smoothing stage. |
| `kdj` | Smoothed with `1 / signal_length`; undefined on a dead range. |
| `kst` | The rates of change are already percentages, so the outer hundred is gone. |
| `rvgi` | The symmetric `(1, 2, 2, 1)` weights the index is defined with. |
| `vhf` | Highest and lowest close rather than high and low; default length 28. |
| `stochastic` | `fast`, `slow` and `full` now differ by how much %K is smoothed. |
| `ppo` | Defaults to the exponential averages it is defined with. |
| `psl` | The share of bars that closed up, whether or not the frame has `open`. |
| `rsx` | No value during warm-up, instead of a literal `50.0`. |
| `svapo` | The falling leg reads a falling volume trend. |
| `qqe` | A band that ratchets, and a trend that separates the two crossing directions. |
| `supertrend` | Built on Wilder's ATR. |
| `chop`, `pgo`, `ultimate_oscillator` | One shared true range instead of three inline copies. |

Every correction is stated independently in `tests/test_indicator_references.py`,
which rewrites each definition from the reference literature rather than from
this module, and checks the properties a definition forces -- the lag a weighted
mean must show on a straight line, the range a bounded reading may occupy, and
the equivariance a price-scale reading must have under a change of unit.

`cti` preserves Pearson-r behavior with a NumPy implementation and does not
introduce SciPy as a runtime dependency.

## Agreement with TA-Lib

Sixty-nine of the hundred and two callables have a counterpart in a widely used
library, and **every one is checked in CI**.

`tests/fixtures/talib-reference.json` holds what TA-Lib 0.6.4 returned for them
on a six-hundred-row frame, so the comparison runs without TA-Lib installed --
building it needs a C library the test environment does not carry, and
recording its answers is what lets the check survive that. Four readings have no
TA-Lib counterpart and were taken from `ta` 0.11 instead; the fixture names
which. The frame itself is regenerated from a seed rather than stored, and only
the rows the comparison reads are kept.

The remaining thirty-three callables are in neither library. Their evidence is
the rest of `tests/test_indicator_references.py`, which restates each definition
from the reference literature rather than from another implementation, and
checks the properties a definition forces -- the lag a weighted mean must show
on a straight line, the range a bounded reading may occupy, and the
equivariance a price-scale reading must have under a change of unit.

- **Exponential averages seed differently, and Ohlryn follows pandas.**
  `ewm(adjust=False)` starts from the first observation, so `ema`, `dema`,
  `tema`, `macd`, `ppo` and `pvo` report from row `0`. TA-Lib seeds with a
  simple mean of the first `length` rows and reports nothing before that. Both
  are conventional -- `ta` and pandas-ta use the pandas form -- and the two
  converge as the seed washes out, which is why the comparison reads the settled
  rows. `t3` is the exception: it uses a mean-seeded exponential average
  internally and matches TA-Lib from its first row.
- **Warm-up is reported per column, not per call.** `stochastic` publishes
  `fast_k` at row 13 where TA-Lib pads it to row 15 so both its outputs start
  together. `kst` and `efi` start later here than in `ta`, which fills from the
  first row it can. Where the two both report a value, the values agree.

`beta`, `percentile` and `rvol` follow TA-Lib's reading of an ambiguous
definition rather than the more obvious one: `beta` fits the low against the
high, `percentile` reports a value the window actually held instead of
interpolating between two, and `rvol` measures a bar against the bars before it
so that a spike cannot dilute its own baseline. Each is pinned by the recorded
fixture.

## Order Flow

Every callable here reads candles, and a candle does not record who crossed the
spread. Several readings approximate that; none measures it.

`ad` and `cmf` split a bar's volume by where the close sat inside its range,
`obv` assigns the whole bar to one side by the sign of its change, and `mfi`,
`bop`, `efi` and `pvt` infer the same thing from other combinations of price
and volume. The inference is reasonable and it is still an inference: the same
bar shape can come out of opposite order flow, because a hundred contracts
lifted from the offer and a hundred rested on the bid leave the same high, low
and total.

What the engine does hold is coarser than a trade and finer than a candle. The
`taker_volume` market series carries `taker_buy_volume` and
`taker_buy_quote_volume` per interval -- aggressor-side volume, already
aggregated -- so a bar's signed imbalance is
`2 * taker_buy_volume - volume` without inferring anything. A strategy reads it
through the market series reader described in the
[market data contract](market-data.md), bounded by that series' own timeframe.
Two limits apply today: only the Binance source supplies it, and no callable in
this module consumes it, because every one of them takes a candle frame.

Three inputs are absent entirely, and each rules out a family of readings.

- **Trade prints with an aggressor flag.** Without them, cumulative volume
  delta exists only at bar resolution, and divergences that live inside a bar
  are invisible.
- **Volume at price within a bar.** Footprint charts, the point of control, and
  value area high and low are all distributions across a bar's range, which a
  single volume figure has already collapsed.
- **Book depth snapshots.** Imbalance, absorption and order flow imbalance read
  resting size on each side, which no candle or aggregated series carries.

Closing those is data collection before it is indicator work, and in that
order: a second acquisition path, a storage layout for series two or three
orders of magnitude larger than candles, and a decision about how a strategy
receives them -- pre-aggregated onto the candle frame, or as a separate frame
with its own causality bound. Only after that does an indicator have anything
to read. It is future work rather than a gap in this module.

## Renames

Applying the naming rules renamed six callables. The change is a hard rename:
the old names are gone, not aliased. Every renamed callable returns the same
values it did before; only the name, its parameters, and its column labels
moved. The mapping is recorded in the behavior fixture under `scope.renames`.

| Removed | Replacement | Why |
| --- | --- | --- |
| `directional_indicators` | `dmi` | Plural, and spelled out where its sibling `adx` is not. |
| `simple_stochastic_oscillator` | `stochastic_k` | `simple_` distinguished nothing; the callable returns the %K line. |
| `traditional_stochastic_oscillator` | `stochastic_kd` | `traditional_` distinguished nothing; the callable returns %K and %D. |
| `toss_std_ev_all` | `linreg_channel` | Opaque, and `_all` carried no meaning. It is a linear-regression channel. |
| `mom` | `momentum` | A truncated common word where `slope` and `stochastic` are spelled out. |
| `know_sure_thing` | `kst` | The callable already labeled its own output column `kst`. |

Parameter and column renames apply across the whole surface and are visible in
the tables above. The ones most likely to appear in existing code:

| Removed | Replacement |
| --- | --- |
| `window`, `period`, `window_size` | `length` |
| `fast_period`, `slow_period`, `signal_period` | `fast_length`, `slow_length`, `signal_length` |
| `k_period`, `d_period` | `k_length`, `d_length` |
| `std_dev`, `mult`, `dev_h`, `dev_l`, `std1`-`std3` | `multiplier`, `upper_multiplier`, `lower_multiplier`, `multiplier_1`-`multiplier_3` |
| `+di`, `-di` | `plus_di`, `minus_di` |
| `fast_%K`, `%K`, `%D` | `fast_k`, `k`, `d` |
| `upper_band`, `up_band`, `dn_band`, `upperband`, `svapo_upper` | `upper` |
| `upper_0.236`, `upper_1` | `upper_236`, `upper_1000` |
| `kst_signal` | `signal` |
