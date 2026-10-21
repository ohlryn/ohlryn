"""Manual chart reads use the canonical indicator implementation and bounded history."""

import inspect
import json
from pathlib import Path

import pandas as pd
import pytest

from ohlryn import indicators
from ohlryn.application.live.manual_chart import ManualChartRead


class Venue:
    def __init__(self):
        self.calls = []

    async def fetch_chart_candles(self, symbol, timeframe, *, limit, before):
        self.calls.append((symbol, timeframe, limit, before))
        end = before or 1_800_000_000
        return {
            "candles": [
                {
                    "time": end - i * 60,
                    "open": 100.0,
                    "high": 102.0,
                    "low": 99.0,
                    "close": 101.0,
                    "volume": 10.0,
                }
                for i in range(limit, 0, -1)
            ],
            "has_more": None,
            "boundary_reason": "unconfirmed",
        }


async def test_capabilities_publish_every_canonical_function_and_exact_defaults():
    service = ManualChartRead(Venue(), venue_id="bybit", canonical=str)
    result = await service.capabilities("BTC/USDT:USDT")
    catalog = {entry["id"]: entry for entry in result["indicators"]}
    assert set(catalog) == set(indicators.__all__)
    contracts = json.loads(Path("tests/fixtures/indicators-golden.json").read_text())["contracts"]
    for name, entry in catalog.items():
        defaults = {
            p.name: p.default
            for p in inspect.signature(getattr(indicators, name)).parameters.values()
            if p.name != "dataframe"
        }
        assert {p["name"]: p["default"] for p in entry["params"]} == defaults
        assert [column["column"] for column in entry["outputs"]] == contracts[name]["columns"]
    assert {t["id"] for t in result["timeframes"] if t["supported"]} == {
        "1m",
        "3m",
        "5m",
        "15m",
        "30m",
        "1h",
        "2h",
        "4h",
        "6h",
        "12h",
        "1d",
        "1w",
        "1M",
    }


async def test_history_keeps_exclusive_cursor_and_polling_is_single_flight():
    import asyncio

    venue = Venue()
    service = ManualChartRead(venue, venue_id="bybit", canonical=lambda _: "BTC/USDT:USDT")
    first, second = await asyncio.gather(service.candles("BTC", "1m"), service.candles("BTC", "1m"))
    assert first == second
    assert len(venue.calls) == 1
    older = await service.candles("BTC", "1m", before=first["next_before"])
    assert max(row["time"] for row in older["candles"]) < min(
        row["time"] for row in first["candles"]
    )
    assert older["has_more"] is None


async def test_calculations_match_canonical_and_return_nulls_and_candle_outputs():
    service = ManualChartRead(Venue(), venue_id="bybit", canonical=str)
    end = 1_800_000_000
    specs = json.dumps(
        [
            {"instance_id": "sma", "id": "sma", "params": {"length": 20}},
            {"instance_id": "ha", "id": "heikin_ashi"},
            {"instance_id": "macd", "id": "macd"},
        ]
    )
    result = await service.calculate("BTC", "1m", end - 100 * 60, end, specs)
    series = {entry["column"]: entry for entry in result["series"]}
    assert series["sma"]["points"][-1]["value"] == 101
    assert len([s for s in series.values() if s["style"] == "candle"]) == 4
    assert series["histogram"]["style"] == "histogram"
    assert result["calculation_origin"] < end - 5000 * 60
    assert len(series["sma"]["points"]) <= 101
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize(
    "spec",
    [
        {"id": "__import__", "instance_id": "x"},
        {"id": "sma", "instance_id": "x", "params": {"length": True}},
        {"id": "sma", "instance_id": "x", "params": {"length": 2001}},
        {"id": "sma", "instance_id": "x", "params": {"code": "print(1)"}},
        {"id": "macd", "instance_id": "x", "params": {"fast_length": 30}},
        {"id": "stochastic", "instance_id": "x", "params": {"stoch_type": "arbitrary"}},
    ],
)
async def test_invalid_indicator_requests_do_not_reach_the_venue(spec):
    from ohlryn.application.live.chart_catalog import ChartQueryError

    venue = Venue()
    service = ManualChartRead(venue, venue_id="bybit", canonical=str)
    with pytest.raises(ChartQueryError):
        await service.calculate("BTC", "1m", 1, 100, json.dumps([spec]))
    assert not venue.calls


@pytest.mark.parametrize("name", indicators.__all__)
async def test_every_chart_output_matches_canonical_values(name):
    from test_indicators import _ohlcv

    frame = _ohlcv()
    stamps = (pd.DatetimeIndex(frame["date"]).as_unit("s").asi8).tolist()
    rows = [
        {
            "time": stamp,
            **{
                column: float(frame.iloc[i][column])
                for column in ("open", "high", "low", "close", "volume")
            },
        }
        for i, stamp in enumerate(stamps)
    ]

    class FixtureVenue:
        async def fetch_chart_candles(self, symbol, timeframe, *, limit, before):
            return {
                "candles": [row for row in rows if before is None or row["time"] < before][-limit:],
                "has_more": False,
                "boundary_reason": "fixture_start",
            }

    result = await ManualChartRead(FixtureVenue(), venue_id="bybit", canonical=str).calculate(
        "BTC", "1h", stamps[0], stamps[-1], json.dumps([{"id": name, "instance_id": "fixture"}])
    )
    expected = getattr(indicators, name)(frame)
    if isinstance(expected, pd.Series):
        expected = expected.to_frame(name=name)
    assert [entry["column"] for entry in result["series"]] == list(expected.columns)
    for entry in result["series"]:
        actual = pd.Series([point["value"] for point in entry["points"]], dtype=float)
        pd.testing.assert_series_equal(
            actual,
            expected[entry["column"]].reset_index(drop=True).astype(float),
            check_names=False,
        )


@pytest.mark.parametrize("venue", ["binance", "bybit"])
async def test_monthly_reverse_cursor_reaches_venue_without_fixed_duration(venue):
    from unittest.mock import AsyncMock

    from ohlryn.live.exchange.binance._rest import BinanceFuturesClient
    from ohlryn.live.exchange.bybit._rest import BybitFuturesClient

    cls = BinanceFuturesClient if venue == "binance" else BybitFuturesClient
    client = object.__new__(cls)
    january = int(pd.Timestamp("2024-01-01", tz="UTC").timestamp())
    february = int(pd.Timestamp("2024-02-01", tz="UTC").timestamp())
    march = int(pd.Timestamp("2024-03-01", tz="UTC").timestamp())
    rows = [[stamp * 1000, "1", "2", "0", "1", "10"] for stamp in (january, february)]
    client._request_async = AsyncMock(
        return_value=rows if venue == "binance" else {"result": {"list": rows[::-1]}}
    )
    result = await ManualChartRead(client, venue_id=venue, canonical=str).candles(
        "BTC/USDT:USDT", "1M", before=march
    )
    params = client._request_async.call_args.kwargs["params"]
    assert params["endTime" if venue == "binance" else "end"] == march * 1000 - 1
    assert [row["time"] for row in result["candles"]] == [january, february]
    assert result["next_before"] == january


async def test_kis_chart_reads_first_minute_fixture():
    from _kis_fixtures import FakeResponse, initialized_client, load

    client, session = await initialized_client()
    session.queue(
        "/uapi/overseas-price/v1/quotations/inquire-time-itemchartprice",
        FakeResponse(load("kis-minute-price.json")),
    )
    page = await client.fetch_chart_candles("AAPL", "1m", limit=300, before=None)
    assert page["candles"]
    assert page["has_more"] in (None, False)


async def test_cancelled_calculation_stops_requesting_further_pages():
    import asyncio

    entered, release = asyncio.Event(), asyncio.Event()

    class BlockingVenue(Venue):
        async def fetch_chart_candles(self, *args, **kwargs):
            entered.set()
            await release.wait()
            return await super().fetch_chart_candles(*args, **kwargs)

    venue = BlockingVenue()
    service = ManualChartRead(venue, venue_id="bybit", canonical=str)
    task = asyncio.create_task(
        service.calculate("BTC", "1m", 1799994000, 1800000000, '[{"id":"sma","instance_id":"x"}]')
    )
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    release.set()
    await asyncio.sleep(0.03)
    assert len(venue.calls) <= 1


async def test_current_open_bar_indicator_inputs_refresh_after_two_seconds(monkeypatch):
    from datetime import UTC, datetime
    from types import SimpleNamespace

    import ohlryn.application.live.manual_chart as module

    ticks = [0.0]
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: ticks[0]))
    venue = Venue()
    now = datetime(2026, 10, 21, 1, 30, tzinfo=UTC)
    before = int(now.replace(minute=0).timestamp()) + 1
    service = ManualChartRead(venue, venue_id="bybit", canonical=str, clock=lambda: now)
    await service.candles("BTC", "1h", before=before)
    ticks[0] += 3
    await service.candles("BTC", "1h", before=before)
    assert len(venue.calls) == 2
    await service.candles("BTC", "1h", before=before - 1)
    ticks[0] += 3
    await service.candles("BTC", "1h", before=before - 1)
    assert len(venue.calls) == 3


async def test_one_cancelled_waiter_does_not_abort_shared_venue_read():
    import asyncio

    entered, release = asyncio.Event(), asyncio.Event()

    class SlowVenue(Venue):
        async def fetch_chart_candles(self, *args, **kwargs):
            entered.set()
            await release.wait()
            return await super().fetch_chart_candles(*args, **kwargs)

    venue = SlowVenue()
    service = ManualChartRead(venue, venue_id="bybit", canonical=str)
    first = asyncio.create_task(service.candles("BTC", "1m"))
    second = asyncio.create_task(service.candles("BTC", "1m"))
    await entered.wait()
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    release.set()
    assert len((await second)["candles"]) == 300
    assert len(venue.calls) == 1


@pytest.mark.parametrize(
    "name,param,value",
    [
        ("bollinger_bands", "multiplier", 2.5),
        ("alma", "sigma", 6.5),
        ("svapo", "cutoff", 0.75),
        ("roc", "scalar", 99.5),
    ],
)
async def test_float_annotations_accept_fractional_values_even_when_default_is_integer(
    name, param, value
):
    service = ManualChartRead(Venue(), venue_id="bybit", canonical=str)
    result = await service.calculate(
        "BTC",
        "1m",
        1799994000,
        1800000000,
        json.dumps([{"id": name, "instance_id": "x", "params": {param: value}}]),
    )
    assert result["series"]


async def test_kis_reverse_cursor_daily_gap_and_confirmed_retention():
    from datetime import UTC, datetime

    from _kis_fixtures import FakeResponse, initialized_client, load

    minute = "/uapi/overseas-price/v1/quotations/inquire-time-itemchartprice"
    daily = "/uapi/overseas-price/v1/quotations/dailyprice"
    client, session = await initialized_client()
    service = ManualChartRead(client, venue_id="kis", canonical=str)
    before = int(datetime(2026, 7, 20, 13, 40, tzinfo=UTC).timestamp())
    session.queue(minute, FakeResponse(load("kis-minute-price.json")))
    result = await service.candles("AAPL", "1m", before=before)
    params = session.requests[-1]["params"]
    assert params["KEYB"] == "20260720094000"
    assert params["NEXT"] == "1"
    assert all(row["time"] < before for row in result["candles"])
    assert result["source"]["adjustment"] == "traded"
    assert result["has_more"] is None
    # An empty Sunday cursor advances one day, never skipping Friday.
    gap = int(datetime(2026, 7, 19, 13, 40, tzinfo=UTC).timestamp())
    empty = {"rt_cd": "0", "output1": {"next": "1"}, "output2": []}
    session.queue(minute, FakeResponse(empty))
    result = await service.candles("AAPL", "1m", before=gap)
    assert result["has_more"] is None
    assert result["next_before"] == gap - 86400
    assert result["boundary_reason"] == "empty_window"
    confirmed = {"rt_cd": "0", "output1": {"next": "0"}, "output2": []}
    session.queue(minute, FakeResponse(confirmed))
    result = await service.candles("AAPL", "1m", before=gap - 86400)
    assert result["has_more"] is False
    session.queue(daily, FakeResponse(load("kis-daily-price.json")))
    boundary = int(datetime(2026, 7, 20, tzinfo=UTC).timestamp())
    result = await service.candles("AAPL", "1d", before=boundary)
    params = session.requests[-1]["params"]
    assert params["BYMD"] == "20260720" and params["MODP"] == "1"
    assert all(row["time"] < boundary for row in result["candles"])
    assert result["source"]["adjustment"] == "split_dividend_adjusted"
    session.queue(daily, FakeResponse({"rt_cd": "0", "output1": {}, "output2": []}))
    result = await service.candles("AAPL", "1d", before=boundary - 86400)
    assert result["has_more"] is None
    assert result["next_before"] == boundary - 2 * 86400


@pytest.mark.parametrize(
    "specs",
    [
        [{"id": "sma", "instance_id": str(i)} for i in range(11)],
        [{"id": "fibonacci_bollinger_bands", "instance_id": str(i)} for i in range(7)],
        [{"id": "fwma", "instance_id": "x", "params": {"length": 1475}}],
        [{"id": "pwma", "instance_id": "x", "params": {"length": 1025}}],
        [{"id": "bollinger_bands", "instance_id": "x", "params": {"multiplier": float("inf")}}],
    ],
)
async def test_instance_output_and_numeric_budgets_are_enforced_before_reads(specs):
    from ohlryn.application.live.chart_catalog import ChartQueryError

    venue = Venue()
    with pytest.raises(ChartQueryError):
        await ManualChartRead(venue, venue_id="bybit", canonical=str).calculate(
            "BTC", "1h", 1, 100, json.dumps(specs)
        )
    assert not venue.calls


async def test_large_canonical_matrix_request_has_explicit_memory_budget_error():
    from ohlryn.application.live.chart_catalog import ChartQueryError

    service = ManualChartRead(Venue(), venue_id="bybit", canonical=str)
    with pytest.raises(ChartQueryError, match="calculation_memory_budget_exceeded"):
        await service.calculate(
            "BTC",
            "1m",
            1800000000 - 4999 * 60,
            1800000000,
            json.dumps([{"id": "cci", "instance_id": "x", "params": {"length": 2000}}]),
        )
