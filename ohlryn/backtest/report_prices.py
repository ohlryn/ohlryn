"""Read and attest only the candle inputs a completed run declared."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from ohlryn.backtest.data_paths import resolve_data_file
from ohlryn.backtest.engine.artifact import _DATA_FINGERPRINT_DOMAIN
from ohlryn.backtest.engine.data import (
    load_ohlcv_data,
    load_series_data,
    load_stock_data,
    resolve_series_file,
)
from ohlryn.backtest.engine.sessions import normalize_session_name, strategy_history_start
from ohlryn.calendar import get_calendar
from ohlryn.data import format_timeframe, parse_timeframe
from ohlryn.data.equity_store import load_adjusted_bars, parse_data_sources
from ohlryn.data.pipeline import filter_calendar_overlaps
from ohlryn.data.sources.tabular import DataFrameCandleSource
from ohlryn.strategy_data import strategy_data_requirements


def verified_prices(
    spec: dict[str, Any],
    *,
    pair: str,
    timeframe: str,
    data_dir: Path,
    start: str,
    end: str,
    expected_fingerprint: str | None,
    backend: str = "python",
    price_inputs: Sequence[dict[str, Any]] = (),
    series_fingerprints: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    strategies = spec.get("strategies", [])
    run_start = pd.Timestamp(spec["data"].get("start") or start).to_pydatetime()
    run_end = pd.Timestamp(spec["data"].get("end") or end).to_pydatetime()
    history_start = run_start
    for strategy in strategies:
        requirements = strategy_data_requirements(strategy)
        history_start = min(
            history_start,
            strategy_history_start(
                run_start,
                requirements.primary_timeframe,
                requirements.informative_timeframes,
                requirements.required_history_bars,
                {normalize_session_name(strategy.get("calendar", "always_open"))},
            ),
        )
    if price_inputs:
        windows = [r["window"] for r in price_inputs if "window" in r]
        if windows:
            if any(window != windows[0] for window in windows):
                raise ValueError("Price chart unavailable: conflicting native input windows.")
            run_start = pd.Timestamp(windows[0]["start"]).to_pydatetime()
            run_end = pd.Timestamp(windows[0]["end"]).to_pydatetime()
            history_start = pd.Timestamp(windows[0]["history_start"]).to_pydatetime()
    relevant = [s for s in strategies if pair in s.get("instrument_ids", [])]
    exchanges = {s.get("data", spec["data"])["exchange"] for s in relevant}
    if len(exchanges) != 1:
        raise ValueError("Price chart unavailable: ambiguous source receipt for the instrument.")
    exchange = exchanges.pop()
    market = "stock" if exchange == "us" else "crypto"
    calendars = {normalize_session_name(s.get("calendar", "always_open")) for s in relevant}
    venue_protection = any(
        s.get(field, "local") != "local" for s in relevant for field in ("stop_loss", "take_profit")
    )
    calendar = (
        "nyse_rth"
        if market == "stock"
        else next(iter(calendars))
        if len(calendars) == 1 and not venue_protection
        else "always_open"
    )
    timeframes = {
        spelling for s in relevant for spelling in strategy_data_requirements(s).timeframes
    }
    frames = {}
    fingerprints = {}
    declared_sources = spec["data"].get("sources")
    sources = None if declared_sources is None else parse_data_sources(declared_sources)
    for spelling in sorted(timeframes):
        path = resolve_data_file(
            pair, spelling, data_dir=data_dir, exchange=exchange, market_type=market
        ).resolve()
        if not path.is_relative_to(data_dir):
            raise ValueError("Price chart unavailable: input path escapes the approved data root.")
        # The stock reader also opens an adjacent daily adjustment input.
        if market == "stock":
            adjustment = (data_dir / "stocks" / exchange / "1d" / f"{pair}.parquet").resolve()
            if not adjustment.is_relative_to(data_dir):
                raise ValueError(
                    "Price chart unavailable: adjustment input escapes the approved root."
                )
        if market == "stock" and sources is not None:
            # Every layer lives under the data root by construction: a source is
            # a plain directory name, never a path.
            frame, _receipt = load_adjusted_bars(
                data_dir, exchange, pair, spelling, sources, start=history_start, end=run_end
            )
        else:
            loader = load_stock_data if market == "stock" else load_ohlcv_data
            frame = loader(
                pair, spelling, history_start, run_end, data_dir=data_dir, exchange=exchange
            )
        if frame.empty:
            raise ValueError(f"Price chart unavailable: original {spelling} OHLCV is missing.")
        frame["date"] = pd.to_datetime(frame["date"], utc=True)
        duration = parse_timeframe(spelling)
        frame = filter_calendar_overlaps(
            frame, get_calendar(calendar), duration, open_time_column="date"
        )
        if not backend.endswith(".rust"):
            fingerprints[format_timeframe(duration)] = DataFrameCandleSource(
                pair, duration, frame
            ).fingerprint()
        frames[spelling] = frame
    if backend.endswith(".rust"):
        actual = _native_receipt(
            relevant,
            frames,
            backend,
            price_inputs,
            pair=pair,
            data_dir=data_dir,
            exchange=exchange,
            start=history_start,
            end=run_end,
            series_fingerprints=series_fingerprints or {},
        )
    elif len(fingerprints) == 1:
        actual = next(iter(fingerprints.values()))
    else:
        digest = hashlib.sha256(_DATA_FINGERPRINT_DOMAIN)
        for spelling, fingerprint in sorted(fingerprints.items()):
            digest.update(f"{spelling}:{fingerprint}\n".encode())
        actual = digest.hexdigest()
    if actual != expected_fingerprint:
        raise ValueError(
            "Price chart unavailable: input OHLCV does not match the canonical data receipt. "
            "Restore the original run inputs."
        )
    frame = frames[timeframe]
    # History attests the run but the viewer displays only its simulation window.
    frame = frame[(frame["date"] >= run_start) & (frame["date"] <= run_end)].sort_values("date")
    return [
        {
            "timestamp": row[0].isoformat(),
            **dict(zip(("open", "high", "low", "close", "volume"), row[1:], strict=True)),
        }
        for row in frame.loc[:, ["date", "open", "high", "low", "close", "volume"]].itertuples(
            index=False, name=None
        )
    ]


def _native_frame_digest(frame: pd.DataFrame) -> bytes:
    """crates/ohlryn-provider/src/run.rs::frame_digest, before analysis.

    The bridge passes only OHLCV and declared auxiliary columns, with epoch
    milliseconds and little-endian IEEE-754 bits (including missing values).
    """
    digest = hashlib.sha256(b"ohlryn.native.frame.v1\0")
    dates = pd.DatetimeIndex(frame["date"])
    if (dates.as_unit("ns").asi8 % 1_000_000).any():
        raise ValueError(
            "Price chart unavailable: timestamp precision does not match native receipt."
        )
    times = dates.as_unit("ms").asi8
    digest.update(times.astype("<i8").tobytes())
    for name in sorted(set(frame.columns) - {"date"}):
        digest.update(name.encode() + b"\0")
        digest.update(np.asarray(frame[name], dtype="<f8").tobytes())
    return digest.digest()


def _native_receipt(
    strategies: list[dict[str, Any]],
    frames: dict[str, pd.DataFrame],
    backend: str,
    receipts: Sequence[dict[str, Any]],
    *,
    pair: str,
    data_dir: Path,
    exchange: str,
    start: Any,
    end: Any,
    series_fingerprints: dict[str, str],
) -> str:
    inputs = []
    for strategy in strategies:
        primary = strategy["timeframe"]
        configured = strategy.get("informative_timeframes", [])
        receipt = next(
            (
                r
                for r in receipts
                if r["strategy_id"] == strategy["id"] and pair in r["instrument_ids"]
            ),
            None,
        )
        if receipts and receipt is None:
            raise ValueError("Price chart unavailable: native input declaration is missing.")
        resampled = receipt["resampled_timeframes"] if receipt is not None else []
        # Historical trading-strategies SampleLadderStrategy hashes this internal-only
        # frame marker. Its stored receipt still has to match; no strategy code
        # is imported and no stored informative input is replaced by a resample.
        if (
            receipt is None
            and backend == "trading-strategies.rust"
            and strategy["class_name"] == "SampleLadderStrategy"
        ):
            resampled = [strategy.get("strategy_params", {}).get("confirmation_timeframe", "480m")]
        auxiliary = (
            receipt["auxiliary_series"]
            if receipt is not None
            else [
                name
                for name in ("open_interest",)
                if f"{pair}:{name}:{format_timeframe(parse_timeframe(primary))}"
                in series_fingerprints
            ]
        )
        base = frames[primary].loc[:, ["date", "open", "high", "low", "close", "volume"]]
        for name in auxiliary:
            if name != "open_interest":
                raise ValueError("Price chart unavailable: unknown native auxiliary input.")
            path = resolve_series_file(
                pair, primary, "oi", data_dir=data_dir, exchange=exchange
            ).resolve()
            if not path.is_relative_to(data_dir):
                raise ValueError(
                    "Price chart unavailable: auxiliary input escapes the approved data root."
                )
            series = load_series_data(
                pair, primary, "oi", start, end, data_dir=data_dir, exchange=exchange
            )
            series["date"] = pd.to_datetime(series["date"], utc=True)
            base = base.merge(series[["date", name]], on="date", how="left", validate="one_to_one")
        digest = hashlib.sha256(_native_frame_digest(base))
        for timeframe in [*configured, *(tf for tf in resampled if tf not in configured)]:
            digest.update(timeframe.encode() + b"\0")
            digest.update(
                _native_frame_digest(
                    frames[timeframe].loc[:, ["date", "open", "high", "low", "close", "volume"]]
                )
                if timeframe in configured
                else b"resampled-from-base"
            )
        inputs.append((f"{strategy['id']}:{primary}", digest.digest()))
    digest = hashlib.sha256(b"ohlryn.native.inputs.v1\0")
    for label, fingerprint in sorted(inputs):
        digest.update(label.encode() + b"\0" + fingerprint)
    return digest.hexdigest()
