"""US equity dividends and splits from Massive.

Massive needs a key, read from ``MASSIVE_API_KEY`` (see
``ohlryn.acquisition.credentials``) and sent as the ``apiKey`` query
parameter. Two corporate-action endpoints build one symbol's ledger under
``massive/us/``:

- ``/stocks/v1/dividends`` -- each cash distribution with its ex-date,
  declaration, record and payment dates. ``cash_amount`` is the amount paid
  per share then, before any later split, which is what the ledger divides by
  the raw previous close; ``split_adjusted_cash_amount`` is not kept.
  ``distribution_type`` is kept as the kind, ``recurring`` filed as
  ``regular`` like every other source's ordinary dividend.
- ``/stocks/v1/splits`` -- each split, reverse split or stock dividend as
  ``split_to`` shares for every ``split_from``.

Massive's free plan holds two years of daily bars, too little to be a main bar
source, so bars are not read from it: a run takes its bars from another
source's layer and may name Massive as the main source of dividends. Both
endpoints are asked for whole every time and followed through ``next_url``;
the plan's request budget (five a minute on the free tier) is kept here.

An empty answer from both endpoints is ambiguous -- a symbol that never paid
or split, or one Massive does not know -- so it is resolved against the
ticker reference before anything is written.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Final
from zoneinfo import ZoneInfo

import pandas as pd

from ohlryn.acquisition.credentials import SourceKey
from ohlryn.acquisition.equity_sources import (
    BAR_COLUMNS,
    DIVIDEND_COLUMNS,
    OVERLAP_SESSIONS,
    SPLIT_COLUMNS,
    EquitySourceError,
    EquityUpdate,
    actions_frame,
    bars_frame,
    check_adjustment,
    last_closed_session,
    merge_action_versions,
    merge_bar_history,
    read_layer,
    require_symbol,
)
from ohlryn.acquisition.errors import AcquisitionError, HttpRefusal
from ohlryn.acquisition.store import drop_forming_candles
from ohlryn.acquisition.transfer import RequestBudget, TransferPolicy, fetch, open_client
from ohlryn.data.equity_store import (
    DIVIDENDS,
    SPLITS,
    EquityStoreError,
    adjustment_factors,
    source_file,
)
from ohlryn.timeframes import parse_timeframe

SOURCE: Final = "massive"
MASSIVE_API: Final = "https://api.massive.com"
_PAGE_LIMIT: Final = 5000
#: ``distribution_type`` values filed under another source's spelling.
_KINDS: Final[Mapping[str, str]] = {"recurring": "regular"}
#: The free tier's allowance; a paid plan may pass a larger budget.
FREE_PLAN_BUDGET: Final = RequestBudget(5, 60.0)


def fetch_massive(
    client: Any,
    path: str,
    *,
    key: SourceKey,
    policy: TransferPolicy,
    params: Mapping[str, str] | None = None,
    budget: RequestBudget | None = None,
) -> list[dict[str, Any]] | None:
    """Every ``results`` row of one reference endpoint, following ``next_url``.

    Returns None when Massive answers that the resource does not exist.
    Without ``budget`` the free plan's shared budget is kept.
    """

    budget = budget or FREE_PLAN_BUDGET
    key.guard_logs()
    url: str | None = f"{MASSIVE_API}{path}"
    query: dict[str, str] = {**(params or {})}
    rows: list[dict[str, Any]] = []
    while url is not None:
        try:
            content = fetch(
                client, url, policy=policy, params={**query, "apiKey": key.value}, budget=budget
            )
        except HttpRefusal as exc:
            # The status says what to do next; the body may quote the request.
            raise HttpRefusal(exc.status, key.redact(f"Massive {path}")) from None
        except AcquisitionError as exc:
            raise AcquisitionError(key.redact(str(exc))) from None
        if content is None:
            if rows or url != f"{MASSIVE_API}{path}":
                # A later page that went missing is a failed read, not an
                # answer that the resource does not exist.
                raise AcquisitionError(f"Massive {path} lost a page while it was being read")
            return None
        try:
            payload = json.loads(content)
        except ValueError as exc:
            raise AcquisitionError(
                f"Massive {path} answered with something other than JSON"
            ) from exc
        if not isinstance(payload, dict) or payload.get("status") not in {"OK", "DELAYED"}:
            status = payload.get("status") if isinstance(payload, dict) else type(payload).__name__
            raise AcquisitionError(f"Massive {path} answered with status {status}")
        results = payload.get("results") or []
        rows.extend(results if isinstance(results, list) else [results])
        # The cursor carries the query; only the key is sent again.
        url = payload.get("next_url")
        if url is not None and not str(url).startswith(f"{MASSIVE_API}/"):
            # The key is sent to whatever the cursor names; only Massive's own.
            raise AcquisitionError(f"Massive {path} named a next page on another host")
        query = {}
    return rows


def _splits(rows: list[dict[str, Any]], observed_at: datetime) -> Any:
    kept = []
    for row in rows:
        try:
            ratio = float(row["split_to"]) / float(row["split_from"])
        except (KeyError, TypeError, ValueError, ZeroDivisionError):
            raise EquitySourceError(f"Massive split {row!r} has no usable ratio") from None
        if not ratio > 0:
            raise EquitySourceError(f"Massive split {row!r} has no usable ratio")
        kept.append({"ex_date": row["execution_date"], "ratio": ratio, "observed_at": observed_at})
    return actions_frame(kept, SPLIT_COLUMNS)


def _dividends(
    rows: list[dict[str, Any]], observed_at: datetime
) -> tuple[Any, list[str], list[tuple[object, ...]]]:
    """The distributions with an amount, notes on the others, and the events they name."""

    kept: list[dict[str, Any]] = []
    notes: list[str] = []
    mentioned: list[tuple[object, ...]] = []
    for row in rows:
        try:
            amount = float(row.get("cash_amount"))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            amount = 0.0
        kind = str(row.get("distribution_type") or "unknown").casefold()
        if not amount > 0:
            notes.append(
                f"distribution of {row.get('ex_dividend_date')} has no amount and is left out"
            )
            mentioned.append(
                (
                    pd.Timestamp(row["ex_dividend_date"], tz="UTC").normalize(),
                    _KINDS.get(kind, kind),
                )
            )
            continue
        kept.append(
            {
                "ex_date": row["ex_dividend_date"],
                "kind": _KINDS.get(kind, kind),
                "amount": amount,
                "currency": row.get("currency"),
                "record_date": row.get("record_date"),
                "pay_date": row.get("pay_date"),
                "announced_date": row.get("declaration_date"),
                "confirmed": True,
                "observed_at": observed_at,
            }
        )
    frame = actions_frame(kept, DIVIDEND_COLUMNS)
    twins = frame.duplicated(["ex_date", "amount"], keep=False)
    if twins.any():
        # One payment stated under two types would be taken out of the share
        # twice; which type is right cannot be told from the answer.
        day = frame.loc[twins, "ex_date"].iloc[0].date()
        raise EquitySourceError(
            f"Massive states the same amount on {day} under two distribution types"
        )
    return frame, notes, mentioned


#: How our timeframe units name Massive's ``timespan``.
_TIMESPANS: Final[Mapping[str, str]] = {"m": "minute", "h": "hour", "d": "day"}
#: The earliest bar Massive holds; a plan may hold less.
EARLIEST: Final = date(2003, 9, 10)
#: Base aggregates one request may cover (the documented ``limit``).
_AGGREGATE_LIMIT: Final = 50_000
#: The most one-minute aggregates a session can have, pre- and post-market included.
_MINUTES_PER_DAY: Final = 16 * 60
_NEW_YORK: Final = ZoneInfo("America/New_York")
#: A split the vendor's own adjusted close is compared with; Massive adjusts
#: for splits only, and prints prices to four places.
_SPLIT_CHECK_TOLERANCE: Final = 1e-4
_PRICE_ROUNDING: Final = 0.00005


def bar_span(timeframe: str) -> tuple[int, str]:
    """``"15m"`` -> ``(15, "minute")``: Massive's multiplier and timespan for a timeframe."""

    match = re.fullmatch(r"([1-9][0-9]*)([mh])|(1)(d)", timeframe)
    if match is None:
        raise AcquisitionError(
            f"Massive has no bars of {timeframe!r} here; use minutes, hours or 1d"
        )
    if match[4]:
        return 1, "day"
    return int(match[1]), _TIMESPANS[match[2]]


def _chunks(start: date, end: date, timeframe: str) -> list[tuple[date, date]]:
    """Windows small enough that each stays within one request's aggregate limit."""

    multiplier, span = bar_span(timeframe)
    if span == "day":
        return [(start, end)]
    # Minute aggregates feed every intraday bar, whatever its size.
    days = max(1, (_AGGREGATE_LIMIT * 4 // 5) // _MINUTES_PER_DAY)
    windows, cursor = [], start
    while cursor <= end:
        last = min(end, cursor + timedelta(days=days - 1))
        windows.append((cursor, last))
        cursor = last + timedelta(days=1)
    return windows


def _bar_rows(results: list[dict[str, Any]], timeframe: str) -> list[dict[str, Any]]:
    """Massive aggregates as stored bars: a day at its session's UTC midnight, else as opened."""

    daily = bar_span(timeframe)[1] == "day"
    rows = []
    for item in results:
        opened = datetime.fromtimestamp(int(item["t"]) / 1000, tz=UTC)
        if daily:
            session = opened.astimezone(_NEW_YORK).date()
            opened = datetime(session.year, session.month, session.day, tzinfo=UTC)
        rows.append(
            {
                "date": opened,
                "open": item.get("o"),
                "high": item.get("h"),
                "low": item.get("l"),
                "close": item.get("c"),
                "volume": item.get("v"),
            }
        )
    return rows


def _fetch_bars(
    client: Any,
    symbol: str,
    timeframe: str,
    start: date,
    end: date,
    *,
    adjusted: bool,
    key: SourceKey,
    policy: TransferPolicy,
    budget: RequestBudget | None,
) -> list[dict[str, Any]]:
    multiplier, span = bar_span(timeframe)
    rows: list[dict[str, Any]] = []
    for first, last in _chunks(start, end, timeframe):
        path = f"/v2/aggs/ticker/{symbol}/range/{multiplier}/{span}/{first}/{last}"
        try:
            results = fetch_massive(
                client,
                path,
                params={
                    "adjusted": "true" if adjusted else "false",
                    "sort": "asc",
                    "limit": str(_AGGREGATE_LIMIT),
                },
                key=key,
                policy=policy,
                budget=budget,
            )
        except HttpRefusal as exc:
            if exc.status in {401, 403}:
                raise EquitySourceError(
                    f"Massive refused {symbol} {timeframe} bars from {first} (HTTP {exc.status}); "
                    "the plan may hold less history than that -- pass a later --start"
                ) from None
            raise
        rows.extend(results or [])
    return _bar_rows(rows, timeframe)


def _since(stored: pd.DataFrame | None, *, full: bool, start: date | None, daily: bool) -> date:
    """Where a bar refresh starts: the requested start, or the last five stored sessions.

    A daily bar is stamped at its session's UTC midnight, so its UTC date is
    the session; a shorter bar's session is its New York date.
    """

    if full or stored is None or stored.empty:
        return start or EARLIEST
    stamps = stored["date"] if daily else stored["date"].dt.tz_convert(_NEW_YORK)
    days = stamps.dt.date.drop_duplicates().sort_values()
    resume = days.iloc[max(len(days) - OVERLAP_SESSIONS, 0)]
    return max(resume, start) if start is not None else resume


def prepare_massive_update(
    symbol: str,
    *,
    data_dir: Path,
    key: SourceKey,
    market: str = "us",
    full: bool = False,
    timeframes: Sequence[str] = (),
    start: date | None = None,
    client: Any = None,
    policy: TransferPolicy | None = None,
    budget: RequestBudget | None = None,
    now: datetime | None = None,
) -> EquityUpdate:
    """Read and version ``symbol``'s Massive dividends and splits, and the bars of ``timeframes``.

    Nothing is written. Bars are raw; a day's are checked against Massive's own
    split-adjusted close, and carry ``adjusted_close`` rebuilt from the ledger
    like every daily layer. Only closed bars are kept. ``full`` asks for every
    bar again from ``start`` (by default the earliest Massive holds).
    """

    require_symbol(symbol)
    if market != "us":
        raise AcquisitionError(f"Massive has no market {market!r} here; use us")
    for timeframe in timeframes:
        bar_span(timeframe)
    observed_at = (now or datetime.now(UTC)).astimezone(UTC)
    policy = policy or TransferPolicy()
    root = Path(data_dir)
    stored_splits = read_layer(source_file(root, SOURCE, market, SPLITS, symbol), SPLIT_COLUMNS)
    stored_dividends = read_layer(
        source_file(root, SOURCE, market, DIVIDENDS, symbol), DIVIDEND_COLUMNS
    )
    owned = client is None
    client = client or open_client(policy)
    try:
        dividend_rows = fetch_massive(
            client,
            "/stocks/v1/dividends",
            params={"ticker": symbol, "limit": str(_PAGE_LIMIT)},
            key=key,
            policy=policy,
            budget=budget,
        )
        split_rows = fetch_massive(
            client,
            "/stocks/v1/splits",
            params={"ticker": symbol, "limit": str(_PAGE_LIMIT)},
            key=key,
            policy=policy,
            budget=budget,
        )
        if not dividend_rows and not split_rows and not timeframes:
            known = fetch_massive(
                client, f"/v3/reference/tickers/{symbol}", key=key, policy=policy, budget=budget
            )
            if not known:
                raise EquitySourceError(f"Massive has no symbol {symbol}")
        try:
            update = _versioned(
                symbol,
                market,
                stored_splits,
                stored_dividends,
                split_rows,
                dividend_rows,
                observed_at,
            )
            bars: dict[str, pd.DataFrame] = {}
            notes = list(update.notes)
            checked, worst = 0, 0.0
            for timeframe in timeframes:
                frame, more, rows, gap = _prepare_bars(
                    client,
                    symbol,
                    timeframe,
                    data_dir=root,
                    market=market,
                    update=update,
                    stored_splits=stored_splits,
                    full=full,
                    start=start,
                    observed_at=observed_at,
                    key=key,
                    policy=policy,
                    budget=budget,
                )
                bars[timeframe] = frame
                notes.extend(more)
                checked, worst = checked + rows, max(worst, gap)
        except EquitySourceError:
            raise
        except (EquityStoreError, KeyError, TypeError, ValueError) as exc:
            raise EquitySourceError(f"Massive {symbol}: {key.redact(str(exc))}") from None
    finally:
        if owned:
            client.close()
    return EquityUpdate(
        SOURCE,
        market,
        symbol,
        bars.pop("1d", None),
        update.splits,
        update.dividends,
        tuple(notes),
        checked,
        worst,
        intraday=bars,
    )


def _prepare_bars(
    client: Any,
    symbol: str,
    timeframe: str,
    *,
    data_dir: Path,
    market: str,
    update: EquityUpdate,
    stored_splits: pd.DataFrame | None,
    full: bool,
    start: date | None,
    observed_at: datetime,
    key: SourceKey,
    policy: TransferPolicy,
    budget: RequestBudget | None,
) -> tuple[pd.DataFrame, list[str], int, float]:
    """One timeframe's merged raw bars, the notes on them, and the daily check's result."""

    daily = bar_span(timeframe)[1] == "day"
    columns = BAR_COLUMNS if daily else BAR_COLUMNS[:-1]
    stored = read_layer(source_file(data_dir, SOURCE, market, timeframe, symbol), columns)
    since = _since(stored, full=full, start=start, daily=daily)
    notes: list[str] = []
    if daily and not full and stored is not None:
        # A split changed before the sessions asked for again cannot be checked
        # by them; ask for the whole history and check against all of it.
        changed = update.splits.loc[
            update.splits["observed_at"] == pd.Timestamp(observed_at), "ex_date"
        ]
        if not changed.empty and changed.min().date() <= since:
            notes.append(
                f"a split of {changed.min().date()} changed, before the refreshed sessions; "
                "the whole history was fetched to check it"
            )
            since = start or EARLIEST
            full = True
    through = last_closed_session(observed_at) if daily else observed_at.date()
    fetched = bars_frame(
        _fetch_bars(
            client,
            symbol,
            timeframe,
            since,
            through,
            adjusted=False,
            key=key,
            policy=policy,
            budget=budget,
        ),
        daily=daily,
    )
    if not daily and not fetched.empty:
        # Only bars whose interval has ended: a forming bar is a price still moving.
        fetched = drop_forming_candles(fetched, parse_timeframe(timeframe), as_of=observed_at)
    if fetched.empty:
        raise EquitySourceError(f"Massive stated no {timeframe} bars for {symbol} from {since}")
    # A replace covers only the window asked for: what is stored before it
    # was not asked about and stays.
    window_start = pd.Timestamp(datetime(since.year, since.month, since.day), tz=_NEW_YORK)
    keep_before = (
        pd.Timestamp(datetime(since.year, since.month, since.day), tz=UTC)
        if daily
        else window_start.tz_convert(UTC)
    )
    raw, merged_notes = merge_bar_history(
        stored, fetched, replace=stored is None or full, keep_before=keep_before
    )
    notes.extend(merged_notes)
    if not daily:
        return raw, notes, 0, 0.0
    vendor = bars_frame(
        _fetch_bars(
            client,
            symbol,
            timeframe,
            since,
            through,
            adjusted=True,
            key=key,
            policy=policy,
            budget=budget,
        )
    ).set_index("date")["close"]
    split_only = adjustment_factors(
        raw["date"], raw["close"], update.splits, update.dividends.iloc[0:0]
    )
    rebuilt = pd.Series(raw["close"].to_numpy() * split_only, index=raw["date"]).reindex(
        vendor.index
    )
    checked, worst = check_adjustment(
        rebuilt, vendor, tolerance=_SPLIT_CHECK_TOLERANCE, rounding=_PRICE_ROUNDING
    )
    bars = raw.copy()
    bars["adjusted_close"] = bars["close"].to_numpy(dtype="float64") * adjustment_factors(
        raw["date"], raw["close"], update.splits, update.dividends
    )
    return bars[list(BAR_COLUMNS)].reset_index(drop=True), notes, checked, worst


def _versioned(
    symbol: str,
    market: str,
    stored_splits: Any,
    stored_dividends: Any,
    split_rows: list[dict[str, Any]] | None,
    dividend_rows: list[dict[str, Any]] | None,
    observed_at: datetime,
) -> EquityUpdate:
    fetched_dividends, notes, mentioned = _dividends(dividend_rows or [], observed_at)
    dividends, new_dividends = merge_action_versions(
        stored_dividends,
        fetched_dividends,
        keys=("ex_date", "kind"),
        observed_at=observed_at,
        mentioned=mentioned,
    )
    splits, new_splits = merge_action_versions(
        stored_splits,
        _splits(split_rows or [], observed_at),
        keys=("ex_date",),
        observed_at=observed_at,
    )
    if len(new_splits) or len(new_dividends):
        notes.append(
            f"{len(new_splits)} split and {len(new_dividends)} dividend versions newly observed"
        )
    return EquityUpdate(SOURCE, market, symbol, None, splits, dividends, tuple(notes))


__all__ = ["FREE_PLAN_BUDGET", "MASSIVE_API", "SOURCE", "fetch_massive", "prepare_massive_update"]
