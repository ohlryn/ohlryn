"""Read-only Manual chart fixture server. No credentials, accounts or venue network.

Run: PYTHONPATH=. .venv/bin/python scripts/manual_chart_mock.py --port 19001
Connect a separate console dev server to http://127.0.0.1:19001 (no login).
"""

from __future__ import annotations

import argparse
from functools import lru_cache

import numpy as np
import pandas as pd
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from ohlryn.application.live.chart_catalog import ChartQueryError
from ohlryn.application.live.manual_chart import ManualChartRead

app = FastAPI()
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://127.0.0.1:15173"],
    allow_methods=["GET"],
    allow_headers=["*"],
)
metrics = {"writes": 0, "history_reads": 0, "calculations": 0}


@lru_cache(maxsize=20)
def fixture(timeframe: str) -> list[dict]:
    freq = "MS" if timeframe == "1M" else timeframe.replace("m", "min")
    size = 240 if timeframe == "1M" else 12000
    dates = pd.date_range(end="2026-10-21T00:00:00Z", periods=size, freq=freq)
    rng = np.random.default_rng(42)
    close = 100 + np.cumsum(rng.normal(0, 0.12, size))
    return [
        {
            "time": int(stamp.timestamp()),
            "open": float(price - 0.1),
            "high": float(price + 0.5),
            "low": float(price - 0.5),
            "close": float(price),
            "volume": float(100 + i % 30),
        }
        for i, (stamp, price) in enumerate(zip(dates, close, strict=True))
    ]


class FixtureVenue:
    async def fetch_chart_candles(self, symbol, timeframe, *, limit, before):
        if before is not None:
            metrics["history_reads"] += 1
        rows = [row for row in fixture(timeframe) if before is None or row["time"] < before]
        return {
            "candles": rows[-limit:],
            "has_more": len(rows) > limit,
            "boundary_reason": "unconfirmed" if len(rows) > limit else "fixture_start",
        }


chart = ManualChartRead(FixtureVenue(), venue_id="bybit", canonical=str)


@app.middleware("http")
async def forbid_writes(request, call_next):
    if request.method not in ("GET", "OPTIONS", "HEAD"):
        metrics["writes"] += 1
        return JSONResponse({"detail": "Fixture backend refuses every write"}, status_code=405)
    return await call_next(request)


@app.exception_handler(ChartQueryError)
async def bad_query(_request, error):
    return JSONResponse({"detail": {"code": error.code}}, status_code=422)


@app.get("/metrics")
async def read_metrics():
    return metrics


@app.get("/api/v1/console/manual/chart/capabilities")
async def capabilities(instrument: str):
    return await chart.capabilities(instrument)


@app.get("/api/v1/console/manual/chart/candles")
async def candles(
    instrument: str, timeframe: str = "1h", limit: int = 300, before: int | None = None
):
    return await chart.candles(instrument, timeframe, limit, before)


@app.get("/api/v1/console/manual/chart/indicators")
async def calculate(instrument: str, timeframe: str, start: int, end: int, specs: str = Query(...)):
    metrics["calculations"] += 1
    return await chart.calculate(instrument, timeframe, start, end, specs)


@app.get("/api/v1/console/manual/candles")
async def old_candles(instrument: str, timeframe: str = "1h", limit: int = 300):
    return (await chart.candles(instrument, timeframe, limit))["candles"]


@app.get("/api/v1/console/venue")
async def venue():
    return {"currency": "USDT", "cash_account": False}


@app.get("/api/v1/console/bots")
async def bots():
    return {"bots": [], "streams": [], "uptime_seconds": 100}


@app.get("/api/v1/console/entry_blocks")
async def blocks():
    return []


@app.get("/api/v1/console/manual")
async def manual():
    return {
        "owner": "manual",
        "instruments": ["BTC/USDT:USDT", "ETH/USDT:USDT"],
        "observed_at": "2026-10-21T00:00:00Z",
        "account": {
            "wallet": 1000,
            "available": 800,
            "unrealized_pnl": 0,
            "margin_policy": "cross",
        },
        "holdings": [],
        "orders": [],
        "residuals": [],
        "watchlist": ["BTC/USDT:USDT", "ETH/USDT:USDT"],
    }


@app.get("/api/v1/console/manual/quote")
async def quote(instrument: str):
    return {
        "instrument_id": instrument,
        "tradable": True,
        "refusal": None,
        "price": fixture("1h")[-1]["close"],
        "mark_price": None,
        "funding_rate": 0.0001,
        "next_funding_at": None,
        "price_precision": 2,
        "min_quantity": 0.001,
        "min_notional": 5,
        "leverage": 1,
        "leverage_fixed_by": None,
        "declared_by": [],
        "strategy_positions": [],
        "strategy_net": None,
    }


@app.get("/api/v1/console/manual/instruments")
async def instruments(q: str = ""):
    return [
        {"instrument_id": symbol, "strategy_id": None, "held": False}
        for symbol in ("BTC/USDT:USDT", "ETH/USDT:USDT")
        if q.lower() in symbol.lower()
    ]


@app.get("/api/v1/console/manual/history")
async def history():
    return []


@app.get("/{path:path}")
async def missing(path: str):
    raise HTTPException(404)


if __name__ == "__main__":
    import uvicorn

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=19001)
    args = parser.parse_args()
    uvicorn.run(app, host="127.0.0.1", port=args.port)
