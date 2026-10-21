"""Bounded, read-only chart service, independent of strategy and order state."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import sys
import time
from collections import OrderedDict
from datetime import UTC, datetime
from typing import Any

import pandas as pd

from ohlryn import indicators
from ohlryn.application.live.chart_catalog import LIMITS, ChartQueryError, catalog, parse_specs

VENUE_TIMEFRAMES = {
    "bybit": "1m 3m 5m 15m 30m 1h 2h 4h 6h 12h 1d 1w 1M".split(),
    "binance": "1m 3m 5m 15m 30m 1h 2h 4h 6h 8h 12h 1d 3d 1w 1M".split(),
    "kis": "1m 3m 5m 10m 15m 30m 1h 2h 4h 1d".split(),
}
TIMEFRAMES = list(dict.fromkeys(t for values in VENUE_TIMEFRAMES.values() for t in values))


class ManualChartRead:
    def __init__(self, venue, *, venue_id: str, canonical, clock=None):
        self.venue, self.venue_id, self.canonical = venue, venue_id, canonical
        self.clock = clock or (lambda: datetime.now(UTC))
        self._reads, self._calculations = asyncio.Semaphore(2), asyncio.Semaphore(1)
        self._cache: OrderedDict[str, tuple[float, int, dict]] = OrderedDict()
        self._bytes = 0
        self._pending: dict[str, asyncio.Task] = {}
        self._waiters: dict[str, int] = {}

    def _source(self, instrument: str, timeframe: str | None = None) -> dict:
        return {
            "venue": self.venue_id,
            "instrument": self.canonical(instrument),
            "timeframe": timeframe,
            "adjustment": "split_dividend_adjusted"
            if self.venue_id == "kis" and timeframe == "1d"
            else "timeframe_dependent"
            if self.venue_id == "kis" and timeframe is None
            else "traded",
            "revision": "manual-chart-v1",
        }

    def _timeframe(self, timeframe: str):
        if timeframe not in VENUE_TIMEFRAMES.get(self.venue_id, []):
            raise ChartQueryError("unsupported_timeframe")

    async def capabilities(self, instrument: str) -> dict:
        enabled = callable(getattr(self.venue, "fetch_chart_candles", None))
        return {
            "version": 1,
            "source": self._source(instrument),
            "limits": LIMITS,
            "timeframes": [
                {
                    "id": tf,
                    "label": tf,
                    "supported": enabled and tf in VENUE_TIMEFRAMES.get(self.venue_id, []),
                    "reason": None
                    if enabled and tf in VENUE_TIMEFRAMES.get(self.venue_id, [])
                    else "Venue adapter does not support this timeframe",
                    "interval_kind": "calendar_month" if tf == "1M" else "fixed",
                }
                for tf in TIMEFRAMES
            ],
            "indicators": catalog(),
        }

    async def _cached(self, key: str, ttl: int, operation):
        cached = self._cache.get(key)
        if cached and cached[0] > time.monotonic():
            self._cache.move_to_end(key)
            return cached[2]
        task = self._pending.get(key)
        if task is not None and task.cancelling():
            raise ChartQueryError("chart_busy_retry")
        if task is None:
            if len(self._pending) >= 16:
                raise ChartQueryError("chart_busy_retry")

            async def run():
                try:
                    result = await operation()
                    size = await asyncio.to_thread(_document_bytes, result)
                    if size <= 64 * 1024 * 1024:
                        previous = self._cache.pop(key, None)
                        if previous:
                            self._bytes -= previous[1]
                        self._cache[key] = (time.monotonic() + ttl, size, result)
                        self._bytes += size
                        while len(self._cache) > 64 or self._bytes > 64 * 1024 * 1024:
                            self._bytes -= self._cache.popitem(last=False)[1][1]
                    return result
                finally:
                    self._pending.pop(key, None)

            task = asyncio.create_task(run())
            # A disconnected waiter must not cancel a running worker or release its slot.
            task.add_done_callback(lambda done: done.exception() if not done.cancelled() else None)
            self._pending[key] = task
        self._waiters[key] = self._waiters.get(key, 0) + 1
        try:
            return await asyncio.shield(task)
        finally:
            self._waiters[key] -= 1
            if self._waiters[key] == 0:
                self._waiters.pop(key)
                if not task.done():
                    task.cancel()

    async def _page(self, instrument: str, timeframe: str, limit: int, before: int | None):
        async with self._reads:
            page = await self.venue.fetch_chart_candles(
                self.canonical(instrument), timeframe, limit=limit, before=before
            )
        rows = {
            int(row["time"]): row
            for row in page["candles"]
            if before is None or row["time"] < before
        }
        ordered = [rows[key] for key in sorted(rows)][-limit:]
        cursor = ordered[0]["time"] if ordered else page.get("next_before")
        if cursor is not None and before is not None and cursor >= before:
            cursor = None
        return {
            **page,
            "candles": ordered,
            "next_before": cursor,
            "source": self._source(instrument, timeframe),
            "observed_at": int(self.clock().timestamp()),
        }

    async def candles(self, instrument: str, timeframe: str, limit=300, before=None) -> dict:
        self._timeframe(timeframe)
        if not 1 <= limit <= 1000 or before is not None and not 0 < before <= 4102444800:
            raise ChartQueryError("invalid_candle_query")
        key = json.dumps([self._source(instrument, timeframe), limit, before], sort_keys=True)
        now = self.clock()
        if timeframe == "1M":
            open_time = int(
                now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp()
            )
        else:
            seconds = (
                int(timeframe[:-1]) * {"m": 60, "h": 3600, "d": 86400, "w": 604800}[timeframe[-1]]
            )
            offset = 4 * 86400 if timeframe.endswith("w") else 0
            open_time = (int(now.timestamp()) - offset) // seconds * seconds + offset
        ttl = 2 if before is None or before > open_time else 60
        return await self._cached(
            key, ttl, lambda: self._page(instrument, timeframe, limit, before)
        )

    async def calculate(
        self, instrument: str, timeframe: str, start: int, end: int, specs: str
    ) -> dict:
        self._timeframe(timeframe)
        if not 0 < start <= end <= 4102444800:
            raise ChartQueryError("invalid_window")
        parsed = parse_specs(specs)
        spec_hash = hashlib.sha256(json.dumps(parsed, sort_keys=True).encode()).hexdigest()[:20]
        source = self._source(instrument, timeframe)
        key = json.dumps([source, start, end, spec_hash], sort_keys=True)

        async def compute():
            # Backward pages share the exact source and cache as visible candles.
            rows: dict[int, dict] = {}
            cursor, boundary, seed_count = end + 1, False, 0
            for _ in range(LIMITS["venue_pages"]):
                page = await self.candles(instrument, timeframe, 1000, cursor)
                rows.update({row["time"]: row for row in page["candles"]})
                if sum(start <= stamp <= end for stamp in rows) > LIMITS["window_bars"]:
                    raise ChartQueryError("window_budget_exceeded")
                seed_count = sum(stamp < start for stamp in rows)
                if seed_count >= LIMITS["seed_bars"] or page["has_more"] is False:
                    boundary = page["has_more"] is False
                    break
                next_cursor = page.get("next_before")
                if next_cursor is None or next_cursor >= cursor:
                    break
                cursor = next_cursor
            ordered = [rows[stamp] for stamp in sorted(rows)]
            window = [row for row in ordered if row["time"] >= start]
            seed = [row for row in ordered if row["time"] < start][-LIMITS["seed_bars"] :]
            if ordered and ordered[0]["time"] > start and not boundary:
                raise ChartQueryError("window_page_budget_exceeded")
            async with self._calculations:
                worker = asyncio.create_task(
                    asyncio.to_thread(
                        _calculate,
                        seed + window,
                        parsed,
                        start,
                        end,
                        spec_hash,
                        source,
                        seed_count < LIMITS["seed_bars"],
                    )
                )
                try:
                    return await asyncio.shield(worker)
                except asyncio.CancelledError:
                    # Python threads cannot be killed. Keep the single calculation
                    # slot until this bounded worker exits, then discard its result.
                    await worker
                    raise

        return await self._cached(key, 2, compute)


def _document_bytes(document) -> int:
    """Count retained Python objects, rather than undercounting JSON wire bytes."""
    pending, seen, total = [document], set(), 0
    while pending:
        value = pending.pop()
        identity = id(value)
        if identity in seen:
            continue
        seen.add(identity)
        total += sys.getsizeof(value)
        if isinstance(value, dict):
            pending.extend(value.keys())
            pending.extend(value.values())
        elif isinstance(value, (list, tuple)):
            pending.extend(value)
    return total


def _calculate(
    rows: list[dict],
    specs: list[dict],
    start: int,
    end: int,
    spec_hash: str,
    source: dict,
    insufficient: bool,
) -> dict:
    # Canonical rolling matrices materialize a rows × length array. Estimate
    # the largest scratch allocation plus retained points before executing it.
    entries = {entry["id"]: entry for entry in catalog()}
    window_count = sum(start <= row["time"] <= end for row in rows)
    outputs = sum(
        len(
            entries[spec["id"]]["output_variants"].get(
                spec["params"].get("stoch_type"), entries[spec["id"]]["outputs"]
            )
        )
        for spec in specs
    )
    matrix_ids = {"wma", "hma", "alma", "swma", "sinma", "pwma", "fwma", "avgdev", "cci"}
    scratch = max(
        (
            len(rows)
            * spec["params"].get("length", 1)
            * (24 if spec["id"] in {"avgdev", "cci"} else 8)
            for spec in specs
            if spec["id"] in matrix_ids
        ),
        default=0,
    )
    if scratch + outputs * window_count * 320 > LIMITS["working_bytes"]:
        raise ChartQueryError("calculation_memory_budget_exceeded")
    deadline = time.monotonic() + LIMITS["calculation_seconds"]
    frame = pd.DataFrame(rows, columns=["time", "open", "high", "low", "close", "volume"])
    frame.index = pd.to_datetime(frame["time"], unit="s", utc=True)
    frame["date"] = frame.index
    result: dict[str, Any] = {
        "spec_hash": spec_hash,
        "calculation_origin": rows[0]["time"] if rows else None,
        "input_end": rows[-1]["time"] if rows else None,
        "series": [],
        "status": "insufficient_history" if insufficient else "ready",
        "source": source,
    }
    if not rows:
        result["status"] = "insufficient_history"
        return result
    for spec in specs:
        if time.monotonic() > deadline:
            raise ChartQueryError("calculation_time_budget_exceeded")
        output = getattr(indicators, spec["id"])(frame, **spec["params"])
        if isinstance(output, pd.Series):
            output = output.to_frame(name=spec["id"])
        metadata = {column["column"]: column for column in entries[spec["id"]]["outputs"]}
        for column in output.columns:
            meta = metadata.get(column, {"style": "line", "pane": spec["pane"]})
            points = []
            for stamp, value in zip(frame["time"], output[column], strict=True):
                if start <= stamp <= end:
                    points.append(
                        {
                            "time": int(stamp),
                            "value": float(value)
                            if pd.notna(value) and math.isfinite(value)
                            else None,
                        }
                    )
            missing = any(point["value"] is None for point in points)
            result["series"].append(
                {
                    "instance_id": spec["instance_id"],
                    "column": column,
                    "pane": "separate"
                    if spec["id"] == "supertrend" and column == "in_uptrend"
                    else spec["pane"],
                    "style": meta["style"],
                    "points": points,
                    "status": "warming"
                    if missing
                    else "insufficient_history"
                    if insufficient
                    else "ready",
                    "null_reason": "warmup_or_nonfinite" if missing else None,
                }
            )
    return result
