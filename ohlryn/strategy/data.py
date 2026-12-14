"""Strategy-scoped composition over shared market-data readers."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from datetime import UTC, datetime, timedelta
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Protocol

import numpy as np
import pandas as pd
from pandas.api.types import is_bool_dtype, is_numeric_dtype

from ohlryn._validation import require_utc_datetime
from ohlryn.calendar import TradingCalendar, session_close
from ohlryn.data.candles import CandleFrame
from ohlryn.data.frames import (
    STRATEGY_CANDLE_COLUMNS,
    empty_strategy_frame,
    to_strategy_frame,
    validate_strategy_frame,
)
from ohlryn.data.readers import CandleReader
from ohlryn.data.series import MarketSeriesReader
from ohlryn.data.timeframes import parse_timeframe

if TYPE_CHECKING:
    from ohlryn.data.macro import MacroSeriesFrame
    from ohlryn.data.signal_inputs import SignalCandleReader, SignalData
    from ohlryn.signal_inputs import SignalInput


class _AnalyzedSnapshot:
    """One published analyzed frame and its lazily bound column buffers.

    Most publishes are only ever read as a frame, so the per-column buffers
    are bound on the first row read rather than on publish. The integer open
    times every visibility read searches are bound the same way, and like the
    buffers they live and die with this snapshot.
    """

    __slots__ = ("_columns", "_open_times", "closes", "duration", "frame")

    def __init__(
        self, frame: pd.DataFrame, duration: timedelta, closes: np.ndarray | None = None
    ) -> None:
        self.frame = frame
        self.duration = duration
        # When each row's interval ends, in UTC microseconds, for a series whose
        # candles are exchange sessions; None when each ends ``duration`` after
        # it opens.
        self.closes = closes
        self._columns: tuple[Mapping[str, int], tuple[Any, ...]] | None = None
        self._open_times: tuple[np.ndarray, str, int] | None = None

    def open_times(self) -> tuple[np.ndarray, str, int]:
        """The index as integers in its own unit, that unit, and the duration in microseconds."""

        if self._open_times is None:
            index = self.frame.index
            self._open_times = (index.asi8, index.unit, self.duration // _MICROSECOND)
        return self._open_times

    def row(self, row_position: int) -> _AnalyzedRow:
        if self._columns is None:
            names = tuple(self.frame.columns)
            self._columns = (
                MappingProxyType({name: position for position, name in enumerate(names)}),
                tuple(self.frame[name].array for name in names),
            )
        return _AnalyzedRow(*self._columns, row_position)


class _AnalyzedRow(Mapping[str, Any]):
    """Immutable mapping over one analyzed row, read one column at a time.

    The row binds column buffers rather than the frame, so it keeps the
    point-in-time values of its publish without retaining the published
    DataFrame and without materializing columns nobody reads.
    """

    __slots__ = ("_arrays", "_column_positions", "_row_position")

    def __init__(
        self,
        column_positions: Mapping[str, int],
        arrays: tuple[Any, ...],
        row_position: int,
    ) -> None:
        self._column_positions = column_positions
        self._arrays = arrays
        self._row_position = row_position

    def __getitem__(self, key: str) -> Any:
        return self._arrays[self._column_positions[key]][self._row_position]

    def __iter__(self) -> Iterator[str]:
        return iter(self._column_positions)

    def __len__(self) -> int:
        return len(self._column_positions)


def _complete_prefix_stop(
    index: pd.DatetimeIndex,
    latest_complete_open: pd.Timestamp,
) -> int:
    if index.empty:
        return 0
    try:
        index_cutoff = latest_complete_open.as_unit(index.unit, round_ok=True)
    except pd.errors.OutOfBoundsDatetime:
        return 0 if latest_complete_open < index[0] else len(index)
    return int(index.searchsorted(index_cutoff, side="right"))


def _analyzed_reusing_trusted_raw(
    frame: pd.DataFrame,
    raw: pd.DataFrame,
) -> pd.DataFrame | None:
    """Return the canonical analyzed frame when it reuses the trusted raw candles.

    ``raw`` was validated once on the way into the view and ``CandleFrame``
    keeps candle values immutable after loading, so an analyzed frame whose
    index and canonical columns still equal it inherits that validation
    instead of repeating it per publish. Everything this cannot establish
    cheaply — including exact types, so DataFrame subclasses and any raw the
    public path would normalize differently fall through — returns ``None``,
    leaving both the checks and the error messages to that path.
    """

    if not _is_canonical_raw(raw):
        return None
    if type(frame) is not pd.DataFrame:
        return None
    columns = frame.columns
    if any(type(name) is not str for name in columns) or not columns.is_unique:
        return None
    if any(name not in columns for name in STRATEGY_CANDLE_COLUMNS):
        return None
    # An object-dtype Index of the same Timestamps compares equal, so the
    # exact type check is what keeps the comparison below meaningful.
    if type(frame.index) is not pd.DatetimeIndex:
        return None
    if _raw_candle_mismatch(frame, raw) is not None:
        return None
    result = frame.copy(deep=False)
    # The trusted index is already the UTC, unnamed normalization that the
    # public path would have produced.
    result.index = raw.index
    return result


def _is_canonical_raw(raw: pd.DataFrame) -> bool:
    """Report whether the retained raw candles can anchor the trusted path.

    A ``CandleFrame`` projects to float64 columns, but the empty view a read
    with no candles answers is object dtype, which the public path rejects.
    Column values are already guaranteed by ``CandleFrame``, so confirming
    the canonical dtypes is all that stands between a validated frame and a
    canonical one, and it costs one lookup per column rather than a scan per
    row.
    """

    if type(raw.index) is not pd.DatetimeIndex or raw.index.tz is None:
        return False
    if not isinstance(raw["date"].dtype, pd.DatetimeTZDtype):
        return False
    return all(
        is_numeric_dtype(raw[name].dtype) and not is_bool_dtype(raw[name].dtype)
        for name in ("open", "high", "low", "close", "volume")
    )


def _raw_candle_mismatch(frame: pd.DataFrame, raw: pd.DataFrame) -> str | None:
    """Why ``frame`` does not carry ``raw``'s candles unchanged, or ``None``.

    The one equality check behind both publish paths: the trusted path only
    needs to know whether it holds, the validating path reports why not.
    """

    if len(frame) != len(raw) or not frame.index.equals(raw.index):
        return "analyzed strategy view must preserve the raw candle rows"
    for name in STRATEGY_CANDLE_COLUMNS:
        if not frame[name].equals(raw[name]):
            return f"analyzed strategy view must preserve raw candle field {name}"
    return None


class AuxiliaryReads(Protocol):
    """What a strategy declared beside its candles, read from a run's store."""

    @property
    def dividend_symbols(self) -> frozenset[str]: ...

    @property
    def macro_series(self) -> frozenset[str]: ...

    def dividends(self, symbol: str) -> Any: ...

    def macro(self, series_id: str) -> MacroSeriesFrame: ...


class StrategyDataView:
    """Raw candle reads plus isolated strategy-owned analyzed state."""

    def __init__(
        self,
        reader: CandleReader,
        *,
        clock: Callable[[], datetime],
        series_reader: MarketSeriesReader | None = None,
        timeframes: tuple[str, ...] | None = None,
        auxiliary: AuxiliaryReads | None = None,
        signal_inputs: tuple[SignalInput, ...] = (),
        signal_at_limit: Callable[[], datetime | None] | None = None,
        macro_reader: Callable[[str], MacroSeriesFrame] | None = None,
        signal_reader: SignalCandleReader | None = None,
        session_calendars: Mapping[str, TradingCalendar] | None = None,
    ) -> None:
        self._reader = reader
        self._clock = clock
        # Timeframes whose candles are the sessions of a calendar: each closes
        # at its session's close -- an early one included -- rather than a
        # fixed duration after it opens.
        self._session_calendars = dict(session_calendars or {})
        # The dividends and macro series the strategy declared, read from the
        # run's store. Absent, a strategy that reads them is told so.
        self._auxiliary = auxiliary
        # What the strategy decides on from a store other than its venue's,
        # read at this view's clock. Declared ones without a reader are refused
        # when read, so a run composed without a data directory says so.
        self._signal_inputs = signal_inputs
        self._signal_at_limit = signal_at_limit
        self._macro_reader = macro_reader
        self._signal_reader = signal_reader
        self._timeframes = None if timeframes is None else frozenset(timeframes)
        # Open interest and taker volume are optional capabilities, so a view
        # composed without a series reader does not have them at all rather
        # than having them and returning nothing.
        self._series_reader = series_reader
        self._analyzed: dict[tuple[str, str], _AnalyzedSnapshot] = {}
        self._pending_raw: dict[tuple[str, str], pd.DataFrame] = {}
        # The last latest-bar answer per series, keyed by the exact snapshot
        # and cutoff it was computed from. See ``get_latest_bar``.
        self._latest_bars: dict[
            tuple[str, str], tuple[_AnalyzedSnapshot, datetime, _AnalyzedRow | None]
        ] = {}

    @property
    def signal_data(self) -> SignalData:
        """The declared signal inputs, read as of this view's clock."""

        from ohlryn.data.signal_inputs import SignalData

        return SignalData(
            self._signal_inputs,
            self._signal_reader,
            self._clock,
            at_limit=self._signal_at_limit,
            macro_reader=self._macro_reader or self.load_macro_series,
        )

    def require_timeframe(self, timeframe: str) -> None:
        """Refuse reads outside this strategy's authored candle declaration."""
        if self._timeframes is not None and timeframe not in self._timeframes:
            raise ValueError(
                f"undeclared candle timeframe {timeframe!r}; add it to "
                "informative_timeframes in this strategy's config"
            )

    def latest_open_time(self, pair: str, timeframe: str) -> datetime | None:
        """When the newest candle ``load_ohlcv_data`` would return opened.

        The same read, without projecting it into a frame. A caller that only
        needs to know whether a new candle has closed would otherwise build the
        whole frame to look at its last row.
        """

        self.require_timeframe(timeframe)
        candles = self._reader.read_candles(
            pair,
            parse_timeframe(timeframe),
            as_of=require_utc_datetime(self._clock(), "strategy data clock"),
        )
        return None if candles is None else candles.open_time_at(-1)

    def load_ohlcv_data(self, pair: str, timeframe: str) -> pd.DataFrame:
        self.require_timeframe(timeframe)
        duration = parse_timeframe(timeframe)
        candles = self._reader.read_candles(
            pair,
            duration,
            as_of=require_utc_datetime(
                self._clock(),
                "strategy data clock",
            ),
        )
        if candles is not None and not isinstance(candles, CandleFrame):
            # The retained frame anchors the trusted publish path, so the
            # reader's declared return type is enforced rather than assumed.
            raise ValueError("candle reader must return a CandleFrame or None")
        result = empty_strategy_frame() if candles is None else to_strategy_frame(candles)
        # Copy-on-write already isolates the retained candles from whatever
        # the caller does to the frame it receives, as it does in publish_raw.
        self._pending_raw[(pair, timeframe)] = result.copy(deep=False)
        return result

    def load_dividends(self, symbol: str, *, include_unattested: bool = False) -> Any:
        """The declared ``symbol``'s dividends as known at this view's clock.

        The same bound as a backtest's read while it decides a candle: a
        version not yet known at the moment is not in the history at all.
        """

        auxiliary = self._require_auxiliary("dividends")
        if symbol not in auxiliary.dividend_symbols:
            raise ValueError(
                f"dividends for {symbol} were not declared; add {symbol!r} to the strategy's "
                "dividends so the reference refresh keeps them current"
            )
        history = auxiliary.dividends(symbol)
        as_of = require_utc_datetime(self._clock(), "strategy data clock")
        return history.known_by(as_of, include_unattested=include_unattested)

    def load_macro_series(self, series_id: str) -> MacroSeriesFrame:
        """The declared macro series; read it as of a moment with ``visible_through``."""

        auxiliary = self._require_auxiliary("macro series")
        if series_id not in auxiliary.macro_series:
            raise ValueError(
                f"macro series {series_id} was not declared; add {series_id!r} to the "
                "strategy's macro"
            )
        as_of = require_utc_datetime(self._clock(), "strategy data clock")
        frame = auxiliary.macro(series_id)
        # Only what was published by the moment, as a backtest reads it.
        return type(frame)(frame.series, frame.visible_through(as_of, include_unattested=True))

    @property
    def declared_macro(self) -> frozenset[str]:
        """The macro series this strategy declared, which a decision needs observed."""

        return frozenset() if self._auxiliary is None else self._auxiliary.macro_series

    def _require_auxiliary(self, what: str) -> AuxiliaryReads:
        if self._auxiliary is None:
            raise ValueError(f"{what} need a run with a candle store to read them from")
        return self._auxiliary

    def load_oi_data(self, pair: str, timeframe: str) -> pd.DataFrame:
        return self._load_series(pair, "open_interest", timeframe, "open-interest")

    def load_taker_volume_data(self, pair: str, timeframe: str) -> pd.DataFrame:
        return self._load_series(pair, "taker_volume", timeframe, "taker-volume")

    def _load_series(
        self,
        pair: str,
        kind: str,
        timeframe: str,
        capability: str,
    ) -> pd.DataFrame:
        """Read one non-price series at the same bound every other read uses.

        The bound is the series' own timeframe, not the timeframe of the
        candles the reading strategy trades: a 15m strategy asking for 4h open
        interest must wait for the 4h interval to end.

        A series the composer declared but the reader cannot find is an error
        rather than an empty frame. An empty frame is a legitimate answer --
        the series exists and no interval of it has ended -- so a consumer that
        handles emptiness by proceeding without the data cannot tell the two
        apart, and a run whose source was never there would report success with
        that input silently absent.
        """

        if self._series_reader is None:
            raise ValueError(f"{capability} data requires a composed market series reader")
        duration = parse_timeframe(timeframe)
        observations = self._series_reader.read_series(
            pair,
            kind,
            duration,
            as_of=require_utc_datetime(self._clock(), "strategy data clock"),
        )
        if observations is None:
            raise ValueError(f"no {kind} series for {pair} at {timeframe}")
        return observations

    def publish_raw(
        self,
        pair: str,
        timeframe: str,
        frame: pd.DataFrame,
        *,
        trusted: bool = False,
    ) -> pd.DataFrame:
        """Publish an already canonical raw strategy frame without candle objectification.

        ``trusted`` is the caller's word that ``frame`` came out of
        ``validate_strategy_frame`` and has not changed since -- a loader that
        validated it on the way in -- so it is not scanned again.
        """

        self.require_timeframe(timeframe)
        duration = parse_timeframe(timeframe)
        validated = frame if trusted else validate_strategy_frame(frame)
        if len(validated.index):
            try:
                validated.index[-1].to_pydatetime(warn=False) + duration
            except (OverflowError, ValueError) as exc:
                raise ValueError(
                    "raw strategy frame interval endpoint must be representable"
                ) from exc
        if len(validated.index) > 1:
            intervals = validated.index[1:] - validated.index[:-1]
            if (intervals < pd.Timedelta(duration)).any():
                raise ValueError("raw strategy frame intervals must not overlap")
        cutoff = pd.Timestamp(
            require_utc_datetime(
                self._clock(),
                "strategy data clock",
            )
        )
        closes = self._session_closes(timeframe, validated.index)
        stop = (
            _complete_prefix_stop(validated.index, cutoff - pd.Timedelta(duration))
            if closes is None
            else _closed_stop(closes, cutoff.to_pydatetime())
        )
        canonical = (
            validated.iloc[:stop].loc[:, STRATEGY_CANDLE_COLUMNS].copy(deep=False)
            if stop
            else empty_strategy_frame()
        )
        self._pending_raw[(pair, timeframe)] = canonical
        return canonical.copy(deep=False)

    def publish_analyzed(self, pair: str, timeframe: str, frame: pd.DataFrame) -> None:
        self.require_timeframe(timeframe)
        duration = parse_timeframe(timeframe)
        # Reject a non-frame before any reader work, so an unusable argument
        # still reports itself rather than whatever the reader does next.
        if not isinstance(frame, pd.DataFrame):
            validate_strategy_frame(frame)
        key = (pair, timeframe)
        raw = self._pending_raw.get(key)
        if raw is None:
            self.load_ohlcv_data(pair, timeframe)
            raw = self._pending_raw[key]
        validated = _analyzed_reusing_trusted_raw(frame, raw)
        if validated is None:
            validated = validate_strategy_frame(frame)
            mismatch = _raw_candle_mismatch(validated, raw)
            if mismatch is not None:
                raise ValueError(mismatch)
        self._analyzed[key] = _AnalyzedSnapshot(
            validated, duration, self._session_closes(timeframe, validated.index)
        )
        # The remembered answer names the replaced snapshot and could never
        # match again; dropping it also stops it keeping that frame alive.
        self._latest_bars.pop(key, None)

    def has_analyzed(self, pair: str, timeframe: str) -> bool:
        """Whether an analyzed frame has been published for this series.

        Answered from what is retained rather than from a frame cut out of it.
        A cut hangs a copy-on-write reference on every block of the retained
        frame, and pandas prunes dead ones only hundreds at a time, so a caller
        asking this of every instrument on every tick would keep that many per
        instrument for nothing it reads.
        """

        self.require_timeframe(timeframe)
        return (pair, timeframe) in self._analyzed

    def get_analyzed_dataframe(
        self,
        pair: str,
        timeframe: str,
        current_time: datetime | None = None,
    ) -> pd.DataFrame:
        visible = self._visible_analyzed(pair, timeframe, current_time)
        if visible is None:
            return empty_strategy_frame()
        snapshot, stop = visible
        return snapshot.frame.iloc[:stop]

    def analyzed_extent(
        self,
        pair: str,
        timeframe: str,
        current_time: datetime | None,
        opened_by: datetime,
    ) -> tuple[pd.DataFrame, int]:
        """The whole published frame and how many leading rows a read may use.

        The rows counted are those closed at ``current_time`` that opened by
        ``opened_by``. Nothing is cut: an engine reading hundreds of series each
        cycle cuts only the window it keeps, once, and the frame must not reach
        a strategy uncut since its later rows are the future.
        """

        visible = self._visible_analyzed(pair, timeframe, current_time)
        if visible is None:
            return empty_strategy_frame(), 0
        snapshot, stop = visible
        opened_by = require_utc_datetime(opened_by, "opened_by")
        opened = (
            _visible_stop(snapshot, opened_by + snapshot.duration)
            if snapshot.closes is None
            else int(snapshot.frame.index.searchsorted(pd.Timestamp(opened_by), side="right"))
        )
        return snapshot.frame, min(stop, opened)

    def _session_closes(self, timeframe: str, opens: pd.DatetimeIndex) -> np.ndarray | None:
        """When each candle of a session timeframe closes, in UTC microseconds."""

        calendar = self._session_calendars.get(timeframe)
        if calendar is None:
            return None
        return np.array(
            [
                (session_close(calendar, opened.to_pydatetime()) - _EPOCH) // _MICROSECOND
                for opened in opens
            ],
            dtype=np.int64,
        )

    def _visible_analyzed(
        self,
        pair: str,
        timeframe: str,
        current_time: datetime | None,
    ) -> tuple[_AnalyzedSnapshot, int] | None:
        analyzed, cutoff = self._analyzed_at(pair, timeframe, current_time)
        if analyzed is None:
            return None
        return analyzed, _visible_stop(analyzed, cutoff)

    def _analyzed_at(
        self,
        pair: str,
        timeframe: str,
        current_time: datetime | None,
    ) -> tuple[_AnalyzedSnapshot | None, datetime]:
        """Validate a read's arguments and find its snapshot, in that order."""

        self.require_timeframe(timeframe)
        if type(timeframe) is not str:
            parse_timeframe(timeframe)
        analyzed = self._analyzed.get((pair, timeframe))
        if analyzed is None:
            parse_timeframe(timeframe)
        cutoff = require_utc_datetime(
            self._clock() if current_time is None else current_time,
            "strategy data current_time",
        )
        return analyzed, cutoff

    def get_latest_bar(
        self,
        pair: str,
        timeframe: str,
        current_time: datetime,
    ) -> Mapping[str, Any] | None:
        """The last analyzed row whose interval has closed by ``current_time``.

        The answer is a function of the published snapshot and the cutoff
        alone, and a run asks it many times per cutoff -- every strategy on
        the series, at every stage of the candle -- so the last answer per
        series is kept and returned again for the same snapshot and cutoff.
        The arguments are validated on every call, hit or not; a republished
        snapshot or any other cutoff, earlier or later, computes afresh.
        """

        analyzed, cutoff = self._analyzed_at(pair, timeframe, current_time)
        if analyzed is None:
            return None
        key = (pair, timeframe)
        remembered = self._latest_bars.get(key)
        if remembered is not None and remembered[0] is analyzed and remembered[1] == cutoff:
            return remembered[2]
        stop = _visible_stop(analyzed, cutoff)
        row = None if stop == 0 else analyzed.row(stop - 1)
        self._latest_bars[key] = (analyzed, cutoff, row)
        return row


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MICROSECOND = timedelta(microseconds=1)
# The representable nanosecond range; its negative end stops one short of
# int64 because that value is NaT.
_NANOSECOND_LIMIT = 2**63 - 1


def _visible_stop(analyzed: _AnalyzedSnapshot, cutoff: datetime) -> int:
    """How many rows of a snapshot have closed intervals at ``cutoff``.

    The same answer as ``_complete_prefix_stop(index, Timestamp(cutoff) -
    duration)``, computed in integers because every candle of a run asks at a
    new cutoff. ``cutoff`` is the validated UTC ``datetime`` of the read, so it
    is exact in microseconds; coarser units floor like ``as_unit`` does, and a
    nanosecond bound outside the representable range sees nothing or
    everything, as the pandas fallback does.
    """

    if analyzed.closes is not None:
        return _closed_stop(analyzed.closes, cutoff)
    opens, unit, duration = analyzed.open_times()
    if not len(opens):
        return 0
    through = (cutoff - _EPOCH) // _MICROSECOND - duration
    if unit == "ns":
        through *= 1_000
        if through > _NANOSECOND_LIMIT:
            return len(opens)
        if through < -_NANOSECOND_LIMIT:
            return 0
    elif unit == "ms":
        through //= 1_000
    elif unit == "s":
        through //= 1_000_000
    elif unit != "us":
        raise ValueError(f"analyzed index has unsupported datetime unit {unit!r}")
    return int(opens.searchsorted(through, side="right"))


def _closed_stop(closes: np.ndarray, cutoff: datetime) -> int:
    """How many rows whose intervals end at ``closes`` have closed at ``cutoff``."""

    return int(closes.searchsorted((cutoff - _EPOCH) // _MICROSECOND, side="right"))


__all__ = ["StrategyDataView"]
