"""A signal input's dividends are read where the input is; a decision needs its macro observed."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from ohlryn.application.live.candidate_data import _declared_inputs, _signal_files
from ohlryn.application.live.stored_candles import LocalCandleStore, StoreAuxiliaryReads
from ohlryn.backtest.engine.artifact import build_engine_artifact
from ohlryn.backtest.engine.market import MarketType
from ohlryn.config import load_backtest_spec
from ohlryn.data import MacroSeries, MacroSeriesFrame
from ohlryn.data.equity_store import DataSources, source_file
from ohlryn.data.signal_inputs import SignalData, StoredSignalCandles
from ohlryn.strategy.portfolio import PortfolioTargetError, prepare_portfolio_target
from tests.test_signal_inputs import (  # noqa: F401 - the fixture is used by name
    SPY,
    _bars,
    _declaration,
    _document,
    _engine,
    _write,
    backtest_root,
)

_YIELD_STRATEGY = """
from datetime import UTC, datetime, timedelta

from ohlryn.strategy.target import (
    IntervalSchedule,
    PortfolioData,
    PortfolioStrategy,
    TargetDecision,
)


class FollowWithYield(PortfolioStrategy):
    can_short = False
    custom_leverage = 1
    data = PortfolioData(history_bars=3)
    schedule = IntervalSchedule(datetime(2026, 1, 1, tzinfo=UTC), timedelta(days=1))
    _known: list = []

    async def compute_target(self, context):
        history = self.dp.load_dividends("SPY", include_unattested=True)
        known = history.visible_through(context.data_through, include_unattested=True)
        type(self)._known.append(
            (context.data_through, [stamp.date().isoformat() for stamp in known["ex_date"]])
        )
        return TargetDecision.cash()
"""


def _dividends(ex_dates: list[str]) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "ex_date": pd.to_datetime(ex_dates, utc=True),
            "kind": ["regular"] * len(ex_dates),
            "amount": [1.0] * len(ex_dates),
            "currency": ["USD"] * len(ex_dates),
            "observed_at": pd.to_datetime(["2026-10-15"] * len(ex_dates), utc=True),
        }
    )


def _empty_splits() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "ex_date": pd.Series(dtype="datetime64[ns, UTC]"),
            "ratio": pd.Series(dtype="float64"),
            "observed_at": pd.Series(dtype="datetime64[ns, UTC]"),
        }
    )


def _store_actions(data: Path) -> None:
    """The research vendor's ledger for the fund: two dividends, no split."""

    _dividends(["2026-02-24", "2026-03-02"]).to_parquet(
        _mkdir(source_file(data, "eodhd", "us", "dividends", "SPY")), index=False
    )
    _empty_splits().to_parquet(_mkdir(source_file(data, "eodhd", "us", "splits", "SPY")))


def _mkdir(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def test_a_signal_inputs_raw_close_is_the_traded_close_whatever_dividends_came_later(
    tmp_path: Path,
) -> None:
    """A yield read from ``raw_close`` is the same in a backtest and a live run.

    A backtest's store holds the dividends after a decision, and the adjusted
    close of every session before an ex-date is scaled down by them; a live
    store at that decision does not hold them yet. ``raw_close`` is the close
    as traded in both.
    """

    days = ["2026-02-20", "2026-02-23", "2026-02-24", "2026-02-25", "2026-03-02"]
    closes = [100.0, 100.0, 100.0, 100.0, 100.0]
    later = tmp_path / "backtest"
    _write(_bars(days, closes), source_file(later, "eodhd", "us", "1d", "SPY"))
    _store_actions(later)
    now = tmp_path / "live"
    _write(_bars(days[:2], closes[:2]), source_file(now, "eodhd", "us", "1d", "SPY"))
    _dividends([]).to_parquet(
        _mkdir(source_file(now, "eodhd", "us", "dividends", "SPY")), index=False
    )
    _empty_splits().to_parquet(_mkdir(source_file(now, "eodhd", "us", "splits", "SPY")))
    decision = datetime(2026, 2, 23, 22, tzinfo=UTC)

    def at_decision(data: Path) -> pd.DataFrame:
        signal = SignalData((SPY,), StoredSignalCandles(data), lambda: decision)
        return signal.candles("SPY")["SPY"]

    backtest, live = at_decision(later), at_decision(now)

    assert list(backtest.index) == list(live.index)
    assert list(backtest["raw_close"]) == list(live["raw_close"]) == [100.0, 100.0]
    # The adjusted close folds in the two later dividends the backtest's store holds.
    assert backtest["close"].iloc[-1] < live["close"].iloc[-1] == 100.0


async def test_a_crypto_run_reads_a_signal_inputs_dividends_from_its_market(
    backtest_root: Path,  # noqa: F811
) -> None:
    (backtest_root / "workspace" / "strategies" / "yield.py").write_text(
        _YIELD_STRATEGY, encoding="utf-8"
    )
    _store_actions(backtest_root / "data")
    document = _document(class_name="FollowWithYield", dividends=["SPY"])
    engine = _engine(backtest_root, document)
    (strategy,) = {type(s) for s in engine.strategy_map.values()}
    strategy._known.clear()

    await engine.run_async()

    known = {through.date().isoformat(): ex for through, ex in strategy._known}
    # The run's own market is the crypto venue; the fund's dividends are the
    # US store's, read under the input's own source.
    # Vendor history is read from its ex-dates: known on the ex-date, not before.
    assert known["2026-02-23"] == []
    assert known["2026-02-24"] == ["2026-02-24"]
    assert known["2026-03-03"] == ["2026-02-24", "2026-03-02"]
    artifact = build_engine_artifact(
        engine,
        spec=load_backtest_spec(json.dumps(document)),
        run_id="yield-run",
        created_at=datetime(2026, 3, 5, tzinfo=UTC),
    )
    receipt = artifact.manifest.input_sources["signal:us:eodhd:SPY:dividends"]
    assert [layer["path"] for layer in receipt["layers"]] == ["eodhd/us/dividends/SPY.parquet"]


async def test_a_crypto_run_still_refuses_dividends_of_a_symbol_it_does_not_read(
    backtest_root: Path,  # noqa: F811
) -> None:
    engine = _engine(backtest_root, _document(dividends=["SPY", "QQQ"]))
    strategy = engine.strategy_map[("EXAMPLE/USDT", "follow")]

    with pytest.raises(ValueError, match="stock strategy's market, or for a symbol it reads"):
        strategy.dp.load_dividends("QQQ")


def test_a_live_run_reads_a_signal_inputs_dividends_from_its_market(tmp_path: Path) -> None:
    _store_actions(tmp_path)
    venue = LocalCandleStore(
        directory=tmp_path,
        exchange="binance",
        market_type=MarketType.CRYPTO,
        sources=DataSources({"dividends": "kis"}),
    )
    reads = StoreAuxiliaryReads(venue, frozenset({"SPY"}), frozenset(), (SPY,))

    history = reads.dividends("SPY")

    assert list(history.versions["source"]) == ["eodhd", "eodhd"]
    with pytest.raises(FileNotFoundError, match="no file for them"):
        StoreAuxiliaryReads(venue, frozenset({"SPY"}), frozenset()).dividends("SPY")


def test_a_candidate_freezes_a_signal_inputs_dividends_from_its_market(tmp_path: Path) -> None:
    _write(
        pd.DataFrame(
            {
                "date": pd.to_datetime(["2026-02-27"], utc=True),
                "open": [1.0],
                "high": [1.0],
                "low": [1.0],
                "close": [1.0],
                "volume": [1.0],
            }
        ),
        source_file(tmp_path, "eodhd", "us", "1d", "SPY"),
    )
    _store_actions(tmp_path)
    entry = {"timeframe": "1d", "dividends": ["SPY"], "signal_inputs": [_declaration()]}
    document = {"strategies": [entry]}

    # Read where the run's own venue is, the fund's dividends are not found;
    # they are frozen with the input's layers instead.
    assert (
        _declared_inputs(
            document, data_dir=tmp_path, venue="binance", sources=DataSources({"bars": "kis"})
        )
        == set()
    )
    assert source_file(tmp_path, "eodhd", "us", "dividends", "SPY") in _signal_files(
        document, tmp_path
    )


# ---- a decision needs its declared macro observed ----------------------------

_UNRATE = MacroSeries(source="FRED", code="UNRATE", cadence="1mo")


def _unrate(released: list[str]) -> MacroSeriesFrame:
    return MacroSeriesFrame(
        _UNRATE,
        pd.DataFrame(
            {
                "date": pd.to_datetime([day[:8] + "01" for day in released], utc=True),
                "value": [4.1] * len(released),
                "released_date": pd.to_datetime(released, utc=True),
                "release_attested": [True] * len(released),
            }
        ),
    )


def _deciding(frame: MacroSeriesFrame):
    from _live_driver_fixtures import MemoryTradeStore

    from tests.test_candle_portfolio_request import CandleStrategy, frames

    strategy = CandleStrategy(MemoryTradeStore(), frames())
    strategy.dp = SimpleNamespace(
        get_analyzed_dataframe=strategy.read,
        declared_macro=frozenset({"FRED:UNRATE:1mo"}),
        load_macro_series=lambda series_id: frame,
    )
    return strategy


async def test_a_decision_is_held_while_a_declared_macro_series_has_nothing_published() -> None:
    # Decided at 00:00 UTC on 22 September 2026.
    unpublished = _deciding(_unrate(["2026-10-02"]))

    with pytest.raises(
        PortfolioTargetError,
        match="macro series FRED:UNRATE:1mo has no observation published by 2026-09-22",
    ):
        await prepare_portfolio_target(unpublished, datetime(2026, 9, 22, tzinfo=UTC), ("A", "B"))
    assert unpublished.ranks == []

    # However old the one observation is, it is the strategy's to judge.
    published = _deciding(_unrate(["2026-06-05"]))
    target = await prepare_portfolio_target(
        published, datetime(2026, 9, 22, tzinfo=UTC), ("A", "B")
    )
    assert target is not None


async def test_a_macro_series_the_run_cannot_read_holds_the_decision() -> None:
    strategy = _deciding(_unrate(["2026-06-05"]))

    def missing(series_id: str) -> MacroSeriesFrame:
        raise FileNotFoundError(f"macro series {series_id} has no file")

    strategy.dp.load_macro_series = missing

    with pytest.raises(PortfolioTargetError, match="cannot be read: macro series FRED"):
        await prepare_portfolio_target(strategy, datetime(2026, 9, 22, tzinfo=UTC), ("A", "B"))


_MACRO_STRATEGY = """
from datetime import UTC, datetime, timedelta

from ohlryn.strategy.target import (
    IntervalSchedule,
    PortfolioData,
    PortfolioStrategy,
    TargetDecision,
)


class FollowTheRate(PortfolioStrategy):
    can_short = False
    custom_leverage = 1
    data = PortfolioData(history_bars=3)
    schedule = IntervalSchedule(datetime(2026, 1, 1, tzinfo=UTC), timedelta(days=1))
    _decided: list = []

    async def compute_target(self, context):
        type(self)._decided.append(context.data_through)
        return TargetDecision.cash()
"""


async def test_a_backtest_holds_cycles_until_its_declared_macro_series_is_first_published(
    backtest_root: Path,  # noqa: F811
) -> None:
    (backtest_root / "workspace" / "strategies" / "rate.py").write_text(
        _MACRO_STRATEGY, encoding="utf-8"
    )
    path = _mkdir(backtest_root / "data" / "fred" / "macro" / "UNRATE-1mo.parquet")
    _unrate(["2026-02-27"]).observations.to_parquet(path, index=False)
    engine = _engine(
        backtest_root, _document(class_name="FollowTheRate", macro=["FRED:UNRATE:1mo"])
    )
    (strategy,) = {type(s) for s in engine.strategy_map.values()}
    strategy._decided.clear()

    await engine.run_async()

    decided = sorted(through.date().isoformat() for through in strategy._decided)
    # Released on the 27th, public once that day has ended: no cycle before
    # 28 February is decided, and every one from it is.
    assert decided[0] == "2026-02-28"
    assert decided == sorted(set(decided))
    assert "2026-03-03" in decided


async def test_a_live_run_reads_a_signal_inputs_dividends_through_its_strategys_view(
    tmp_path: Path,
) -> None:
    from ohlryn.application.live.driver import LiveStrategyDriver
    from ohlryn.application.live.shared_config import StrategyDataRequirements
    from tests.test_live_portfolio import PAIRS, PortfolioStrategy
    from tests.test_signal_inputs_live import SignalRun

    _store_actions(tmp_path)

    class DividendRun(SignalRun):
        async def start(self) -> None:
            self.driver = LiveStrategyDriver(
                strategy_id="portfolio",
                strategy_type=PortfolioStrategy,
                params={},
                instrument_ids=PAIRS,
                capital_weight=0.95,
                requirements=StrategyDataRequirements(
                    primary_timeframe="1h",
                    required_history_bars=18,
                    dividends=("SPY",),
                    macro=("FRED:UNRATE:1mo",),
                    signal_inputs=(SPY,),
                ),
                candle_store=LocalCandleStore(
                    directory=tmp_path, exchange="binance", market_type=MarketType.CRYPTO
                ),
                signal_reader=self.reader,
            )
            await self.driver.start(self.context())

    run = DividendRun(tmp_path)
    await run.start()
    view = run.driver._view

    history = view.load_dividends("SPY", include_unattested=True)

    # The run's clock is 1 March: the 2 March dividend is not known yet.
    assert list(history.versions["source"]) == ["eodhd"]
    assert [stamp.date().isoformat() for stamp in history.current()["ex_date"]] == ["2026-02-24"]
    assert view.declared_macro == frozenset({"FRED:UNRATE:1mo"})


@pytest.mark.parametrize(
    ("declared", "named"),
    [({"macro": ["FRED:UNRATE:1mo"]}, "macro"), ({"dividends": ["SPY"]}, "dividends")],
)
def test_a_live_run_with_no_data_store_refuses_the_reads_it_could_not_make(
    tmp_path: Path, declared: dict, named: str
) -> None:
    """Refused by the doctor and the run alike, rather than failing inside a decision."""

    from _paper_fixtures import write_paper_bot

    from ohlryn.application.live.doctor import check_live_config

    path = write_paper_bot(tmp_path, strategy=declared)
    document = json.loads(path.read_text(encoding="utf-8"))
    del document["data"]
    path.write_text(json.dumps(document), encoding="utf-8")

    ok, lines = check_live_config(path)

    assert not ok
    assert lines[-1] == (
        f"  refused: strategy 'probe' declares {named}, which a live run reads from its data "
        "store; declare the bot's data block"
    )


_NAMED_RATE = {"id": "jobs", "kind": "series", "source": "fred", "code": "UNRATE", "cadence": "1mo"}
_NAMED_FUND = {
    "id": "fund",
    "exchange": "us",
    "source": "eodhd",
    "symbol": "SPY",
    "timeframe": "1d",
}


async def test_named_fund_and_rate_reach_the_backtest_and_frozen_candidate(
    backtest_root: Path,  # noqa: F811
) -> None:
    from ohlryn.application.config_data import plan_config_data
    from ohlryn.application.live.candidate_data import prepare_candidate_data
    from ohlryn.application.live.deploy import declared_source_keys

    data = backtest_root / "data"
    path = _mkdir(data / "fred/macro/UNRATE-1mo.parquet")
    rates = _unrate(["2026-01-06", "2026-02-27"]).observations
    rates["release_attested"] = [False, True]
    rates.to_parquet(path, index=False)
    strategy = _MACRO_STRATEGY.replace(
        "type(self)._decided.append(context.data_through)",
        "rate = context.signal_data.series('jobs')\n"
        "        fund = context.signal_data.candles('fund')['fund']\n"
        "        sample = (context.data_through, rate.value.iloc[-1], fund.close.iloc[-1])\n"
        "        type(self)._decided.append(sample)",
    )
    (backtest_root / "workspace/strategies/rate.py").write_text(strategy)
    doc = _document(class_name="FollowTheRate", signal_inputs=[_NAMED_FUND, _NAMED_RATE])
    config = backtest_root / "run.json"
    config.write_text(json.dumps(doc))
    plan = plan_config_data([config], data_dir=data)
    assert plan.macro == ["FRED:UNRATE:1mo"]
    assert ("eodhd", "SPY") in plan.layers
    assert set(declared_source_keys([config])) == {"FRED_API_KEY", "EODHD_API_KEY"}
    frozen = prepare_candidate_data(
        config, data_dir=data, acquire=False, snapshot_dir=backtest_root / "frozen"
    )
    assert "fred/macro/UNRATE-1mo.parquet" in frozen["files"]
    engine = _engine(backtest_root, doc)
    (cls,) = {type(s) for s in engine.strategy_map.values()}
    await engine.run_async()
    assert cls._decided[0] == (datetime(2026, 2, 28, tzinfo=UTC), 4.1, 104.0)


def test_named_inputs_share_the_live_clock_and_hide_unconfirmed_values(tmp_path: Path) -> None:
    from ohlryn.data.signal_inputs import SignalInputUnavailable
    from ohlryn.strategy.data import StrategyDataView
    from ohlryn.strategy_data import strategy_data_requirements

    entries = [dict(_NAMED_FUND, source="kis"), _NAMED_RATE]
    req = strategy_data_requirements({"timeframe": "15m", "signal_inputs": entries})
    _write(_bars(["2026-02-27"], [80.0]), source_file(tmp_path, "kis", "us", "1d", "SPY"))
    path = _mkdir(tmp_path / "fred/macro/UNRATE-1mo.parquet")
    rates = _unrate(["2026-01-03", "2026-02-27", "2026-03-03"]).observations
    rates["release_attested"] = [False, True, True]
    rates.to_parquet(path, index=False)
    store = LocalCandleStore(directory=tmp_path, exchange="binance", market_type=MarketType.CRYPTO)
    now = datetime(2026, 2, 28, tzinfo=UTC)
    view = StrategyDataView(
        None,
        clock=lambda: now,
        auxiliary=StoreAuxiliaryReads(store, frozenset(), frozenset(req.macro)),
        signal_inputs=req.signal_inputs,
        signal_reader=StoredSignalCandles(tmp_path),
    )
    signals = view.signal_data
    assert signals.candles("fund")["fund"]["close"].tolist() == [80.0]
    with pytest.raises(SignalInputUnavailable, match="no confirmed"):
        signals.at(datetime(2026, 2, 27, 23, 59, tzinfo=UTC)).series("jobs")
    assert signals.at(datetime(2026, 4, 1, tzinfo=UTC)).series("jobs")["value"].tolist() == [4.1]
    with pytest.raises(ValueError, match="not a declared"):
        signals.series("other")
    with pytest.raises(ValueError, match="declares fund"):
        strategy_data_requirements(
            {"timeframe": "1d", "signal_inputs": [_NAMED_FUND, dict(_NAMED_RATE, id="fund")]}
        )
