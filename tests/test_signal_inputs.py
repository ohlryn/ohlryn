"""Signal inputs: declared once, aligned to sessions, bounded in time, refused when stale."""

from __future__ import annotations

import json
import logging
import os
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from ohlryn.application.live.shared_config import strategy_settings
from ohlryn.backtest.engine.artifact import build_engine_artifact
from ohlryn.backtest.engine.assembly import EngineAssemblyError, build_engine
from ohlryn.calendar import get_calendar
from ohlryn.config import load_backtest_spec
from ohlryn.data.equity_store import source_file, unlabeled_file
from ohlryn.data.signal_inputs import (
    SignalData,
    SignalInputUnavailable,
    StoredSignalCandles,
    align_to_sessions,
    last_closed_session,
)
from ohlryn.signal_inputs import SignalCandles, parse_signal_inputs
from ohlryn.strategy_data import strategy_data_requirements

_NEW_YORK = ZoneInfo("America/New_York")
_NYSE = get_calendar("nyse_rth")


def _declaration(**changes: Any) -> dict[str, Any]:
    declared: dict[str, Any] = {
        "kind": "candles",
        "exchange": "us",
        "source": "eodhd",
        "delivery": "closed",
        "timeframe": "1d",
        "calendar": "nyse_rth",
        "symbols": ["SPY"],
    }
    declared.update(changes)
    return declared


def _bars(days: list[str], closes: list[float], *, stamped_in: Any = UTC) -> pd.DataFrame:
    """Daily bars opened at 00:00 of each day in ``stamped_in``, as a source files them."""

    opens = [datetime.fromisoformat(day).replace(tzinfo=stamped_in).astimezone(UTC) for day in days]
    return pd.DataFrame(
        {
            "date": pd.DatetimeIndex(opens),
            "open": closes,
            "high": [close + 1 for close in closes],
            "low": [close - 1 for close in closes],
            "close": closes,
            "volume": [10.0] * len(closes),
            # What the reader delivers beside the OHLCV; a source files no such column.
            "raw_close": closes,
        }
    )


def _write(frame: pd.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    stored = frame.drop(columns=["raw_close"], errors="ignore")
    # A research file of the old layout carried its own adjustment.
    stored["adjusted_close"] = stored["close"]
    stored.to_parquet(path, index=False)


def _session(day: str) -> pd.Timestamp:
    return pd.Timestamp(day, tz=UTC)


SPY = SignalCandles("us", "eodhd", "1d", "nyse_rth", ("SPY",))


# ---- the declaration ---------------------------------------------------------


def test_a_candle_declaration_parses_and_spells_back() -> None:
    (parsed,) = parse_signal_inputs([_declaration(symbols=["SPY", "TLT"])])

    assert parsed == SignalCandles("us", "eodhd", "1d", "nyse_rth", ("SPY", "TLT"))
    assert parsed.to_payload() == _declaration(symbols=["SPY", "TLT"])


@pytest.mark.parametrize(
    ("changes", "refusal"),
    [
        ({"kind": "series", "name": "UNRATE"}, "series needs id"),
        ({"delivery": "live"}, "live delivery, which is not supported yet"),
        ({"exchange": "binance"}, "exchange 'binance' is not supported yet"),
        ({"source": "EODHD"}, "lowercase source name"),
        ({"timeframe": "1h"}, "timeframe must be one of ['1d']"),
        ({"calendar": "always_open"}, "calendar must be one of ['nyse_rth']"),
        ({"symbols": []}, "symbols must be a non-empty array"),
        ({"symbols": ["SPY", "SPY"]}, "must not repeat a ticker"),
        ({"name": "SPY"}, "unknown field 'name'"),
        ({"kind": "bars"}, "kind must be 'candles'"),
    ],
)
def test_a_declaration_outside_what_is_delivered_is_refused(
    changes: dict[str, Any], refusal: str
) -> None:
    with pytest.raises(ValueError, match="signal_inputs\\[0\\]") as raised:
        parse_signal_inputs([_declaration(**changes)])

    assert refusal in str(raised.value)


def test_a_stock_input_must_name_its_main_source() -> None:
    declared = _declaration()
    del declared["source"]

    with pytest.raises(ValueError, match="must name its main source"):
        parse_signal_inputs([declared])


def test_one_symbol_is_read_from_one_declaration() -> None:
    with pytest.raises(ValueError, match="declares SPY in both entry 0 and entry 1"):
        parse_signal_inputs([_declaration(), _declaration(source="kis")])


def test_every_mode_reads_the_declaration_through_the_one_requirements_parser() -> None:
    entry = {"timeframe": "1d", "signal_inputs": [_declaration()]}

    assert strategy_data_requirements(entry).signal_inputs == (SPY,)
    assert strategy_data_requirements({"timeframe": "1d"}).signal_inputs == ()
    with pytest.raises(ValueError, match="not supported yet"):
        strategy_data_requirements({**entry, "signal_inputs": [_declaration(delivery="live")]})


# ---- sessions ----------------------------------------------------------------


def test_bars_stamped_by_different_sources_land_on_the_same_sessions() -> None:
    days = ["2026-02-23", "2026-02-24", "2026-02-25"]
    research = _bars(days, [100.0, 101.0, 102.0], stamped_in=UTC)
    broker = _bars(days, [100.0, 101.0, 102.0], stamped_in=_NEW_YORK)

    utc = align_to_sessions(research, _NYSE, timedelta(days=1), label="SPY")
    new_york = align_to_sessions(broker, _NYSE, timedelta(days=1), label="SPY")

    assert list(utc.index) == [_session(day) for day in days]
    pd.testing.assert_frame_equal(utc, new_york)


def test_a_view_filled_from_a_differently_stamped_source_reads_as_one_session_series(
    tmp_path: Path,
) -> None:
    """The research vendor to Wednesday at 00:00 UTC, the broker on from Thursday at 00:00 ET."""

    _write(
        _bars(["2026-02-23", "2026-02-24", "2026-02-25"], [100.0, 101.0, 102.0]),
        source_file(tmp_path, "eodhd", "us", "1d", "SPY"),
    )
    _write(
        _bars(["2026-02-26", "2026-02-27"], [103.0, 104.0], stamped_in=_NEW_YORK),
        source_file(tmp_path, "kis", "us", "1d", "SPY"),
    )

    frame = StoredSignalCandles(tmp_path).read(SPY, "SPY")

    assert list(frame.index) == [
        _session(day)
        for day in ["2026-02-23", "2026-02-24", "2026-02-25", "2026-02-26", "2026-02-27"]
    ]
    assert list(frame["close"]) == [100.0, 101.0, 102.0, 103.0, 104.0]


def test_a_placeholder_off_every_session_is_left_out() -> None:
    frame = _bars(["2026-02-27", "2026-02-28", "2026-03-02"], [100.0, 100.0, 101.0])

    aligned = align_to_sessions(frame, _NYSE, timedelta(days=1), label="SPY")

    assert list(aligned.index) == [_session("2026-02-27"), _session("2026-03-02")]


def test_a_bar_spanning_two_sessions_is_refused() -> None:
    frame = _bars(["2026-02-24"], [100.0])
    frame["date"] = frame["date"] + pd.Timedelta(hours=18)

    with pytest.raises(SignalInputUnavailable, match="overlaps the nyse_rth sessions"):
        align_to_sessions(frame, _NYSE, timedelta(days=1), label="SPY")


def test_two_bars_on_one_session_are_refused() -> None:
    frame = pd.concat(
        [_bars(["2026-02-24"], [100.0]), _bars(["2026-02-24"], [100.5], stamped_in=_NEW_YORK)]
    )

    with pytest.raises(SignalInputUnavailable, match="two bars fall on the nyse_rth session"):
        align_to_sessions(frame, _NYSE, timedelta(days=1), label="SPY")


# ---- what a moment sees ------------------------------------------------------


def _signal_data(tmp_path: Path, moment: datetime, days: list[str]) -> SignalData:
    _write(
        _bars(days, [100.0 + index for index in range(len(days))]),
        source_file(tmp_path, "eodhd", "us", "1d", "SPY"),
    )
    return SignalData((SPY,), StoredSignalCandles(tmp_path), lambda: moment.astimezone(UTC))


def test_a_session_is_seen_once_it_has_closed_and_not_before(tmp_path: Path) -> None:
    days = ["2026-02-23", "2026-02-24", "2026-02-25"]
    trading = datetime(2026, 2, 25, 15, 0, tzinfo=_NEW_YORK)
    closed = datetime(2026, 2, 25, 16, 0, tzinfo=_NEW_YORK)

    during = _signal_data(tmp_path, trading, days).candles(["SPY"])["SPY"]
    after = _signal_data(tmp_path, closed, days).candles("SPY")["SPY"]

    assert during.index[-1] == _session("2026-02-24")
    assert after.index[-1] == _session("2026-02-25")
    assert list(after.columns) == ["open", "high", "low", "close", "volume", "raw_close"]


def test_a_read_missing_its_expected_session_is_refused_rather_than_answered_stale(
    tmp_path: Path,
) -> None:
    """Friday's close is expected by Sunday; a store that stops at Thursday is behind."""

    sunday = datetime(2026, 3, 1, 17, tzinfo=UTC)
    stale = _signal_data(tmp_path, sunday, ["2026-02-25", "2026-02-26"])

    with pytest.raises(SignalInputUnavailable) as refused:
        stale.candles()
    assert str(refused.value) == (
        "SPY has no 1d bar for the nyse_rth session 2026-02-27 from us/eodhd "
        "(latest stored session: 2026-02-26)"
    )
    # The bars it does have are still there for anyone who asks for them as such.
    assert stale.visible("SPY").index[-1] == _session("2026-02-26")

    current = _signal_data(tmp_path, sunday, ["2026-02-25", "2026-02-26", "2026-02-27"])
    current.require_current()


def test_the_expected_session_skips_a_closure() -> None:
    # Presidents' Day, 2026-02-16: the market is shut on the Monday.
    tuesday_morning = datetime(2026, 2, 17, 9, 0, tzinfo=_NEW_YORK)

    assert last_closed_session(_NYSE, tuesday_morning) == date(2026, 2, 13)


def test_a_symbol_not_declared_is_refused(tmp_path: Path) -> None:
    data = _signal_data(tmp_path, datetime(2026, 3, 1, tzinfo=UTC), ["2026-02-27"])

    with pytest.raises(ValueError, match="QQQ is not a declared signal input"):
        data.candles(["QQQ"])


def test_a_view_without_a_reader_says_it_has_nowhere_to_read_from() -> None:
    data = SignalData((SPY,), None, lambda: datetime(2026, 3, 1, tzinfo=UTC))

    with pytest.raises(ValueError, match="need a run with a data directory"):
        data.candles()


def test_a_refreshed_file_is_read_again_and_an_unchanged_one_is_not(tmp_path: Path) -> None:
    path = source_file(tmp_path, "eodhd", "us", "1d", "SPY")
    _write(_bars(["2026-02-25", "2026-02-26"], [100.0, 101.0]), path)
    reader = StoredSignalCandles(tmp_path)

    first = reader.read(SPY, "SPY")
    assert reader.read(SPY, "SPY") is first

    _write(_bars(["2026-02-25", "2026-02-26", "2026-02-27"], [100.0, 101.0, 102.0]), path)
    # A rewrite inside the same clock tick still changes the size it is known by.
    os.utime(path, ns=(1, 1))
    refreshed = reader.read(SPY, "SPY")

    assert refreshed.index[-1] == _session("2026-02-27")


def test_a_symbol_no_layer_holds_is_unavailable(tmp_path: Path) -> None:
    with pytest.raises(SignalInputUnavailable, match="no source layer"):
        StoredSignalCandles(tmp_path).read(SPY, "SPY")


# ---- a backtest --------------------------------------------------------------

_PORTFOLIO = '''
from datetime import UTC, datetime, timedelta

from ohlryn.models.trade import PositionSide
from ohlryn.strategy.portfolio import PortfolioWeight
from ohlryn.strategy.target import (
    IntervalSchedule,
    PortfolioData,
    PortfolioStrategy,
    TargetDecision,
)


class FollowTheFund(PortfolioStrategy):
    """Hold the instrument while the fund it tracks closed up on its last session."""

    can_short = False
    custom_leverage = 1
    data = PortfolioData(history_bars=3)
    schedule = IntervalSchedule(datetime(2026, 1, 1, tzinfo=UTC), timedelta(days=1))
    target: str = "EXAMPLE/USDT"
    _decisions: list = []

    async def compute_target(self, context):
        closes = context.signal_data.candles(["SPY"])["SPY"]["close"]
        type(self)._decisions.append((context.data_through, closes.index[-1]))
        if closes.iloc[-1] > closes.iloc[-2]:
            return TargetDecision.allocate([PortfolioWeight(self.target, PositionSide.LONG, 1.0)])
        return TargetDecision.cash()
'''


@pytest.fixture
def backtest_root(tmp_path: Path) -> Path:
    strategies = tmp_path / "workspace" / "strategies"
    strategies.mkdir(parents=True)
    (strategies / "follow.py").write_text(_PORTFOLIO, encoding="utf-8")
    venue = tmp_path / "data" / "example-venue"
    venue.mkdir(parents=True)
    days = pd.date_range("2026-02-20", "2026-03-04", freq="1D", tz="UTC")
    pd.DataFrame(
        {
            "date": days,
            "open": [100.0] * len(days),
            "high": [101.0] * len(days),
            "low": [99.0] * len(days),
            "close": [100.0] * len(days),
            "volume": [10.0] * len(days),
        }
    ).to_feather(venue / "EXAMPLE_USDT-1d.feather")
    data = tmp_path / "data"
    # The research vendor to Wednesday, stamped at 00:00 UTC; the broker's
    # newer sessions at 00:00 New York time, through Monday 2 March.
    _write(
        _bars(
            ["2026-02-19", "2026-02-20", "2026-02-23", "2026-02-24", "2026-02-25"],
            [100.0, 101.0, 100.0, 102.0, 103.0],
        ),
        source_file(data, "eodhd", "us", "1d", "SPY"),
    )
    _write(
        _bars(
            ["2026-02-26", "2026-02-27", "2026-03-02"], [102.0, 104.0, 105.0], stamped_in=_NEW_YORK
        ),
        source_file(data, "kis", "us", "1d", "SPY"),
    )
    return tmp_path


def _document(**strategy: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "id": "follow",
        "class_name": "FollowTheFund",
        "instruments": [
            {
                "id": "EXAMPLE/USDT",
                "currency": "EXAMPLE",
                "settlement_currency": "USDT",
                "type": "spot",
                "multiplier": 1,
            }
        ],
        "timeframe": "1d",
        "calendar": "always_open",
        "signal_inputs": [_declaration()],
    }
    entry.update(strategy)
    return {
        "schema_version": 1,
        "account": {
            "settlement_currency": "USDT",
            "initial_cash": 1000,
            "margin": {"policy": "cross", "max_leverage": 1, "short_enabled": False},
        },
        "cost_model": {
            "commission": {"enabled": False, "model": "none", "rate": 0},
            "slippage": {"enabled": False, "model": "none", "rate": 0},
            "funding": {"enabled": False},
        },
        "execution_policy": {"event_order": "candle_event_order_v1"},
        "mark_policy": {"policy": "position_worst"},
        "liquidation_policy": {"maintenance_margin_rate": 0.004},
        "data": {"exchange": "example-venue"},
        "workspace": {"source": "external", "path": "workspace"},
        "strategies": [entry],
    }


def _engine(root: Path, document: dict[str, Any]):
    return build_engine(load_backtest_spec(json.dumps(document)), config_root=root)


def _strategy_class(engine):
    (strategy,) = {type(s) for s in engine.strategy_map.values()}
    strategy._decisions.clear()
    return strategy


async def test_a_backtest_decides_on_the_last_closed_session_and_holds_when_it_is_missing(
    backtest_root: Path, caplog: pytest.LogCaptureFixture
) -> None:
    engine = _engine(backtest_root, _document())
    strategy = _strategy_class(engine)

    with caplog.at_level(logging.WARNING):
        trades, _ = await engine.run_async()

    decided = {through.date(): session.date() for through, session in strategy._decisions}
    # Decided at 00:00 UTC on the strategy's own days, on the NYSE session
    # that had closed by then -- Friday's through the weekend, the broker's
    # rows exactly as the vendor's.
    assert decided[date(2026, 2, 24)] == date(2026, 2, 23)
    assert decided[date(2026, 2, 27)] == date(2026, 2, 26)
    assert decided[date(2026, 2, 28)] == date(2026, 2, 27)
    assert decided[date(2026, 3, 2)] == date(2026, 2, 27)
    assert decided[date(2026, 3, 3)] == date(2026, 3, 2)
    # Tuesday's session closed by 4 March and nothing has stored it: no decision.
    assert date(2026, 3, 4) not in decided
    assert any(
        "signal inputs are not current" in record.getMessage()
        and "session 2026-03-03" in record.getMessage()
        for record in caplog.records
    )
    assert trades

    artifact = build_engine_artifact(
        engine,
        spec=load_backtest_spec(json.dumps(_document())),
        run_id="signal-run",
        created_at=datetime(2026, 3, 5, tzinfo=UTC),
    )
    receipt = artifact.manifest.input_sources["signal:us:eodhd:SPY:1d"]
    assert [layer["source"] for layer in receipt["layers"]] == ["eodhd", "kis"]
    assert receipt["main"] == "eodhd"

    # What a live run compares against: the published spec read back by its own
    # reader carries the same declaration, and a changed one is a changed spec.
    manifest = json.loads(artifact.serialized_files()["manifest.json"])
    (entry,) = manifest["spec"]["strategies"]
    read_back = strategy_settings(
        manifest["spec"],
        entry,
        root=backtest_root,
        config_path=backtest_root / "bot.json",
        manifest=True,
    )
    assert read_back.requirements.signal_inputs == (SPY,)
    changed = load_backtest_spec(json.dumps(_document(signal_inputs=[_declaration(source="kis")])))
    assert changed.fingerprint != load_backtest_spec(json.dumps(_document())).fingerprint


async def test_a_target_weighting_a_signal_input_is_refused_by_name(
    backtest_root: Path, caplog: pytest.LogCaptureFixture
) -> None:
    engine = _engine(backtest_root, _document(strategy_params={"target": "SPY"}))

    with caplog.at_level(logging.WARNING):
        trades, _ = await engine.run_async()

    assert trades == []
    assert any(
        "target gives weight to signal input SPY, which the strategy reads and never trades"
        in record.getMessage()
        for record in caplog.records
    )


def test_a_backtest_whose_signal_inputs_were_never_stored_is_refused(
    backtest_root: Path,
) -> None:
    document = _document(signal_inputs=[_declaration(symbols=["SPY", "QQQ"])])

    with pytest.raises(EngineAssemblyError, match=r"holds bars for: QQQ \(us/eodhd 1d\)"):
        _engine(backtest_root, document)


def test_the_unlabeled_layer_is_read_when_the_named_source_has_no_file(tmp_path: Path) -> None:
    _write(
        _bars(["2026-02-26", "2026-02-27"], [100.0, 101.0]),
        unlabeled_file(tmp_path, "us", "1d", "SPY"),
    )

    frame = StoredSignalCandles(tmp_path).read(SPY, "SPY")

    assert frame.index[-1] == _session("2026-02-27")


# ---- the portfolio request a live run re-derives -----------------------------


def _requesting(tmp_path: Path, closes: list[float], days: list[str]):
    from types import SimpleNamespace

    from _live_driver_fixtures import MemoryTradeStore

    from tests.test_candle_portfolio_request import CandleStrategy, frames

    _write(_bars(days, closes), source_file(tmp_path, "eodhd", "us", "1d", "SPY"))
    strategy = CandleStrategy(MemoryTradeStore(), frames())
    signal = SignalData(
        (SPY,), StoredSignalCandles(tmp_path), lambda: datetime(2026, 9, 22, tzinfo=UTC)
    )
    strategy.dp = SimpleNamespace(get_analyzed_dataframe=strategy.read, signal_data=signal)
    return strategy


def test_a_live_request_names_the_signal_bars_it_is_decided_on(tmp_path: Path) -> None:
    days = ["2026-09-18", "2026-09-21"]
    now = datetime(2026, 9, 22, tzinfo=UTC)

    first = _requesting(tmp_path / "a", [100.0, 101.0], days).portfolio_request(now, ("A", "B"))
    same = _requesting(tmp_path / "b", [100.0, 101.0], days).portfolio_request(now, ("A", "B"))
    revised = _requesting(tmp_path / "c", [100.0, 101.5], days).portfolio_request(now, ("A", "B"))

    assert first == same
    assert revised.data_fingerprint != first.data_fingerprint
    assert revised.revision == first.revision


async def test_a_stale_signal_input_holds_the_decision_and_saves_nothing(tmp_path: Path) -> None:
    from ohlryn.strategy.portfolio import PortfolioTargetError, prepare_portfolio_target

    # Decided at 00:00 UTC on Tuesday 22 September: Monday's close is expected.
    strategy = _requesting(tmp_path, [100.0, 101.0], ["2026-09-17", "2026-09-18"])

    with pytest.raises(
        PortfolioTargetError, match="signal inputs are not current: SPY .*2026-09-21"
    ):
        await prepare_portfolio_target(strategy, datetime(2026, 9, 22, tzinfo=UTC), ("A", "B"))

    assert strategy.ranks == []
    assert await strategy.repository.get_kv("portfolio.target.v1:candles") is None


# ---- a candle strategy -------------------------------------------------------


def _hourly(start: str, hours: int) -> pd.DataFrame:
    opens = pd.date_range(start, periods=hours, freq="1h", tz="UTC")
    return pd.DataFrame({"date": opens, "close": range(hours)})


def test_each_candle_sees_the_session_its_close_could_see(tmp_path: Path) -> None:
    data = _signal_data(
        tmp_path,
        datetime.max.replace(tzinfo=UTC),
        ["2026-02-24", "2026-02-25", "2026-02-26"],
    )
    # Wednesday 25 February, 19:00 to 23:00 UTC: the session closes at 21:00 UTC.
    candles = _hourly("2026-02-25T19:00", 4)

    aligned = data.aligned_to(candles, "SPY", "1h")

    assert list(aligned.index) == list(candles.index)
    assert [stamp.date().isoformat() for stamp in aligned["session"]] == [
        "2026-02-24",  # closes 20:00, Wednesday still trading
        "2026-02-25",  # closes 21:00, at the session's close
        "2026-02-25",
        "2026-02-25",
    ]
    assert list(aligned["close"]) == [100.0, 101.0, 101.0, 101.0]


def test_a_candle_whose_session_is_not_stored_reads_missing_rather_than_older(
    tmp_path: Path,
) -> None:
    data = _signal_data(tmp_path, datetime.max.replace(tzinfo=UTC), ["2026-02-24", "2026-02-25"])
    candles = _hourly("2026-02-26T19:00", 2)  # the second closes with Thursday's session

    aligned = data.aligned_to(candles, "SPY", "1h")

    assert aligned["close"].iloc[0] == 101.0
    assert pd.isna(aligned["close"].iloc[1])
    assert aligned["session"].iloc[1] == _session("2026-02-26")


def test_a_whole_history_analysis_and_one_candle_at_a_time_agree_row_for_row(
    tmp_path: Path,
) -> None:
    days = ["2026-02-23", "2026-02-24", "2026-02-25", "2026-02-26", "2026-02-27"]
    whole = _signal_data(tmp_path, datetime.max.replace(tzinfo=UTC), days)
    candles = _hourly("2026-02-24T00:00", 24 * 4)
    analysed = whole.aligned_to(candles, "SPY", "1h")

    # The whole history is every session, with nothing expected of it.
    assert whole.candles("SPY")["SPY"].index[-1] == _session("2026-02-27")

    for position in range(0, len(candles), 7):
        closed_at = candles["date"].iloc[position].to_pydatetime() + timedelta(hours=1)
        live = whole.at(closed_at)
        seen = live.aligned_to(candles.iloc[: position + 1], "SPY", "1h")
        pd.testing.assert_frame_equal(seen, analysed.iloc[: position + 1])
        # And a read at that close is the same session, current.
        assert live.candles("SPY")["SPY"].index[-1] == analysed["session"].iloc[position]


_CANDLE_STRATEGY = """
from ohlryn.strategy import IStrategy


class FundFilter(IStrategy):
    can_short = False
    custom_leverage = 1

    async def calculate_indicators(self, pair, dataframe):
        aligned = self.dp.signal_data.aligned_to(dataframe, "SPY", self.timeframe)
        frame = dataframe.copy()
        frame["spy_session"] = aligned["session"].to_numpy()
        frame["spy_close"] = aligned["close"].to_numpy()
        return frame

    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["enter_long"] = (rows["spy_close"] > 103).astype(int)
        return rows

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = 0
        return rows

    async def custom_stake_amount(self, current_time, pair, current_rate, side):
        return 10.0
"""


async def test_a_candle_strategy_puts_each_session_on_the_candles_that_could_see_it(
    backtest_root: Path,
) -> None:
    (backtest_root / "workspace" / "strategies" / "fund_filter.py").write_text(
        _CANDLE_STRATEGY, encoding="utf-8"
    )
    engine = _engine(backtest_root, _document(class_name="FundFilter"))

    await engine.run_async()

    strategy = engine.strategy_map[("EXAMPLE/USDT", "follow")]
    analyzed = strategy.dp.get_analyzed_dataframe("EXAMPLE/USDT", "1d")
    by_day = {
        row.date.date().isoformat(): (
            None if pd.isna(row.spy_session) else row.spy_session.date().isoformat(),
            row.spy_close,
        )
        for row in analyzed.itertuples()
    }
    # A daily candle opened at 00:00 UTC closes at the next 00:00, after that
    # day's NYSE session -- or, over a weekend, after Friday's.
    assert by_day["2026-02-25"] == ("2026-02-25", 103.0)
    assert by_day["2026-02-27"] == ("2026-02-27", 104.0)
    assert by_day["2026-02-28"] == ("2026-02-27", 104.0)
    assert by_day["2026-03-02"] == ("2026-03-02", 105.0)
    # Tuesday 3 March closed and nothing stored it: missing, not Monday's again.
    assert by_day["2026-03-03"][0] == "2026-03-03"
    assert pd.isna(by_day["2026-03-03"][1])


async def test_backtest_exit_reads_signals_at_the_callback_time(backtest_root: Path) -> None:
    source = (
        _CANDLE_STRATEGY.replace(
            '(rows["spy_close"] > 103).astype(int)', '(rows["spy_close"] == 101).astype(int)'
        )
        + """

    async def custom_exit(self, current_time, pair, trade, current_rate):
        signals = self.dp.signal_data
        current = signals.at(current_time).candles("SPY")["SPY"]
        future = signals.at(current_time + timedelta(days=10)).candles("SPY")["SPY"]
        assert current.index[-1] == future.index[-1]
        assert signals.candles("SPY")["SPY"]["close"].iloc[-1] == 101.0
        return current["close"].iloc[-1] == 105.0
"""
    )
    (backtest_root / "workspace/strategies/fund_filter.py").write_text(
        "from datetime import timedelta\n" + source, encoding="utf-8"
    )
    engine = _engine(backtest_root, _document(class_name="FundFilter"))

    trades, _ = await engine.run_async()

    assert trades[0].exit_date == datetime(2026, 3, 3, tzinfo=UTC)


def test_a_resumed_backtest_is_held_to_the_signal_inputs_it_started_with(
    backtest_root: Path,
) -> None:
    from ohlryn.backtest.engine.checkpoint import _identity

    declared = _identity(_engine(backtest_root, _document()))
    elsewhere = _identity(
        _engine(backtest_root, _document(signal_inputs=[_declaration(source="kis")]))
    )

    assert declared != elsewhere


def test_a_backtest_starting_after_its_signal_inputs_end_is_refused(
    backtest_root: Path,
) -> None:
    """Every cycle would be held, and the run would still report success."""

    # Without the broker's layer the fund's bars stop at Wednesday 25 February.
    source_file(backtest_root / "data", "kis", "us", "1d", "SPY").unlink()
    document = _document()
    document["data"]["start"] = "2026-03-02T00:00:00Z"

    with pytest.raises(
        EngineAssemblyError,
        match=r"end before the run starts at 2026-03-02.*SPY \(latest stored session 2026-02-25\)",
    ):
        _engine(backtest_root, document)

    document["data"]["start"] = "2026-02-26T00:00:00Z"
    _engine(backtest_root, document)


def test_one_symbol_read_from_two_sources_records_each(tmp_path: Path) -> None:
    _write(_bars(["2026-02-26"], [100.0]), source_file(tmp_path, "eodhd", "us", "1d", "SPY"))
    _write(_bars(["2026-02-26"], [100.5]), source_file(tmp_path, "kis", "us", "1d", "SPY"))
    receipts: dict[str, Any] = {}
    reader = StoredSignalCandles(tmp_path, receipts=receipts)

    reader.read(SPY, "SPY")
    reader.read(SignalCandles("us", "kis", "1d", "nyse_rth", ("SPY",)), "SPY")

    assert {key: receipt["main"] for key, receipt in receipts.items()} == {
        "signal:us:eodhd:SPY:1d": "eodhd",
        "signal:us:kis:SPY:1d": "kis",
    }


def _stock_reading(sources: dict[str, Any], **strategy: Any) -> dict[str, Any]:
    document = _document(**strategy)
    document["data"] = {"exchange": "us", "sources": sources}
    return document


def test_a_symbol_read_both_as_a_signal_and_through_data_sources_names_one_source() -> None:
    from ohlryn.config import SpecValidationError

    eodhd = {"bars": "eodhd", "splits": "eodhd", "dividends": "eodhd"}
    load_backtest_spec(json.dumps(_stock_reading(eodhd, dividends=["SPY"])))

    # The download would fill massive's dividends; the decision reads eodhd's.
    split = {**eodhd, "symbols": {"SPY": {"dividends": "massive"}}}
    with pytest.raises(SpecValidationError, match="SPY as a signal input from eodhd.*massive"):
        load_backtest_spec(json.dumps(_stock_reading(split)))
    massive = {"bars": "massive", "splits": "massive", "dividends": "massive"}
    with pytest.raises(SpecValidationError, match="its bars from massive"):
        load_backtest_spec(json.dumps(_stock_reading(massive, dividends=["SPY"])))


def test_a_signal_symbol_data_sources_never_reads_needs_no_agreement() -> None:
    massive = {"bars": "massive", "splits": "massive", "dividends": "massive"}
    # SPY is only a signal input: the defaults are for what the run trades.
    load_backtest_spec(json.dumps(_stock_reading(massive)))
    # And sources of a run on another market name that market's SPY, not this one.
    document = _stock_reading({**massive, "symbols": {"SPY": {"bars": "massive"}}})
    document["data"]["exchange"] = "example-venue"
    load_backtest_spec(json.dumps(document))


def _market_signal(**changes: Any) -> dict[str, Any]:
    return dict(
        {
            "id": "cash",
            "exchange": "bybit",
            "market_type": "spot",
            "symbol": "EXAMPLE/USDT",
            "timeframe": "15m",
            "required_history_bars": 2,
        },
        **changes,
    )


def test_explicit_candles_and_series_use_their_own_fields_in_one_config() -> None:
    market = _market_signal(kind="candles")
    del market["required_history_bars"]
    rate = {"id": "jobs", "kind": "series", "source": "fred", "code": "UNRATE", "cadence": "1mo"}
    entries = [rate, market]
    load_backtest_spec(json.dumps(_document(signal_inputs=entries)))
    req = strategy_data_requirements({"timeframe": "15m", "signal_inputs": entries})
    assert req.macro == ("FRED:UNRATE:1mo",)
    assert req.candle_inputs == parse_signal_inputs([_market_signal(required_history_bars=1)])
    assert len(req.signal_inputs) == 2
    for bad in [
        dict(rate, timeframe="15m"),
        dict(market, kind="series"),
        dict(market, code="VIXCLS"),
    ]:
        with pytest.raises(ValueError):
            parse_signal_inputs([bad])


def test_market_inputs_are_read_by_id_on_their_own_closed_grid(tmp_path: Path) -> None:
    from ohlryn.acquisition.store import resolve_candle_destination
    from ohlryn.application.live.candidate_data import prepare_candidate_data, read_seedable

    signals = [
        _market_signal(),
        _market_signal(
            id="swap", exchange="binance", market_type="futures", symbol="EXAMPLE/USDT:USDT"
        ),
    ]
    inputs = parse_signal_inputs(signals)
    assert [d.to_payload() for d in inputs] == signals
    config = tmp_path / "run.json"
    config.write_text(json.dumps(_document(signal_inputs=signals)))
    data = tmp_path / "data"
    snapshot = tmp_path / "snapshot"
    dates = pd.date_range("2025-01-01", periods=4, freq="15min", tz=UTC)
    for offset, (venue, pair, tf) in enumerate(
        [
            ("example-venue", "EXAMPLE/USDT", "1d"),
            ("bybit", "EXAMPLE/USDT", "15m"),
            ("binance", "EXAMPLE/USDT:USDT", "15m"),
        ]
    ):
        path = resolve_candle_destination(pair, tf, data_dir=data, venue=venue)
        path.parent.mkdir(parents=True, exist_ok=True)
        frame = pd.DataFrame(
            {
                "date": dates,
                "open": 10.0,
                "close": 10.0 + offset,
                "high": 15.0,
                "low": 8.0,
                "volume": 1.0,
            }
        )
        frame.to_feather(path)
    result = prepare_candidate_data(config, data_dir=data, snapshot_dir=snapshot, acquire=False)
    assert len(result["files"]) == 3
    assert len(read_seedable(snapshot)) == 1
    view = SignalData(inputs, StoredSignalCandles(snapshot), lambda: dates[2].to_pydatetime())
    visible = view.at(dates[3].to_pydatetime()).candles()
    assert visible["cash"]["close"].tolist() == [11.0, 11.0]
    assert visible["swap"]["close"].tolist() == [12.0, 12.0]
    assert view.aligned_to(frame, "swap", "15m")["close"].isna().tolist() == [
        False,
        False,
        True,
        True,
    ]
    with pytest.raises(SignalInputUnavailable, match="2 consecutive"):
        view.at(dates[1].to_pydatetime()).candles("swap")
    frame.drop(index=1).to_feather(path)
    with pytest.raises(SignalInputUnavailable, match="swap"):
        SignalData(inputs, StoredSignalCandles(data), lambda: dates[3].to_pydatetime()).candles(
            "swap"
        )
    path.unlink()
    with pytest.raises(ValueError, match="signal input data missing"):
        prepare_candidate_data(config, data_dir=data, acquire=False)


@pytest.mark.parametrize(
    "change",
    [
        {"id": "cash"},
        {"market_type": "futures"},
        {"required_history_bars": 0},
        {"symbol": "../USDT"},
        {"timeframe": "7m"},
        {"exchange": "us"},
    ],
)
def test_ambiguous_or_invalid_signal_declarations_fail(change: dict) -> None:
    with pytest.raises(ValueError):
        parse_signal_inputs([_market_signal(), _market_signal(**{"id": "other", **change})])


def test_market_download_includes_history_even_when_trading_elsewhere(tmp_path):
    from types import SimpleNamespace

    from ohlryn.acquisition.download_config import config_batches

    config = tmp_path / "run.json"
    doc = _document(signal_inputs=[_market_signal()])
    doc["data"]["exchange"] = "binance"
    config.write_text(json.dumps(doc))
    args = SimpleNamespace(
        config=[config],
        data=tmp_path,
        start="2025-01-01",
        end=None,
        source=None,
        venue=None,
        pair=None,
        timeframe=None,
        all=False,
        funding=None,
    )
    batches = config_batches(args, policy=None)
    (batch,) = [b for b in batches if b.source == "bybit"]
    assert batch.pairs == ("EXAMPLE/USDT",)
    assert batch.timeframes == ("15m",)
    assert batch.start == "2024-12-31T23:30:00Z"
    assert not batch.funding
