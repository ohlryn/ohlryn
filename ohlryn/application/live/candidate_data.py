"""Prepare and identify the public market data a candidate backtest reads."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import shutil
import sys
import time
from collections.abc import Mapping
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event, Thread

from ohlryn.application.live.candidate_progress import emit_event
from ohlryn.backtest.data_paths import resolve_data_file, resolve_series_file
from ohlryn.config import load_backtest_spec_file, parse_jsonc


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


def _requirements(document: dict) -> tuple[list[tuple[str, str]], set[str]]:
    candles: set[tuple[str, str]] = set()
    funded: set[str] = set()
    for entry in document["strategies"]:
        if "instrument_universe" in entry:
            raise ValueError("candidate data preparation requires fixed strategy instruments")
        requirements = entry.get("data_requirements") or {}
        live = entry.get("live") or {}
        timeframes = {
            requirements.get("primary_timeframe", entry["timeframe"]),
            *requirements.get("informative_timeframes", ()),
            *live.get("informative_timeframes", ()),
        }
        pairs = {_instrument_id(item) for item in entry["instruments"]}
        candles.update((pair, timeframe) for pair in pairs for timeframe in timeframes)
        model = entry.get("cost_model") or document.get("cost_model") or {}
        funding = model.get("funding", False)
        enabled = funding if isinstance(funding, bool) else (funding or {}).get("enabled", False)
        if enabled:
            funded.update(pair for pair in pairs if ":" in pair)
    return sorted(candles), funded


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


def prepare_candidate_data(
    config: Path,
    *,
    data_dir: Path,
    snapshot_dir: Path | None = None,
    acquire: bool = True,
    as_of: datetime | None = None,
) -> dict[str, object]:
    """Fill missing closed candles/funding and fingerprint exact stored files.

    Progress goes to stderr; stdout belongs to the CLI's one JSON result.
    A changed file means a changed candidate input, even when the capsule is
    unchanged. The five-minute grace avoids requesting a just-closed candle
    before the public source has published it.
    """

    spec = load_backtest_spec_file(config)
    document = parse_jsonc(config.read_text(encoding="utf-8"))
    if not isinstance(document, dict):
        raise ValueError("candidate document must be an object")
    venue = spec.data["exchange"]
    market_type = spec.data["market_type"]
    acquire = acquire and market_type == "crypto" and venue in {"binance", "bybit"}
    moment = (as_of or datetime.now(UTC) - timedelta(minutes=5)).astimezone(UTC)
    end = min(moment, _moment(spec.data["end"])) if "end" in spec.data else moment
    # A server's already stored prefix is incidental state. Use the same
    # source-aware lower bound as reference refresh so a fresh host and an old
    # host do not silently verify different historical windows.
    start = (
        _moment(spec.data["start"]) if "start" in spec.data else datetime(2017, 1, 1, tzinfo=UTC)
    )
    candles, funded = _requirements(document)
    paths: set[Path] = set()
    first_by_pair: dict[str, datetime] = {}
    tasks = len(candles) + len(funded)
    _progress(
        f"data: {venue} {tasks} series, start={start.isoformat()}, "
        f"end={end.isoformat()}, mode={'acquire' if acquire else 'existing'}",
        location=os.environ.get("OHLRYN_PROGRESS_LOCATION", "local"),
        activity="Checking market data",
        current=0,
        total=tasks,
        status="running",
    )
    for index, (pair, timeframe) in enumerate(candles, 1):
        path = resolve_data_file(
            pair,
            timeframe,
            data_dir=data_dir,
            exchange=venue,
            market_type=market_type,
        )
        if not acquire:
            if not path.is_file():
                raise ValueError(f"candidate candle data missing: {pair} {timeframe}: {path}")
            paths.add(path)
            _progress(
                f"data {index}/{tasks}: {pair} {timeframe} ready (existing)",
                location=os.environ.get("OHLRYN_PROGRESS_LOCATION", "local"),
                activity=f"{pair} {timeframe}",
                current=index,
                total=tasks,
                status="existing",
            )
            continue
        _progress(
            f"data {index}/{tasks}: {venue} {pair} {timeframe} checking",
            location=os.environ.get("OHLRYN_PROGRESS_LOCATION", "local"),
            activity=f"{pair} {timeframe}",
            current=index - 1,
            total=tasks,
            status="checking",
        )
        with _heartbeat(f"{pair} {timeframe}"):
            result = ensure_candle_coverage(
                pair, timeframe, data_dir=data_dir, venue=venue, as_of=end, start=start
            )
        if not result.complete or result.frame.empty:
            raise ValueError(
                f"candidate candle data incomplete: {pair} {timeframe}: "
                f"{result.unavailable_segments} {result.remaining_gaps}"
            )
        first = result.frame["date"].min().to_pydatetime()
        first_by_pair[pair] = min(first, first_by_pair.get(pair, first))
        paths.add(path)
        _progress(
            f"data {index}/{tasks}: {pair} {timeframe} ready "
            f"({len(result.frame)} candles, {'updated' if result.written else 'unchanged'})",
            location=os.environ.get("OHLRYN_PROGRESS_LOCATION", "local"),
            activity=f"{pair} {timeframe}",
            current=index,
            total=tasks,
            status="updated" if result.written else "unchanged",
        )
    for index, pair in enumerate(sorted(funded), len(candles) + 1):
        path = resolve_series_file(pair, "8h", "funding_rate", data_dir=data_dir, exchange=venue)
        if not acquire:
            if not path.is_file():
                raise ValueError(f"candidate funding data missing: {pair}: {path}")
            paths.add(path)
            _progress(
                f"data {index}/{tasks}: {pair} funding ready (existing)",
                location=os.environ.get("OHLRYN_PROGRESS_LOCATION", "local"),
                activity=f"{pair} funding",
                current=index,
                total=tasks,
                status="existing",
            )
            continue
        _progress(
            f"data {index}/{tasks}: {venue} {pair} funding checking",
            location=os.environ.get("OHLRYN_PROGRESS_LOCATION", "local"),
            activity=f"{pair} funding",
            current=index - 1,
            total=tasks,
            status="checking",
        )
        with _heartbeat(f"{pair} funding"):
            result = ensure_funding_coverage(
                pair,
                data_dir=data_dir,
                venue=venue,
                start=first_by_pair[pair],
                end=end,
                as_of=moment,
            )
        if not result.complete:
            raise ValueError(
                f"candidate funding data incomplete: {pair}: {result.unavailable_segments}"
            )
        paths.add(path)
        _progress(
            f"data {index}/{tasks}: {pair} funding ready "
            f"({'updated' if result.written else 'unchanged'})",
            location=os.environ.get("OHLRYN_PROGRESS_LOCATION", "local"),
            activity=f"{pair} funding",
            current=index,
            total=tasks,
            status="updated" if result.written else "unchanged",
        )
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
    payload = json.dumps(files, sort_keys=True, separators=(",", ":")).encode()
    return {
        "data_digest": hashlib.sha256(payload).hexdigest(),
        "as_of": moment.isoformat(),
        "files": files,
    }


def _sha256_file(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()
