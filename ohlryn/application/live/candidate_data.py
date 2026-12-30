"""Prepare and identify the public market data a candidate backtest reads."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import shutil
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event, Lock, Thread
from typing import Any

from ohlryn.application.live.candidate_progress import emit_event
from ohlryn.backtest.data_paths import prefer_parquet, resolve_data_file, resolve_series_file
from ohlryn.config import load_backtest_spec, load_backtest_spec_file, parse_jsonc
from ohlryn.strategy_data import strategy_data_requirements

#: Where a candidate capsule carries the members its selector-only strategies
#: were resolved to, so a host without that history prepares the same ones.
UNIVERSE_MEMBERSHIP_DOCUMENT = "candidate/universe-membership.json"

#: Instruments checked at once, on a venue whose request budget every download in
#: the process shares. There the budget, not this, bounds how fast the venue is
#: asked, so this only bounds how much reading, validating and waiting overlaps.
SERIES_CONCURRENCY = 4
#: Venues whose every candle and funding read goes through one shared budget.
#: Binance klines REST does not, so a Binance candidate stays one instrument at a
#: time rather than multiplying requests on an address the live bots share.
_BUDGETED_VENUES = frozenset({"bybit"})


def _progress(message: str, **event: object) -> None:
    if os.environ.get("OHLRYN_PROGRESS") == "jsonl":
        emit_event(stage="data", **event)
    else:
        print(message, file=sys.stderr, flush=True)


def _instrument_id(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping) and isinstance(value.get("id"), str):
        return value["id"]
    raise ValueError(f"invalid candidate instrument: {value!r}")


def _moment(value: object) -> datetime:
    if not isinstance(value, str):
        raise ValueError("candidate data window must be a date or timestamp")
    moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)


def _selector_only(document: Mapping[str, object]) -> list[str]:
    """Strategies whose only instrument declaration is a live selector."""

    strategies = document.get("strategies")
    return [
        entry["id"]
        for entry in (strategies if isinstance(strategies, list) else [])
        if isinstance(entry, dict)
        and "instruments" not in entry
        and isinstance(entry.get("live"), dict)
        and "instrument_universe" in entry["live"]
    ]


def universe_membership(document: dict, *, data_dir: Path) -> dict[str, list[str]]:
    """Each selector-only strategy's members, resolved once from local evidence.

    Empty when every strategy states a fixed list, so such a candidate carries
    nothing it did not carry before.
    """

    selector_only = _selector_only(document)
    if not selector_only:
        return {}
    spec = load_backtest_spec(json.dumps(document), data_dir=data_dir)
    return {strategy: list(spec.universe_membership[strategy]) for strategy in selector_only}


def _requirements(
    document: dict, membership: Mapping[str, Sequence[str]]
) -> tuple[list[tuple[str, str]], set[str], list[set[str]], set[str]]:
    """What to read, plus which instruments a live exchange universe covers.

    The last two results exist for the one place a missing instrument is
    tolerable. A strategy declaring ``live.instrument_universe`` trades whatever
    the exchange lists as trading when it runs, so its fixed ``instruments`` are
    a historical snapshot: one the exchange no longer carries can never be
    traded live. A selector-only strategy's members are that snapshot too, read
    from its resolved ``membership``. Every other strategy needs each of its
    instruments for its backtest to mean anything.
    """

    candles: set[tuple[str, str]] = set()
    funded: set[str] = set()
    universes: list[set[str]] = []
    fixed: set[str] = set()
    for entry in document["strategies"]:
        if "instrument_universe" in entry:
            raise ValueError("candidate data preparation requires fixed strategy instruments")
        requirements = strategy_data_requirements(entry)
        live = entry.get("live") or {}
        timeframes = requirements.stored_timeframes
        pairs = _strategy_pairs(entry, membership)
        if live.get("instrument_universe"):
            universes.append(pairs)
        else:
            fixed.update(pairs)
        candles.update((pair, timeframe) for pair in pairs for timeframe in timeframes)
        model = entry.get("cost_model") or document.get("cost_model") or {}
        funding = model.get("funding", False)
        enabled = funding if isinstance(funding, bool) else (funding or {}).get("enabled", False)
        if enabled:
            funded.update(pair for pair in pairs if ":" in pair)
    return sorted(candles), funded, universes, fixed


def _strategy_pairs(entry: Mapping[str, Any], membership: Mapping[str, Sequence[str]]) -> set[str]:
    if "instruments" in entry:
        return {_instrument_id(item) for item in entry["instruments"]}
    return set(membership[entry["id"]])


def _history_bars(
    document: dict, membership: Mapping[str, Sequence[str]]
) -> dict[tuple[str, str], int]:
    longest: dict[tuple[str, str], int] = {}
    for entry in document["strategies"]:
        requirements = strategy_data_requirements(entry)
        for timeframe in requirements.stored_timeframes:
            bars = requirements.stored_history_bars_for(timeframe)
            for pair in _strategy_pairs(entry, membership):
                longest[pair, timeframe] = max(longest.get((pair, timeframe), 0), bars)
    return longest


def _signal_files(document: dict, data_dir: Path) -> set[Path]:
    """Every stored layer file the strategies' signal inputs are read from.

    Frozen with the candles: the candidate backtest reads them from the
    snapshot, and a changed file is a changed candidate input. Nothing is
    downloaded here -- signal inputs come from stores this preparation does not
    fill -- so a symbol with no stored bars is refused.
    """

    declared = [
        inputs
        for entry in document["strategies"]
        for inputs in strategy_data_requirements(entry).candle_inputs
        if not inputs.market_type
    ]
    if not declared:
        # Imported only when there is something to read: this preparation runs
        # without the numeric stack for every candidate that declares none.
        return set()
    from ohlryn.data.signal_inputs import StoredSignalCandles, missing_signal_bars

    missing = missing_signal_bars(data_dir, declared)
    if missing:
        raise ValueError(f"candidate signal input data missing: {', '.join(missing)}")
    reader = StoredSignalCandles(data_dir)
    return {
        path
        for inputs in declared
        for symbol in inputs.symbols
        for path in reader.files(inputs, symbol)
    }


def seedable_path(snapshot_dir: Path) -> Path:
    """Where a snapshot's inputs a host does not acquire itself are listed."""

    return snapshot_dir.parent / f"{snapshot_dir.name}.seedable.json"


def read_seedable(snapshot_dir: Path) -> list[str]:
    """The listed inputs; none from an engine that lists none."""

    path = seedable_path(snapshot_dir)
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else []


def _timeframe_step(timeframe: str) -> timedelta:
    # Imported here: the module must load without the numeric stack, and the
    # timeframe vocabulary lives beside it.
    from ohlryn.data import parse_timeframe

    return parse_timeframe(timeframe)


@contextmanager
def _heartbeat(label: str):
    """Keep a slow public download visibly alive without changing its API."""

    done = Event()
    started = time.monotonic()

    def report() -> None:
        while not done.wait(15):
            elapsed = int(time.monotonic() - started)
            _progress(
                f"data: {label} still running ({elapsed}s)",
                location=os.environ.get("OHLRYN_PROGRESS_LOCATION", "local"),
                activity=label,
                current=None,
                total=None,
                status="running",
            )

    thread = Thread(target=report, daemon=True)
    thread.start()
    try:
        yield
    finally:
        done.set()
        thread.join()


def ensure_candle_coverage(*args, **kwargs):
    from ohlryn.acquisition.coverage import ensure_candle_coverage as acquire_candles

    return acquire_candles(*args, **kwargs)


def ensure_funding_coverage(*args, **kwargs):
    from ohlryn.acquisition.coverage import ensure_funding_coverage as acquire_funding

    return acquire_funding(*args, **kwargs)


def trading_pairs(venue: str, pairs: list[str]) -> frozenset[str]:
    """The pairs the venue's current listing trades (one public request per market)."""

    from ohlryn.acquisition.binance import trading_binance_pairs
    from ohlryn.acquisition.bybit import trading_bybit_pairs

    return {"binance": trading_binance_pairs, "bybit": trading_bybit_pairs}[venue](pairs)


def _each_concurrently[Item, Result](
    work: Callable[[Item], Result], items: Sequence[Item], *, workers: int
) -> list[Result]:
    """Run ``work`` over ``items`` a few at a time, answering in item order.

    The first failure in item order is the one raised, as it was when the series
    were checked one after another; series not yet started when it is reached
    are not started.
    """

    if not items:
        return []
    with ThreadPoolExecutor(max_workers=min(workers, len(items))) as pool:
        futures = [pool.submit(work, item) for item in items]
        try:
            return [future.result() for future in futures]
        except BaseException:
            for future in futures:
                future.cancel()
            raise


class _Completed:
    """How many series have finished, for a progress count that only rises."""

    def __init__(self) -> None:
        self._count = 0
        self._lock = Lock()

    def now(self) -> int:
        with self._lock:
            return self._count

    def report(self, message: str, **event: object) -> None:
        """Count one more finished series and say so, in the order they finish."""

        with self._lock:
            self._count += 1
            _progress(message, current=self._count, **event)


def prepare_candidate_data(
    config: Path,
    *,
    data_dir: Path,
    snapshot_dir: Path | None = None,
    acquire: bool = True,
    as_of: datetime | None = None,
    universe_membership: Mapping[str, Sequence[str]] | None = None,
) -> dict[str, object]:
    """Fill missing closed candles/funding and fingerprint exact stored files.

    Progress goes to stderr; stdout belongs to the CLI's one JSON result.
    A changed file means a changed candidate input, even when the capsule is
    unchanged. A selector-only strategy prepares ``universe_membership`` when
    given (a host without the history it was resolved from), else what
    ``data_dir`` resolves it to; its preserved classification observations are
    inputs too, since a backtest of the snapshot resolves its members from
    them. The five-minute grace avoids requesting a just-closed candle
    before the public source has published it.

    On Binance every download of the run shares one client and one
    ``exchangeInfo`` (``BinanceCandleBatch``): each series asked for its own, a
    megabyte per series, and a 677-instrument universe asked for 1,354 of them.
    """

    with ExitStack() as stack:
        return _prepare_candidate_data(
            config,
            data_dir=data_dir,
            snapshot_dir=snapshot_dir,
            acquire=acquire,
            as_of=as_of,
            universe_membership=universe_membership,
            stack=stack,
        )


def _prepare_candidate_data(
    config: Path,
    *,
    data_dir: Path,
    snapshot_dir: Path | None,
    acquire: bool,
    as_of: datetime | None,
    universe_membership: Mapping[str, Sequence[str]] | None,
    stack: ExitStack,
) -> dict[str, object]:
    document = parse_jsonc(config.read_text(encoding="utf-8"))
    if not isinstance(document, dict):
        raise ValueError("candidate document must be an object")
    selector_only = _selector_only(document)
    spec = (
        load_backtest_spec_file(config, data_dir=data_dir, universe_membership=universe_membership)
        if selector_only
        else load_backtest_spec_file(config)
    )
    venue = spec.data["exchange"]
    market_type = spec.data["market_type"]
    # Whether a host acquires this candidate's candles and funding itself,
    # whatever this run was asked to do: the local check never downloads.
    host_acquires = _host_acquires(spec.data)
    acquire_signals = acquire
    acquire = acquire and host_acquires
    sources = None
    if market_type == "stock" and "sources" in spec.data:
        from ohlryn.data.equity_store import parse_data_sources

        sources = parse_data_sources(spec.data["sources"], label="data sources")
    candle_downloads: dict[str, object] = {}
    funding_downloads: dict[str, object] = {}
    if acquire and venue == "binance":
        from ohlryn.acquisition.binance import BinanceCandleBatch

        batch = stack.enter_context(BinanceCandleBatch())
        candle_downloads = {"download": batch.download}
        funding_downloads = {"download": batch.download_funding}
    moment = (as_of or datetime.now(UTC) - timedelta(minutes=5)).astimezone(UTC)
    start, end = _window(spec.data, moment)
    candles, funded, universes, fixed = _requirements(
        document, spec.universe_membership if selector_only else {}
    )
    # Only an instrument no fixed strategy needs may be left out, and only on
    # positive evidence that nothing can fill it (see ``unfillable`` below).
    skippable = set().union(*universes) - fixed
    excluded: dict[str, str] = {}
    paths: set[Path] = set()
    first_by_pair: dict[str, datetime] = {}
    #: Where each instrument's last closed candle ends. A backtest reads no
    #: funding past it, so it is as far as funding is worth asking for: asked
    #: for to "now", a refresh's evidence (which stops at the candle it covered)
    #: is outdated within minutes and every pair is requested again.
    closed_by_pair: dict[str, datetime] = {}
    tasks = len(candles) + len(funded)
    location = os.environ.get("OHLRYN_PROGRESS_LOCATION", "local")
    _progress(
        f"data: {venue} {tasks} series, start={start.isoformat()}, "
        f"end={end.isoformat()}, mode={'acquire' if acquire else 'existing'}",
        location=location,
        activity="Checking market data",
        current=0,
        total=tasks,
        status="running",
    )
    completed = _Completed()
    workers = SERIES_CONCURRENCY if venue in _BUDGETED_VENUES else 1
    listing: list[frozenset[str]] = []
    listing_lock = Lock()

    def listed() -> frozenset[str]:
        # Asked at most once, by whichever instrument first needs it.
        with listing_lock:
            if not listing:
                listing.append(trading_pairs(venue, sorted(skippable)))
            return listing[0]

    # An instrument's timeframes are walked in order by one worker, so one that
    # is excluded stops its later timeframes exactly as the single walk did, and
    # the first failure in instrument order is the first failure in series order.
    series_of: dict[str, list[tuple[int, str]]] = {}
    for index, (pair, timeframe) in enumerate(candles, 1):
        series_of.setdefault(pair, []).append((index, timeframe))

    def check_candles(
        item: tuple[str, list[tuple[int, str]]],
    ) -> tuple[set[Path], datetime | None, datetime | None, str | None]:
        pair, series = item
        pair_paths: set[Path] = set()
        pair_first: datetime | None = None
        pair_closed: datetime | None = None
        for index, timeframe in series:
            path = resolve_data_file(
                pair,
                timeframe,
                data_dir=data_dir,
                exchange=venue,
                market_type=market_type,
            )
            if not acquire:
                if sources is not None:
                    # Every layer the view is read from, and the ledger it is
                    # adjusted by: a candidate attests what its run read.
                    layered = _layered_inputs(data_dir, venue, pair, timeframe, sources)
                    if not layered:
                        raise ValueError(
                            f"candidate candle data missing: {pair} {timeframe}: no source holds it"
                        )
                    pair_paths.update(layered)
                elif not path.is_file():
                    raise ValueError(f"candidate candle data missing: {pair} {timeframe}: {path}")
                else:
                    pair_paths.add(path)
                completed.report(
                    f"data {index}/{tasks}: {pair} {timeframe} ready (existing)",
                    location=location,
                    activity=f"{pair} {timeframe}",
                    total=tasks,
                    status="existing",
                )
                continue
            _progress(
                f"data {index}/{tasks}: {venue} {pair} {timeframe} checking",
                location=location,
                activity=f"{pair} {timeframe}",
                current=completed.now(),
                total=tasks,
                status="checking",
            )
            with _heartbeat(f"{pair} {timeframe}"):
                result = ensure_candle_coverage(
                    pair,
                    timeframe,
                    data_dir=data_dir,
                    venue=venue,
                    as_of=end,
                    start=start,
                    **candle_downloads,
                )
            if not result.complete or result.frame.empty:
                reason = None
                if pair in skippable:
                    if any(segment.unlisted for segment in result.unavailable_segments):
                        reason = "the source reports the symbol does not exist"
                    elif (
                        result.source_answered_gaps
                        and result.remaining_gaps
                        and not result.unavailable_segments
                        and not result.frame.empty
                    ):
                        # The source was asked for every empty span and answered
                        # nothing, so no later run can fill them either.
                        shown = [
                            f"{low:%Y-%m-%d}..{high:%Y-%m-%d}"
                            for low, high in result.remaining_gaps
                        ]
                        spans = ", ".join(shown[:3]) + (
                            f" and {len(shown) - 3} more" if len(shown) > 3 else ""
                        )
                        reason = (
                            f"the source has no candles for {spans}, "
                            "so its history cannot be completed"
                        )
                    # An ended market still serves its old candles, so the
                    # source never says "invalid symbol". The venue's own
                    # listing then says whether anything could ever fill it.
                    elif pair not in listed():
                        reason = f"{venue} no longer trades it, so its history cannot be completed"
                if reason is None:
                    raise ValueError(
                        f"candidate candle data incomplete: {pair} {timeframe}: "
                        f"{result.unavailable_segments} {result.remaining_gaps}"
                    )
                completed.report(
                    f"data {index}/{tasks}: WARNING excluded {pair} {timeframe}: {reason}; "
                    "the candidate is verified without it",
                    location=location,
                    activity=f"{pair} {timeframe}",
                    total=tasks,
                    status="excluded",
                )
                return set(), None, None, reason
            first = result.frame["date"].min().to_pydatetime()
            pair_first = first if pair_first is None else min(first, pair_first)
            closed = result.frame["date"].max().to_pydatetime() + _timeframe_step(timeframe)
            pair_closed = closed if pair_closed is None else max(closed, pair_closed)
            pair_paths.add(path)
            completed.report(
                f"data {index}/{tasks}: {pair} {timeframe} ready "
                f"({len(result.frame)} candles, {'updated' if result.written else 'unchanged'})",
                location=location,
                activity=f"{pair} {timeframe}",
                total=tasks,
                status="updated" if result.written else "unchanged",
            )
        return pair_paths, pair_first, pair_closed, None

    # A funding series starts at its instrument's first candle, so every candle
    # series is settled before any funding one is asked for.
    for pair, (pair_paths, pair_first, pair_closed, reason) in zip(
        series_of,
        _each_concurrently(check_candles, list(series_of.items()), workers=workers),
        strict=True,
    ):
        if reason is not None:
            excluded[pair] = reason
            continue
        paths |= pair_paths
        if pair_first is not None:
            first_by_pair[pair] = pair_first
        if pair_closed is not None:
            closed_by_pair[pair] = pair_closed

    def check_funding(item: tuple[int, str]) -> Path:
        index, pair = item
        path = resolve_series_file(pair, "8h", "funding_rate", data_dir=data_dir, exchange=venue)
        if not acquire:
            if not path.is_file():
                raise ValueError(f"candidate funding data missing: {pair}: {path}")
            completed.report(
                f"data {index}/{tasks}: {pair} funding ready (existing)",
                location=location,
                activity=f"{pair} funding",
                total=tasks,
                status="existing",
            )
            return path
        _progress(
            f"data {index}/{tasks}: {venue} {pair} funding checking",
            location=location,
            activity=f"{pair} funding",
            current=completed.now(),
            total=tasks,
            status="checking",
        )
        with _heartbeat(f"{pair} funding"):
            result = ensure_funding_coverage(
                pair,
                data_dir=data_dir,
                venue=venue,
                start=first_by_pair[pair],
                end=min(end, closed_by_pair[pair]),
                as_of=moment,
                **funding_downloads,
            )
        if not result.complete:
            raise ValueError(
                f"candidate funding data incomplete: {pair}: {result.unavailable_segments}"
            )
        completed.report(
            f"data {index}/{tasks}: {pair} funding ready "
            f"({'updated' if result.written else 'unchanged'})",
            location=location,
            activity=f"{pair} funding",
            total=tasks,
            status="updated" if result.written else "unchanged",
        )
        return path

    funding_series = list(enumerate(sorted(funded - excluded.keys()), len(candles) + 1))
    paths.update(_each_concurrently(check_funding, funding_series, workers=workers))
    for members in universes:
        if members <= excluded.keys():
            raise ValueError(
                "candidate candle data incomplete: a strategy with an instrument universe "
                f"has no instrument left after excluding {sorted(members)}"
            )
    if excluded:
        _progress(
            f"data: WARNING {len(excluded)} instruments excluded from the candidate: "
            + ", ".join(sorted(excluded)),
            location=os.environ.get("OHLRYN_PROGRESS_LOCATION", "local"),
            activity="Excluded instruments",
            current=None,
            total=None,
            status="excluded",
        )
    # What a host fills on its own: the public candles and funding it was
    # just asked to acquire. Everything else -- a vendor's bars, macro series,
    # dividend ledgers, signal inputs -- it reads from a store a keyed refresh
    # keeps, and a host the bot has never run on has none of it yet.
    acquired = set(paths) if host_acquires else set()
    # Public market signals have their own venue, even for a stock bot.
    for (exchange, pair, timeframe), bars in _market_signal_histories(document):
        path = resolve_data_file(
            pair, timeframe, data_dir=data_dir, exchange=exchange, market_type="crypto"
        )
        if acquire_signals and (path not in acquired or "start" in spec.data):
            result = ensure_candle_coverage(
                pair,
                timeframe,
                data_dir=data_dir,
                venue=exchange,
                as_of=end,
                start=_signal_start(spec.data, start, timeframe, bars),
            )
            if not result.complete or len(result.frame) < bars:
                raise ValueError(
                    f"candidate signal input incomplete: {exchange} {pair} {timeframe}"
                )
        if not path.is_file():
            raise ValueError(f"candidate signal input data missing: {exchange} {pair} {timeframe}")
        acquired.add(path)
        paths.add(path)
    paths.update(_declared_inputs(document, data_dir=data_dir, venue=venue, sources=sources))
    signal_files = _signal_files(document, data_dir)
    if signal_files:
        _progress(
            f"data: {len(signal_files)} signal input files ready (existing)",
            location=os.environ.get("OHLRYN_PROGRESS_LOCATION", "local"),
            activity="Signal inputs",
            current=None,
            total=None,
            status="existing",
        )
        paths |= signal_files
    seedable = sorted(path.relative_to(data_dir).as_posix() for path in paths - acquired)
    if market_type == "crypto":
        paths |= _stored_derivative_series(
            [series for series in candles if series[0] not in excluded],
            data_dir=data_dir,
            venue=venue,
        )
    if selector_only:
        from ohlryn.instrument_classification import universe_metadata_folder

        # Announcement records reference a shared current exchangeInfo capture.
        # Freeze those dependencies beside the records for offline replay.
        paths.update(universe_metadata_folder(data_dir, venue).rglob("*.json"))
    files: dict[str, str] = {}
    _progress(
        f"data: freezing {len(paths)} input files",
        location=os.environ.get("OHLRYN_PROGRESS_LOCATION", "local"),
        activity="Fingerprinting input files",
        current=None,
        total=None,
        status="running",
    )
    for source in sorted(paths):
        relative = source.relative_to(data_dir)
        if snapshot_dir is None:
            frozen = source
        else:
            frozen = snapshot_dir / relative
            frozen.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.link(source, frozen)
            except OSError as exc:
                if exc.errno != errno.EXDEV:
                    raise
                shutil.copy2(source, frozen)
        files[relative.as_posix()] = _sha256_file(frozen)
    if snapshot_dir is not None:
        # Beside the snapshot rather than in the result, whose shape an
        # orchestrator of another engine version checks exactly.
        seedable_path(snapshot_dir).write_text(json.dumps(seedable), encoding="utf-8")
    payload = json.dumps(files, sort_keys=True, separators=(",", ":")).encode()
    return {
        "data_digest": hashlib.sha256(payload).hexdigest(),
        "as_of": moment.isoformat(),
        "files": files,
    }


def _stored_derivative_series(
    candles: Sequence[tuple[str, str]], *, data_dir: Path, venue: str
) -> set[Path]:
    """The open interest, taker volume and funding a strategy may load beside its candles.

    Strategies load these without declaring them, so only those already stored
    are named, and the backtest refuses a read of one that is not.
    """

    series = {
        (pair, interval, kind)
        for pair, timeframe in candles
        for kind, interval in (
            ("oi", timeframe),
            ("taker_volume", timeframe),
            ("funding_rate", "8h"),
        )
    }
    paths = {
        prefer_parquet(resolve_series_file(*wanted, data_dir=data_dir, exchange=venue))
        for wanted in series
    }
    return {path for path in paths if path.is_file()}


def _host_acquires(data: Mapping[str, Any]) -> bool:
    return data["market_type"] == "crypto" and data["exchange"] in {"binance", "bybit"}


def _window(data: Mapping[str, Any], moment: datetime) -> tuple[datetime, datetime]:
    start = _moment(data["start"]) if "start" in data else datetime(2017, 1, 1, tzinfo=UTC)
    return start, min(moment, _moment(data["end"])) if "end" in data else moment


def _market_signal_histories(document: dict) -> list[tuple[tuple[str, str, str], int]]:
    histories: dict[tuple[str, str, str], int] = {}
    for entry in document["strategies"]:
        for signal in strategy_data_requirements(entry).candle_inputs:
            if signal.market_type:
                key = signal.exchange, signal.symbols[0], signal.timeframe
                histories[key] = max(histories.get(key, 0), signal.required_history_bars)
    return sorted(histories.items())


def _signal_start(data: Mapping[str, Any], start: datetime, timeframe: str, bars: int) -> datetime:
    return start - _timeframe_step(timeframe) * bars if "start" in data else start


@dataclass(frozen=True, slots=True)
class AcquiredSeries:
    """One public series a host downloads itself, and the window a candidate reads of it."""

    name: str
    instrument: str
    kind: str
    step: timedelta
    start: datetime
    last: datetime
    optional: bool
    history_bars: int = 0


def acquired_series(
    config: Path,
    *,
    data_dir: Path,
    universe_membership: Mapping[str, Sequence[str]],
    as_of: datetime,
) -> list[AcquiredSeries]:
    document = parse_jsonc(config.read_text(encoding="utf-8"))
    if not isinstance(document, dict):
        raise ValueError("candidate document must be an object")
    data = (
        load_backtest_spec_file(config, data_dir=data_dir, universe_membership=universe_membership)
        if _selector_only(document)
        else load_backtest_spec_file(config)
    ).data
    start, end = _window(data, as_of.astimezone(UTC))
    found: dict[str, AcquiredSeries] = {}

    def add(path: Path, instrument: str, kind: str, step: timedelta, **window: Any) -> None:
        name = path.relative_to(data_dir).as_posix()
        series = AcquiredSeries(name, instrument, kind, step, **window)
        earlier = found.get(name)
        if earlier is not None:
            series = replace(
                series,
                start=min(series.start, earlier.start),
                optional=series.optional and earlier.optional,
                history_bars=max(series.history_bars, earlier.history_bars),
            )
        found[name] = series

    if _host_acquires(data):
        candles, funded, universes, fixed = _requirements(document, universe_membership)
        skippable = set().union(*universes) - fixed
        history = _history_bars(document, universe_membership)
        venue = data["exchange"]
        for pair, timeframe in candles:
            step = _timeframe_step(timeframe)
            path = resolve_data_file(
                pair, timeframe, data_dir=data_dir, exchange=venue, market_type="crypto"
            )
            window = {"start": start, "last": end - step, "optional": pair in skippable}
            add(path, pair, "candles", step, history_bars=history[pair, timeframe], **window)
        for pair in sorted(funded):
            path = resolve_series_file(
                pair, "8h", "funding_rate", data_dir=data_dir, exchange=venue
            )
            window = {"start": start, "last": end, "optional": pair in skippable}
            add(path, pair, "funding", timedelta(hours=8), **window)
    for (exchange, pair, timeframe), bars in _market_signal_histories(document):
        step = _timeframe_step(timeframe)
        path = resolve_data_file(
            pair, timeframe, data_dir=data_dir, exchange=exchange, market_type="crypto"
        )
        signal_start = _signal_start(data, start, timeframe, bars)
        window = {"start": signal_start, "last": end - step, "optional": False}
        add(path, pair, "candles", step, history_bars=bars, **window)
    return list(found.values())


def _layered_inputs(
    data_dir: Path, market: str, symbol: str, timeframe: str, sources: Any
) -> set[Path]:
    """The bar layers of one series and the ledger layers that adjust it; empty when none."""

    from ohlryn.data.equity_store import layer_files

    bars = layer_files(
        data_dir, market, timeframe, symbol, main=sources.main(symbol, "bars", timeframe)
    )
    if not bars:
        return set()
    found = {path for _source, path in bars}
    for kind in ("splits", "dividends"):
        found.update(
            path
            for _source, path in layer_files(
                data_dir, market, kind, symbol, main=sources.main(symbol, kind)
            )
        )
    return found


def _declared_inputs(
    document: Mapping[str, object], *, data_dir: Path, venue: str, sources: Any
) -> set[Path]:
    """The declared macro series' files and, with sources, the declared dividends' layers.

    Each must exist. Nothing is added for a candidate that declares neither.
    """

    found: set[Path] = set()
    strategies = document.get("strategies") or []
    assert isinstance(strategies, list)
    for strategy in strategies:
        requirements = strategy_data_requirements(strategy)
        # A signal input's dividends are frozen with its other layers, from
        # its own market (``_signal_files``).
        signal_symbols = {
            symbol for declared in requirements.candle_inputs for symbol in declared.symbols
        }
        for symbol in requirements.dividends if sources is not None else ():
            if symbol in signal_symbols:
                continue
            layered = _layered_inputs(data_dir, venue, symbol, "1d", sources)
            if not any(path.parent.name == "dividends" for path in layered):
                raise ValueError(f"candidate dividend data missing: {symbol}: no source holds it")
            found.update(layered)
        for series_id in requirements.macro:
            from ohlryn.backtest.engine.data import locate_macro_series_file
            from ohlryn.data.macro import MacroSeries

            source, code, cadence = series_id.split(":")
            path = locate_macro_series_file(
                MacroSeries(source=source, code=code, cadence=cadence), data_dir=data_dir
            )
            if not path.is_file():
                raise ValueError(f"candidate macro data missing: {series_id}: {path}")
            found.add(path)
    return found


def _sha256_file(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()
