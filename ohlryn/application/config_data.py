"""``ohlryn download --config`` for what a strategy reads beyond exchange candles.

A config states what each strategy reads and, in ``data.sources``, which source
is main for each kind of data. This turns that into one plan: per symbol and
source, the layer to refresh -- the daily bars of every instrument and of every
symbol whose dividends a stock strategy declares, with the splits and dividends
that adjust them; the daily bars, splits and dividends of every symbol any
strategy declares as a signal input, from that input's own ``source``, whatever
market the strategy trades; and the published macro series the strategies
declare.

The plan is run as one unit. Every symbol and every series is read and checked
before anything is written, and one failure writes nothing: the inputs one
strategy reads must never be half refreshed. (The exchange candle download
writes what it got and exits 1; that is a different contract, and a config
carrying both kinds of strategy keeps it for its exchange strategies.)
"""

from __future__ import annotations

import re
import sys
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ohlryn.acquisition.credentials import SourceKey, resolve_source_key
from ohlryn.acquisition.errors import AcquisitionError
from ohlryn.application.root import resolve_ohlryn_root
from ohlryn.data.equity_store import BARS, DIVIDENDS, SPLITS, DataSources, parse_data_sources
from ohlryn.signal_inputs import SignalCandles
from ohlryn.strategy_data import StrategyDataRequirements, strategy_data_requirements

#: What each vendor states, by the kind a run names a main source for.
VENDOR_KINDS: Mapping[str, frozenset[str]] = {
    "eodhd": frozenset({BARS, SPLITS, DIVIDENDS}),
    "massive": frozenset({BARS, SPLITS, DIVIDENDS}),
}
#: The bar timeframes each vendor states; None for any minute, hour or day bar.
VENDOR_BAR_TIMEFRAMES: Mapping[str, frozenset[str] | None] = {
    "eodhd": frozenset({"1d"}),
    "massive": None,
}
_BAR_TIMEFRAME = re.compile(r"(?:[1-9][0-9]*[mh]|1d)\Z")
#: The stock market a stock config's ``data.exchange`` names.
STOCK_MARKET = "us"


class ConfigDataError(AcquisitionError):
    """A config's declared data cannot be planned or prepared."""

    def __init__(
        self,
        message: str,
        failed: Mapping[str, str] | None = None,
        causes: Mapping[str, Exception] | None = None,
    ) -> None:
        super().__init__(message)
        self.failed = dict(failed or {})
        #: The error behind each of ``failed``, for a caller that reads more than its text.
        self.causes = dict(causes or {})


@dataclass
class ConfigDataPlan:
    """What one or more configs read, by source, before anything is fetched."""

    data_dir: Path
    #: (source, symbol) -> the kinds that source is main for there.
    layers: dict[tuple[str, str], set[str]] = field(default_factory=dict)
    #: Declared macro series, as SOURCE:CODE:CADENCE.
    macro: list[str] = field(default_factory=list)
    #: How many strategies read exchange candles, which the candle download keeps.
    market_strategies: int = 0
    broker_symbols: set[str] = field(default_factory=set)

    @property
    def empty(self) -> bool:
        return not self.layers and not self.macro

    def sources(self) -> set[str]:
        keyed = {source for source, _symbol in self.layers}
        keyed.update(series.split(":", 1)[0].casefold() for series in self.macro)
        return keyed


def _instrument_ids(strategy: Mapping[str, Any]) -> list[str]:
    items = strategy.get("instruments") or []
    return [item if isinstance(item, str) else str(item["id"]) for item in items]


def plan_config_data(
    paths: Iterable[Path],
    *,
    data_dir: Path | None = None,
    resolve_document: Callable[[Path], Mapping[str, Any]] | None = None,
) -> ConfigDataPlan:
    """Plan the vendor layers and macro series every given config declares."""

    if resolve_document is None:
        from ohlryn.config import resolve_backtest_document

        def resolve_document(path: Path) -> Mapping[str, Any]:
            return resolve_backtest_document(path).document

    plan: ConfigDataPlan | None = None
    for path in paths:
        try:
            document = resolve_document(Path(path))
            root = (
                data_dir
                if data_dir is not None
                else resolve_ohlryn_root("local", anchor=Path(path)).data
            )
            if plan is None:
                plan = ConfigDataPlan(Path(root))
            elif Path(root).resolve() != plan.data_dir.resolve():
                raise ConfigDataError("data roots conflict; use --data")
            data = document.get("data") or {}
            sources = (
                parse_data_sources(data["sources"], label="data sources")
                if "sources" in data
                else None
            )
            for strategy in document.get("strategies") or []:
                requirements = strategy_data_requirements(strategy, label="strategy")
                for series in requirements.macro:
                    if series not in plan.macro:
                        plan.macro.append(series)
                # Whatever market the strategy trades: a perpetual run on US
                # fund closes needs them downloaded as much as a stock run does.
                _plan_signal_inputs(plan, strategy, requirements)
                exchange = (strategy.get("data") or data).get("exchange")
                if exchange != STOCK_MARKET:
                    plan.market_strategies += 1
                    continue
                _plan_stock_strategy(plan, strategy, requirements, sources)
        except (ValueError, KeyError, TypeError) as exc:
            raise ConfigDataError(f"config {path}: {exc}") from exc
    if plan is None:
        raise ConfigDataError("no config was given")
    return plan


def _plan_stock_strategy(
    plan: ConfigDataPlan,
    strategy: Mapping[str, Any],
    requirements: StrategyDataRequirements,
    sources: DataSources | None,
) -> None:
    label = f"strategy {strategy.get('id')!r}"
    traded = _instrument_ids(strategy)
    if not traded and not requirements.dividends:
        return
    if sources is None:
        raise ConfigDataError(
            f"{label} reads US stocks and the config names no data.sources, so there is no "
            "source to download them from"
        )
    # Every traded symbol at every timeframe the strategy reads -- and its daily
    # bars, which shorter ones take their adjustment from -- and every symbol
    # whose dividends are read: its bars, and the splits and dividends that
    # adjust them.
    timeframes = dict.fromkeys(["1d", *requirements.timeframes])
    for symbol in dict.fromkeys([*traded, *requirements.dividends]):
        bar_timeframes = timeframes if symbol in traded else {"1d": None}
        for timeframe in bar_timeframes:
            main = sources.main(symbol, BARS, timeframe)
            if main is None:
                raise ConfigDataError(
                    f"{label}: no main source is named for {symbol}'s {timeframe} bars"
                )
            _require_vendor(label, symbol, main, BARS)
            stated = VENDOR_BAR_TIMEFRAMES[main]
            if (stated is not None and timeframe not in stated) or not _BAR_TIMEFRAME.fullmatch(
                timeframe
            ):
                raise ConfigDataError(f"{label}: {main} states no {timeframe} bars for {symbol}")
            plan.layers.setdefault((main, symbol), set()).add(f"{BARS}:{timeframe}")
        for kind in (SPLITS, DIVIDENDS):
            main = sources.main(symbol, kind)
            if main is None:
                if kind == DIVIDENDS and symbol in requirements.dividends:
                    raise ConfigDataError(
                        f"{label} reads {symbol}'s dividends and no main dividend source is "
                        "named for it"
                    )
                continue
            _require_vendor(label, symbol, main, kind)
            plan.layers.setdefault((main, symbol), set()).add(kind)


def _plan_signal_inputs(
    plan: ConfigDataPlan, strategy: Mapping[str, Any], requirements: StrategyDataRequirements
) -> None:
    """Each signal symbol's bars, and the splits and dividends that adjust them, from its source.

    A signal input is read with its own ``source`` as main for all three, so
    that source's ledger is what adjusts the bars -- the same layers a stock
    symbol of that source is downloaded into.
    """

    label = f"strategy {strategy.get('id')!r}"
    for declared in requirements.signal_inputs:
        if declared.market_type:
            plan.market_strategies += 1
            continue
        if declared.id and declared.source == "kis":
            # The KIS bot keeps its own layer. Never send it to a keyed vendor.
            plan.broker_symbols.update(declared.symbols)
            continue
        stated = VENDOR_BAR_TIMEFRAMES.get(declared.source)
        for symbol in declared.symbols:
            _require_vendor(label, symbol, declared.source, BARS)
            if stated is not None and declared.timeframe not in stated:
                raise ConfigDataError(
                    f"{label}: {declared.source} states no {declared.timeframe} bars for "
                    f"signal input {symbol}"
                )
            layers = plan.layers.setdefault((declared.source, symbol), set())
            layers.add(f"{BARS}:{declared.timeframe}")
            layers.update(VENDOR_KINDS[declared.source] & {SPLITS, DIVIDENDS})


def signal_input_sources(
    inputs: Iterable[SignalCandles], base: DataSources | None = None
) -> DataSources | None:
    """``base`` with each stock signal symbol read from its input's ``source``, or ``base``.

    Where a symbol is both a signal input and named by ``data.sources`` the
    two agree (a config that says otherwise is refused at load), so the
    input's statement can stand for it.
    """

    symbols = {
        symbol: {BARS: declared.source, SPLITS: declared.source, DIVIDENDS: declared.source}
        for declared in inputs
        if declared.exchange == STOCK_MARKET
        for symbol in declared.symbols
    }
    if not symbols:
        return base
    if base is None:
        return DataSources({}, symbols)
    return DataSources(base.defaults, {**base.symbols, **symbols})


def _require_vendor(label: str, symbol: str, main: str, kind: str) -> None:
    if main not in VENDOR_KINDS:
        raise ConfigDataError(
            f"{label}: {symbol}'s main {kind} source {main!r} is not one a download "
            f"reads ({', '.join(sorted(VENDOR_KINDS))}); a broker's history is kept by "
            "its bot's reference refresh"
        )
    if kind not in VENDOR_KINDS[main]:
        raise ConfigDataError(f"{label}: {main} states no {kind} for {symbol}")


def _preparer(source: str) -> Callable[..., Any]:
    from ohlryn.application.equity_download import _preparer as equity_preparer

    return equity_preparer(source)


def run_config_data(
    plan: ConfigDataPlan,
    *,
    full: bool = False,
    start: datetime | None = None,
    environ: Mapping[str, str] | None = None,
    report: Callable[[str], None] = print,
    preparers: Mapping[str, Callable[..., Any]] | None = None,
    fetch_macro: Callable[..., Any] | None = None,
    now: datetime | None = None,
) -> int:
    """Prepare everything the plan names, then write all of it or none; 0 or 2."""

    if plan.broker_symbols:
        from ohlryn.data.equity_store import source_file

        for symbol in sorted(plan.broker_symbols):
            path = source_file(plan.data_dir, "kis", STOCK_MARKET, "1d", symbol)
            status = "stored" if path.is_file() else "missing"
            report(f"kis {symbol} ({status}): maintained by the KIS bot's reference refresh")
    try:
        apply_config_data(
            plan,
            full=full,
            start=start,
            environ=environ,
            report=report,
            preparers=preparers,
            fetch_macro=fetch_macro,
            now=now,
        )
    except ConfigDataError as exc:
        for name, reason in exc.failed.items():
            print(f"failed {name}: {reason}", file=sys.stderr)
        print(f"download error: {exc}", file=sys.stderr)
        return 2
    return 0


def apply_config_data(
    plan: ConfigDataPlan,
    *,
    full: bool = False,
    start: datetime | None = None,
    environ: Mapping[str, str] | None = None,
    report: Callable[[str], None] = print,
    preparers: Mapping[str, Callable[..., Any]] | None = None,
    fetch_macro: Callable[..., Any] | None = None,
    now: datetime | None = None,
) -> None:
    """Prepare everything the plan names, then write all of it, or raise and write none.

    Writing is staged: every file is built before the first one is renamed into
    place (see ``publish_updates`` for what a failing rename can still leave).
    """

    from ohlryn.acquisition.equity_sources import publish_updates
    from ohlryn.acquisition.macro import (
        macro_destination,
        macro_resume_point,
        merge_macro_series,
        read_stored_series,
    )
    from ohlryn.data.macro import MacroSeries

    if plan.empty:
        return
    keys: dict[str, SourceKey] = {}
    try:
        for source in sorted(plan.sources()):
            keys[source] = resolve_source_key(source, environ=environ)
    except AcquisitionError as exc:
        raise ConfigDataError(str(exc)) from None
    for source in sorted(keys):
        report(f"{source}: key from {keys[source].origin}")

    failed: dict[str, str] = {}
    causes: dict[str, Exception] = {}
    updates = []
    for (source, symbol), kinds in sorted(plan.layers.items()):
        prepare = (preparers or {}).get(source) or _preparer(source)
        options: dict[str, Any] = {} if now is None else {"now": now}
        if VENDOR_BAR_TIMEFRAMES.get(source, frozenset()) is None:
            # A vendor of several timeframes is told which, and from when.
            options["timeframes"] = tuple(
                sorted(kind.split(":", 1)[1] for kind in kinds if kind.startswith(f"{BARS}:"))
            )
            options["start"] = None if start is None else start.date()
        try:
            update = prepare(symbol, data_dir=plan.data_dir, key=keys[source], full=full, **options)
        except (AcquisitionError, ValueError, KeyError, TypeError) as exc:
            failed[f"{source} {symbol}"] = keys[source].redact(str(exc))
            causes[f"{source} {symbol}"] = exc
            continue
        report(
            f"  {source} {symbol} ({', '.join(sorted(kinds))}): "
            f"{len(update.splits)} split and {len(update.dividends)} dividend versions"
            + ("" if update.bars is None else f", {len(update.bars)} 1d bars")
            + "".join(f", {len(frame)} {tf} bars" for tf, frame in update.intraday.items())
        )
        for note in update.notes:
            report(f"    note: {note}")
        updates.append(update)

    staged_macro = []
    for series_id in plan.macro:
        source, code, cadence = series_id.split(":")
        series = MacroSeries(source=source, code=code, cadence=cadence)
        key = keys[source.casefold()]
        destination = macro_destination(series, data_dir=plan.data_dir)
        try:
            stored = read_stored_series(series, data_dir=plan.data_dir)
            resume = macro_resume_point(
                stored, start or datetime(1900, 1, 1, tzinfo=UTC), incremental=not full
            )
            fetched = (fetch_macro or _fetch_fred)(series, key=key, start=resume)
            # Merged and validated here, so publishing has nothing left to refuse.
            merged = merge_macro_series([stored, merge_macro_series([fetched])])
        except (AcquisitionError, ValueError, KeyError, TypeError) as exc:
            failed[series_id] = key.redact(str(exc))
            continue
        report(f"  {series_id}: {len(fetched)} observations from {resume.date()}")
        if not destination.exists() or not merged.equals(stored):
            staged_macro.append((destination, merged, _write_parquet))

    if failed:
        raise ConfigDataError(
            f"nothing written: {len(failed)} of the config's inputs failed, and a config's "
            "inputs are written together or not at all",
            failed,
            causes,
        )
    publish_updates(updates, plan.data_dir, extra=staged_macro)
    written = [f"{len(updates)} layers"] if plan.layers else []
    written += [f"{len(staged_macro)} macro series"] if plan.macro else []
    report(f"{' and '.join(written)} written")


def _write_parquet(frame: Any, path: Path) -> None:
    frame.to_parquet(path, index=False, compression="zstd")


def _fetch_fred(series: Any, *, key: SourceKey, start: datetime) -> Any:
    from ohlryn.acquisition.fred import fetch_fred_observations
    from ohlryn.acquisition.transfer import TransferPolicy, open_client

    if series.source.casefold() != "fred":
        raise ConfigDataError(f"no macro downloader for {series.source}")
    key.guard_logs()
    policy = TransferPolicy()
    client = open_client(policy)
    try:
        return fetch_fred_observations(
            series, api_key=key.value, start=start, client=client, policy=policy
        )
    except AcquisitionError as exc:
        raise AcquisitionError(key.redact(str(exc))) from None
    finally:
        client.close()


__all__ = [
    "VENDOR_KINDS",
    "apply_config_data",
    "ConfigDataError",
    "ConfigDataPlan",
    "plan_config_data",
    "run_config_data",
]
