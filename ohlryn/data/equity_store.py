"""US equity history kept by source, and the one view a run reads from it.

Several sources state the same history. A research vendor holds decades of a
ticker's daily bars and corporate actions, a broker continues the newest
sessions its bot needs, and a second vendor may publish a dividend's amount
sooner than either. Writing all of them into one file loses the thing a run
needs to judge them by: where each value came from, and what the others said
about the same day. So every source keeps its own layer, and nothing is ever
overwritten by another source's statement::

    {data}/{source}/{market}/{timeframe}/{SYMBOL}.parquet   raw OHLCV bars
    {data}/{source}/{market}/splits/{SYMBOL}.parquet        share splits
    {data}/{source}/{market}/dividends/{SYMBOL}.parquet     cash dividends

The layout written before sources had directories of their own --
``stocks/{market}/...`` -- is read as one more layer, the unlabeled one.

**One view, from a main source.** A run declares, per kind and optionally per
symbol, which source is the main one (``data.sources``). The view it reads is
that source's rows, with only the dates the main source does not have filled
from the other layers -- every other source in name order, the unlabeled
layer last. Every row of the view says which layer it came from, and where a
filling layer also has a date the view already took, the two are compared and
a disagreement is reported rather than resolved.

**Adjustment is derived, never stored truth.** Raw prices and the corporate
action ledger are what is kept. ``adjusted_close`` is rebuilt over the whole
view from the splits and dividends on every read::

    f(t) = prod(1 / ratio | split ex-date > t)
         * prod(1 - amount / previous close | dividend ex-date > t)

An appended session can therefore never leave a step in the adjustment at the
point it was appended, which is what continuing a vendor's adjusted column
did. The ledger is used when the main sources of both kinds hold a file for
the symbol; with neither, the bars' own stored ``adjusted_close`` is used as
before; with only one, the read is refused, because half a ledger adjusts for
the splits and silently not for the dividends (or the reverse).

**When an action became known.** A corporate action row carries
``observed_at``, the moment Ohlryn first saw that version of it. A correction
is a new row with a later ``observed_at``; the old one stays. A point-in-time
read takes, per event, the latest version observed by the moment asked about.
History fetched long after the fact has no honest observation time before the
fetch, so a reader that wants it -- a backtest over years a vendor states
today -- asks for it explicitly and gets those rows from their ex-date on, the
same opt-in the macro series contract asks for unattested releases.
"""

from __future__ import annotations

import hashlib
import logging
import math
import os
import re
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final

import numpy as np
import pandas as pd

from ohlryn._validation import require_utc_datetime

logger = logging.getLogger(__name__)

BARS: Final = "bars"
SPLITS: Final = "splits"
DIVIDENDS: Final = "dividends"
#: The kinds a run names a main source for.
SOURCE_KINDS: Final = (BARS, SPLITS, DIVIDENDS)

#: The layer read from the layout written before sources had directories.
UNLABELED: Final = "unlabeled"
LEGACY_ROOT: Final = "stocks"
#: Top-level data directories that are never a source's layer.
_NOT_SOURCES: Final = frozenset({LEGACY_ROOT, "macro", UNLABELED})
_SOURCE_NAME: Final = re.compile(r"[a-z][a-z0-9_-]*\Z")
_SYMBOL: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]*\Z")
_TIMEFRAME: Final = re.compile(r"[1-9][0-9]*[mhdw]\Z")

#: How far two sources' closes for one session may sit apart before the
#: difference is reported: a print's rounding, not a different price.
OVERLAP_CLOSE_TOLERANCE: Final = 0.002

_BAR_COLUMNS: Final = ("date", "open", "high", "low", "close", "volume")
_PRICE_COLUMNS: Final = ("open", "high", "low", "close")
_PLACEHOLDER_CLOSE: Final = 999_999.9999
_MIN_DAILY_PRICE_RATIO: Final = 0.60
_DATE_COLUMNS: Final = ("ex_date", "record_date", "pay_date", "announced_date", "observed_at")
#: The kind of a dividend announced and not yet stated with an amount.
PENDING: Final = "pending"


class EquityStoreError(ValueError):
    """The stored layers cannot be read into one honest view."""


@dataclass(frozen=True)
class DataSources:
    """Which source is main for each kind of data, by default and per symbol.

    ``defaults`` maps a kind to a source; ``symbols`` maps a symbol to the
    kinds it names a different main source for. A symbol's own statement wins
    over the default; a kind named by neither has no main source, and its view
    is read from whatever layers hold it.

    Bars may name a source per timeframe -- ``{"1d": "eodhd", "1m": "massive"}``
    -- since one vendor's long daily history and another's minute bars are
    both worth having; a timeframe the mapping does not name falls back to the
    default's.
    """

    defaults: Mapping[str, str | Mapping[str, str]] = field(default_factory=dict)
    symbols: Mapping[str, Mapping[str, str | Mapping[str, str]]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        def frozen(kinds: Mapping[str, Any]) -> Mapping[str, Any]:
            return MappingProxyType(
                {
                    kind: MappingProxyType(dict(value)) if isinstance(value, Mapping) else value
                    for kind, value in kinds.items()
                }
            )

        object.__setattr__(self, "defaults", frozen(self.defaults))
        object.__setattr__(
            self,
            "symbols",
            MappingProxyType({symbol: frozen(kinds) for symbol, kinds in self.symbols.items()}),
        )

    def __deepcopy__(self, memo: dict[int, Any]) -> DataSources:
        # Immutable, and its read-only mappings cannot be copied.
        return self

    def to_payload(self) -> dict[str, Any]:
        """The declaration as ``data.sources`` spells it."""

        def plain(kinds: Mapping[str, Any]) -> dict[str, Any]:
            return {
                kind: dict(value) if isinstance(value, Mapping) else value
                for kind, value in kinds.items()
            }

        payload: dict[str, Any] = plain(self.defaults)
        if self.symbols:
            payload["symbols"] = {symbol: plain(kinds) for symbol, kinds in self.symbols.items()}
        return payload

    def main(self, symbol: str, kind: str, timeframe: str = "1d") -> str | None:
        """The main source of ``kind`` for ``symbol``; for bars, of ``timeframe``'s bars."""

        if kind not in SOURCE_KINDS:
            raise ValueError(f"unknown data kind {kind!r}")

        def resolved(value: Any) -> str | None:
            if isinstance(value, Mapping):
                return value.get(timeframe)
            return value

        own = resolved(self.symbols.get(symbol, {}).get(kind))
        return own if own is not None else resolved(self.defaults.get(kind))


def parse_data_sources(value: object, *, label: str = "data sources") -> DataSources:
    """Validate ``data.sources``: ``{kind: source, ..., "symbols": {SYM: {kind: source}}}``."""

    if not isinstance(value, Mapping):
        raise ValueError(f"{label} must be an object")

    def kinds(entries: Mapping[str, Any], where: str) -> dict[str, Any]:
        parsed: dict[str, Any] = {}
        for kind, source in entries.items():
            if kind not in SOURCE_KINDS:
                raise ValueError(f"{where} names unknown kind {kind!r}; use one of {SOURCE_KINDS}")
            if kind == BARS and isinstance(source, Mapping):
                if not source:
                    raise ValueError(f"{where} bars must name at least one timeframe")
                for timeframe in source:
                    if type(timeframe) is not str or not _TIMEFRAME.fullmatch(timeframe):
                        raise ValueError(
                            f"{where} bars names {timeframe!r}; spell timeframes like '1d' or '1m'"
                        )
                parsed[kind] = {
                    timeframe: source_name(name, label=f"{where} bars {timeframe}")
                    for timeframe, name in source.items()
                }
                continue
            parsed[kind] = source_name(source, label=f"{where} {kind}")
        return parsed

    symbols_value = value.get("symbols", {})
    if not isinstance(symbols_value, Mapping):
        raise ValueError(f"{label} symbols must be an object")
    symbols: dict[str, dict[str, str]] = {}
    for symbol, entries in symbols_value.items():
        if type(symbol) is not str or not _SYMBOL.fullmatch(symbol):
            raise ValueError(f"{label} symbols must name ticker symbols such as 'SPY'")
        if not isinstance(entries, Mapping) or not entries:
            raise ValueError(f"{label} symbols {symbol} must name at least one kind")
        symbols[symbol] = kinds(entries, f"{label} symbols {symbol}")
    defaults = kinds({k: v for k, v in value.items() if k != "symbols"}, label)
    return DataSources(defaults, symbols)


def is_ticker(value: object) -> bool:
    """Whether ``value`` spells a ticker as the store files it, such as ``SPY`` or ``BRK.B``."""

    return type(value) is str and bool(_SYMBOL.fullmatch(value))


def source_name(value: object, *, label: str = "source") -> str:
    """A source as its directory spells it: lowercase, and not a reserved directory."""

    if type(value) is not str or not _SOURCE_NAME.fullmatch(value) or value in _NOT_SOURCES:
        raise ValueError(f"{label} must be a lowercase source name such as 'eodhd', not {value!r}")
    return value


def source_file(data_dir: Path, source: str, market: str, segment: str, symbol: str) -> Path:
    """Where one source keeps one kind of a symbol's history.

    ``segment`` is the bars' timeframe (``1d``) or the action kind
    (``splits``, ``dividends``).
    """

    return Path(data_dir) / source_name(source) / market / segment / f"{symbol}.parquet"


def unlabeled_file(data_dir: Path, market: str, segment: str, symbol: str) -> Path:
    """The same file in the layout written before sources had directories."""

    return Path(data_dir) / LEGACY_ROOT / market / segment / f"{symbol}.parquet"


def layer_files(
    data_dir: Path, market: str, segment: str, symbol: str, *, main: str | None
) -> list[tuple[str, Path]]:
    """Every stored layer of one kind of a symbol's history, in reading order.

    The main source first, then every other source directory in name order,
    then the unlabeled layer. Only layers that hold a file are returned.
    """

    root = Path(data_dir)
    others: list[str] = []
    if root.is_dir():
        others = sorted(
            entry.name
            for entry in root.iterdir()
            if entry.is_dir()
            and entry.name != main
            and entry.name not in _NOT_SOURCES
            and _SOURCE_NAME.fullmatch(entry.name)
        )
    ordered = [*([main] if main is not None else []), *others]
    layers = [(source, source_file(root, source, market, segment, symbol)) for source in ordered]
    layers.append((UNLABELED, unlabeled_file(root, market, segment, symbol)))
    return [(source, path) for source, path in layers if path.is_file()]


@dataclass(frozen=True)
class LayerReceipt:
    """One stored layer a view was read from, and what it contributed."""

    source: str
    path: str
    sha256: str
    rows: int

    def to_payload(self) -> dict[str, Any]:
        return {"source": self.source, "path": self.path, "sha256": self.sha256, "rows": self.rows}


@dataclass(frozen=True)
class OverlapReceipt:
    """What a filling layer said about dates the view had already taken."""

    source: str
    compared: int
    differing: int
    max_relative_difference: float
    first_differing: str | None

    def to_payload(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "compared": self.compared,
            "differing": self.differing,
            "max_relative_difference": self.max_relative_difference,
            "first_differing": self.first_differing,
        }


@dataclass(frozen=True)
class ViewReceipt:
    """Which layers one view was built from, so a run can say what it read."""

    symbol: str
    segment: str
    main: str | None
    layers: tuple[LayerReceipt, ...]
    overlaps: tuple[OverlapReceipt, ...] = ()
    adjustment: str | None = None
    adjustment_inputs: tuple[ViewReceipt, ...] = ()

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "main": self.main,
            "layers": [layer.to_payload() for layer in self.layers],
            "overlaps": [overlap.to_payload() for overlap in self.overlaps],
        }
        if self.adjustment is not None:
            payload["adjustment"] = self.adjustment
        if self.adjustment_inputs:
            payload["adjustment_inputs"] = {
                inputs.segment: inputs.to_payload() for inputs in self.adjustment_inputs
            }
        return payload


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _relative(path: Path, data_dir: Path) -> str:
    try:
        return path.relative_to(data_dir).as_posix()
    except ValueError:
        return path.as_posix()


def _utc(values: pd.Series) -> pd.Series:
    return pd.to_datetime(values, utc=True).astype("datetime64[ns, UTC]")


def _read_layer(path: Path, required: Iterable[str]) -> pd.DataFrame:
    try:
        frame = pd.read_parquet(path)
    except (OSError, ValueError) as exc:
        raise EquityStoreError(f"cannot read {path}: {exc}") from exc
    missing = [column for column in required if column not in frame.columns]
    if missing:
        raise EquityStoreError(f"{path} has no {missing[0]} column")
    return frame


def session_days(stamps: pd.Series, market: str = "us") -> pd.Series:
    """The session each bar belongs to, as its UTC midnight.

    A US bar's session is its New York date: a post-market minute of a winter
    evening is past UTC midnight and still the day that traded. Daily bars,
    stamped at their session's UTC midnight, are their own UTC date either way.
    """

    if market != "us":
        return stamps.dt.normalize()
    local = stamps.dt.tz_convert("America/New_York").dt.normalize().dt.tz_localize(None)
    return local.dt.tz_localize("UTC").astype("datetime64[ns, UTC]")


def _merge_by_day(
    layers: list[tuple[str, pd.DataFrame]],
    key: str,
    compare: Any,
    day: Any = None,
) -> tuple[pd.DataFrame, list[OverlapReceipt], dict[str, int]]:
    """Take the first layer's days, then each later layer's days not yet taken.

    ``compare(taken, offered)`` returns the relative difference per shared row
    as a Series; it is how a disagreement gets reported. ``day`` maps a stamp to
    the day it belongs to (by default its UTC date).
    """

    def days_of(frame: pd.DataFrame) -> pd.Series:
        return frame[key].dt.normalize() if day is None else day(frame[key])

    taken: pd.DataFrame | None = None
    overlaps: list[OverlapReceipt] = []
    contributed: dict[str, int] = {}
    for source, frame in layers:
        days = days_of(frame)
        if taken is None:
            fresh = frame
        else:
            held = days_of(taken)
            shared = days.isin(set(held))
            if shared.any():
                difference = compare(taken, frame.loc[shared])
                over = difference[difference > OVERLAP_CLOSE_TOLERANCE]
                first = None if over.empty else pd.Timestamp(over.index.min()).date().isoformat()
                overlaps.append(
                    OverlapReceipt(
                        source,
                        int(len(difference)),
                        int(len(over)),
                        float(difference.max()) if len(difference) else 0.0,
                        first,
                    )
                )
                if not over.empty:
                    logger.warning(
                        "%s disagrees with the view on %d of %d shared days (largest %.4f%%, "
                        "first %s); the view keeps the earlier layer's values",
                        source,
                        len(over),
                        len(difference),
                        100 * float(over.max()),
                        first,
                    )
            fresh = frame.loc[~shared]
        contributed[source] = int(len(fresh))
        taken = fresh if taken is None else pd.concat([taken, fresh], ignore_index=True)
    assert taken is not None
    return taken.sort_values(key, kind="stable").reset_index(drop=True), overlaps, contributed


def _close_difference(taken: pd.DataFrame, offered: pd.DataFrame) -> pd.Series:
    """Closes of the bars both layers state, matched by when they opened.

    A day the later layer shares holds many bars at an intraday timeframe, and
    only the ones stamped the same can be said to disagree.
    """

    held = taken.set_index("date")["close"]
    other = offered.set_index("date")["close"]
    shared = other.index.intersection(held.index)
    return _relative_difference(held.loc[shared], other.loc[shared])


def _relative_difference(held: pd.Series, other: pd.Series) -> pd.Series:
    """Per shared day, how far ``other`` sits from ``held``.

    A held value of zero -- an event the earlier layer withdrew -- against
    anything else is a whole disagreement; two zeros agree. Days with no
    value on either side are left out.
    """

    with np.errstate(divide="ignore", invalid="ignore"):
        difference = (other - held).abs() / held.abs()
    whole = pd.Series(np.where(other != 0, 1.0, 0.0), index=other.index).where(other.notna())
    difference = difference.where(held != 0, whole)
    return difference.replace([np.inf, -np.inf], np.nan).dropna()


def _stated_difference(column: str, combine: str) -> Any:
    """Compare two layers' current statements of each ex-date's ``column``."""

    def stated(frame: pd.DataFrame) -> pd.Series:
        current = latest_versions(frame)
        if "kind" in current.columns:
            current = current.loc[current["kind"] != PENDING]
        values = current.groupby(current["ex_date"].dt.normalize())[column].agg(combine)
        # A date the layer holds only withdrawn versions for still states
        # something -- that nothing happened -- and is compared as zero.
        # A pending announcement states no amount, so it is not a statement
        # of nothing either.
        stating = frame.loc[frame["kind"] != PENDING] if "kind" in frame.columns else frame
        held_days = pd.Index(stating["ex_date"].dt.normalize().unique())
        return values.reindex(held_days.union(values.index), fill_value=0.0)

    def compare(taken: pd.DataFrame, offered: pd.DataFrame) -> pd.Series:
        held, other = stated(taken), stated(offered)
        shared = held.index.intersection(other.index)
        return _relative_difference(held.loc[shared], other.loc[shared])

    return compare


def _bars_layer(source: str, path: Path, timeframe: str) -> pd.DataFrame:
    frame = _read_layer(path, _BAR_COLUMNS)
    frame["date"] = _utc(frame["date"])
    stamps = frame["date"].dt.normalize() if timeframe == "1d" else frame["date"]
    if stamps.duplicated().any():
        raise EquityStoreError(f"{path} has two bars for one date")
    stamped = (
        frame["source"].astype("object").where(frame["source"].notna(), None)
        if "source" in frame.columns
        else pd.Series([None] * len(frame), index=frame.index, dtype="object")
    )
    # Rows the unlabeled layer carries from a broker already say so.
    frame["source"] = stamped.where(stamped.notna(), source) if source == UNLABELED else source
    return frame.sort_values("date", kind="stable").reset_index(drop=True)


def read_bar_view(
    data_dir: Path,
    market: str,
    symbol: str,
    timeframe: str,
    sources: DataSources,
    *,
    quality: EquityBarQuality | None = None,
) -> tuple[pd.DataFrame, ViewReceipt]:
    """The raw bars a run reads for ``symbol``, one row per date, each with its ``source``.

    By default, drop invalid prices and repeated placeholders, and warn on
    unexplained daily moves. A caller reading several timeframes can supply
    one quality report and emit its summary after reading them.
    """

    root = Path(data_dir)
    main = sources.main(symbol, BARS, timeframe)
    found = layer_files(root, market, timeframe, symbol, main=main)
    if not found:
        return pd.DataFrame(columns=[*_BAR_COLUMNS, "source"]), ViewReceipt(
            symbol, timeframe, main, ()
        )
    if main is not None and found[0][0] != main:
        logger.warning(
            "the main bar source %s has no %s %s file; the view is read from %s",
            main,
            symbol,
            timeframe,
            ", ".join(source for source, _path in found),
        )
    layers = [(source, _bars_layer(source, path, timeframe)) for source, path in found]
    merged, overlaps, contributed = _merge_by_day(
        layers,
        "date",
        _close_difference,
        None if timeframe == "1d" else (lambda stamps: session_days(stamps, market)),
    )
    report = quality if quality is not None else EquityBarQuality(root, market, symbol, sources)
    merged = report.filter(merged, timeframe)
    if quality is None:
        report.log_summary()
    receipt = ViewReceipt(
        symbol,
        timeframe,
        main,
        tuple(
            LayerReceipt(source, _relative(path, root), _sha256(path), contributed[source])
            for source, path in found
        ),
        tuple(overlaps),
    )
    return merged, receipt


def _large_move(current: np.ndarray, previous: np.ndarray) -> np.ndarray:
    # The same factor in both directions: a 40% drop takes a 67% rise to undo.
    return (current <= previous * _MIN_DAILY_PRICE_RATIO) | (
        previous <= current * _MIN_DAILY_PRICE_RATIO
    )


def _expected_closes(
    root: Path,
    market: str,
    symbol: str,
    sources: DataSources | None,
    days: pd.DatetimeIndex,
    previous: np.ndarray,
    candidates: np.ndarray,
) -> np.ndarray:
    """Apply recorded actions between each previous session and the next bar."""

    expected = previous.copy()
    for kind in (SPLITS, DIVIDENDS):
        actions, _receipt = read_action_view(root, market, symbol, kind, sources)
        for action in latest_versions(actions).itertuples(index=False):
            position = int(days.searchsorted(action.ex_date.normalize())) - 1
            if not 0 <= position < len(previous) or not candidates[position]:
                continue
            if kind == SPLITS:
                expected[position] /= action.ratio
            elif action.kind != PENDING and 0 < action.amount < previous[position]:
                # Match adjustment_factors' cash adjustment relative to the
                # traded previous close, including on a day with a split.
                expected[position] *= 1 - action.amount / previous[position]
    return expected


class EquityBarQuality:
    """Apply the configured quality policy and summarize one public equity read."""

    def __init__(
        self, root: Path, market: str, symbol: str, sources: DataSources | None = None
    ) -> None:
        self.root = root
        self.market = market
        self.symbol = symbol
        self.sources = sources
        self.mode = os.environ.get("OHLRYN_EQUITY_QUALITY", "quarantine")
        if self.mode not in {"quarantine", "warn", "reject", "off"}:
            raise EquityStoreError("OHLRYN_EQUITY_QUALITY must be quarantine, warn, reject, or off")
        self.counts: Counter[tuple[str, str]] = Counter()

    def _findings(self, bars: pd.DataFrame, timeframe: str) -> dict[str, np.ndarray]:
        prices = bars[[column for column in _PRICE_COLUMNS if column in bars]].to_numpy(
            dtype="float64", na_value=np.nan
        )
        valid = np.isfinite(prices) & (prices > 0)
        closes = bars["close"].to_numpy(dtype="float64", na_value=np.nan)
        at_placeholder = closes == _PLACEHOLDER_CLOSE
        repeated = at_placeholder[1:] & at_placeholder[:-1]
        # Mark both ends of each matching pair, including the first bar in a run.
        placeholders = np.zeros(len(bars), dtype=bool)
        placeholders[:-1] |= repeated
        placeholders[1:] |= repeated
        findings = {
            "nonpositive or nonfinite OHLC": ~valid.all(axis=1),
            "repeated placeholder raw close": placeholders,
        }
        if timeframe == "1d":
            current, previous = closes[1:], closes[:-1]
            usable = valid[1:, -1] & valid[:-1, -1] & ~(at_placeholder[1:] | at_placeholder[:-1])
            candidates = usable & _large_move(current, previous)
            if candidates.any():
                days = pd.DatetimeIndex(_utc(bars["date"])).normalize()
                try:
                    expected = _expected_closes(
                        self.root,
                        self.market,
                        self.symbol,
                        self.sources,
                        days,
                        previous,
                        candidates,
                    )
                except EquityStoreError:
                    # A raw reader can still report a move without readable action context.
                    # Adjusted readers enforce their ledger contract separately.
                    expected = previous
                findings["unexplained daily close move"] = np.r_[
                    False, candidates & _large_move(current, expected)
                ]
        return findings

    def filter(self, bars: pd.DataFrame, timeframe: str) -> pd.DataFrame:
        if self.mode == "off" or bars.empty:
            return bars
        order = None
        ordered = bars
        if not bars["date"].is_monotonic_increasing:
            order = bars["date"].reset_index(drop=True).sort_values(kind="stable").index.to_numpy()
            ordered = bars.iloc[order]
        excluded = np.zeros(len(bars), dtype=bool)
        for reason, flagged in self._findings(ordered, timeframe).items():
            count = int(flagged.sum())
            if not count:
                continue
            action = "rejected" if self.mode == "reject" else "warned"
            if self.mode == "quarantine" and reason != "unexplained daily close move":
                excluded |= flagged
                action = "quarantined"
            self.counts[(action, reason)] += count
            if logger.isEnabledFor(logging.DEBUG):
                logger.debug(
                    "equity data quality %s/%s %s %s %s at %s",
                    self.market,
                    self.symbol,
                    timeframe,
                    action,
                    reason,
                    ", ".join(
                        pd.Timestamp(date).isoformat() for date in ordered.loc[flagged, "date"]
                    ),
                )
        if self.mode == "reject" and self.counts:
            raise EquityStoreError(self._summary())
        if excluded.any():
            kept = ~excluded if order is None else np.sort(order[~excluded])
            return bars.iloc[kept].reset_index(drop=True)
        return bars

    def _summary(self) -> str:
        counts = ", ".join(
            f"{action} {reason}={count}" for (action, reason), count in self.counts.items()
        )
        return f"equity data quality {self.market}/{self.symbol}: {counts}"

    def log_summary(self) -> None:
        if self.counts:
            logger.warning("%s", self._summary())


def _actions_layer(source: str, path: Path, kind: str) -> pd.DataFrame:
    if kind == SPLITS:
        frame = _read_layer(path, ("ex_date", "ratio", "observed_at"))
        ratio = pd.to_numeric(frame["ratio"], errors="coerce")
        if not (np.isfinite(ratio) & (ratio > 0)).all():
            raise EquityStoreError(f"{path} has a split ratio that is not a positive number")
        frame["ratio"] = ratio.astype("float64")
    else:
        frame = _read_layer(path, ("ex_date", "kind", "amount", "observed_at"))
        frame["amount"] = pd.to_numeric(frame["amount"], errors="coerce").astype("float64")
        frame["kind"] = frame["kind"].astype("object")
        if (frame["amount"].isna() & (frame["kind"] != PENDING)).any():
            raise EquityStoreError(
                f"{path} has a dividend with no amount that is not a pending announcement"
            )
    for column in _DATE_COLUMNS:
        if column in frame.columns:
            frame[column] = _utc(frame[column])
    if frame["observed_at"].isna().any():
        raise EquityStoreError(f"{path} has a row with no observed_at")
    frame["withdrawn"] = (
        frame["withdrawn"].fillna(False).astype("bool") if "withdrawn" in frame.columns else False
    )
    frame["source"] = source
    return frame.sort_values(["ex_date", "observed_at"], kind="stable").reset_index(drop=True)


def _empty_actions(kind: str) -> pd.DataFrame:
    columns: dict[str, pd.Series] = {
        "ex_date": pd.Series(dtype="datetime64[ns, UTC]"),
        "observed_at": pd.Series(dtype="datetime64[ns, UTC]"),
        "source": pd.Series(dtype="object"),
        "withdrawn": pd.Series(dtype="bool"),
    }
    if kind == SPLITS:
        columns["ratio"] = pd.Series(dtype="float64")
    else:
        columns["kind"] = pd.Series(dtype="object")
        columns["amount"] = pd.Series(dtype="float64")
    return pd.DataFrame(columns)


def read_action_view(
    data_dir: Path,
    market: str,
    symbol: str,
    kind: str,
    sources: DataSources | None,
) -> tuple[pd.DataFrame, ViewReceipt]:
    """Every stored version of ``symbol``'s splits or dividends, merged by ex-date.

    An ex-date the main layer states is taken from it with all its versions;
    an ex-date it does not state is filled from the next layer that does.
    A run that names no ``sources`` reads the unlabeled file alone, as it did
    before sources had layers: a source directory another run downloaded into
    the same root is not its input.
    """

    if kind not in (SPLITS, DIVIDENDS):
        raise ValueError(f"{kind!r} is not a corporate action kind")
    root = Path(data_dir)
    main = sources.main(symbol, kind) if sources is not None else None
    found = layer_files(root, market, kind, symbol, main=main)
    if sources is None:
        found = [(source, path) for source, path in found if source == UNLABELED]
    if not found:
        return _empty_actions(kind), ViewReceipt(symbol, kind, main, ())
    layers = [(source, _actions_layer(source, path, kind)) for source, path in found]
    compare = (
        _stated_difference("amount", "sum")
        if kind == DIVIDENDS
        else _stated_difference("ratio", "prod")
    )
    merged, overlaps, contributed = _merge_by_day(layers, "ex_date", compare)
    merged = merged.sort_values(["ex_date", "observed_at"], kind="stable").reset_index(drop=True)
    receipt = ViewReceipt(
        symbol,
        kind,
        main,
        tuple(
            LayerReceipt(source, _relative(path, root), _sha256(path), contributed[source])
            for source, path in found
        ),
        tuple(overlaps),
    )
    return merged, receipt


_EX_DAY: Final = pd.Timedelta(days=1)


def known_at(actions: pd.DataFrame, *, include_unattested: bool = False) -> pd.Series:
    """When each version of a corporate action became known.

    A version is known once it was observed. With ``include_unattested``, an
    event no one observed until after its ex-day -- history fetched after the
    fact -- has its first version known from its ex-date instead; any later
    correction of it is still known only once it was observed. An event is an
    ex-date: if any dividend of that date was observed in time, none of that
    date's versions is moved earlier, which can only make a read later.
    """

    known = actions["observed_at"]
    if not include_unattested or actions.empty:
        return known
    day = actions["ex_date"].dt.normalize()
    first = actions.groupby(day)["observed_at"].transform("min")
    backfilled = (first >= day + _EX_DAY) & (actions["observed_at"] == first)
    return known.where(~backfilled, day)


def latest_versions(
    actions: pd.DataFrame,
    *,
    as_of: datetime | None = None,
    include_unattested: bool = False,
) -> pd.DataFrame:
    """Each corporate action as most recently stated, optionally as of a moment.

    Visibility is ``known_at``'s. Per event the latest visible version wins,
    an event whose latest version withdraws it is gone, and a dividend stated
    with an amount supersedes a pending announcement of the same ex-date.
    """

    if actions.empty:
        return actions.copy()
    visible = actions
    if as_of is not None:
        cutoff = pd.Timestamp(require_utc_datetime(as_of, "corporate action read as_of"))
        visible = actions.loc[known_at(actions, include_unattested=include_unattested) <= cutoff]
    keys = ["ex_date", "kind"] if "kind" in visible.columns else ["ex_date"]
    latest = visible.sort_values([*keys, "observed_at"], kind="stable").drop_duplicates(
        keys, keep="last"
    )
    if "withdrawn" in latest.columns:
        latest = latest.loc[~latest["withdrawn"].astype("bool")]
    if "kind" in latest.columns:
        stated = set(latest.loc[latest["kind"] != PENDING, "ex_date"])
        latest = latest.loc[(latest["kind"] != PENDING) | ~latest["ex_date"].isin(stated)]
    return latest.sort_values(keys, kind="stable").reset_index(drop=True)


def adjustment_factors(
    dates: pd.Series,
    closes: pd.Series,
    splits: pd.DataFrame,
    dividends: pd.DataFrame,
) -> np.ndarray:
    """The back-adjustment factor of every bar, from the current action ledger.

    A dividend's factor is taken against the raw close of the last bar before
    its ex-date, so an ex-date that falls on a closed day still applies. One
    that precedes every bar, or has no amount yet, adjusts nothing. Neither
    does an action announced for after the last bar: the prices have not gone
    ex yet, and the close before its ex-date is not known.
    """

    # Compared as dates: a bar and an ex-date name a session, whatever instant
    # of the day either was stamped at.
    stamps = pd.DatetimeIndex(_utc(dates)).normalize().tz_convert(None).as_unit("ns").to_numpy()
    raw = closes.to_numpy(dtype="float64")
    factor = np.ones(len(stamps))
    if not len(stamps):
        return factor
    last = stamps[-1]
    for split in latest_versions(splits).itertuples(index=False):
        ex_date = _session_day(split.ex_date)
        if ex_date > last:
            continue
        factor[stamps < ex_date] /= float(split.ratio)
    current = latest_versions(dividends)
    if not current.empty:
        current = current.loc[(current["kind"] != PENDING) & (current["amount"] > 0)]
    for dividend in current.itertuples(index=False):
        ex_date = _session_day(dividend.ex_date)
        position = int(np.searchsorted(stamps, ex_date))
        if position == 0 or ex_date > last:
            continue
        previous = raw[position - 1]
        if not math.isfinite(previous) or previous <= 0:
            raise EquityStoreError(
                f"the bar before the {pd.Timestamp(dividend.ex_date).date()} dividend has no "
                "usable close"
            )
        ratio = 1.0 - float(dividend.amount) / previous
        if ratio <= 0:
            raise EquityStoreError(
                f"the {pd.Timestamp(dividend.ex_date).date()} dividend of {dividend.amount} is "
                f"not below the previous close {previous}"
            )
        factor[stamps < ex_date] *= ratio
    return factor


def _session_day(value: object) -> np.datetime64:
    stamp = pd.Timestamp(value)  # type: ignore[arg-type]
    stamp = stamp.tz_localize("UTC") if stamp.tzinfo is None else stamp.tz_convert("UTC")
    return np.datetime64(stamp.normalize().tz_convert(None), "ns")


def _stored_factors(view: pd.DataFrame) -> tuple[np.ndarray, str]:
    if "adjusted_close" not in view.columns or view["adjusted_close"].isna().all():
        return np.ones(len(view)), "none"
    if view["adjusted_close"].isna().any():
        sources = sorted(set(view.loc[view["adjusted_close"].isna(), "source"].astype(str)))
        raise EquityStoreError(
            f"rows from {', '.join(sources)} have no adjusted_close and no corporate action "
            "ledger adjusts them, so the view would mix adjusted and raw prices"
        )
    adjusted = pd.to_numeric(view["adjusted_close"], errors="coerce").to_numpy(dtype="float64")
    close = view["close"].to_numpy(dtype="float64")
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(close != 0, adjusted / close, np.nan), "stored"


def _held_ledger(root: Path, market: str, symbol: str, sources: DataSources) -> dict[str, bool]:
    """Whether each action kind's main source holds a ledger file for ``symbol``."""

    held = {}
    for kind in (SPLITS, DIVIDENDS):
        main = sources.main(symbol, kind)
        held[kind] = main is not None and source_file(root, main, market, kind, symbol).is_file()
    return held


def daily_factors(
    data_dir: Path,
    market: str,
    symbol: str,
    sources: DataSources,
    daily: pd.DataFrame,
) -> tuple[np.ndarray, str, tuple[ViewReceipt, ...]]:
    """How the daily view is adjusted: from the ledger, from stored values, or not at all."""

    root = Path(data_dir)
    held = _held_ledger(root, market, symbol, sources)
    if held[SPLITS] != held[DIVIDENDS]:
        have, lack = (SPLITS, DIVIDENDS) if held[SPLITS] else (DIVIDENDS, SPLITS)
        raise EquityStoreError(
            f"{symbol}: the main {have} source holds a ledger and the main {lack} source does "
            f"not ({sources.main(symbol, lack)}), so the adjustment would leave out every "
            f"{lack[:-1]}; download both, or name a main source that holds both"
        )
    if not held[SPLITS]:
        factors, mode = _stored_factors(daily)
        return factors, mode, ()
    splits, splits_receipt = read_action_view(root, market, symbol, SPLITS, sources)
    dividends, dividends_receipt = read_action_view(root, market, symbol, DIVIDENDS, sources)
    factors = adjustment_factors(daily["date"], daily["close"], splits, dividends)
    return factors, "ledger", (splits_receipt, dividends_receipt)


def _refuse_actions_past_daily(
    root: Path,
    market: str,
    symbol: str,
    sources: DataSources,
    daily: pd.DataFrame,
    intraday: pd.DataFrame,
    end: datetime,
) -> None:
    """Refuse intraday bars a run reads past the daily bars across a corporate action.

    Their factor is carried from the last daily bar, which has not gone ex yet;
    raw prices from both sides of the action would be joined at one factor.
    Only actions that adjust prices count: a pending dividend adjusts nothing.
    """

    last_daily = daily["date"].dt.normalize().max()
    read = intraday.loc[intraday["date"] <= pd.Timestamp(end), "date"]
    if read.empty:
        return
    last_intraday = session_days(read, market).max()
    if last_intraday <= last_daily:
        return
    for kind in (SPLITS, DIVIDENDS):
        actions, _receipt = read_action_view(root, market, symbol, kind, sources)
        actions = latest_versions(actions)
        if kind == DIVIDENDS and not actions.empty:
            actions = actions.loc[(actions["kind"] != PENDING) & (actions["amount"] > 0)]
        days = actions["ex_date"].dt.normalize()
        between = actions.loc[(days > last_daily) & (days <= last_intraday)]
        if not between.empty:
            raise EquityStoreError(
                f"{symbol}: intraday bars run to {last_intraday.date()} past the daily bars "
                f"({last_daily.date()}) across a {kind[:-1]} on "
                f"{between['ex_date'].min().date()}; refresh the daily bars first"
            )


def load_adjusted_bars(
    data_dir: Path,
    market: str,
    symbol: str,
    timeframe: str,
    sources: DataSources,
    *,
    start: datetime,
    end: datetime,
    with_raw_close: bool = False,
) -> tuple[pd.DataFrame, ViewReceipt]:
    """The adjusted OHLCV a run walks for ``symbol``, and the receipt of what built it.

    Intraday bars take the factor of their calendar date from the daily view,
    which is where the ledger's previous closes come from. ``with_raw_close``
    keeps the close as traded under ``raw_close``: the factor of a bar folds in
    every later ex-date the store holds, so a level such as a yield is read
    from the raw close, not the adjusted one.
    """

    root = Path(data_dir)
    quality = EquityBarQuality(root, market, symbol, sources)
    view, receipt = read_bar_view(root, market, symbol, timeframe, sources, quality=quality)
    columns = [*_BAR_COLUMNS, "raw_close"] if with_raw_close else list(_BAR_COLUMNS)
    if view.empty:
        quality.log_summary()
        return pd.DataFrame(columns=columns), receipt
    inputs: tuple[ViewReceipt, ...]
    if timeframe == "1d":
        quality.log_summary()
        factors, mode, inputs = daily_factors(root, market, symbol, sources, view)
    else:
        daily, daily_receipt = read_bar_view(root, market, symbol, "1d", sources, quality=quality)
        quality.log_summary()
        if daily.empty:
            if any(_held_ledger(root, market, symbol, sources).values()):
                raise EquityStoreError(
                    f"{symbol}: a corporate action ledger is held but no daily bars are, so "
                    f"its {timeframe} bars cannot be adjusted against a previous close"
                )
            factors, mode = _stored_factors(view)
            inputs = ()
        else:
            by_day, mode, ledger = daily_factors(root, market, symbol, sources, daily)
            if mode == "ledger":
                _refuse_actions_past_daily(root, market, symbol, sources, daily, view, end)
            lookup = pd.Series(by_day, index=daily["date"].dt.normalize().to_numpy())
            factors = (
                pd.Series(session_days(view["date"], market).map(lookup), index=view.index)
                .ffill()
                .bfill()
                .to_numpy(dtype="float64")
            )
            inputs = (daily_receipt, *ledger)
    adjusted = view.copy()
    adjusted["raw_close"] = adjusted["close"].to_numpy(dtype="float64")
    for column in ("open", "high", "low", "close"):
        adjusted[column] = adjusted[column].to_numpy(dtype="float64") * factors
    window = (adjusted["date"] >= pd.Timestamp(start)) & (adjusted["date"] <= pd.Timestamp(end))
    adjusted = adjusted.loc[window, columns].reset_index(drop=True)
    return adjusted, ViewReceipt(
        receipt.symbol,
        receipt.segment,
        receipt.main,
        receipt.layers,
        receipt.overlaps,
        mode,
        inputs,
    )


def bar_date_bounds(
    data_dir: Path, market: str, symbol: str, timeframe: str, sources: DataSources
) -> tuple[datetime, datetime] | None:
    """The first and last date any layer of the view holds, or None when none does."""

    main = sources.main(symbol, BARS, timeframe)
    firsts, lasts = [], []
    for _source, path in layer_files(Path(data_dir), market, timeframe, symbol, main=main):
        dates = _utc(pd.read_parquet(path, columns=["date"])["date"])
        if dates.empty:
            continue
        firsts.append(dates.min())
        lasts.append(dates.max())
    if not firsts:
        return None
    return min(firsts).to_pydatetime(), max(lasts).to_pydatetime()


@dataclass(frozen=True, eq=False)
class DividendHistory:
    """Every stored version of one symbol's cash dividends, merged across sources.

    ``versions`` keeps each version a source stated, with the ``source`` it came
    from; ``visible_through`` is the point-in-time read a strategy decides on.

    ``unbounded`` marks a history handed to a strategy while no candle was
    being decided on -- a whole-frame analysis pass. Its latest values would be
    the future to most of the rows it is computed for, so ``current`` refuses
    and the strategy names the moment of each read with ``visible_through``.
    """

    symbol: str
    versions: pd.DataFrame
    unbounded: bool = False
    #: How a history handed to a strategy was asked to be read, which its own
    #: reads then follow unless told otherwise.
    include_unattested: bool = False

    def current(self) -> pd.DataFrame:
        """Each dividend as most recently stated among the versions held."""

        if self.unbounded:
            raise ValueError(
                f"dividends for {self.symbol} were read outside any candle's decision, so "
                "their latest values may lie after the rows they are used for; read them "
                "as of each row's moment with visible_through(as_of)"
            )
        return latest_versions(self.versions)

    def visible_through(
        self, as_of: datetime, *, include_unattested: bool | None = None
    ) -> pd.DataFrame:
        """The dividends as they were known at ``as_of``.

        Without ``include_unattested`` only versions observed by ``as_of`` are
        known, which is honest for history kept as it happened and hides
        history fetched afterwards. With it, an event first observed after its
        ex-day counts as known from that ex-date -- the reading a backtest over
        vendor history needs, with the vendor's word as the evidence -- while a
        later correction is still known only once it was observed.
        """

        if include_unattested is None:
            include_unattested = self.include_unattested
        return latest_versions(self.versions, as_of=as_of, include_unattested=include_unattested)

    def known_by(
        self, as_of: datetime | None, *, include_unattested: bool = False
    ) -> DividendHistory:
        """Only the versions known at ``as_of``, each with the ``known_at`` it became known.

        What a strategy is handed: nothing in it was unknown at the moment it
        decides. ``None`` -- no candle is being decided on -- keeps every
        version and returns an ``unbounded`` history, which answers only reads
        that name their own moment.
        """

        known = known_at(self.versions, include_unattested=include_unattested)
        versions = self.versions.assign(known_at=known)
        if as_of is not None:
            cutoff = pd.Timestamp(require_utc_datetime(as_of, "dividend read as_of"))
            versions = versions.loc[known <= cutoff]
        return DividendHistory(
            self.symbol,
            versions.reset_index(drop=True),
            unbounded=as_of is None,
            include_unattested=include_unattested,
        )


def load_dividend_history(
    data_dir: Path, market: str, symbol: str, sources: DataSources | None
) -> tuple[DividendHistory, ViewReceipt]:
    """``symbol``'s dividends merged across every layer, main source first."""

    versions, receipt = read_action_view(Path(data_dir), market, symbol, DIVIDENDS, sources)
    return DividendHistory(symbol, versions), receipt


__all__ = [
    "BARS",
    "DIVIDENDS",
    "LEGACY_ROOT",
    "OVERLAP_CLOSE_TOLERANCE",
    "PENDING",
    "SOURCE_KINDS",
    "SPLITS",
    "UNLABELED",
    "DataSources",
    "DividendHistory",
    "EquityStoreError",
    "LayerReceipt",
    "OverlapReceipt",
    "ViewReceipt",
    "adjustment_factors",
    "bar_date_bounds",
    "daily_factors",
    "is_ticker",
    "known_at",
    "latest_versions",
    "layer_files",
    "load_adjusted_bars",
    "load_dividend_history",
    "parse_data_sources",
    "read_action_view",
    "read_bar_view",
    "source_file",
    "source_name",
    "unlabeled_file",
]
