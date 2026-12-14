"""Signal inputs: data a strategy decides on that its own venue does not publish.

A strategy trades the instruments its bot's venue quotes, and those quotes are
what fills are priced and orders are sized against. What it decides *on* may
come from somewhere else -- a crypto future's target set from the daily closes
of the exchange-traded funds it tracks. The strategy gives an input a lookup key.
Its kind determines which fields it carries and when it can be read.

The parser routes each kind to its own validator. Each declaration supplies
keys for uniqueness and a canonical payload for run identity. Live runs and
backtests carry the same tuple of declarations to the strategy. Consumers
that need a specific format select only that type, for example when checking
candle files or scheduling publication downloads.

A named spot or futures input reads one pair on its own UTC clock.
Only the declaration lives here, so every mode reads it with the one parser
without importing the numeric stack. Reading, session alignment and the
freshness rule are in :mod:`ohlryn.data.signal_inputs`.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

CANDLES: Final = "candles"
SERIES: Final = "series"
CLOSED: Final = "closed"
LIVE: Final = "live"

#: The market stores a signal input may read today: stock markets, whose daily
#: bars are aligned to an exchange's sessions.
_STOCK_MARKETS: Final = frozenset({"us"})
#: The calendars whose sessions a closed candle input is aligned to.
_SESSION_CALENDARS: Final = frozenset({"nyse_rth"})
#: The timeframes a session-aligned candle input is delivered at.
_SESSION_TIMEFRAMES: Final = frozenset({"1d"})
_SYMBOL: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]*\Z")
_CANDLE_FIELDS: Final = frozenset(
    {
        "kind",
        "exchange",
        "source",
        "delivery",
        "timeframe",
        "calendar",
        "symbols",
        "id",
        "required_history_bars",
    }
)


@dataclass(frozen=True, slots=True)
class SignalCandles:
    """Closed candles of signal-only symbols, aligned to a calendar's sessions."""

    exchange: str
    source: str
    timeframe: str
    calendar: str
    symbols: tuple[str, ...]
    delivery: str = CLOSED

    id: str | None = None
    market_type: str | None = None
    required_history_bars: int = 1

    @property
    def keys(self) -> tuple[str, ...]:
        return (self.id,) if self.id else self.symbols

    def to_payload(self) -> dict[str, Any]:
        """The declaration as a strategy config spells it."""

        if self.market_type:
            return {
                "id": self.id,
                "exchange": self.exchange,
                "market_type": self.market_type,
                "symbol": self.symbols[0],
                "timeframe": self.timeframe,
                "required_history_bars": self.required_history_bars,
            }
        return {
            **(
                {"id": self.id, "required_history_bars": self.required_history_bars}
                if self.id
                else {}
            ),
            "kind": CANDLES,
            "exchange": self.exchange,
            "source": self.source,
            "delivery": self.delivery,
            "timeframe": self.timeframe,
            "calendar": self.calendar,
            "symbols": list(self.symbols),
        }


@dataclass(frozen=True, slots=True)
class SignalSeries:
    """A lookup name for a published FRED series in the macro store."""

    id: str
    code: str
    cadence: str

    @property
    def keys(self) -> tuple[str, ...]:
        return (self.id,)

    @property
    def series_id(self) -> str:
        return f"FRED:{self.code}:{self.cadence}"

    def to_payload(self) -> dict[str, str]:
        return {
            "id": self.id,
            "kind": SERIES,
            "source": "fred",
            "code": self.code,
            "cadence": self.cadence,
        }


SignalInput = SignalCandles | SignalSeries


def candle_inputs(inputs: tuple[SignalInput, ...]) -> tuple[SignalCandles, ...]:
    return tuple(d for d in inputs if isinstance(d, SignalCandles))


def series_inputs(inputs: tuple[SignalInput, ...]) -> tuple[SignalSeries, ...]:
    return tuple(d for d in inputs if isinstance(d, SignalSeries))


def _identifier(entry: Mapping, label: str) -> str:
    name = entry.get("id")
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]*", name):
        raise ValueError(f"{label} invalid signal id")
    return name


def _history(entry: Mapping, label: str) -> int:
    count = entry.get("required_history_bars", 1)
    if type(count) is not int or count < 1:
        raise ValueError(f"{label} required_history_bars must be a positive integer")
    return count


def parse_signal_inputs(value: object, *, label: str = "strategy") -> tuple[SignalInput, ...]:
    """Validate a strategy's ``signal_inputs`` list, refusing what is not delivered yet."""

    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{label} signal_inputs must be an array of signal input objects")
    parsed: list[SignalInput] = []
    for position, entry in enumerate(value):
        parsed.append(_signal_input(entry, f"{label} signal_inputs[{position}]"))
    owners: dict[str, int] = {}
    for position, declared in enumerate(parsed):
        for symbol in declared.keys:
            if symbol in owners:
                raise ValueError(
                    f"{label} signal_inputs declares {symbol} in both entry {owners[symbol]} "
                    f"and entry {position}; a strategy reads one series per symbol"
                )
            owners[symbol] = position
    return tuple(parsed)


def _signal_input(entry: object, label: str) -> SignalInput:
    if not isinstance(entry, Mapping):
        raise ValueError(f"{label} must be an object")
    kind = entry.get("kind", CANDLES)
    if kind == SERIES:
        return _series_input(entry, label)
    if kind != CANDLES:
        raise ValueError(f"{label} kind must be {CANDLES!r} or {SERIES!r}, not {kind!r}")
    if "market_type" in entry:
        return _market_input(entry, label)
    return _session_input(entry, label)


def _series_input(entry: Mapping, label: str) -> SignalSeries:
    if set(entry) != {"id", "kind", "source", "code", "cadence"} or entry["source"] != "fred":
        raise ValueError(f"{label} series needs id, kind, source 'fred', code and cadence")
    code, cadence = entry["code"], entry["cadence"]
    if not isinstance(code, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", code):
        raise ValueError(f"{label} invalid FRED code")
    if not isinstance(cadence, str) or not re.fullmatch(r"[1-9][0-9]*(d|w|mo|q|y)", cadence):
        raise ValueError(f"{label} invalid FRED cadence")
    return SignalSeries(_identifier(entry, label), code, cadence)


def _session_input(entry: Mapping, label: str) -> SignalCandles:
    if "symbol" in entry and "id" in entry:
        if "symbols" in entry:
            raise ValueError(f"{label} declare a single symbol for an id")
        fields = dict(entry)
        fields["symbols"] = [fields.pop("symbol")]
        fields.setdefault("kind", CANDLES)
        fields.setdefault("calendar", "nyse_rth")
        fields.setdefault("delivery", CLOSED)
        entry = fields
    if "kind" not in entry:
        raise ValueError(f"{label} kind must be {CANDLES!r}")
    unknown = sorted(set(entry) - _CANDLE_FIELDS)
    if unknown:
        raise ValueError(f"{label} has unknown field {unknown[0]!r}")
    delivery = entry.get("delivery")
    if delivery == LIVE:
        raise ValueError(
            f"{label} asks for live delivery, which is not supported yet; "
            f"declare delivery {CLOSED!r} to read closed values from the store"
        )
    if delivery != CLOSED:
        raise ValueError(f"{label} delivery must be {CLOSED!r}, not {delivery!r}")
    exchange = entry.get("exchange")
    if type(exchange) is not str or not exchange.strip():
        raise ValueError(f"{label} exchange must name the market store it reads, such as 'us'")
    exchange = exchange.strip()
    if exchange not in _STOCK_MARKETS:
        raise ValueError(
            f"{label} exchange {exchange!r} is not supported yet; candle signal inputs "
            f"read a stock market's store ({', '.join(sorted(_STOCK_MARKETS))})"
        )
    if "source" not in entry:
        raise ValueError(
            f"{label} must name its main source, the vendor whose layer it reads first, "
            "such as 'eodhd'"
        )
    from ohlryn.data.equity_store import source_name

    source = source_name(entry["source"], label=f"{label} source")
    timeframe = entry.get("timeframe")
    if timeframe not in _SESSION_TIMEFRAMES:
        raise ValueError(
            f"{label} timeframe must be one of {sorted(_SESSION_TIMEFRAMES)}, not {timeframe!r}; "
            "candle signal inputs are delivered one bar per session"
        )
    calendar = entry.get("calendar")
    if calendar not in _SESSION_CALENDARS:
        raise ValueError(
            f"{label} calendar must be one of {sorted(_SESSION_CALENDARS)}, not {calendar!r}; "
            "it is the calendar whose sessions the bars are aligned to"
        )
    symbols = entry.get("symbols")
    if not isinstance(symbols, (list, tuple)) or not symbols:
        raise ValueError(f"{label} symbols must be a non-empty array of tickers")
    if any(type(symbol) is not str or not _SYMBOL.fullmatch(symbol) for symbol in symbols):
        raise ValueError(f"{label} symbols must name tickers such as 'SPY'")
    if len(set(symbols)) != len(symbols):
        raise ValueError(f"{label} symbols must not repeat a ticker")
    name = _identifier(entry, label) if "id" in entry else None
    if name and len(symbols) != 1:
        raise ValueError(f"{label} an id must name exactly one ticker")
    if not name and "required_history_bars" in entry:
        raise ValueError(f"{label} required_history_bars requires an id")
    return SignalCandles(
        id=name,
        required_history_bars=_history(entry, label),
        exchange=exchange,
        source=source,
        timeframe=timeframe,
        calendar=calendar,
        symbols=tuple(symbols),
    )


def _market_input(entry: Mapping, label: str) -> SignalCandles:
    required = {"id", "exchange", "market_type", "symbol", "timeframe"}
    allowed = required | {"kind", "required_history_bars"}
    if not required <= entry.keys() <= allowed:
        raise ValueError(
            f"{label} market candle needs {sorted(required)} "
            "with optional kind and required_history_bars"
        )
    name, venue, market = _identifier(entry, label), entry["exchange"], entry["market_type"]
    symbol, tf = entry["symbol"], entry["timeframe"]
    if venue not in ("binance", "bybit") or market not in ("spot", "futures"):
        raise ValueError(f"{label} expected binance or bybit and spot or futures")
    pattern = r"[A-Z0-9]+/" + (r"(USDT|USDC):\1" if market == "futures" else r"[A-Z0-9]+")
    if not isinstance(symbol, str) or not re.fullmatch(pattern, symbol):
        raise ValueError(f"{label} invalid {market} symbol {symbol!r}")
    frames = ("1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "12h", "1d")
    if tf not in frames and not (venue == "binance" and tf == "8h"):
        raise ValueError(f"{label} unsupported {venue} signal timeframe {tf!r}")
    return SignalCandles(
        venue,
        venue,
        tf,
        "always_open",
        (symbol,),
        id=name,
        market_type=market,
        required_history_bars=_history(entry, label),
    )


def signal_payload(inputs: tuple[SignalInput, ...]) -> list[dict[str, Any]]:
    """Keep existing fingerprints stable: candles first, then other declarations in order."""
    ordered = sorted(inputs, key=lambda item: not isinstance(item, SignalCandles))
    return [item.to_payload() for item in ordered]


def signal_symbols(inputs: tuple[SignalCandles, ...]) -> frozenset[str]:
    """Every symbol the declarations read."""

    return frozenset(symbol for declared in inputs for symbol in declared.keys)


__all__ = [
    "CANDLES",
    "CLOSED",
    "LIVE",
    "SERIES",
    "SignalCandles",
    "SignalSeries",
    "SignalInput",
    "candle_inputs",
    "series_inputs",
    "signal_payload",
    "parse_signal_inputs",
    "signal_symbols",
]
