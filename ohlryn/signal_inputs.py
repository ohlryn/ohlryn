"""Signal inputs: data a strategy decides on that its own venue does not publish.

A strategy trades the instruments its bot's venue quotes, and those quotes are
what fills are priced and orders are sized against. What it decides *on* may
come from somewhere else -- a crypto future's target set from the daily closes
of the exchange-traded funds it tracks. Each signal input says three things:

* what it is (``kind``): candles here; series are declared the same way and
  refused until they are delivered;
* how fresh it is (``delivery``): ``closed`` values read from the store once
  their session has closed; ``live`` values streamed from a connection are
  refused until they are delivered;
* where it comes from: the market store it is kept in (``exchange``, the same
  name a ``data.exchange`` gives) and, for a stock market, the source whose
  layer is the main one (``source``, the vendor name the store files it under).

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
    {"kind", "exchange", "source", "delivery", "timeframe", "calendar", "symbols"}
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
            "kind": CANDLES,
            "exchange": self.exchange,
            "source": self.source,
            "delivery": self.delivery,
            "timeframe": self.timeframe,
            "calendar": self.calendar,
            "symbols": list(self.symbols),
        }


def parse_signal_inputs(value: object, *, label: str = "strategy") -> tuple[SignalCandles, ...]:
    """Validate a strategy's ``signal_inputs`` list, refusing what is not delivered yet."""

    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{label} signal_inputs must be an array of signal input objects")
    parsed: list[SignalCandles] = []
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


def _signal_input(entry: object, label: str) -> SignalCandles:
    if not isinstance(entry, Mapping):
        raise ValueError(f"{label} must be an object")
    if "market_type" in entry:
        return _market_input(entry, label)
    kind = entry.get("kind")
    if kind == SERIES:
        raise ValueError(
            f"{label} is a series signal input, which is not supported yet; "
            "only candle signal inputs are delivered"
        )
    if kind != CANDLES:
        raise ValueError(f"{label} kind must be {CANDLES!r}, not {kind!r}")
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
    return SignalCandles(
        exchange=exchange,
        source=source,
        timeframe=timeframe,
        calendar=calendar,
        symbols=tuple(symbols),
    )


def _market_input(entry: Mapping, label: str) -> SignalCandles:
    fields = {"id", "exchange", "market_type", "symbol", "timeframe", "required_history_bars"}
    if set(entry) != fields:
        raise ValueError(f"{label} market candle fields must be {sorted(fields)}")
    name, venue, market = entry["id"], entry["exchange"], entry["market_type"]
    symbol, tf, count = entry["symbol"], entry["timeframe"], entry["required_history_bars"]
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]*", name):
        raise ValueError(f"{label} invalid signal id")
    if venue not in ("binance", "bybit") or market not in ("spot", "futures"):
        raise ValueError(f"{label} expected binance or bybit and spot or futures")
    pattern = r"[A-Z0-9]+/" + (r"(USDT|USDC):\1" if market == "futures" else r"[A-Z0-9]+")
    if not isinstance(symbol, str) or not re.fullmatch(pattern, symbol):
        raise ValueError(f"{label} invalid {market} symbol {symbol!r}")
    frames = ("1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "12h", "1d")
    if tf not in frames and not (venue == "binance" and tf == "8h"):
        raise ValueError(f"{label} unsupported {venue} signal timeframe {tf!r}")
    if type(count) is not int or count < 1:
        raise ValueError(f"{label} required_history_bars must be a positive integer")
    return SignalCandles(
        venue,
        venue,
        tf,
        "always_open",
        (symbol,),
        id=name,
        market_type=market,
        required_history_bars=count,
    )


def signal_symbols(inputs: tuple[SignalCandles, ...]) -> frozenset[str]:
    """Every symbol the declarations read."""

    return frozenset(symbol for declared in inputs for symbol in declared.keys)


__all__ = [
    "CANDLES",
    "CLOSED",
    "LIVE",
    "SERIES",
    "SignalCandles",
    "parse_signal_inputs",
    "signal_symbols",
]
