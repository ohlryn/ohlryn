"""Read a strategy's closed signal candles, aligned to sessions and bounded in time.

Three rules, the same in a backtest and a live run:

**Aligned to sessions.** Sources stamp the same daily bar differently -- a
research vendor at 00:00 UTC of the session date, a broker at 00:00 New York
time. Each bar is put on the one session of the declared calendar its interval
overlaps, and the frame a strategy reads is indexed by that session's date at
00:00 UTC. A bar overlapping no session (a vendor's weekend placeholder) is
left out, as a calendared backtest leaves it out; a bar overlapping two, or two
bars on one session, is refused, because which one a decision used would be a
guess.

**Visible once the session has closed.** A closed value is the session's
close, so a read at a moment sees the sessions that closed by it and none that
is still trading.

**Current, or refused.** The session a read expects is the last one the
calendar closed by its moment. A symbol whose stored bars stop before it has
not been refreshed, and a decision made from it would be made on yesterday's
data without saying so, so the read refuses with
:class:`SignalInputUnavailable` instead of answering.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import MappingProxyType
from typing import Any, Protocol

import pandas as pd

from ohlryn._validation import require_utc_datetime
from ohlryn.acquisition.errors import AcquisitionError
from ohlryn.calendar import TradingCalendar, get_calendar, session_bounds
from ohlryn.data.equity_store import (
    BARS,
    DIVIDENDS,
    SPLITS,
    DataSources,
    EquityStoreError,
    layer_files,
    load_adjusted_bars,
)
from ohlryn.data.macro import MacroSeriesFrame
from ohlryn.signal_inputs import SignalCandles, SignalInput, candle_inputs, series_inputs
from ohlryn.timeframes import parse_timeframe

logger = logging.getLogger(__name__)

#: The columns of a delivered signal candle frame, indexed by session: the
#: adjusted OHLC a return is read from, the volume, and the close as traded a
#: level (a yield) is read from.
SIGNAL_CANDLE_COLUMNS = ("open", "high", "low", "close", "volume", "raw_close")
_EARLIEST = datetime.min.replace(tzinfo=UTC)
_LATEST = datetime.max.replace(tzinfo=UTC)
#: How far back a read looks for the last closed session: past any closure.
_SESSION_SEARCH_DAYS = 370


class SignalInputUnavailable(ValueError):
    """A declared signal input does not hold the closed value a decision expects."""


class SignalCandleReader(Protocol):
    """Where a run's signal candles come from, aligned to their sessions."""

    def read(self, declared: SignalCandles, symbol: str) -> pd.DataFrame: ...


def signal_data_sources(declared: SignalCandles) -> DataSources:
    """The input's own source as the main one for its bars and the ledger adjusting them."""

    return DataSources({BARS: declared.source, SPLITS: declared.source, DIVIDENDS: declared.source})


def align_to_sessions(
    frame: pd.DataFrame,
    calendar: TradingCalendar,
    duration: timedelta,
    *,
    label: str,
) -> pd.DataFrame:
    """One row per session, indexed by the session's date at 00:00 UTC.

    ``frame`` holds ``date`` (each bar's open, UTC) and :data:`SIGNAL_CANDLE_COLUMNS`.
    """

    if frame.empty:
        return _empty_frame()
    sessions: list[date] = []
    kept: list[int] = []
    for position, opened in enumerate(pd.DatetimeIndex(frame["date"]).to_pydatetime()):
        closes = opened + duration
        first_local = opened.astimezone(calendar.timezone).date()
        found = []
        # A bar's interval reaches at most three local dates of any timezone.
        for offset in range(3):
            day = first_local + timedelta(days=offset)
            bounds = session_bounds(calendar, day)
            if bounds is not None and bounds.opens_at < closes and bounds.closes_at > opened:
                found.append(day)
        if len(found) > 1:
            raise SignalInputUnavailable(
                f"{label}: the bar opened at {opened.isoformat()} overlaps the "
                f"{calendar.id.value} sessions of {found[0]} and {found[1]}, so which "
                "session it closes cannot be told"
            )
        if found:
            kept.append(position)
            sessions.append(found[0])
    index = pd.DatetimeIndex(pd.to_datetime(sessions), name="session").tz_localize(UTC)
    duplicated = index.duplicated()
    if duplicated.any():
        raise SignalInputUnavailable(
            f"{label}: two bars fall on the {calendar.id.value} session of "
            f"{index[duplicated][0].date()}"
        )
    aligned = frame.iloc[kept].loc[:, list(SIGNAL_CANDLE_COLUMNS)].astype("float64")
    aligned.index = index
    return aligned.sort_index(kind="stable")


def _empty_frame() -> pd.DataFrame:
    return pd.DataFrame(
        {column: pd.Series(dtype="float64") for column in SIGNAL_CANDLE_COLUMNS},
        index=pd.DatetimeIndex([], tz=UTC, name="session"),
    )


def last_closed_session(calendar: TradingCalendar, moment: datetime) -> date:
    """The latest session of ``calendar`` that closed at or before ``moment``."""

    local = moment.astimezone(calendar.timezone).date()
    for offset in range(_SESSION_SEARCH_DAYS):
        day = local - timedelta(days=offset)
        bounds = session_bounds(calendar, day)
        if bounds is not None and bounds.closes_at <= moment:
            return day
    raise SignalInputUnavailable(
        f"{calendar.id.value} has no session closed in the year before {moment.isoformat()}"
    )


class StoredSignalCandles:
    """Signal candles read from a run's data directory, re-read when their files change.

    A live run's reference refresh rewrites the files while the bot runs, so a
    read is answered from what was read before only while every layer file it
    was built from is unchanged. ``receipts``, when given, collects what each
    symbol was read from, keyed ``signal:{exchange}:{source}:{SYMBOL}:{timeframe}``, for
    a run manifest to attest.
    """

    def __init__(self, data_dir: Path, *, receipts: dict[str, Any] | None = None) -> None:
        self._data_dir = Path(data_dir)
        self._receipts = receipts
        self._read: dict[tuple[SignalCandles, str], tuple[tuple[Any, ...], pd.DataFrame]] = {}

    @property
    def data_dir(self) -> Path:
        return self._data_dir

    def files(self, declared: SignalCandles, symbol: str) -> list[Path]:
        """Every stored layer file a read of ``symbol`` is built from."""

        if declared.market_type:
            from ohlryn.acquisition.store import resolve_candle_destination

            return [
                resolve_candle_destination(
                    symbol, declared.timeframe, data_dir=self._data_dir, venue=declared.exchange
                )
            ]
        sources = signal_data_sources(declared)
        found: list[Path] = []
        for segment, kind in ((declared.timeframe, BARS), (SPLITS, SPLITS), (DIVIDENDS, DIVIDENDS)):
            found.extend(
                path
                for _source, path in layer_files(
                    self._data_dir,
                    declared.exchange,
                    segment,
                    symbol,
                    main=sources.main(symbol, kind, declared.timeframe),
                )
            )
        return found

    def read(self, declared: SignalCandles, symbol: str) -> pd.DataFrame:
        label = f"signal input {declared.exchange}/{declared.source} {symbol} {declared.timeframe}"
        try:
            files = self.files(declared, symbol)
            stamp = tuple((str(path), *_stat(path)) for path in files)
        except OSError as exc:
            raise SignalInputUnavailable(f"{label}: its files cannot be read: {exc}") from exc
        key = (declared, symbol)
        held = self._read.get(key)
        if held is not None and held[0] == stamp:
            return held[1]
        if declared.market_type:
            from ohlryn.acquisition.store import read_stored_candles

            try:
                bars = read_stored_candles(files[0])
            except (AcquisitionError, OSError, ValueError) as exc:
                raise SignalInputUnavailable(f"{label}: {exc}") from exc
            step = parse_timeframe(declared.timeframe)
            index = pd.DatetimeIndex(bars["date"])
            if bars.empty or not index.equals(index.floor(step)):
                raise SignalInputUnavailable(f"{label}: missing or misaligned candles")
            bars["raw_close"] = bars["close"]
            aligned = bars.set_index("date")
            self._read[key] = (stamp, aligned)
            return aligned
        try:
            bars, receipt = load_adjusted_bars(
                self._data_dir,
                declared.exchange,
                symbol,
                declared.timeframe,
                signal_data_sources(declared),
                start=_EARLIEST,
                end=_LATEST,
                with_raw_close=True,
            )
        except (EquityStoreError, OSError, ValueError) as exc:
            raise SignalInputUnavailable(f"{label}: {exc}") from exc
        if not receipt.layers:
            raise SignalInputUnavailable(
                f"{label}: no source layer under {self._data_dir} holds its bars"
            )
        aligned = align_to_sessions(
            bars,
            get_calendar(declared.calendar),
            parse_timeframe(declared.timeframe),
            label=label,
        )
        if self._receipts is not None:
            self._receipts[
                f"signal:{declared.exchange}:{declared.source}:{symbol}:{declared.timeframe}"
            ] = receipt.to_payload()
        self._read[key] = (stamp, aligned)
        return aligned


def missing_signal_bars(data_dir: Path, inputs: Iterable[SignalCandles]) -> list[str]:
    """The declared symbols no source layer under ``data_dir`` holds bars for."""

    missing = []
    reader = StoredSignalCandles(data_dir)
    for declared in inputs:
        if declared.market_type:
            path = reader.files(declared, declared.symbols[0])[0]
            if not path.is_file():
                missing.append(
                    f"{declared.id} ({declared.exchange} "
                    f"{declared.symbols[0]} {declared.timeframe})"
                )
            continue
        main = declared.source
        for symbol in declared.symbols:
            if not layer_files(
                Path(data_dir), declared.exchange, declared.timeframe, symbol, main=main
            ):
                missing.append(
                    f"{symbol} ({declared.exchange}/{declared.source} {declared.timeframe})"
                )
    return missing


def ending_before(data_dir: Path, inputs: Iterable[SignalCandles], moment: datetime) -> list[str]:
    """The declared symbols whose stored sessions stop before the one ``moment`` expects.

    A run starting at ``moment`` would hold every decision on such a symbol.
    """

    reader = StoredSignalCandles(data_dir)
    behind = []
    for declared in inputs:
        if declared.market_type:
            frame = reader.read(declared, declared.symbols[0])
            step = parse_timeframe(declared.timeframe)
            if frame.index[-1] < pd.Timestamp(moment).floor(step) - step:
                behind.append(f"{declared.id} (latest open {frame.index[-1].isoformat()})")
            continue
        expected = last_closed_session(get_calendar(declared.calendar), moment)
        for symbol in declared.symbols:
            frame = reader.read(declared, symbol)
            if not len(frame) or frame.index[-1].date() < expected:
                latest = frame.index[-1].date().isoformat() if len(frame) else "none"
                behind.append(f"{symbol} (latest stored session {latest})")
    return behind


def _stat(path: Path) -> tuple[int, int]:
    status = os.stat(path)
    return status.st_mtime_ns, status.st_size


class SignalData:
    """The signal inputs a strategy declared, as they stood at one moment.

    Read the way a strategy's own candles are read. A whole-history analysis
    -- a backtest computing indicators over every bar before it walks them,
    whose clock is the latest representable moment -- gets every stored
    session; anything that would put those values on a candle goes through
    :meth:`aligned_to`, which gives each candle only the session its close
    could see. A read at a decision moment gets the sessions closed by then,
    and is refused when the one it expects is missing.
    """

    def __init__(
        self,
        inputs: tuple[SignalInput, ...],
        reader: SignalCandleReader | None,
        clock: Callable[[], datetime],
        *,
        at_limit: Callable[[], datetime | None] | None = None,
        macro_reader: Callable[[str], MacroSeriesFrame] | None = None,
    ) -> None:
        self._series = {item.id: item for item in series_inputs(inputs)}
        self._macro_reader = macro_reader
        self._inputs = inputs
        self._reader = reader
        self._clock = clock
        self._at_limit = at_limit
        self._declared: dict[str, SignalCandles] = {
            symbol: declared for declared in candle_inputs(inputs) for symbol in declared.keys
        }

    @property
    def inputs(self) -> tuple[SignalInput, ...]:
        """The declarations, as the strategy config states them."""

        return self._inputs

    @property
    def symbols(self) -> tuple[str, ...]:
        """Every declared symbol, in declaration order."""

        return tuple(self._declared)

    def at(self, moment: datetime) -> SignalData:
        """The same inputs read as of ``moment`` rather than the run's clock."""

        fixed = require_utc_datetime(moment, "signal data moment")
        limit = self._at_limit() if self._at_limit is not None else None
        fixed = min(fixed, limit if limit is not None else self._moment())
        return SignalData(
            self._inputs,
            self._reader,
            lambda: fixed,
            macro_reader=self._macro_reader,
        )

    def series(self, name: str) -> pd.DataFrame:
        """Attested observations whose release day has ended by this decision."""
        declared = self._series.get(name)
        if declared is None:
            raise ValueError(f"{name} is not a declared series signal input")
        moment = self._moment()
        if moment == _LATEST:
            raise ValueError("a whole-history analysis must name a decision time with at(moment)")
        if self._macro_reader is None:
            raise SignalInputUnavailable(f"{name} needs a macro store")
        try:
            frame = self._macro_reader(declared.series_id).visible_through(moment)
        except (OSError, ValueError, RuntimeError) as exc:
            raise SignalInputUnavailable(f"{name}: {exc}") from exc
        if frame.empty:
            raise SignalInputUnavailable(f"{name} has no confirmed release by {moment.isoformat()}")
        return frame

    def candles(self, symbols: str | Iterable[str] | None = None) -> Mapping[str, pd.DataFrame]:
        """Each symbol's closed bars by this moment, through its expected session.

        Frames are indexed by session date (00:00 UTC) with ``open``, ``high``,
        ``low``, ``close`` and ``volume``, and ``raw_close``. The prices are
        adjusted for the splits and dividends the store holds -- every later one,
        so a ratio of two closes is a total return but a close's level is not
        what traded that day. A level (a dividend yield) is read from
        ``raw_close``, the close as traded. Asking for every declared symbol is
        ``symbols=None``. A whole-history analysis gets every stored session
        and no expectation, as it gets every candle.
        """

        wanted = (
            self.symbols
            if symbols is None
            else (symbols,)
            if isinstance(symbols, str)
            else tuple(symbols)
        )
        moment = self._moment()
        frames: dict[str, pd.DataFrame] = {}
        stale: list[str] = []
        for symbol in wanted:
            frame, problem = self._visible(symbol, moment)
            if problem is not None:
                stale.append(problem)
            frames[symbol] = frame
        if stale:
            raise SignalInputUnavailable("; ".join(stale))
        return MappingProxyType(frames)

    def require_current(self) -> None:
        """Require current candles and at least one confirmed release per named series."""

        self.candles()
        for name in self._series:
            self.series(name)

    def visible(self, symbol: str) -> pd.DataFrame:
        """``symbol``'s closed bars by this moment, current or not."""

        return self._visible(symbol, self._moment())[0]

    def aligned_to(self, candles: pd.DataFrame, symbol: str, timeframe: str) -> pd.DataFrame:
        """``symbol``'s session bars as each of ``candles`` saw them at its close.

        Row for row with ``candles`` (opened at their ``date`` column, or at
        their index when they have none): the bar of the last session the
        calendar had closed by that candle's close, and the session's date
        under ``session``. A candle whose session the store does not hold reads
        NaN rather than an older session -- the same answer a decision at that
        close gets refused with -- so a whole-history analysis and a run deciding
        one candle at a time see the same values on every row, given the same
        stored sessions. A session counts from its close: a live candle closing
        before the store has been refreshed reads NaN where a backtest has it.
        """

        declared, frame = self._read(symbol)
        opens = pd.DatetimeIndex(candles["date"] if "date" in candles.columns else candles.index)
        if opens.tz is None:
            raise ValueError("candles to align signal inputs to must carry UTC open times")
        closes = opens.tz_convert(UTC) + parse_timeframe(timeframe)
        if declared.market_type:
            step = parse_timeframe(declared.timeframe)
            expected = closes.floor(step) - step
            moment = self._moment()
            if moment != _LATEST:
                expected = expected.where(closes <= moment, pd.NaT)
        else:
            expected = _expected_sessions(get_calendar(declared.calendar), closes)
            if declared.id and self._moment() != _LATEST:
                expected = expected.where(closes <= self._moment(), pd.NaT)
        aligned = frame.reindex(expected)
        aligned.index = candles.index
        aligned.insert(0, "session", expected)
        moment = self._moment()
        if len(aligned) and moment != _LATEST and pd.isna(aligned["close"].iloc[-1]):
            logger.warning(
                "%s has no %s bar for the %s session %s from %s/%s; the newest candle reads it "
                "as missing",
                symbol,
                declared.timeframe,
                declared.calendar,
                "none" if pd.isna(expected[-1]) else expected[-1].date().isoformat(),
                declared.exchange,
                declared.source,
            )
        return aligned

    def _moment(self) -> datetime:
        return require_utc_datetime(self._clock(), "signal data clock")

    def _read(self, symbol: str) -> tuple[SignalCandles, pd.DataFrame]:
        declared = self._declared.get(symbol)
        if declared is None:
            raise ValueError(
                f"{symbol} is not a declared signal input; add it to the strategy's "
                "signal_inputs to read it"
            )
        if self._reader is None:
            raise ValueError("signal inputs need a run with a data directory to read them from")
        return declared, self._reader.read(declared, declared.symbols[0] if declared.id else symbol)

    def _visible(self, symbol: str, moment: datetime) -> tuple[pd.DataFrame, str | None]:
        declared, frame = self._read(symbol)
        if moment == _LATEST:
            # A whole-history analysis: every session, as every candle.
            return frame, None
        if declared.market_type:
            step = parse_timeframe(declared.timeframe)
            last = pd.Timestamp(moment).floor(step) - step
            visible = frame.iloc[: frame.index.searchsorted(last, side="right")]
            count = declared.required_history_bars
            first = last - step * (count - 1)
            if (
                len(visible) >= count
                and visible.index[-count] == first
                and visible.index[-1] == last
            ):
                return visible, None
            return (
                visible,
                f"{symbol} needs {count} consecutive {declared.timeframe} bars "
                f"through {last.isoformat()} from {declared.exchange}",
            )
        calendar = get_calendar(declared.calendar)
        expected = last_closed_session(calendar, moment)
        stop = int(frame.index.searchsorted(pd.Timestamp(expected, tz=UTC), side="right"))
        visible = frame.iloc[:stop]
        if stop and visible.index[-1].date() == expected:
            if len(visible) < declared.required_history_bars:
                return visible, f"{symbol} needs {declared.required_history_bars} sessions"
            return visible, None
        latest = visible.index[-1].date().isoformat() if stop else "none"
        return visible, (
            f"{symbol} has no {declared.timeframe} bar for the {declared.calendar} session "
            f"{expected.isoformat()} from {declared.exchange}/{declared.source} "
            f"(latest stored session: {latest})"
        )


def _expected_sessions(calendar: TradingCalendar, moments: pd.DatetimeIndex) -> pd.DatetimeIndex:
    """For each moment, the date of the last session ``calendar`` closed by it (00:00 UTC)."""

    if moments.empty:
        return pd.DatetimeIndex([], tz=UTC, name="session")
    first = moments.min().tz_convert(calendar.timezone).date() - timedelta(
        days=_SESSION_SEARCH_DAYS
    )
    last = moments.max().tz_convert(calendar.timezone).date()
    days: list[date] = []
    closes: list[datetime] = []
    day = first
    while day <= last:
        bounds = session_bounds(calendar, day)
        if bounds is not None:
            days.append(day)
            closes.append(bounds.closes_at.astimezone(UTC))
        day += timedelta(days=1)
    closed = pd.DatetimeIndex(closes).as_unit("ns")
    positions = closed.searchsorted(moments.as_unit("ns"), side="right") - 1
    sessions = pd.DatetimeIndex(pd.to_datetime(days), name="session").tz_localize(UTC)
    picked = sessions.take(positions.clip(min=0))
    return picked.where(positions >= 0, pd.NaT)


def no_signal_data(clock: Callable[[], datetime]) -> SignalData:
    """The signal data of a strategy that declared none."""

    return SignalData((), None, clock)


__all__ = [
    "SIGNAL_CANDLE_COLUMNS",
    "SignalCandleReader",
    "SignalData",
    "SignalInputUnavailable",
    "StoredSignalCandles",
    "align_to_sessions",
    "ending_before",
    "last_closed_session",
    "missing_signal_bars",
    "signal_data_sources",
    "no_signal_data",
]
