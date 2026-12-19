"""Plan and run bounded acquisition jobs without concurrent destination writers."""

from __future__ import annotations

import argparse
import signal
import sys
from collections.abc import Callable, Iterator
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Event, current_thread, main_thread
from typing import Any

from ohlryn.acquisition import AcquisitionError, TransferPolicy
from ohlryn.acquisition.control import AcquisitionCancelled, AcquisitionControl, acquisition_scope
from ohlryn.acquisition.download_config import DownloadBatch, config_batches
from ohlryn.acquisition.instruments import resolve_instrument_destination
from ohlryn.acquisition.series import resolve_series_destination
from ohlryn.acquisition.store import resolve_candle_destination
from ohlryn.application.root import OhlrynRootError, resolve_ohlryn_root


@dataclass
class DownloadJob:
    kind: str
    label: str
    destinations: frozenset[Path]
    action: Callable[[], Any]
    dependencies: set[int] = field(default_factory=set)


@dataclass(frozen=True)
class DownloadPlan:
    jobs: list[DownloadJob]
    #: Selector pairs left out: no classification evidence names their class.
    unclassified: tuple[str, ...] = ()


def plan_download(args: argparse.Namespace) -> DownloadPlan:
    from ohlryn import acquisition
    from ohlryn.acquisition import binance_interval
    from ohlryn.acquisition.binance import (
        BinanceMarket,
        SharedExchangeInfo,
        market_for_pair,
        unclassified_binance_pairs,
    )
    from ohlryn.acquisition.bybit import bybit_interval
    from ohlryn.acquisition.hyperliquid import hyperliquid_interval
    from ohlryn.acquisition.okx import okx_bar
    from ohlryn.cli import (
        _parse_utc_moment,
        _resolve_downloader,
        _resolve_funding_downloader,
        _resolve_instrument_downloader,
    )
    from ohlryn.instrument_classification import unclassified_pairs, universe_metadata_folder

    workers = getattr(args, "jobs", 4)
    if workers < 1:
        raise ValueError("--jobs must be at least 1")
    policy = TransferPolicy(concurrency=8 if args.concurrency is None else args.concurrency)
    shared_info = SharedExchangeInfo()
    left_out: dict[str, None] = {}

    def unclassified(venue: str, root: Path, pairs: tuple[str, ...]) -> tuple[str, ...]:
        # Declining the universe pass leaves the store as it is, so only the
        # observations already there will classify what this run writes.
        found = (
            unclassified_pairs(pairs, data_dir=root, venue=venue)
            if args.no_universe_metadata
            else unclassified_binance_pairs(
                pairs, data_dir=root, venue=venue, policy=policy, by_market=shared_info
            )
        )
        left_out.update(dict.fromkeys(found))
        return found

    if args.config or args.all:
        batches = config_batches(args, policy=policy, unclassified=unclassified)
    else:
        if not args.pair or not args.timeframe or not args.start:
            raise ValueError("--pair, --timeframe and --start are required without --config")
        source = args.source or "binance"
        batches = [
            DownloadBatch(
                source,
                args.venue or source,
                tuple(args.pair),
                tuple(args.timeframe),
                args.start,
                args.end,
                args.data or resolve_ohlryn_root("local").data,
                bool(args.funding),
            )
        ]
    jobs: list[DownloadJob] = []
    unique: dict[tuple[Any, ...], int] = {}
    source_for_path: dict[Path, str] = {}
    groups: dict[tuple[str, str, Path], tuple[list[str], set[int], Any]] = {}
    universes: dict[tuple[str, Path], Any] = {}
    moment = datetime.now(UTC)

    def add(key: tuple[Any, ...], job: DownloadJob, source: str) -> int:
        if key in unique:
            return unique[key]
        for path in job.destinations:
            previous = source_for_path.setdefault(path, source)
            if previous != source:
                raise ValueError(f"conflicting download sources for destination {path}")
        unique[key] = len(jobs)
        jobs.append(job)
        return len(jobs) - 1

    def perpetual(pair: str) -> bool:
        try:
            return market_for_pair(pair) is BinanceMarket.USD_M_FUTURES
        except AcquisitionError:
            # The candle job reports an unsupported settlement on its own line.
            return False

    # Complete validation and planning before any candle/funding write.
    for batch in batches:
        first = _parse_utc_moment(batch.start, label="start")
        last = moment if batch.end is None else _parse_utc_moment(batch.end, label="end")
        if last <= first:
            raise ValueError("end must be after start")
        if args.no_verify_checksums and batch.source != "binance":
            raise ValueError(f"{batch.source} publishes no archive checksums to skip")
        funded = _resolve_funding_downloader(batch.source) if batch.funding else None
        if batch.funding and funded is None:
            raise ValueError(f"{batch.source} has no funding downloader")
        validate = {
            "binance": binance_interval,
            "bybit": bybit_interval,
            "okx": okx_bar,
            "hyperliquid": hyperliquid_interval,
        }[batch.source]
        for timeframe in batch.timeframes:
            validate(timeframe)
        options: dict[str, Any] = {
            "start": first,
            "end": last,
            "data_dir": batch.data_dir,
            "venue": batch.venue,
            "policy": policy,
        }
        if batch.source == "binance":
            options.update(verify_checksums=not args.no_verify_checksums, by_market=shared_info)
        group_key = (batch.source, batch.venue, batch.data_dir.resolve())
        pairs, candle_ids, metadata = groups.setdefault(group_key, ([], set(), None))
        download = _resolve_downloader(batch.source)
        batch_candles: set[int] = set()
        for pair in dict.fromkeys(batch.pairs):
            if pair not in pairs:
                pairs.append(pair)
            for timeframe in dict.fromkeys(batch.timeframes):
                path = resolve_candle_destination(
                    pair, timeframe, data_dir=batch.data_dir, venue=batch.venue
                ).resolve()
                key = ("candles", batch.source, path, first, last)
                identifier = add(
                    key,
                    DownloadJob(
                        "candles",
                        f"{batch.source} {pair} {timeframe}",
                        frozenset({path}),
                        partial(download, pair, timeframe, **options),
                    ),
                    batch.source,
                )
                batch_candles.add(identifier)
                candle_ids.add(identifier)
        for pair in dict.fromkeys(batch.pairs):
            if funded is not None and ":" in pair:
                path = resolve_series_destination(
                    pair,
                    "8h",
                    "funding_rate",
                    data_dir=batch.data_dir,
                    venue=batch.venue,
                ).resolve()
                identifier = add(
                    ("funding", batch.source, path, first, last),
                    DownloadJob(
                        "funding",
                        f"{batch.source} {pair} funding",
                        frozenset({path}),
                        partial(funded, pair, **options),
                        set(batch_candles),
                    ),
                    batch.source,
                )
                jobs[identifier].dependencies.update(batch_candles)
        if not args.no_instrument_metadata:
            downloader = _resolve_instrument_downloader(batch.source)
            if downloader is not None:
                metadata_options: dict[str, Any] = {
                    "data_dir": batch.data_dir,
                    "venue": batch.venue,
                    "policy": policy,
                }
                if batch.source == "binance":
                    metadata_options["by_market"] = shared_info
                metadata = partial(downloader, pairs, **metadata_options)
        groups[group_key] = (pairs, candle_ids, metadata)
        if (
            batch.source == "binance"
            and not args.no_universe_metadata
            and any(perpetual(pair) for pair in batch.pairs)
        ):
            universes.setdefault(
                (batch.venue, batch.data_dir.resolve()),
                partial(
                    acquisition.download_binance_universe_metadata,
                    data_dir=batch.data_dir,
                    venue=batch.venue,
                    policy=policy,
                    by_market=shared_info,
                ),
            )
    for (source, venue, root), (pairs, dependencies, action) in groups.items():
        if action is not None:
            destinations = frozenset(
                resolve_instrument_destination(pair, data_dir=root, venue=venue).resolve()
                for pair in pairs
            )
            add(
                ("metadata", source, venue, root),
                DownloadJob(
                    "metadata",
                    f"{source} instrument metadata ({len(pairs)} pairs)",
                    destinations,
                    action,
                    dependencies,
                ),
                source,
            )
    for (venue, root), action in universes.items():
        add(
            ("universe", venue, root),
            DownloadJob(
                "universe",
                f"binance universe metadata ({venue})",
                frozenset({universe_metadata_folder(root, venue).resolve()}),
                action,
            ),
            "binance",
        )
    return DownloadPlan(jobs, tuple(sorted(left_out)))


def result_messages(job: DownloadJob, result: Any) -> tuple[str, list[tuple[str, bool]]]:
    messages: list[tuple[str, bool]] = []
    if job.kind == "metadata":
        failed = False
        written = False
        for item in result:
            written |= item.written
            if item.complete:
                state = "recorded" if item.written else "unchanged"
                messages.append((f"{item.pair} instrument: {state} -> {item.path}", False))
            else:
                failed = True
                messages.append(
                    (f"  instrument unavailable: {item.pair}: {item.unavailable_reason}", True)
                )
        return ("failed" if failed else "success" if written else "skip"), messages
    if job.kind == "universe":
        if result.path is None:
            return "skip", [("universe metadata: unchanged (no new classification)", False)]
        message = f"universe metadata: {result.added} new classifications -> {result.path}"
        return "success", [(message, False)]
    label = job.label.split(" ", 1)[1]
    count = result.candle_count if job.kind == "candles" else result.row_count
    units = "candles" if job.kind == "candles" else "events"
    messages.append((f"{label}: {count} {units} -> {result.path}", False))
    for segment in result.unavailable_segments:
        name = "unavailable funding" if job.kind == "funding" else "unavailable"
        messages.append((f"  {name}: {segment.name}: {segment.reason}", True))
    if getattr(result, "leading_shortfall", None) is not None:
        first, last = result.leading_shortfall
        messages.append((f"  leading shortfall: {first.isoformat()} .. {last.isoformat()}", True))
    for first, last in result.remaining_gaps:
        name = "funding gap" if job.kind == "funding" else "gap"
        messages.append((f"  {name}: {first.isoformat()} .. {last.isoformat()}", True))
    return ("failed" if not result.complete else "success" if result.written else "skip"), messages


@contextmanager
def _defer_default_sigint() -> Iterator[Callable[[], bool]]:
    requested = False

    def record_request(_signum: int, _frame: Any) -> None:
        # Raising here can interrupt futures.wait while it holds future locks.
        nonlocal requested
        requested = True

    previous = signal.getsignal(signal.SIGINT)
    if current_thread() is not main_thread() or previous is not signal.default_int_handler:
        yield lambda: False
        return
    signal.signal(signal.SIGINT, record_request)
    try:
        yield lambda: requested
    finally:
        signal.signal(signal.SIGINT, previous)


def run_download(args: argparse.Namespace) -> int:
    from ohlryn.application.download_progress import DownloadProgress

    print("planning download jobs...", flush=True)
    try:
        plan = plan_download(args)
    except KeyboardInterrupt:
        print("download cancelled during planning", file=sys.stderr, flush=True)
        return 130
    except (AcquisitionError, OhlrynRootError, ValueError) as exc:
        print(f"download error: {exc}", file=sys.stderr, flush=True)
        return 2
    jobs = plan.jobs
    workers = getattr(args, "jobs", 4)
    if not args.no_instrument_metadata:
        from ohlryn.cli import _resolve_instrument_downloader

        for source in dict.fromkeys(job.label.split(" ", 1)[0] for job in jobs):
            if _resolve_instrument_downloader(source) is None:
                print(
                    f"note: no instrument metadata is collected for {source} yet",
                    file=sys.stderr,
                    flush=True,
                )
    cancelled = Event()
    events: SimpleQueue[tuple[int, str, str]] = SimpleQueue()
    results: dict[int, str] = {}
    acquired: set[int] = set()
    refused: set[int] = set()
    pending = list(range(len(jobs)))
    running: dict[Future[Any], int] = {}
    held: set[Path] = set()
    pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ohlryn-download")

    def execute(identifier: int) -> Any:
        control = AcquisitionControl(
            cancelled,
            lambda phase, detail: events.put((identifier, phase, detail)),
        )
        with acquisition_scope(control):
            return jobs[identifier].action()

    with _defer_default_sigint() as interrupted, DownloadProgress(jobs, workers) as progress:

        def finish(future: Future[Any], identifier: int) -> None:
            job = jobs[identifier]
            held.difference_update(job.destinations)
            try:
                if future.cancelled():
                    raise AcquisitionCancelled("queued job cancelled")
                result = future.result()
                state, messages = result_messages(job, result)
                if job.kind == "candles":
                    acquired.add(identifier)
            except AcquisitionCancelled:
                state, messages = "cancelled", []
            except Exception as exc:
                name = {
                    "candles": "download",
                    "funding": "funding",
                    "metadata": "instrument metadata",
                    "universe": "universe metadata",
                }[job.kind]
                pair = job.kind not in {"metadata", "universe"}
                label = f"{job.label.split(' ', 1)[1]}: " if pair else ""
                state, messages = "failed", [(f"{name} error: {label}{exc}", True)]
                if job.kind == "candles":
                    refused.add(identifier)
            results[identifier] = state
            progress.finished(identifier, state, messages)

        try:
            while (pending or running) and not interrupted():
                for identifier in list(pending):
                    job = jobs[identifier]
                    if interrupted() or len(running) >= workers:
                        break
                    if not job.dependencies <= results.keys() or held & job.destinations:
                        continue
                    pending.remove(identifier)
                    if job.dependencies and not job.dependencies & acquired:
                        results[identifier] = "skip"
                        progress.finished(identifier, "skip", [])
                        continue
                    held.update(job.destinations)
                    progress.started(identifier)
                    if interrupted():
                        break
                    running[pool.submit(execute, identifier)] = identifier
                if interrupted():
                    break
                done, _ = wait(running, timeout=0.1, return_when=FIRST_COMPLETED)
                if interrupted():
                    break
                while True:
                    try:
                        identifier, phase, detail = events.get_nowait()
                    except Empty:
                        break
                    progress.event(identifier, phase, detail)
                for future in sorted(done, key=lambda item: running[item]):
                    identifier = running.pop(future)
                    finish(future, identifier)
                progress.refresh()
        except KeyboardInterrupt:
            cancelled.set()
        finally:
            # Cooperative request/budget/backoff/write checks stop extra work;
            # an in-flight HTTP operation retains its configured transport timeout.
            if interrupted() or cancelled.is_set():
                cancelled.set()
                for future in running:
                    future.cancel()
                progress.cancelled()
                while unfinished := [future for future in running if not future.done()]:
                    wait(unfinished, timeout=0.1, return_when=FIRST_COMPLETED)
                    progress.refresh()
            pool.shutdown(wait=True, cancel_futures=True)
            while True:
                try:
                    identifier, phase, detail = events.get_nowait()
                except Empty:
                    break
                progress.event(identifier, phase, detail)
            for future, identifier in sorted(running.items(), key=lambda item: item[1]):
                finish(future, identifier)
    if plan.unclassified:
        # A backtest would refuse their candles; asking for them only stops it.
        print(
            f"left out {len(plan.unclassified)} unclassified selector pairs: "
            + ", ".join(plan.unclassified),
            flush=True,
        )
    if interrupted() or cancelled.is_set():
        return 130
    if refused:
        print(f"not acquired: {len(refused)} of {len(refused) + len(acquired)}", file=sys.stderr)
    if not acquired:
        return 2
    return 1 if "failed" in results.values() else 0
