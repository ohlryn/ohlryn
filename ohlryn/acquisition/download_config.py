"""Translate authored strategy documents into explicit acquisition batches.

No strategy imports or local candle discovery: a fresh machine must be able to
prepare inputs before it can build a resolved backtest specification.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from ohlryn.acquisition.errors import AcquisitionError
from ohlryn.application.root import resolve_ohlryn_root
from ohlryn.backtest.spec import _coerce_instrument
from ohlryn.config import resolve_backtest_document
from ohlryn.strategy_data import strategy_data_requirements
from ohlryn.timeframes import parse_timeframe


@dataclass(frozen=True)
class DownloadBatch:
    source: str
    venue: str
    pairs: tuple[str, ...]
    timeframes: tuple[str, ...]
    start: str
    end: str | None
    data_dir: Path
    funding: bool


def config_batches(
    args: Any,
    *,
    policy: Any,
    unclassified: Callable[[str, Path, tuple[str, ...]], tuple[str, ...]] | None = None,
) -> list[DownloadBatch]:
    """CLI fields override matching document fields, with stable de-duplication.

    A selector-only strategy's pairs are the venue's whole history, some of it
    delisted before any classification was preserved. Its backtest refuses a
    local candle it cannot classify, so ``unclassified(venue, root, pairs)``
    names those to leave out. A list the document or ``--pair`` states, and
    ``--all``, are asked for as stated.
    """
    batches: list[DownloadBatch] = []
    roots: set[Path] = set()
    universes: dict[tuple[str, str, str], tuple[str, ...]] = {}

    def all_pairs(source: str, market: str, quote: str) -> tuple[str, ...]:
        if source != "binance":
            raise AcquisitionError(f"--all historical discovery supports binance; got {source!r}")
        from ohlryn.acquisition.binance._universe import historical_binance_pairs

        key = (source, market, quote)
        if key not in universes:
            universes[key] = historical_binance_pairs(
                market_type=market, quote=quote, policy=policy
            )
        return universes[key]

    if not args.config:
        if not args.timeframe:
            raise AcquisitionError("--all requires --timeframe or --config")
        source = args.source or "binance"
        return [
            DownloadBatch(
                source,
                args.venue or source,
                all_pairs(source, args.market_type or "perpetual", args.quote or "USDT"),
                tuple(args.timeframe),
                args.start or "2017-01-01",
                args.end,
                args.data if args.data is not None else resolve_ohlryn_root("local").data,
                bool(args.funding),
            )
        ]
    for path in args.config:
        try:
            document = resolve_backtest_document(path).document
            data = document.get("data", {})
            if not isinstance(data, dict):
                raise ValueError("data must be an object")
            root = (
                args.data
                if args.data is not None
                else resolve_ohlryn_root("local", anchor=path).data
            )
            roots.add(root.resolve())
            if len(roots) > 1:
                raise ValueError("data roots conflict; use --data")
            for strategy in document["strategies"]:
                if not isinstance(strategy, dict):
                    raise ValueError("strategies item must be an object")
                declared_source = strategy.get("data", data)
                if not isinstance(declared_source, dict):
                    raise ValueError("strategy data must be an object")
                requirements = strategy_data_requirements(strategy)
                for signal in requirements.candle_inputs:
                    if signal.market_type:
                        since = args.start or data.get("start")
                        if since:
                            begin = datetime.fromisoformat(since)
                            since = (
                                begin
                                - signal.required_history_bars * parse_timeframe(signal.timeframe)
                            ).strftime("%Y-%m-%dT%H:%M:%SZ")
                        batches.append(
                            DownloadBatch(
                                signal.exchange,
                                signal.exchange,
                                signal.symbols,
                                (signal.timeframe,),
                                since or "2017-01-01",
                                args.end or data.get("end"),
                                root,
                                False,
                            )
                        )
                if args.source is None and declared_source.get("exchange") == "us":
                    # A stock strategy's data is the config-data plan's, read from
                    # the equity vendors its data.sources names.
                    continue
                source = args.source or declared_source.get("exchange", "binance")
                if source not in {"binance", "bybit", "okx", "hyperliquid"}:
                    raise ValueError(f"data.exchange {source!r} has no candle downloader")
                venue = args.venue or source
                timeframes = tuple(args.timeframe or requirements.stored_timeframes)
                declared = args.pair or strategy.get("instruments", document.get("instruments"))
                selector = (strategy.get("live") or {}).get("instrument_universe")
                if args.all or (declared is None and selector is not None):
                    if declared:
                        instruments = [
                            _coerce_instrument(item, "instruments item") for item in declared
                        ]
                        identities = {
                            (item.instrument_type.value, item.settlement_currency)
                            for item in instruments
                        }
                    elif selector is not None:
                        from ohlryn.backtest.universe import selector_quote

                        identities = {("perpetual", selector_quote(selector))}
                    else:
                        identities = {
                            (
                                "perpetual",
                                document.get("account", {}).get("settlement_currency", "USDT"),
                            )
                        }
                    pairs = tuple(
                        sorted(
                            {
                                pair
                                for market, quote in identities
                                for pair in all_pairs(
                                    source, args.market_type or market, args.quote or quote
                                )
                            }
                        )
                    )
                    if not args.all and unclassified is not None:
                        # The evidence classifies perpetuals; a selector widened
                        # to spot with --market-type has nothing to ask it.
                        perpetuals = tuple(pair for pair in pairs if ":" in pair)
                        unknown = set(unclassified(venue, root, perpetuals))
                        pairs = tuple(pair for pair in pairs if pair not in unknown)
                else:
                    if not isinstance(declared, list) or not declared:
                        raise ValueError(
                            "strategy instruments must be non-empty; "
                            "use --all for an exchange universe"
                        )
                    pairs = tuple(
                        dict.fromkeys(
                            _coerce_instrument(item, "instruments item").id for item in declared
                        )
                    )
                costs = strategy.get("cost_model", document.get("cost_model", {}))
                if not isinstance(costs, dict):
                    raise ValueError("cost_model must be an object")
                funding = args.funding
                if funding is None:
                    value = costs.get("funding", False)
                    funding = value.get("enabled", False) if isinstance(value, dict) else value
                    if type(funding) is not bool:
                        raise ValueError("cost_model.funding must be a boolean or enabled object")
                if not isinstance(venue, str) or Path(venue).name != venue or venue in {".", ".."}:
                    raise ValueError("venue must name one local source directory")
                start = args.start or data.get("start", "2017-01-01")
                end = args.end or data.get("end")
                if not isinstance(start, str) or (end is not None and not isinstance(end, str)):
                    raise ValueError("data.start/end must be date or UTC timestamp strings")
                batch = DownloadBatch(
                    source,
                    venue,
                    pairs,
                    timeframes,
                    start,
                    end,
                    root,
                    funding,
                )
                if batch not in batches:
                    batches.append(batch)
        except (ValueError, OSError) as exc:
            raise AcquisitionError(f"config {path}: {exc}") from exc
    if not batches:
        raise AcquisitionError("config contains no download requests")
    # Merge overlapping strategies without cross-producting unrelated inputs.
    requests: dict[tuple, tuple[list[str], bool]] = {}
    for batch in batches:
        for pair in batch.pairs:
            key = (batch.source, batch.venue, pair, batch.start, batch.end, batch.data_dir)
            merged_timeframes, funded = requests.setdefault(key, ([], False))
            for timeframe in batch.timeframes:
                if timeframe not in merged_timeframes:
                    merged_timeframes.append(timeframe)
            requests[key] = (merged_timeframes, funded or batch.funding)
    groups: dict[tuple, list[str]] = {}
    for (source, venue, pair, start, end, root), (merged_timeframes, funded) in requests.items():
        groups.setdefault(
            (source, venue, tuple(merged_timeframes), start, end, root, funded), []
        ).append(pair)
    return [
        DownloadBatch(source, venue, tuple(pairs), tfs, start, end, root, funded)
        for (source, venue, tfs, start, end, root, funded), pairs in groups.items()
    ]
