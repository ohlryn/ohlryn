"""Keeping a US equity's daily history and its dividends current from a broker.

Two files per symbol, both under ``stocks/{exchange}/`` beside the research
candles a backtest reads:

- ``1d/{SYMBOL}.parquet`` -- the daily bars. Rows a research download wrote
  are kept as they are, and the sessions after them are appended as the price
  that traded (``close``), never as an adjusted one: an adjusted series moves
  backwards every time a dividend is paid, so appending it would stitch prices
  adjusted as of different days into one column. ``adjusted_close`` -- which
  the backtest reads to adjust OHLC -- is instead rebuilt on every refresh
  from the broker's own adjustment, the ratio of its adjusted close to the
  price that traded, as of that refresh. The research rows' own
  ``adjusted_close`` is frozen once, in ``base_adjusted_close``, and scaled by
  that ratio on the last research session; every row a broker appended says
  so in ``source``.
- ``dividends/{SYMBOL}.parquet`` -- the cash dividends, one row per ex-date and
  kind. A broker may state a dividend's amount only around its payment, weeks
  after it went ex; until then an announced dividend is a ``pending`` row with
  its dates and no amount, so a reader can tell "no dividend" from "a dividend
  whose amount is not known yet". ``observed_at`` is when the row's current
  amount was first seen, which is what a point-in-time reader keys on.

Nothing here talks to a broker: the reads arrive as plain rows and these
functions only decide what the files become.
"""

from __future__ import annotations

import math
import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

import pandas as pd

from ohlryn.acquisition.errors import AcquisitionError
from ohlryn.backtest.data_paths import resolve_data_file

#: What a broker-appended daily row says in ``source``.
BROKER_SOURCE = "kis"

DAILY_COLUMNS = (
    "date",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "adjusted_close",
    "base_adjusted_close",
    "source",
)
DIVIDEND_COLUMNS = (
    "ex_date",
    "kind",
    "amount",
    "currency",
    "record_date",
    "pay_date",
    "announced_date",
    "confirmed",
    "observed_at",
)
#: The kind of a dividend announced and not yet stated with an amount.
PENDING = "pending"
#: How far the research close of the session two sources meet on may sit from
#: the broker's before the carry is refused: a print's rounding, not a
#: different price.
_EDGE_PRICE_TOLERANCE = 0.002


class EquityHistoryError(AcquisitionError):
    """A broker's reads cannot continue the stored history honestly."""


@dataclass(frozen=True, slots=True)
class ConfirmedDividend:
    kind: str
    ex_date: date
    amount: Decimal
    currency: str


@dataclass(frozen=True, slots=True)
class AnnouncedDividend:
    ex_date: date
    record_date: date | None
    pay_date: date | None
    announced_date: date | None


def resolve_daily_file(symbol: str, *, data_dir: Path, exchange: str) -> Path:
    """The daily candle file the backtest reads for this symbol."""

    return resolve_data_file(
        symbol, "1d", data_dir=Path(data_dir), exchange=exchange, market_type="stock"
    )


def resolve_dividend_file(symbol: str, *, data_dir: Path, exchange: str) -> Path:
    """Where this symbol's dividends are kept, beside its candles."""

    return Path(data_dir) / "stocks" / exchange / "dividends" / f"{symbol}.parquet"


def _day(value: date) -> pd.Timestamp:
    """A session or event date as the stored files spell it: midnight UTC."""

    return pd.Timestamp(datetime(value.year, value.month, value.day, tzinfo=UTC))


def _session(stamp: datetime) -> date:
    """The session a broker's daily bar belongs to.

    Stamped at exchange midnight (04:00 or 05:00 UTC), it falls on the UTC date
    of its session, which is the date the stored files stamp at UTC midnight.
    """

    if stamp.tzinfo is None or stamp.utcoffset() is None:
        raise EquityHistoryError("a broker bar must be stamped with a timezone")
    return stamp.astimezone(UTC).date()


def read_daily(path: Path) -> pd.DataFrame:
    if not path.is_file():
        return pd.DataFrame(columns=list(DAILY_COLUMNS))
    frame = pd.read_parquet(path)
    frame["date"] = pd.to_datetime(frame["date"], utc=True)
    if "source" in frame.columns:
        # Parquet hands text back as its own string type; the column is
        # compared by value, so it is kept as the objects it was written as.
        frame["source"] = frame["source"].astype("object").where(frame["source"].notna(), None)
    return frame.sort_values("date", kind="stable").reset_index(drop=True)


def rebuild_daily(
    stored: pd.DataFrame,
    raw: Iterable[Mapping[str, Any]],
    adjusted: Iterable[Mapping[str, Any]],
) -> pd.DataFrame:
    """The daily file after one refresh.

    ``raw`` and ``adjusted`` are the broker's bars from the last research
    session on (or from its first bar, for a symbol with no research history),
    as traded and as adjusted today. Every broker row is rewritten from them, so
    a corrected bar is taken rather than kept.
    """

    frame = stored.copy()
    if frame.empty or "source" not in frame.columns:
        # First refresh over a research file: freeze what it said.
        frame["source"] = None
        base = (
            frame["adjusted_close"]
            if "adjusted_close" in frame.columns
            else frame.get("close", pd.Series(dtype="float64"))
        )
        frame["base_adjusted_close"] = pd.to_numeric(base, errors="coerce")
    research = frame.loc[frame["source"] != BROKER_SOURCE].reset_index(drop=True)
    boundary = research["date"].max() if not research.empty else None

    raw_bars = _by_session(raw, "raw")
    adjusted_bars = _by_session(adjusted, "adjusted")
    factors = {}
    for session, bar in raw_bars.items():
        if session not in adjusted_bars:
            raise EquityHistoryError(f"no adjusted bar for the traded bar of {session}")
        traded, adjusted_close = bar["close"], adjusted_bars[session]["close"]
        if not (_finite_positive(traded) and _finite_positive(adjusted_close)):
            raise EquityHistoryError(f"bar of {session} has no usable close")
        factors[session] = adjusted_close / traded

    if boundary is not None:
        last_research = boundary.date()
        if last_research not in factors:
            raise EquityHistoryError(
                f"the broker has no bar on the last research session {last_research}, "
                "so the research rows cannot be carried onto its adjustment"
            )
        # The carry is right only where the two sources meet: the research
        # file's newest row adjusted by nothing yet, and the same traded price.
        edge = research.iloc[-1]
        if not math.isclose(edge["base_adjusted_close"], edge["close"], rel_tol=1e-9):
            raise EquityHistoryError(
                f"the last research session {last_research} is already adjusted "
                f"({edge['base_adjusted_close']} against a close of {edge['close']}), so a "
                "broker's adjustment cannot continue it"
            )
        broker_close = float(raw_bars[last_research]["close"])
        if not math.isclose(edge["close"], broker_close, rel_tol=_EDGE_PRICE_TOLERANCE):
            raise EquityHistoryError(
                f"research and broker disagree on the {last_research} close "
                f"({edge['close']} against {broker_close})"
            )
        research["adjusted_close"] = research["base_adjusted_close"] * factors[last_research]

    appended = [
        {
            "date": _day(session),
            "open": float(bar["open"]),
            "high": float(bar["high"]),
            "low": float(bar["low"]),
            "close": float(bar["close"]),
            "volume": float(bar["volume"]),
            "adjusted_close": float(bar["close"]) * factors[session],
            "base_adjusted_close": math.nan,
            "source": BROKER_SOURCE,
        }
        for session, bar in sorted(raw_bars.items())
        if boundary is None or _day(session) > boundary
    ]
    # Every column the research file carries stays with its rows; a broker
    # row has no value for one it never stated.
    extra = [column for column in research.columns if column not in DAILY_COLUMNS]
    rebuilt = pd.concat(
        [
            research[[*DAILY_COLUMNS, *extra]],
            pd.DataFrame(appended, columns=list(DAILY_COLUMNS)),
        ],
        ignore_index=True,
    )
    rebuilt["date"] = pd.to_datetime(rebuilt["date"], utc=True)
    if not rebuilt["date"].is_monotonic_increasing or rebuilt["date"].duplicated().any():
        raise EquityHistoryError("rebuilt daily history is not one bar per session in order")
    for column in ("open", "high", "low", "close", "volume", "adjusted_close"):
        rebuilt[column] = rebuilt[column].astype("float64")
    rebuilt["base_adjusted_close"] = rebuilt["base_adjusted_close"].astype("float64")
    rebuilt["source"] = rebuilt["source"].astype("object").where(rebuilt["source"].notna(), None)
    return rebuilt


def _by_session(bars: Iterable[Mapping[str, Any]], label: str) -> dict[date, Mapping[str, Any]]:
    sessions: dict[date, Mapping[str, Any]] = {}
    for bar in bars:
        session = _session(bar["date"])
        if session in sessions:
            raise EquityHistoryError(f"two {label} bars for the session {session}")
        sessions[session] = bar
    return sessions


def _finite_positive(value: Any) -> bool:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return False
    return math.isfinite(number) and number > 0


def read_dividends(path: Path) -> pd.DataFrame:
    if not path.is_file():
        return empty_dividends()
    return _plain_text(pd.read_parquet(path))


def _plain_text(frame: pd.DataFrame) -> pd.DataFrame:
    """Text columns as plain objects, with None for missing.

    Parquet, and pandas when it builds a frame, may hand text back as its own
    string type, whose missing value is NaN rather than the None a pending row
    is written with. Compared by value, that difference would read every
    pending row as restated, and every unchanged file as changed.
    """

    for column in ("kind", "currency"):
        frame[column] = frame[column].astype("object").where(frame[column].notna(), None)
    # One resolution for every date column. A column with no date at all
    # comes back from parquet at another resolution than pandas built it at,
    # which reads an unchanged file as changed.
    for column in ("ex_date", "record_date", "pay_date", "announced_date", "observed_at"):
        frame[column] = pd.to_datetime(frame[column], utc=True).astype("datetime64[ns, UTC]")
    return frame


def empty_dividends() -> pd.DataFrame:
    frame = pd.DataFrame({column: pd.Series(dtype="object") for column in DIVIDEND_COLUMNS})
    frame["amount"] = frame["amount"].astype("float64")
    frame["confirmed"] = frame["confirmed"].astype("bool")
    return frame


def merge_dividends(
    stored: pd.DataFrame,
    *,
    confirmed: Iterable[ConfirmedDividend],
    announced: Iterable[AnnouncedDividend],
    window: tuple[date, date],
    observed_at: datetime,
) -> pd.DataFrame:
    """The dividends file after one read of ``window``.

    A confirmed dividend is never removed: a read that no longer lists one is
    a read that failed to, not a dividend that was taken back. Pending rows are
    the read's own answer inside ``window`` -- an announcement since withdrawn
    or now stated with an amount stops being pending -- and are kept outside
    it. A row whose amount, currency or confirmation is unchanged keeps the
    ``observed_at`` it was first seen with.
    """

    if observed_at.tzinfo is None:
        raise ValueError("observed_at must be timezone-aware")
    start, end = window
    now = pd.Timestamp(observed_at).tz_convert(UTC)
    previous = {
        (pd.Timestamp(row["ex_date"]).date(), row["kind"]): row for row in stored.to_dict("records")
    }
    dates = {item.ex_date: item for item in announced}

    def stated(key, amount, currency, confirmed_flag) -> pd.Timestamp:
        before = previous.get(key)
        if before is not None and (
            bool(before["confirmed"]) == confirmed_flag
            and before["currency"] == currency
            and (
                (amount is None and pd.isna(before["amount"]))
                or (amount is not None and before["amount"] == amount)
            )
        ):
            return pd.Timestamp(before["observed_at"])
        return now

    rows: dict[tuple[date, str], dict[str, Any]] = {}
    for key, row in previous.items():
        ex_date, kind = key
        if kind == PENDING and start <= ex_date <= end:
            continue
        rows[key] = dict(row)
    for item in confirmed:
        key = (item.ex_date, item.kind)
        amount = float(item.amount)
        announcement = dates.get(item.ex_date)
        before = rows.get(key, {})
        rows[key] = {
            "ex_date": _day(item.ex_date),
            "kind": item.kind,
            "amount": amount,
            "currency": item.currency,
            "record_date": _optional_day(announcement.record_date)
            if announcement
            else before.get("record_date"),
            "pay_date": _optional_day(announcement.pay_date)
            if announcement
            else before.get("pay_date"),
            "announced_date": _optional_day(announcement.announced_date)
            if announcement
            else before.get("announced_date"),
            "confirmed": True,
            "observed_at": stated(key, amount, item.currency, True),
        }
    stated_dates = {ex_date for ex_date, kind in rows if kind != PENDING}
    for ex_date, notice in dates.items():
        if not start <= ex_date <= end or ex_date in stated_dates:
            continue
        key = (ex_date, PENDING)
        rows[key] = {
            "ex_date": _day(ex_date),
            "kind": PENDING,
            "amount": math.nan,
            "currency": None,
            "record_date": _optional_day(notice.record_date),
            "pay_date": _optional_day(notice.pay_date),
            "announced_date": _optional_day(notice.announced_date),
            "confirmed": False,
            "observed_at": stated(key, None, None, False),
        }
    if not rows:
        return empty_dividends()
    merged = pd.DataFrame(
        [rows[key] for key in sorted(rows)], columns=list(DIVIDEND_COLUMNS)
    ).reset_index(drop=True)
    for column in ("ex_date", "record_date", "pay_date", "announced_date", "observed_at"):
        merged[column] = pd.to_datetime(merged[column], utc=True)
    merged["amount"] = merged["amount"].astype("float64")
    merged["confirmed"] = merged["confirmed"].astype("bool")
    return _plain_text(merged)


def _optional_day(value: date | None) -> pd.Timestamp | None:
    return None if value is None else _day(value)


def atomic_write_parquet(frame: pd.DataFrame, path: Path) -> None:
    """Publish a frame so no reader sees a partial file (see ``atomic_write_frame``)."""

    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(f"{path.name}.{os.getpid()}.{uuid4().hex}.partial")
    try:
        frame.to_parquet(partial, index=False)
        partial.replace(path)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise


__all__ = [
    "BROKER_SOURCE",
    "DAILY_COLUMNS",
    "DIVIDEND_COLUMNS",
    "PENDING",
    "AnnouncedDividend",
    "ConfirmedDividend",
    "EquityHistoryError",
    "atomic_write_parquet",
    "empty_dividends",
    "merge_dividends",
    "read_daily",
    "read_dividends",
    "rebuild_daily",
    "resolve_daily_file",
    "resolve_dividend_file",
]
