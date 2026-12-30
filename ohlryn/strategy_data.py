"""Common strategy candle requirements for simulation, live and Reference."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from types import MappingProxyType
from typing import Any

from ohlryn.signal_inputs import (
    SignalCandles,
    SignalInput,
    SignalSeries,
    candle_inputs,
    parse_signal_inputs,
    series_inputs,
)
from ohlryn.timeframes import parse_timeframe
from ohlryn.warmup import DEFAULT_WARMUP_BARS

CLOSED_CANDLE_ONLY = "closed-candle-only"
#: When a decision on a session's last candle fills: at the next session's
#: open, as a stock's does, or as soon as the venue takes the order.
NEXT_SESSION_OPEN = "next_session_open"
IMMEDIATE = "immediate"
AFTER_CLOSE_FILLS = (NEXT_SESSION_OPEN, IMMEDIATE)
LONGEST_SESSION = timedelta(hours=6, minutes=30)
_TIMEFRAME = re.compile(r"[1-9][0-9]*[smhdw]\Z")
#: A ticker as the store files it, the schema's ``dividends`` item pattern.
_DIVIDEND_SYMBOL = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]*")
#: A published macro series as ``SOURCE:CODE:CADENCE``, e.g. ``FRED:UNRATE:1mo``.
_MACRO_SERIES = re.compile(r"[A-Za-z][A-Za-z0-9_-]*:[^:\s]+:[1-9][0-9]*(?:s|m|h|d|w|mo|q|y)")


def strategy_historical_exchange(entry: Mapping[str, Any], *, label: str) -> str | None:
    """Validate an optional candle-source override; omission inherits the run source.

    Exchange names are local historical directory names, not connector names.
    A present declaration must contain exactly one non-blank exchange string.
    """

    if "data" not in entry:
        return None
    source = entry["data"]
    if not isinstance(source, Mapping):
        raise ValueError(f"{label} data must be an object")
    if set(source) != {"exchange"}:
        raise ValueError(f"{label} data must contain only exchange")
    exchange = source["exchange"]
    if type(exchange) is not str or not exchange.strip():
        raise ValueError(f"{label} data exchange must be a non-empty string")
    return exchange.strip()


@dataclass(frozen=True, slots=True)
class StrategyDataRequirements:
    """What one strategy consumes, resolved from its shared config document.

    The same declaration a backtest loads its series from: the live side
    subscribes, prefetches and refreshes against it rather than restating the
    timeframe and the history depth in a second place.
    """

    primary_timeframe: str
    informative_timeframes: tuple[str, ...] = ()
    #: Absent from the config, the default; a stated count, including 0, as stated.
    required_history_bars: Mapping[str, int] | int = DEFAULT_WARMUP_BARS
    event_timing: str = CLOSED_CANDLE_ONLY
    #: Symbols whose cash dividends the strategy reads, kept beside their
    #: daily candles (``stocks/{exchange}/dividends/``) by a run whose venue
    #: publishes them. Declared by the strategy, because only it knows that a
    #: yield it computes needs them -- often of a symbol it does not trade.
    dividends: tuple[str, ...] = ()
    #: Published macro series the strategy reads, as ``SOURCE:CODE:CADENCE``.
    #: Declared for the same reason: a download prepares them, a backtest
    #: refuses a read of one that was not declared.
    macro: tuple[str, ...] = ()
    #: Data the strategy decides on from a market store other than its venue's,
    #: such as the daily closes of the funds a crypto future tracks. Read, never
    #: traded: a symbol here is not an instrument unless also declared as one.
    signal_inputs: tuple[SignalInput, ...] = ()
    #: The finer candles a 24-hour market's daily candles are built from, one
    #: per exchange session of the strategy's calendar. None reads the stored
    #: daily candles, which are UTC days.
    session_bars_from: str | None = None
    after_close_fill: str = NEXT_SESSION_OPEN

    def __post_init__(self) -> None:
        parse_timeframe(self.primary_timeframe)
        for timeframe in self.informative_timeframes:
            parse_timeframe(timeframe)
        if self.primary_timeframe in self.informative_timeframes:
            raise ValueError(
                "informative timeframes must not repeat the primary timeframe "
                f"{self.primary_timeframe!r}"
            )
        if len(set(self.informative_timeframes)) != len(self.informative_timeframes):
            raise ValueError("informative timeframes must not repeat")
        spellings_by_duration: dict[timedelta, str] = {}
        for timeframe in self.timeframes:
            duration = parse_timeframe(timeframe)
            previous = spellings_by_duration.get(duration)
            if previous is not None:
                raise ValueError(
                    f"timeframes {previous!r} and {timeframe!r} have the same duration"
                )
            spellings_by_duration[duration] = timeframe
        object.__setattr__(
            self,
            "required_history_bars",
            normalize_history_bars(
                self.required_history_bars,
                self.timeframes,
                "required_history_bars",
            ),
        )
        if any(
            type(symbol) is not str or not _DIVIDEND_SYMBOL.fullmatch(symbol)
            for symbol in self.dividends
        ):
            raise ValueError("dividends must name ticker symbols such as 'SPY'")
        if len(set(self.dividends)) != len(self.dividends):
            raise ValueError("dividends must not repeat a symbol")
        if any(
            type(series) is not str or not _MACRO_SERIES.fullmatch(series) for series in self.macro
        ):
            raise ValueError(
                "macro must name series as SOURCE:CODE:CADENCE, such as 'FRED:UNRATE:1mo'"
            )
        if len(set(self.macro)) != len(self.macro):
            raise ValueError("macro must not repeat a series")
        if self.session_bars_from is not None:
            if parse_timeframe(self.session_bars_from) >= parse_timeframe(self.primary_timeframe):
                raise ValueError(
                    f"session_bars_from {self.session_bars_from!r} must be finer than the "
                    f"timeframe {self.primary_timeframe!r} it builds"
                )
            if self.session_bars_from in self.informative_timeframes:
                raise ValueError(
                    f"session_bars_from {self.session_bars_from!r} is read whole to price the "
                    "instrument; it cannot also be an informative timeframe"
                )
        if self.after_close_fill not in AFTER_CLOSE_FILLS:
            raise ValueError(f"after_close_fill must be one of {list(AFTER_CLOSE_FILLS)}")
        if self.event_timing != CLOSED_CANDLE_ONLY:
            raise ValueError(
                f"this driver runs {CLOSED_CANDLE_ONLY!r} strategies; "
                f"{self.event_timing!r} states a different relationship between a "
                "candle and a decision"
            )

    @property
    def candle_inputs(self) -> tuple[SignalCandles, ...]:
        return candle_inputs(self.signal_inputs)

    @property
    def series_inputs(self) -> tuple[SignalSeries, ...]:
        return series_inputs(self.signal_inputs)

    @property
    def timeframes(self) -> tuple[str, ...]:
        """Every timeframe a run of this strategy has to keep refreshed."""

        return (self.primary_timeframe, *self.informative_timeframes)

    @property
    def stored_timeframes(self) -> tuple[str, ...]:
        """Every timeframe of stored candles a run of this strategy reads.

        Its own, and the finer ones its session candles are built from: what a
        download, a candidate snapshot or a reference has to hold for the run
        to find them.
        """

        if self.session_bars_from is None:
            return self.timeframes
        return (*self.timeframes, self.session_bars_from)

    def history_bars_for(self, timeframe: str) -> int:
        """The declared history depth for one of this strategy's timeframes."""

        return self.required_history_bars[timeframe]  # type: ignore[index]

    def stored_history_bars_for(self, timeframe: str) -> int:
        if timeframe != self.session_bars_from:
            return self.history_bars_for(timeframe)
        candles_per_session = -(-LONGEST_SESSION // parse_timeframe(timeframe))
        return (self.history_bars_for(self.primary_timeframe) + 1) * candles_per_session


def normalize_history_bars(
    value: object,
    timeframes: tuple[str, ...],
    label: str,
) -> Mapping[str, int]:
    """Normalize scalar compatibility and hold a map to its declared series."""

    if type(value) is int:
        if value < 0:
            raise ValueError(f"{label} must be a non-negative integer or timeframe map")
        return MappingProxyType(dict.fromkeys(timeframes, value))
    if not isinstance(value, Mapping):
        raise ValueError(f"{label} must be a non-negative integer or timeframe map")
    unknown = sorted(set(value) - set(timeframes))
    if unknown:
        raise ValueError(f"{label} has undeclared timeframe {unknown[0]!r}")
    missing = sorted(set(timeframes) - set(value))
    if missing:
        raise ValueError(f"{label} requires timeframe {missing[0]!r}")
    normalized: dict[str, int] = {}
    for timeframe in timeframes:
        bars = value[timeframe]
        if type(bars) is not int or bars < 0:
            raise ValueError(f"{label} for {timeframe!r} must be a non-negative integer")
        normalized[timeframe] = bars
    return MappingProxyType(normalized)


def reject_legacy_data_declarations(entry: Mapping[str, Any], *, label: str = "strategy") -> None:
    """Reject retired spellings, including duplicates, before any interpretation."""
    if "data_requirements" in entry:
        raise ValueError(
            f"{label} data_requirements is no longer supported; move primary_timeframe to "
            "timeframe, and informative_timeframes, required_history_bars and event_timing "
            "beside timeframe; remove data_requirements (duplicate declarations are refused)"
        )
    live = entry.get("live", {})
    if not isinstance(live, Mapping):
        raise ValueError(f"{label} live must be an object")
    for field in ("informative_timeframes", "required_history_bars", "event_timing"):
        if field in live:
            raise ValueError(
                f"{label} live {field} is now a strategy setting: state {field} beside "
                "timeframe and remove the live declaration (duplicate declarations are refused)"
            )


def strategy_data_requirements(
    entry: Mapping[str, Any], *, label: str = "strategy"
) -> StrategyDataRequirements:
    """Validate the authored or resolved common declaration, without fallbacks."""
    reject_legacy_data_declarations(entry, label=label)

    def timeframe(value: object, field: str) -> str:
        if not isinstance(value, str) or not _TIMEFRAME.fullmatch(value):
            raise ValueError(f"{label} {field} must be spelled like '15m' or '4h', not {value!r}")
        return value

    primary = timeframe(entry.get("timeframe"), "timeframe")
    informative = entry.get("informative_timeframes", [])
    # Resolved StrategyConfig freezes JSON arrays into tuples.
    if not isinstance(informative, (list, tuple)):
        raise ValueError(f"{label} informative_timeframes must be an array")
    dividends = entry.get("dividends", [])
    if not isinstance(dividends, (list, tuple)):
        raise ValueError(f"{label} dividends must be an array of symbols")
    macro = entry.get("macro", [])
    if not isinstance(macro, (list, tuple)):
        raise ValueError(f"{label} macro must be an array of SOURCE:CODE:CADENCE series")
    inputs = parse_signal_inputs(entry.get("signal_inputs", []), label=label)
    series = series_inputs(inputs)
    named = tuple(dict.fromkeys(d.series_id for d in series if d.series_id not in macro))
    session_bars_from = entry.get("session_bars_from")
    return StrategyDataRequirements(
        primary_timeframe=primary,
        informative_timeframes=tuple(timeframe(v, "informative_timeframes") for v in informative),
        required_history_bars=entry.get("required_history_bars", DEFAULT_WARMUP_BARS),
        event_timing=entry.get("event_timing", CLOSED_CANDLE_ONLY),
        dividends=tuple(dividends),
        macro=tuple(macro) + named,
        signal_inputs=inputs,
        session_bars_from=(
            None if session_bars_from is None else timeframe(session_bars_from, "session_bars_from")
        ),
        after_close_fill=entry.get("after_close_fill", NEXT_SESSION_OPEN),
    )
