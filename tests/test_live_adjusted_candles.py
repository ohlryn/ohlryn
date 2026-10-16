"""A live stock series is read at the adjustment its backtest walks.

The store keeps bars as traded and a backtest multiplies them by the store's
own factors. A live run that handed its strategy the traded bars instead saw
every split inside its window as a crash -- a 2:1 split as a -50% day -- and
decided on a series its research never walked.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from ohlryn.application.live.stored_candles import LocalCandleStore
from ohlryn.backtest.engine.data import load_stock_data, resolve_data_file
from ohlryn.backtest.engine.market import MarketType
from ohlryn.data.candles import CandleFrame
from ohlryn.data.equity_store import load_adjusted_bars
from ohlryn.data.providers import LiveCandleProvider

DAY = timedelta(days=1)


@pytest.fixture(autouse=True)
def _clear_factor_cache():
    from ohlryn.application.live import stored_candles

    stored_candles._FACTOR_CACHE.clear()
    stored_candles._RANGE_FRAME_CACHE.clear()
    yield
    stored_candles._FACTOR_CACHE.clear()
    stored_candles._RANGE_FRAME_CACHE.clear()


START = datetime(2025, 11, 17, tzinfo=UTC)
#: As traded: a 2:1 split takes effect on the third session.
RAW = [100.0, 102.0, 50.0, 51.0, 52.0, 53.0]
ADJUSTED = [50.0, 51.0, 50.0, 51.0, 52.0, 53.0]


def _days(n: int) -> pd.DatetimeIndex:
    return pd.date_range(START, periods=n, freq="D", tz="UTC")


def _write_split_file(data: Path) -> Path:
    path = resolve_data_file(
        "TQQQ", "1d", data_dir=data, exchange="us", market_type=MarketType.STOCK
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(
        {
            "date": _days(len(RAW)),
            "open": RAW,
            "high": RAW,
            "low": RAW,
            "close": RAW,
            "volume": [1.0] * len(RAW),
            "adjusted_close": ADJUSTED,
        }
    ).to_parquet(path)
    return path


def _frame(closes: list[float]) -> CandleFrame:
    opened = _days(len(closes)).tz_localize(None).to_numpy().astype("datetime64[us]")
    values = np.asarray(closes, dtype=np.float64)
    return CandleFrame.from_columns(
        "TQQQ",
        DAY,
        opened,
        {"open": values, "high": values, "low": values, "close": values, "volume": values},
    )


def test_a_stock_series_is_adjusted_the_way_its_backtest_loads_it(tmp_path: Path) -> None:
    _write_split_file(tmp_path)
    store = LocalCandleStore(tmp_path, "us", MarketType.STOCK)

    held = store.read("TQQQ", "1d", DAY)
    assert held is not None
    # The seed stays as traded: what the venue appends after it is too.
    assert list(held.close) == RAW

    walked = load_stock_data(
        "TQQQ", "1d", START, START + 10 * DAY, data_dir=tmp_path, exchange="us"
    )
    adjusted = store.adjust(held)
    for column in ("open", "high", "low", "close"):
        assert list(getattr(adjusted, column)) == pytest.approx(list(walked[column]))
    assert list(adjusted.close) == pytest.approx(ADJUSTED)


def test_a_bar_past_the_store_takes_the_newest_factor(tmp_path: Path) -> None:
    _write_split_file(tmp_path)
    store = LocalCandleStore(tmp_path, "us", MarketType.STOCK)

    # One session the venue appended after the store's newest.
    adjusted = store.adjust(_frame([*RAW, 54.0]))

    assert list(adjusted.close) == pytest.approx([*ADJUSTED, 54.0])


def test_a_series_the_store_never_held_is_left_as_read(tmp_path: Path) -> None:
    store = LocalCandleStore(tmp_path, "us", MarketType.STOCK)
    frame = _frame(RAW)

    assert store.adjust(frame) is frame


def test_a_bar_with_no_factor_stays_as_traded(tmp_path: Path) -> None:
    # A one-row file with a zero close: the factor is not a number, and a
    # price multiplied by it is not one either.
    path = resolve_data_file(
        "ZERO", "1d", data_dir=tmp_path, exchange="us", market_type=MarketType.STOCK
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(
        {
            "date": _days(1),
            "open": [0.0],
            "high": [0.0],
            "low": [0.0],
            "close": [0.0],
            "volume": [0.0],
            "adjusted_close": [0.0],
        }
    ).to_parquet(path)
    store = LocalCandleStore(tmp_path, "us", MarketType.STOCK)
    held = store.read("ZERO", "1d", DAY)
    assert held is not None

    assert list(store.adjust(held).close) == [0.0]


def test_a_source_layered_series_is_adjusted_by_its_ledger(tmp_path: Path) -> None:
    from test_layered_live_inputs import SOURCES
    from test_layered_live_inputs import _store as write_layered_store

    write_layered_store(tmp_path)
    store = LocalCandleStore(tmp_path, "us", MarketType.STOCK, sources=SOURCES)

    held = store.read("SPY", "1d", DAY)
    assert held is not None
    walked, _receipt = load_adjusted_bars(
        tmp_path,
        "us",
        "SPY",
        "1d",
        SOURCES,
        start=datetime(2026, 1, 1, tzinfo=UTC),
        end=datetime(2026, 2, 1, tzinfo=UTC),
    )
    adjusted = store.adjust(held)

    assert list(adjusted.close) == pytest.approx(list(walked["close"]))
    # The dividend's ex-date moved the bars before it, so this is not the
    # traded series handed back unchanged.
    assert list(adjusted.close) != list(held.close)


def test_the_console_reads_older_stock_history_adjusted_too(tmp_path: Path) -> None:
    _write_split_file(tmp_path)
    store = LocalCandleStore(tmp_path, "us", MarketType.STOCK)

    ranged = store.read_range("TQQQ", "1d", DAY, start=START, end=START + 10 * DAY)

    assert ranged is not None
    assert list(ranged.close) == pytest.approx(ADJUSTED)


class _Source:
    def __init__(self, frames: list[CandleFrame]) -> None:
        self._frames = frames

    async def fetch_candles(self, instrument_id: str, timeframe: timedelta) -> CandleFrame | None:
        return self._frames.pop(0)


async def test_held_history_is_readjusted_when_the_factors_move() -> None:
    # An ex-date that passes while the run is up moves every bar before it.
    # The provider keeps the traded bars and adjusts them again on each read,
    # so nothing it holds is left at the factors of an earlier day -- and
    # nothing is adjusted twice by merging onto what was already adjusted.
    factor = {"value": 0.5}

    def adjust(frame: CandleFrame) -> CandleFrame:
        return CandleFrame.from_columns(
            frame.instrument_id,
            frame.timeframe,
            frame.open_time,
            {
                **{
                    name: getattr(frame, name) * factor["value"]
                    for name in ("open", "high", "low", "close")
                },
                "volume": frame.volume,
            },
        )

    newest = _frame([100.0, 102.0, 104.0])
    only_the_new_bar = CandleFrame.from_columns(
        "TQQQ",
        DAY,
        newest.open_time[-1:],
        {name: getattr(newest, name)[-1:] for name in ("open", "high", "low", "close", "volume")},
    )
    provider = LiveCandleProvider(
        _Source([_frame([100.0, 102.0]), only_the_new_bar]), adjust=adjust
    )

    await provider.refresh("TQQQ", DAY)
    first = provider.held("TQQQ", DAY)
    assert first is not None and list(first.close) == [50.0, 51.0]
    factor["value"] = 0.25
    await provider.refresh("TQQQ", DAY)

    held = provider.held("TQQQ", DAY)
    assert held is not None
    assert list(held.close) == [25.0, 25.5, 26.0]


class _NoVenueReads:
    """The store reaches the present, so the venue is never asked."""

    async def fetch_ohlcv(self, *args, **kwargs):  # pragma: no cover - asserting it is unused
        raise AssertionError("a current store needs no venue read")


async def test_a_live_run_hands_its_strategy_the_adjusted_stock_series(tmp_path: Path) -> None:
    from ohlryn.application.live.candle_cache import LiveCandleCache
    from ohlryn.calendar import CalendarId, get_calendar

    _write_split_file(tmp_path)
    candles = LiveCandleCache().subscribe(
        calendar=get_calendar(CalendarId.ALWAYS_OPEN),
        labels={DAY: "1d"},
        history={DAY: len(RAW)},
        store=LocalCandleStore(tmp_path, "us", MarketType.STOCK),
    )
    candles.bind(_NoVenueReads())  # type: ignore[arg-type]

    now = START + len(RAW) * DAY + timedelta(hours=1)
    await candles.refresh("TQQQ", DAY, now=now)
    candles.pin("TQQQ")
    read = candles.read_candles("TQQQ", DAY, as_of=now)

    assert read is not None
    assert list(read.close) == pytest.approx(ADJUSTED)


class _RecordingVenue:
    def __init__(self, closes: list[float]) -> None:
        self.calls: list[dict] = []
        self._closes = closes

    async def fetch_ohlcv(self, symbol, timeframe, limit=1000, since=None, **kwargs):
        self.calls.append(kwargs)
        days = _days(len(self._closes))
        return pd.DataFrame(
            {
                "date": days,
                "open": self._closes,
                "high": self._closes,
                "low": self._closes,
                "close": self._closes,
                "volume": [1.0] * len(self._closes),
            }
        ).iloc[-limit:]


@pytest.mark.parametrize(
    ("market_type", "stored", "asked"),
    [
        (MarketType.STOCK, True, [{"adjusted": False}]),
        # A stock the store holds no factors for is read as the venue
        # adjusts it: read as traded, nothing would adjust it at all.
        (MarketType.STOCK, False, [{}]),
        (MarketType.CRYPTO, False, [{}]),
    ],
)
async def test_the_venue_is_asked_for_traded_bars_only_where_the_store_adjusts_them(
    tmp_path: Path, market_type: MarketType, stored: bool, asked: list[dict]
) -> None:
    # KIS serves daily bars adjusted by default. Merged onto the traded seed
    # and then multiplied by the store's factors, a bar it had already halved
    # for a split would be halved again.
    from ohlryn.application.live.driven_services import VenueCandleSource
    from ohlryn.calendar import CalendarId, get_calendar

    if stored:
        _write_split_file(tmp_path)
    venue = _RecordingVenue([*RAW, 54.0])
    source = VenueCandleSource(
        venue,  # type: ignore[arg-type]
        limits={DAY: len(RAW) + 1},
        labels={DAY: "1d"},
        calendar=get_calendar(CalendarId.ALWAYS_OPEN),
        clock=lambda: START + (len(RAW) + 2) * DAY + timedelta(hours=1),
        store=LocalCandleStore(tmp_path, "us", market_type),
    )

    await source.fetch_candles("TQQQ", DAY)

    assert venue.calls == asked
    assert source.reads_traded("TQQQ", DAY) is (market_type is MarketType.STOCK and stored)


async def test_a_stock_the_store_never_held_reaches_the_strategy_as_the_venue_adjusted_it(
    tmp_path: Path,
) -> None:
    from ohlryn.application.live.candle_cache import LiveCandleCache
    from ohlryn.calendar import CalendarId, get_calendar

    venue = _RecordingVenue(ADJUSTED)
    candles = LiveCandleCache().subscribe(
        calendar=get_calendar(CalendarId.ALWAYS_OPEN),
        labels={DAY: "1d"},
        history={DAY: len(ADJUSTED)},
        store=LocalCandleStore(tmp_path, "us", MarketType.STOCK),
    )
    candles.bind(venue)  # type: ignore[arg-type]

    now = START + len(ADJUSTED) * DAY + timedelta(hours=1)
    await candles.refresh("TQQQ", DAY, now=now)
    candles.pin("TQQQ")
    read = candles.read_candles("TQQQ", DAY, as_of=now)

    assert venue.calls == [{}]
    assert read is not None and list(read.close) == pytest.approx(ADJUSTED)


def test_the_factors_are_read_again_only_when_the_store_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _write_split_file(tmp_path)
    store = LocalCandleStore(tmp_path, "us", MarketType.STOCK)
    reads = []
    original = LocalCandleStore._read_daily_factors

    def counting(self, instrument_id):
        reads.append(instrument_id)
        return original(self, instrument_id)

    monkeypatch.setattr(LocalCandleStore, "_read_daily_factors", counting)
    frame = _frame(RAW)

    store.adjust(frame)
    store.adjust(frame)
    assert len(reads) == 1

    # The reference refresh rewrites the file: a further split is recorded.
    stored = pd.read_parquet(path)
    stored["adjusted_close"] = stored["adjusted_close"] / 2
    stored.to_parquet(path)

    assert list(store.adjust(frame).close) == pytest.approx([a / 2 for a in ADJUSTED])
    assert len(reads) == 2


def test_a_store_whose_factors_cannot_be_read_answers_the_console_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _write_split_file(tmp_path)
    store = LocalCandleStore(tmp_path, "us", MarketType.STOCK)

    def unreadable(self, instrument_id):
        raise ValueError("the splits and dividends ledgers disagree")

    monkeypatch.setattr(LocalCandleStore, "_read_daily_factors", unreadable)

    assert store.read_range("TQQQ", "1d", DAY, start=START, end=START + 10 * DAY) is None
    assert "unreadable" in caplog.text


async def test_the_read_only_wrapper_passes_the_request_for_traded_bars_on() -> None:
    # A live run reads its venue through this wrapper. Dropping the request
    # here would hand the store's factors a bar the venue already adjusted.
    from unittest.mock import AsyncMock

    from ohlryn.application.live.orders import ReadOnlyExchange
    from ohlryn.live import IExchange

    venue = AsyncMock(spec=IExchange)
    wrapped = ReadOnlyExchange(venue)

    await wrapped.fetch_ohlcv("TQQQ", "1d", limit=2, adjusted=False)
    await wrapped.fetch_ohlcv("TQQQ", "1d", limit=2)

    # The default is not forwarded, so a venue written before the parameter
    # still serves every read that does not need it.
    assert [
        call.kwargs.get("adjusted", "absent") for call in venue.fetch_ohlcv.await_args_list
    ] == [
        False,
        "absent",
    ]


async def test_a_series_keeps_its_basis_through_a_rewind_and_reconsiders_it_once_forgotten(
    tmp_path: Path,
) -> None:
    # A rewind re-reads the window onto bars already held, so the basis they
    # were read on stays; a series the run stopped following starts afresh.
    from ohlryn.application.live import stored_candles
    from ohlryn.application.live.driven_services import VenueCandleSource
    from ohlryn.calendar import CalendarId, get_calendar

    path = _write_split_file(tmp_path)
    venue = _RecordingVenue([*RAW, 54.0])
    source = VenueCandleSource(
        venue,  # type: ignore[arg-type]
        limits={DAY: len(RAW) + 1},
        labels={DAY: "1d"},
        calendar=get_calendar(CalendarId.ALWAYS_OPEN),
        clock=lambda: START + (len(RAW) + 2) * DAY + timedelta(hours=1),
        store=LocalCandleStore(tmp_path, "us", MarketType.STOCK),
    )
    await source.fetch_candles("TQQQ", DAY)
    path.unlink()
    stored_candles._FACTOR_CACHE.clear()

    source.rewind("TQQQ", DAY)
    await source.fetch_candles("TQQQ", DAY)
    assert source.reads_traded("TQQQ", DAY)
    assert venue.calls[-1] == {"adjusted": False}

    source.forget("TQQQ", DAY)
    await source.fetch_candles("TQQQ", DAY)
    assert not source.reads_traded("TQQQ", DAY)
    assert venue.calls[-1] == {}


def test_a_store_with_no_usable_factor_has_none(tmp_path: Path) -> None:
    path = resolve_data_file(
        "ZERO", "1d", data_dir=tmp_path, exchange="us", market_type=MarketType.STOCK
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(
        {
            "date": _days(2),
            "open": [0.0, 0.0],
            "high": [0.0, 0.0],
            "low": [0.0, 0.0],
            "close": [0.0, 0.0],
            "volume": [0.0, 0.0],
            "adjusted_close": [0.0, 0.0],
        }
    ).to_parquet(path)

    assert not LocalCandleStore(tmp_path, "us", MarketType.STOCK).has_factors("ZERO")


async def test_a_provider_rereading_a_series_rewinds_its_source_rather_than_forgetting_it() -> None:
    # The bars held stay through a reread, so the source must keep the basis
    # it read them on: rewound, not forgotten.
    class _Basis(_Source):
        def __init__(self, frames: list[CandleFrame]) -> None:
            super().__init__(frames)
            self.told: list[str] = []

        def rewind(self, instrument_id: str, timeframe: timedelta) -> None:
            self.told.append("rewind")

        def forget(self, instrument_id: str, timeframe: timedelta | None = None) -> None:
            self.told.append("forget")

    source = _Basis([_frame([100.0, 102.0])])
    provider = LiveCandleProvider(source)
    await provider.refresh("TQQQ", DAY)

    provider.reread("TQQQ", DAY)
    provider.forget("TQQQ", DAY)

    assert source.told == ["rewind", "forget"]
