"""Resolve perpetual selectors against local historical candle identities.

Discovery reads local names and preserved metadata, never price/volume or today's
exchange registry. Explicit run registries remain fixed snapshots. No acquisition
or live imports belong here.
"""

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ohlryn.backtest.data_paths import resolve_data_file
from ohlryn.backtest.schedule_contract import EngineAssemblyError
from ohlryn.backtest.spec import InstrumentSpec, SpecValidationError, _coerce_instrument
from ohlryn.instrument_classification import parse_asset_classes, read_universe_classifications
from ohlryn.strategy_data import strategy_data_requirements


def selector_quote(value: object) -> str:
    if not isinstance(value, Mapping):
        raise EngineAssemblyError("strategy instrument_universe must be an object")
    allowed = {"source", "quote", "contract", "status", "refresh_interval_seconds", "asset_classes"}
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise EngineAssemblyError(f"unknown strategy instrument_universe field: {unknown[0]}")
    for field, required in {
        "source": "exchange",
        "contract": "perpetual",
        "status": "trading",
    }.items():
        if value.get(field) != required:
            raise EngineAssemblyError(f"strategy instrument_universe {field} must be {required!r}")
    quote = value.get("quote")
    if type(quote) is not str or not quote.strip():
        raise EngineAssemblyError("strategy instrument_universe quote must be non-empty")
    refresh = value.get("refresh_interval_seconds")
    if type(refresh) is not int or refresh < 1:
        raise EngineAssemblyError(
            "strategy instrument_universe refresh_interval_seconds must be positive"
        )
    try:
        parse_asset_classes(value.get("asset_classes", ["crypto"]))
    except ValueError as exc:
        raise EngineAssemblyError(str(exc)) from exc
    return quote


def resolve_historical_universe(
    value: object, instruments: tuple[InstrumentSpec, ...]
) -> list[str]:
    quote = selector_quote(value)
    selected = sorted(
        item.id
        for item in instruments
        if item.instrument_type.value == "perpetual"
        and item.settlement_currency == quote
        and _quote_of(item.id) == quote
    )
    if not selected:
        raise EngineAssemblyError(
            "strategy instrument_universe matched no instruments in the backtest registry"
        )
    return selected


def _quote_of(instrument_id: str) -> str | None:
    _base, separator, remainder = instrument_id.partition("/")
    quote, colon, settlement = remainder.partition(":")
    return quote if separator and colon and quote == settlement else None


def discover_universes(
    document: Mapping[str, Any], data_dir: Path
) -> tuple[list[str], dict[str, Any]]:
    """Return a deterministic registry union and per-strategy discovery receipts."""
    registry: set[str] = set()
    receipts: dict[str, Any] = {}
    for index, strategy in enumerate(document["strategies"]):
        if not isinstance(strategy, Mapping) or "instruments" in strategy:
            continue
        live = strategy.get("live")
        if not isinstance(live, Mapping) or "instrument_universe" not in live:
            continue
        label = f"strategies[{index}] live.instrument_universe"
        try:
            quote = selector_quote(live["instrument_universe"])
            asset_classes = parse_asset_classes(
                live["instrument_universe"].get("asset_classes", ["crypto"])
            )
            source = strategy.get("data", document.get("data", {}))
            exchange = source.get("exchange") if isinstance(source, Mapping) else None
            if type(exchange) is not str or not exchange.strip():
                raise SpecValidationError("data.exchange must be non-empty")
            exchange = exchange.strip()
            if Path(exchange).name != exchange or exchange in {".", ".."}:
                raise SpecValidationError("data.exchange must name one local source directory")
            if exchange == "us":
                raise SpecValidationError("data.exchange 'us' does not store perpetual candles")
            requirements = strategy_data_requirements(strategy)
            timeframe = requirements.primary_timeframe
            folder = data_dir.resolve() / exchange / "futures"
            tail = f"-{timeframe}-futures.feather"
            files: dict[str, list[str]] = {}
            classes, classification = read_universe_classifications(
                data_dir=data_dir.resolve(), venue=exchange
            )
            unknown: list[str] = []
            excluded: list[str] = []
            for path in sorted(folder.glob(f"*{tail}")):
                if not path.is_file():
                    continue
                identity = path.name[: -len(tail)]
                parts = identity.rsplit("_", 2)
                if len(parts) != 3:
                    raise SpecValidationError(f"ambiguous candle filename: {path}")
                base, named_quote, settlement = parts
                # Other quotes are other inputs, but a matching quote must have
                # unambiguous canonical settlement metadata.
                if named_quote != quote:
                    continue
                instrument = _coerce_instrument(f"{base}/{named_quote}:{settlement}", label)
                canonical = resolve_data_file(
                    instrument.id,
                    timeframe,
                    data_dir=data_dir.resolve(),
                    exchange=exchange,
                    market_type="crypto",
                )
                if path != canonical:
                    raise SpecValidationError(f"ambiguous candle filename: {path}")
                product_class = classes.get(instrument.id)
                if product_class is None:
                    unknown.append(instrument.id)
                    continue
                if product_class not in asset_classes:
                    excluded.append(instrument.id)
                    continue
                inputs = [
                    resolve_data_file(
                        instrument.id,
                        tf,
                        data_dir=data_dir.resolve(),
                        exchange=exchange,
                        market_type="crypto",
                    )
                    for tf in sorted(requirements.stored_timeframes)
                ]
                if not all(candidate.is_file() for candidate in inputs):
                    raise SpecValidationError(
                        f"{instrument.id} missing required candle timeframe under {folder}"
                    )
                files[instrument.id] = [str(candidate) for candidate in inputs]
            if unknown:
                raise SpecValidationError(
                    f"unclassified local instruments ({len(unknown)}): {', '.join(unknown)}; "
                    "prepare public evidence with ohlryn download-universe-metadata "
                    "and import archived exchangeInfo or official announcements "
                    "(--announcements) for missing historical members; "
                    "explicit instruments remain available for an intentional fixed cohort"
                )
            if not files:
                raise SpecValidationError(
                    f"matched no local {quote} perpetual {timeframe} candles under {folder}"
                )
            registry.update(files)
            strategy_id = strategy.get("id")
            if type(strategy_id) is not str or not strategy_id.strip():
                raise SpecValidationError("strategy id must be non-empty")
            if strategy_id in receipts:
                raise SpecValidationError(f"duplicate strategy id: {strategy_id}")
            classification["instruments"] = {
                pair: classification["instruments"][pair]
                for pair in sorted(set(files) | set(excluded))
            }
            receipts[strategy_id] = {
                "basis": "local-asset-class-candle-files-v3",
                "asset_classes": list(asset_classes),
                "classification": classification,
                "excluded": excluded,
                "exchange": exchange,
                "quote": quote,
                "timeframe": timeframe,
                "files": files,
            }
        except (ValueError, OSError) as exc:
            raise SpecValidationError(f"{label}: {exc}") from exc
    return sorted(registry), receipts
