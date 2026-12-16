---
title: "Trading calendars"
section: "Configuration and data"
purpose: "The calendar determines trading hours and which candles qualify."
---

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
into a regular-session daily candle -- `session_bars_from`, below, does. For the same reason a perpetual on `12h`
with `nyse_rth` and a stock on `1d` with `off_us_rth` are refused. Stock `1d`
with `us_rth` or `nyse_rth` and `cme_globex` on daily candles still run; an
intraday timeframe must also split every session edge, as
[Reading a configuration](#reading-a-configuration) lists.

## Session candles and fills after the close

A 24-hour market's stored daily candle is its UTC day. A strategy on such a
market that wants one candle per exchange session declares `session_bars_from`,
a finer timeframe, beside `timeframe: "1d"` and `calendar: "nyse_rth"`:

```json
{"timeframe": "1d", "calendar": "nyse_rth", "session_bars_from": "30m", "after_close_fill": "immediate"}
```

- Each NYSE session -- early closes included, holidays left out, across
  daylight-saving changes -- becomes one candle, built by
  `ohlryn.data.session_candles`: the first source candle's open, the highest
  high, the lowest low, the last close and the summed volume. Its `date` is the
  session open, where it executes, as a stock's daily candle does.
- A session missing any source candle has no candle, because a range read from
  part of a session is not the session's range. The run's manifest lists those
  sessions under `missing_sessions`, by instrument; the key is absent when there
  are none.
- The source candles are the instrument's market candles: it is marked, funded
  and liquidated on each of them around the clock, and a stop or target is
  judged on them -- one the strategy watches itself only inside the session.
- `required_history_bars` counts session candles.
- Preparing data gathers the source candles beside the declared timeframes:
  `ohlryn download --config`, a candidate's data snapshot, a reference refresh
  and the coverage it is checked against, and the files `ohlryn doctor` lists.
  The stored `1d` candles stay in that list -- a run that states no `data.start`
  and `data.end` reads its window from them.
- Refused before running: a stock, whose daily candles already are its
  sessions; a timeframe other than `1d`; a calendar other than `nyse_rth`, the
  profile with session bounds; and a source that does not split 09:30, 13:00 and
  16:00 New York time (`1h`, for example; `30m`, `15m` and `5m` do).

`after_close_fill` says when a decision on a session's last candle fills, on
any timeframe:

- `next_session_open`, the default: at the next candle, which is the next
  session's open -- what a stock's daily candle does. A session candle closing
  at 16:00 fills at the next 09:30.
- `immediate`: on the first market candle at or after the close, at its open --
  the 16:00 half hour for a session candle, the 17:00 New York candle for a
  `cme_globex` 15m strategy. The next session's first candle does not act on that
  decision again. A held position is managed there too -- `custom_stop_loss`,
  `adjust_trade_position`, `custom_exit` and `custom_take_profit` are asked on
  that fill row -- and not again on the next session's first candle, which reads
  the same closed candle; its stop and target levels are still held to the
  price. Refused for a stock, whose exchange takes no orders until it opens, and
  for a portfolio target, which orders on its own schedule.

Python and Rust backtests run both fields alike, and so does a live run. It
reads the source candles from the venue, builds the session candles with the
same function, and decides each at its session's close plus the usual grace --
an early close included. With `immediate` it decides a session's last candle
any time before the next session opens, a restart included; a decision still
missing at that open is not taken there, as its backtest never takes it there.
A session the source candles leave incomplete signals nothing and is reported
as an error.

## Compatibility boundary

The migrated baseline measured a closed-session gap in local wall minutes and
then treated that number as an absolute UTC duration. Around DST transitions,
that can shift the true next opening by one hour. Ohlryn intentionally corrects
this behavior; fixture cases classify the divergence as `legacy-divergence` rather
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
follows them, so strategies on one instrument with different calendars and
venue protections run alike on both engines.

## Reading a configuration

What a configuration does follows from three things: the instrument -- a stock
trades in NYSE regular sessions, anything else around the clock -- the
strategy's `timeframe` and `calendar`, and where its stop and target are
enforced. Those two are stated as `live.stop_loss` and `live.take_profit`, and a
backtest reads them as well: `local`, the default, is a level the strategy
watches itself and works only while its calendar takes orders; `venue` rests at
the exchange and fills on any market candle.

| Configuration | Candles the strategy reads | Decides on a candle | A session's last candle fills | `local` stop or target | `venue` stop or target | Marked, funded and liquidated |
|---|---|---|---|---|---|---|
| 24-hour market, `always_open` | every candle, on the UTC grid | at its close | no session closes: every decision fills at the next candle's open | at any time | at any time | on every candle |
| 24-hour market, intraday timeframe splitting every session edge: one dividing `30m` on `nyse_rth`, `us_rth` or `off_us_rth`, one dividing `1h` on `cme_globex` | those overlapping the calendar | at its close, inside the session | `next_session_open`: the next session's first candle. `immediate`: the first market candle at or after the close | while the calendar takes orders | on any market candle | on every candle, around the clock |
| 24-hour market, `1d` + `nyse_rth` + `session_bars_from` | one per NYSE session, built from the source candles | at the session's close | `next_session_open`: the next session's open. `immediate`: at the close | inside the session | on any source candle | on every source candle, around the clock |
| Stock, `1d` + `us_rth` or `nyse_rth` | the vendor's daily candle, one per NYSE session | at the session's close | at the next session's open | inside the session | inside the session: a stock has no candle outside it | inside the session |

Refused before running, by backtests and live runs alike:

- **No decision instant takes orders.** A 24-hour market's `12h`, `1d` or
  longer candle with `nyse_rth` or `us_rth` and no `session_bars_from`; a stock's
  `1d` with `off_us_rth`, and its candles longer than a day with `nyse_rth` or
  `us_rth`.
- **Session candles that cannot be built.** `session_bars_from` on a stock, on a
  timeframe other than `1d`, on a calendar other than `nyse_rth`, or from a
  source that does not split 09:30, 13:00 and 16:00 New York time.
- **A fill nothing takes.** `after_close_fill: immediate` for a stock, whose
  exchange takes no orders until it opens, and for a portfolio target, which
  orders on its own schedule.
- **An intraday candle across a session edge.** A 24-hour market's timeframe
  shorter than a day whose candles a session opens or closes inside: `1h` and
  longer on `nyse_rth`, `us_rth` and `off_us_rth`, whose 09:30 open is half
  past the hour in UTC, and `2h` and longer on `cme_globex`. Such a candle holds
  prices from outside the session, and which candle it is moves when the clocks
  change. The error names the edge and the coarsest timeframe that splits them
  all.
- **A level in two places.** `stop_loss` or `take_profit` of `both`.

A live run also refuses a portfolio target on session candles.

Two things are not checked. The informative timeframes a strategy reads beside
its own are read as context: a `4h` or `1d` candle among them may run across a
session edge. And a 24-hour market has no regular-session hourly candle, one cut
from the session's open at 09:30; building one would extend `session_bars_from`
and is a separate design.

`us_rth` is Monday to Friday, 09:30-16:00 New York time, and nothing else: it
knows no holiday and no early close. A stock's `1d` does not notice -- its
candles are NYSE sessions whichever of the two it declares. A 24-hour market on
an intraday timeframe with `us_rth` decides, and works its `local` stops, on
Thanksgiving and until 16:00 on the Friday after it, as on any weekday. Declare
`nyse_rth` to follow the exchange's schedule.

### A week, configuration by configuration

Thanksgiving week 2025: Thursday 27 November is a NYSE holiday, Friday closes
at 13:00, and New York is five hours behind UTC. Each line is a strategy
entering on that one candle: `tests/test_trading_calendar_timeline.py` runs it
through the engine for the fill and takes the candle and its decision from the
calendar, and fails when a timeline here differs.

A session candle of a 24-hour market. With `next_session_open`, Wednesday's
decision waits over Thanksgiving and Friday's over the weekend; `immediate`
fills each at its close, and the position is then held while the exchange is
shut.

```text
24-hour market, 1d + nyse_rth + session_bars_from 30m, New York time
candle                  decided           next_session_open immediate
Mon 11-24 09:30-16:00   Mon 11-24 16:00   Tue 11-25 09:30   Mon 11-24 16:00
Wed 11-26 09:30-16:00   Wed 11-26 16:00   Fri 11-28 09:30   Wed 11-26 16:00
Thu 11-27               closed for Thanksgiving: no candle
Fri 11-28 09:30-13:00   Fri 11-28 13:00   Mon 12-01 09:30   Fri 11-28 13:00
```

The same candle across the change to summer time on 8 March 2026, in UTC: the
16:00 close is 21:00 UTC on the Friday before and 20:00 UTC on the Monday after.

```text
24-hour market, 1d + nyse_rth + session_bars_from 30m, UTC
candle                  decided           immediate
Fri 03-06 14:30-21:00   Fri 03-06 21:00   Fri 03-06 21:00
Mon 03-09 13:30-20:00   Mon 03-09 20:00   Mon 03-09 20:00
```

The last quarter hour before `cme_globex` breaks, from 17:00 to 18:00 each day
and from Friday 17:00 to Sunday 18:00. The instrument trades through the break,
so `immediate` fills at 17:00. The profile knows no CME holiday: Thanksgiving
runs as any Thursday.

```text
24-hour market, 15m + cme_globex, New York time
candle                  decided           next_session_open immediate
Mon 11-24 16:45-17:00   Mon 11-24 17:00   Mon 11-24 18:00   Mon 11-24 17:00
Thu 11-27 16:45-17:00   Thu 11-27 17:00   Thu 11-27 18:00   Thu 11-27 17:00
Fri 11-28 16:45-17:00   Fri 11-28 17:00   Sun 11-30 18:00   Fri 11-28 17:00
```

A stock's daily candle, dated at its session's date by the vendor and moved to
the session's open. Every decision fills at the next session's open.

```text
stock, 1d + us_rth or nyse_rth, New York time
candle                  decided           fills
Mon 11-24 09:30-16:00   Mon 11-24 16:00   Tue 11-25 09:30
Wed 11-26 09:30-16:00   Wed 11-26 16:00   Fri 11-28 09:30
Thu 11-27               closed for Thanksgiving: no candle
Fri 11-28 09:30-13:00   Fri 11-28 13:00   Mon 12-01 09:30
```

A 24-hour market's daily candle is its UTC day, decided at midnight UTC -- 19:00
the evening before in New York -- and filled at once, holidays and weekends
alike.

```text
24-hour market, 1d + always_open, UTC
candle                  decided           fills
Wed 11-26 00:00-24:00   Thu 11-27 00:00   Thu 11-27 00:00
Thu 11-27 00:00-24:00   Fri 11-28 00:00   Fri 11-28 00:00
Sat 11-29 00:00-24:00   Sun 11-30 00:00   Sun 11-30 00:00
```
