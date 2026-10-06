"""Read and attest only the candle inputs a completed run declared."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import pandas as pd

from ohlryn.backtest.data_paths import resolve_data_file
from ohlryn.backtest.engine.artifact import _DATA_FINGERPRINT_DOMAIN
from ohlryn.backtest.engine.data import load_ohlcv_data, load_stock_data
from ohlryn.backtest.engine.sessions import normalize_session_name, warmup_start
from ohlryn.calendar import get_calendar
from ohlryn.data import format_timeframe, parse_timeframe
from ohlryn.data.pipeline import filter_calendar_overlaps
from ohlryn.data.sources.tabular import DataFrameCandleSource
from ohlryn.strategy_data import strategy_data_requirements
from ohlryn.warmup import resolve_warmup_budget


def verified_prices(
    spec: dict[str, Any],
    *,
    pair: str,
    timeframe: str,
    data_dir: Path,
    start: str,
    end: str,
    expected_fingerprint: str | None,
) -> list[dict[str, Any]]:
    strategies = spec.get("strategies", [])
    run_start = pd.Timestamp(spec["data"].get("start") or start).to_pydatetime()
    run_end = pd.Timestamp(spec["data"].get("end") or end).to_pydatetime()
    history_start = run_start
    for strategy in strategies:
        requirements = strategy_data_requirements(strategy)
        calendar = normalize_session_name(strategy.get("calendar", "always_open"))
        for spelling, bars in resolve_warmup_budget(
            requirements.primary_timeframe,
            requirements.informative_timeframes,
            requirements.required_history_bars,
        ).items():
            history_start = min(history_start, warmup_start(run_start, spelling, bars, calendar))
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
        loader = load_stock_data if market == "stock" else load_ohlcv_data
        frame = loader(pair, spelling, history_start, run_end, data_dir=data_dir, exchange=exchange)
        if frame.empty:
            raise ValueError(f"Price chart unavailable: original {spelling} OHLCV is missing.")
        frame["date"] = pd.to_datetime(frame["date"], utc=True)
        duration = parse_timeframe(spelling)
        frame = filter_calendar_overlaps(
            frame, get_calendar(calendar), duration, open_time_column="date"
        )
        fingerprints[format_timeframe(duration)] = DataFrameCandleSource(
            pair, duration, frame
        ).fingerprint()
        frames[spelling] = frame
    if len(fingerprints) == 1:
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
