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
    TradingCalendar,
    get_calendar,
    intervals_overlap_open,
    is_order_eligible,
    next_open,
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
| `cme_globex` | `exchange` | `America/New_York` | Sunday 18:00–Friday 17:00, with a daily 17:00–18:00 break and a Friday 17:00–Sunday 18:00 weekend break |
| `off_us_rth` | `custom_weekly` | `America/New_York` | Every instant outside Monday–Friday, 09:30–16:00 |

Session ends are exclusive. For example, 16:00 New York time is closed for
`us_rth` and open for `off_us_rth`.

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

The profiles are weekly schedules, not exchange holiday datasets; holiday and
early-close calendars remain unsupported. Ad-hoc session providers and
user-defined calendar metadata are also outside this version.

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

## Compatibility boundary

The migrated baseline measured a closed-session gap in local wall minutes and
then treated that number as an absolute UTC duration. Around DST transitions,
that can shift the true next opening by one hour. Ohlryn intentionally corrects
this behavior; fixture cases classify the divergence as `vector-bug` rather
than preserving it as compatibility.

The causal bar-event toy tracer executes all four public profiles. It applies
them the way the migrated historical path does: interval-overlap filtering at
load time, never an instant check inside the execution loop. `is_order_eligible`
stays a live-trading judgement. An excluded candle is absent from the run
entirely, so it carries no equity mark, no fill, and no liquidation
evaluation — that consequence follows from the filter rather than from a
separate session rule.
