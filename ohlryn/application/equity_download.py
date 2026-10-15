"""``ohlryn download`` for the keyed US equity vendors.

A vendor's symbols are read one after another: the requests are few per
symbol, a vendor counts them per key, and the key's budget is shared with
whatever else uses it. Each symbol is built and checked whole before it is
written, so a failure leaves that symbol's stored layer exactly as it was.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from ohlryn.acquisition.credentials import SourceKey, resolve_source_key
from ohlryn.acquisition.equity_sources import EquityUpdate, publish_updates
from ohlryn.acquisition.errors import AcquisitionError
from ohlryn.application.root import OhlrynRootError, resolve_ohlryn_root


@dataclass(frozen=True)
class EquityRequest:
    source: str
    symbols: tuple[str, ...]
    data_dir: Path
    full: bool = False


def _preparer(source: str) -> Callable[..., EquityUpdate]:
    if source == "eodhd":
        from ohlryn.acquisition.eodhd import prepare_eodhd_update

        return prepare_eodhd_update
    if source == "massive":
        from ohlryn.acquisition.massive import prepare_massive_update

        return prepare_massive_update
    raise AcquisitionError(f"no US equity downloader for {source!r}")


def prepare_symbols(
    request: EquityRequest,
    *,
    key: SourceKey,
    report: Callable[[str], None] = print,
    **options: Any,
) -> tuple[list[EquityUpdate], dict[str, str]]:
    """Build every symbol's update; return those built and why the others were not."""

    prepare = _preparer(request.source)
    built: list[EquityUpdate] = []
    failed: dict[str, str] = {}
    for symbol in request.symbols:
        try:
            update = prepare(
                symbol, data_dir=request.data_dir, key=key, full=request.full, **options
            )
        except (AcquisitionError, ValueError, KeyError, TypeError) as exc:
            # One symbol's failure, whatever raised it, is that symbol's alone.
            failed[symbol] = key.redact(str(exc))
            report(f"  {request.source} {symbol}: failed -- {failed[symbol]}")
            continue
        actions = f"{len(update.splits)} split and {len(update.dividends)} dividend versions"
        shorter = "".join(
            f", {len(frame)} {timeframe} bars" for timeframe, frame in update.intraday.items()
        )
        if update.bars is None:
            report(f"  {request.source} {symbol}: {actions}{shorter}")
        else:
            first, last = update.bars["date"].min().date(), update.bars["date"].max().date()
            report(
                f"  {request.source} {symbol}: {len(update.bars)} bars {first}..{last}, "
                f"{actions}, adjustment checked on {update.checked_rows} rows "
                f"(largest gap {update.worst_adjustment_gap:.4%}){shorter}"
            )
        for note in update.notes:
            report(f"    note: {note}")
        built.append(update)
    return built, failed


def run_equity_download(args: argparse.Namespace) -> int:
    """Download explicit symbols from one equity vendor; 0 all, 1 some, 2 none written."""

    symbols: Sequence[str] = tuple(dict.fromkeys(args.pair or ()))
    if not symbols:
        print(f"download error: --source {args.source} needs --pair SYMBOL ...", file=sys.stderr)
        return 2
    # Options the candle downloaders read and an equity vendor would ignore;
    # a vendor of bars at several timeframes reads which and from when.
    bars_vendor = args.source in BAR_VENDORS
    for option in ("start", "end", "timeframe", "all", "config"):
        if bars_vendor and option in {"start", "timeframe"}:
            continue
        if getattr(args, option, None):
            print(
                f"download error: --{option} is not read by --source {args.source}, which "
                "refreshes each symbol's whole stored history",
                file=sys.stderr,
            )
            return 2
    try:
        data_dir = args.data if args.data is not None else resolve_ohlryn_root("local").data
        key = resolve_source_key(args.source)
    except (AcquisitionError, OhlrynRootError) as exc:
        print(f"download error: {exc}", file=sys.stderr)
        return 2
    print(f"{args.source}: {len(symbols)} symbols into {data_dir} (key from {key.origin})")
    request = EquityRequest(args.source, tuple(symbols), Path(data_dir), bool(args.full))
    options: dict[str, Any] = {}
    if bars_vendor and getattr(args, "start", None) and not getattr(args, "timeframe", None):
        print(
            "download error: --start bounds the bars a --timeframe asks for; the dividends "
            "and splits are always read whole",
            file=sys.stderr,
        )
        return 2
    if bars_vendor:
        try:
            options["timeframes"] = tuple(dict.fromkeys(getattr(args, "timeframe", None) or ()))
            start = getattr(args, "start", None)
            options["start"] = None if start is None else date.fromisoformat(start[:10])
        except ValueError as exc:
            print(f"download error: {exc}", file=sys.stderr)
            return 2
    built, failed = prepare_symbols(request, key=key, **options)
    written = 0
    for update in built:
        try:
            publish_updates([update], request.data_dir)
        except OSError as exc:
            failed[update.symbol] = f"could not be written: {exc}"
            continue
        written += 1
    print(f"{written} written, {len(failed)} failed")
    if failed:
        for symbol, reason in failed.items():
            print(f"failed {symbol}: {reason}", file=sys.stderr)
    return 0 if not failed else (1 if written else 2)


#: Vendors that state bars at timeframes a download names (``--timeframe``).
BAR_VENDORS = frozenset({"massive"})

__all__ = ["BAR_VENDORS", "EquityRequest", "prepare_symbols", "run_equity_download"]
