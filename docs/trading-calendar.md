# Trading Calendar Runtime

Ohlryn owns a small, deterministic trading-calendar runtime for order
eligibility and candle interval filtering. Calendar declarations are
versioned identities: callers select a canonical profile rather than supplying
arbitrary session rules.

## Public imports

Resolve profiles and evaluate instants through the direct calendar module:

```python
from datetime import UTC, datetime, timedelta

from ohlryn.calendar import (
    CalendarId,
    SessionBounds,
    TradingCalendar,
    get_calendar,
    intervals_overlap_open,
    is_order_eligible,
    next_open,
    session_bounds,
)

calendar = get_calendar(CalendarId.US_RTH)
instant = datetime(2026, 7, 23, 14, 0, tzinfo=UTC)

eligible = is_order_eligible(calendar, instant)
opening = next_open(calendar, instant)
```

The canonical candle filtering import is owned by `ohlryn.data`:

```python
from datetime import timedelta

from ohlryn.data import filter_calendar_overlaps

filtered = filter_calendar_overlaps(
    frame,
    calendar,
    timedelta(minutes=15),
)
```

`ohlryn.backtest.candle_adapter` remains a compatibility-only facade for
existing consumers. Calendar objects are not re-exported from `ohlryn`,
`ohlryn.backtest`, or `ohlryn.config`; the direct `ohlryn.calendar` paths and
the canonical `ohlryn.data` pipeline are the stable public boundaries.

## Canonical profiles

All profiles have `version="1"`. `get_calendar` accepts a `CalendarId`, its
string value, or a `TradingCalendarSpec`. A spec must match every canonical
metadata field; a familiar ID with a different kind, version, or timezone is
rejected.

| ID | Kind | Timezone | Eligible local wall time |
| --- | --- | --- | --- |
| `always_open` | `always_open` | `UTC` | Every instant |
| `us_rth` | `exchange` | `America/New_York` | Monday–Friday, 09:30–16:00 |
| `nyse_rth` | `exchange` | `America/New_York` | NYSE schedule, including holidays and early closes |
| `cme_globex` | `exchange` | `America/New_York` | Sunday 18:00–Friday 17:00, with a daily 17:00–18:00 break and a Friday 17:00–Sunday 18:00 weekend break |
| `off_us_rth` | `custom_weekly` | `America/New_York` | Every instant outside Monday–Friday, 09:30–16:00 |

Session ends are exclusive. For example, 16:00 New York time is closed for
`us_rth` and open for `off_us_rth`. `us_rth` remains a weekday-only wall-clock
profile; it does not gain NYSE holiday or early-close semantics.

## NYSE schedule boundaries

`nyse_rth` is the library-backed profile for a strategy that needs NYSE regular
trading days rather than the weekday-only `us_rth` profile. Ohlryn uses
`pandas_market_calendars` 5.x and its `NYSE` schedule internally, but does not
expose provider objects or DataFrames. Use `session_bounds` to obtain the
normalized `SessionBounds` for one local session date:

```python
from datetime import date

calendar = get_calendar(CalendarId.NYSE_RTH)
bounds = session_bounds(calendar, date(2026, 11, 27))
assert bounds is not None
assert bounds.opens_at.tzinfo is not None
assert bounds.closes_at.tzinfo is not None
```

`SessionBounds.opens_at` and `.closes_at` are aware `America/New_York`
datetimes. `None` means that the date is closed, including a provider holiday.
The provider schedule recognizes early closes; its close remains exclusive.
`session_bounds` currently supports only `nyse_rth`; other profiles retain
their eligibility-only contract.

An operations caller can pass `closure_overrides={date(...)}` to
`session_bounds`, `is_order_eligible`, `next_open`, or
`intervals_overlap_open`. The explicit closure wins over a provider-open date.
This is the seam for an exceptional unscheduled closure; it cannot reopen a
provider holiday or invent a custom early close.

## Instant semantics

`is_order_eligible` and `next_open` require timezone-aware `datetime` values.
Eligibility converts the instant into the profile timezone before evaluating
its local weekday and minute. Seconds within an eligible minute remain
eligible.

`next_open` returns the input object unchanged when it is already eligible.
Otherwise it returns the first eligible wall-clock opening expressed in the
input timezone. Openings are constructed in the profile timezone, so UTC
durations change correctly across DST boundaries.

`intervals_overlap_open` evaluates an aware `DatetimeIndex` of positive
half-open intervals as one bulk operation. Candle filtering consumes this
public calendar seam instead of depending on calendar implementation details.

Except for `nyse_rth`, profiles are weekly schedules rather than exchange
holiday datasets. Ad-hoc session providers, user-defined calendar metadata,
and custom early-close overrides remain outside this version.

## Candle interval overlap

`filter_calendar_overlaps` accepts a pandas `DataFrame`, a resolved
`TradingCalendar`, and a positive `timedelta` timeframe. It keeps a candle when
its half-open interval `[open_time, open_time + timeframe)` contains at least
one order-eligible instant. A candle ending exactly at the next opening does not
overlap it.

By default, aware timestamps come from the `open_time` column. Legacy adapters
can supply another name explicitly with `open_time_column=...`; column guessing
is not part of the public contract. Non-empty profiles that require filtering
reject naive and missing timestamps. Aware values with different UTC offsets
are normalized to UTC before calendar conversion. All profiles reject
non-positive timeframes. Empty frames and `always_open` frames are returned
unchanged; filtered results have a fresh positional index.

The pipeline delegates interval decisions to the public calendar overlap
predicate, which preserves exact decisions over spring and fall DST
transitions. It does not read candle files, infer a timeframe, aggregate bars,
fill gaps, or mutate the input frame.

## Decision instants that never take orders

A strategy decides at the instants its candles open. A 24-hour market's candles
open on the UTC grid of their timeframe; a stock's `1d` candle opens at the NYSE
regular-session open it is moved to. When the declared calendar accepts orders
at none of those instants, the strategy never gets to decide, so backtests
(Python and Rust) and live runs refuse the configuration before running it,
through one function, `require_order_eligible_decisions`. The answer comes from
the declaration -- calendar, timeframe, whether the instrument is a stock --
not from a run's window, so it is given before any candle file is read. The
typical case is a perpetual on `1d` with `nyse_rth` (or `us_rth`): 00:00 UTC is
19:00-20:00 in New York, outside regular hours; Python used to succeed with no
trades while live traded the 24-hour candle at the next open. A 24-hour
market's daily candle is its UTC day; declaring a calendar does not turn it
into a regular-session daily candle. For the same reason a perpetual on `12h`
with `nyse_rth` and a stock on `1d` with `off_us_rth` are refused. Stock `1d`
with `us_rth` or `nyse_rth`, `cme_globex` on intraday or daily candles, and any
intraday timeframe with opens inside the session still run.

## Compatibility boundary

The migrated baseline measured a closed-session gap in local wall minutes and
then treated that number as an absolute UTC duration. Around DST transitions,
that can shift the true next opening by one hour. Ohlryn intentionally corrects
this behavior; fixture cases classify the divergence as `vector-bug` rather
than preserving it as compatibility.

## Market candles and strategy calendars

The event-driven engine executes all five public profiles and reads candles
at two levels. An instrument's market candles are the NYSE regular session's
for a stock and every candle for anything else, which trades around the
clock. The instrument is marked, funded and liquidated on each of them, and a
stop or take profit resting at the venue (`venue`) can fill on any of them.
A strategy's calendar decides what the strategy itself sees and when it acts:
it reads only the candles whose interval overlaps the calendar, and at each
event the loop asks `is_order_eligible` whether that calendar takes orders,
skipping the strategy's decisions and the stops and targets it watches itself
(`local`) when it does not. A perpetual traded by a `cme_globex` strategy is
therefore still marked and liquidated over the weekend and the daily break,
while the strategy neither decides then nor fires a local stop.

The Rust provider takes the same answers from Python -- each calendar's
order-eligible instants and the candles each strategy's calendar keeps -- and
follows them, so strategies on one instrument with different calendars, venue
protections, and candles that overlap a session but open before it run alike
on both engines.
