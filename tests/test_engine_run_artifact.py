"""The engine publishes a canonical run artifact that attests the run it came from.

The loop answers a run in memory. These tests pin the seam that turns that
answer into the immutable artifact a later reader can trust: the numbers survive
the round trip unchanged, the costs the artifact reports are the costs the
trades report, and a specification describing a different run than the one
executed is refused rather than published.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from ohlryn.backtest import MarginSpec
from ohlryn.backtest.engine import (
    Backtester,
    EngineArtifactError,
    StrategyRun,
    publish_engine_run,
)
from ohlryn.backtest.engine.data import HistoricalDataSource
from ohlryn.backtest.engine.market import MarketType
from ohlryn.strategy import IStrategy

_EPOCH = datetime(2026, 1, 1, tzinfo=UTC)
_PAIR = "EXAMPLE/USDT"
_OTHER_PAIR = "OTHER/USDT"
_TIMEFRAME = "1h"
_COMMISSION = 0.0005
_SLIPPAGE = 0.0002


class _EnterThenExitStrategy(IStrategy):
    """Enter on the second candle and exit on the fourth."""

    can_short = False
    custom_leverage = 1

    async def calculate_indicators(self, pair, dataframe):
        return dataframe.copy()

    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["enter_long"] = [int(position == 1) for position in range(len(rows))]
        return rows

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = [int(position == 3) for position in range(len(rows))]
        return rows

    async def custom_stake_amount(self, current_time, pair, current_rate, side):
        return 100.0


class _LeveredStrategy(_EnterThenExitStrategy):
    """Enter at fifty times leverage so an adverse move exhausts the margin."""

    custom_leverage = 50


class _AddingStrategy(_EnterThenExitStrategy):
    """Scale into the position once it is open."""

    position_adjustment_enable = True
    max_position_adjustments: int | None = None

    async def adjust_trade_position(
        self,
        current_time,
        trade,
        current_rate,
        current_profit,
        min_stake=None,
        max_stake=None,
        **kwargs,
    ):
        if trade.nr_of_successful_entries > 1:
            return None
        return 100.0


def _frame(closes: list[float], *, step_hours: int = 1) -> pd.DataFrame:
    dates = pd.DatetimeIndex(
        [_EPOCH + timedelta(hours=offset * step_hours) for offset in range(len(closes))]
    ).as_unit("ns")
    frame = pd.DataFrame(
        {
            "date": dates,
            "open": list(closes),
            "high": [value * 1.01 for value in closes],
            "low": [value * 0.99 for value in closes],
            "close": list(closes),
            "volume": [1_000.0] * len(closes),
        }
    )
    frame.index = pd.DatetimeIndex(frame["date"])
    frame.index.name = None
    return frame


class _FrameDataSource(HistoricalDataSource):
    """Serve one in-memory price series for every instrument asked about."""

    def __init__(self, frame: pd.DataFrame, **kwargs) -> None:
        super().__init__(**kwargs)
        self._frame = frame

    def load_ohlcv_data(self, pair: str, timeframe: str) -> pd.DataFrame:
        key = (pair, timeframe)
        if key not in self.dataframes:
            self.dataframes[key] = self._frame.copy(deep=True)
        return super().load_ohlcv_data(pair, timeframe)


class _FundingFrameDataSource(_FrameDataSource):
    """Serve a real funding series so the run reads it the way it reads a file.

    Overriding the rate lookup instead would leave the series cache empty and
    let a test claiming something about funding provenance pass over a run that
    never opened a funding series at all.
    """

    rate = 0.0001

    def load_funding_rate(self, pair: str) -> pd.DataFrame:
        key = (pair, "8h", "funding_rate")
        if key not in self.dataframes:
            self.dataframes[key] = pd.DataFrame(
                {
                    "date": pd.DatetimeIndex(
                        [_EPOCH + timedelta(hours=offset) for offset in range(6)]
                    ).as_unit("ns"),
                    "funding_rate": [self.rate] * 6,
                }
            )
        return self.dataframes[key]


class _EmptyFundingFrameDataSource(_FrameDataSource):
    """Serve a present funding file with no settlements in the run window."""

    def load_funding_rate(self, pair: str) -> pd.DataFrame:
        key = (pair, "8h", "funding_rate")
        if key not in self.dataframes:
            self.dataframes[key] = pd.DataFrame(
                {
                    "date": pd.Series(dtype="datetime64[ns, UTC]"),
                    "funding_rate": pd.Series(dtype="float64"),
                }
            )
        return self.dataframes[key]


def _build(
    strategy_cls,
    closes,
    *,
    pairs=None,
    source_cls=_FrameDataSource,
    pair_params=None,
    informative_timeframes=(),
    **overrides,
):
    pairs = list(pairs or [_PAIR])
    start = _EPOCH
    end = _EPOCH + timedelta(hours=len(closes))
    session_map = dict.fromkeys(pairs, "always_open")
    provider = source_cls(
        _frame(closes),
        start_date=start,
        end_date=end,
        data_dir="/nonexistent",
        market_type=MarketType.CRYPTO,
        exchange="example-venue",
        pair_session_map=session_map,
    )
    kwargs = {
        "start_date": start,
        "end_date": end,
        "strategy_runs": [
            StrategyRun(
                timeframe=_TIMEFRAME,
                informative_timeframes=informative_timeframes,
                pairs=pairs,
                strategy_cls=strategy_cls,
                strategy_id="example",
                pair_params=pair_params,
            )
        ],
        "data_dir": "/nonexistent",
        "market_type": "crypto",
        "exchange": "example",
        "initial_capital": 1_000.0,
        "commission_rate": _COMMISSION,
        "slippage_rate": _SLIPPAGE,
        "margin_mode": "cross",
        "account_margin": MarginSpec("cross", 100, True),
        "maintenance_margin_rate": 0.01,
        "apply_funding_fee": False,
        "pair_session_map": session_map,
        "data_provider": provider,
    }
    kwargs.update(overrides)
    return Backtester(**kwargs)


def _spec(
    *,
    instruments=(_PAIR,),
    strategy_ids=("example",),
    initial_cash=1_000,
    commission_rate=_COMMISSION,
    slippage_rate=_SLIPPAGE,
    maintenance_margin_rate=0.01,
    margin_policy="cross",
    max_leverage=100,
    short_enabled=True,
    funding_enabled=False,
):
    from ohlryn.backtest import (
        AccountSpec,
        BacktestSpec,
        CostComponentSpec,
        CostModelSpec,
        ExecutionPolicySpec,
        FundingCostSpec,
        InstrumentSpec,
        LiquidationPolicySpec,
        MarginSpec,
        MarkPolicySpec,
        StrategyConfig,
        TradingCalendarSpec,
    )

    return BacktestSpec(
        strategies=tuple(StrategyConfig({"id": strategy_id}) for strategy_id in strategy_ids),
        account=AccountSpec(
            settlement_currency="USDT",
            initial_cash=initial_cash,
            margin=MarginSpec(margin_policy, max_leverage, short_enabled),
        ),
        instruments=tuple(
            InstrumentSpec(instrument, "TOY", "USDT", "perpetual", 1) for instrument in instruments
        ),
        cost_model=CostModelSpec(
            CostComponentSpec(True, "proportional", commission_rate),
            CostComponentSpec(True, "proportional", slippage_rate),
            FundingCostSpec(funding_enabled),
        ),
        calendar=TradingCalendarSpec("crypto-24x7", "always_open", "1", "UTC"),
        execution_policy=ExecutionPolicySpec("candle_event_order_v1"),
        mark_policy=MarkPolicySpec("position_worst"),
        liquidation_policy=LiquidationPolicySpec(maintenance_margin_rate),
    )


def _publish(engine, tmp_path: Path, *, spec=None, **overrides):
    kwargs = {
        "spec": spec if spec is not None else _spec(),
        "output_root": tmp_path / "runs",
    }
    kwargs.update(overrides)
    return publish_engine_run(engine, **kwargs)


def _records(path: Path, name: str) -> list[dict]:
    if name == "equity":
        # The engine publishes equity as columns (artifact schema 2); read the
        # stored file back as the records it states.
        from ohlryn.backtest.artifact_equity import decode_equity_parquet

        manifest = json.loads((path / "manifest.json").read_bytes())
        columns = decode_equity_parquet(
            (path / "data" / "equity.parquet").read_bytes(),
            row_count=manifest["datasets"]["equity"]["row_count"],
        )
        return [dict(record) for record in columns.records]
    from ohlryn.backtest.artifact_records import decode_records_parquet

    manifest = json.loads((path / "manifest.json").read_bytes())
    return decode_records_parquet(
        (path / "data" / f"{name}.parquet").read_bytes(),
        row_count=manifest["datasets"][name]["row_count"],
        label=name,
    )


def _run_and_publish(
    tmp_path: Path,
    strategy_cls=_EnterThenExitStrategy,
    closes=None,
    spec_instruments=None,
    **kwargs,
):
    engine = _build(strategy_cls, closes or [100.0, 100.0, 110.0, 120.0, 120.0], **kwargs)
    trades, equity = engine.run()
    spec = None if spec_instruments is None else _spec(instruments=spec_instruments)
    return engine, trades, equity, _publish(engine, tmp_path, spec=spec)


def test_the_published_trades_are_the_trades_the_run_answered_with(tmp_path):
    # The projection is only worth publishing if it changes no number. Each
    # record is held against the position it came from rather than against a
    # count, so a layer that dropped or reordered positions would not pass by
    # producing the right number of them.
    _engine, trades, _equity, published = _run_and_publish(tmp_path)

    records = _records(published.artifact_path, "trades")

    assert len(records) == len(trades) == 1
    for record, trade in zip(records, sorted(trades, key=lambda t: t.entry_date), strict=True):
        assert record["instrument_id"] == trade.pair
        assert record["strategy_id"] == trade.strategy_id
        assert record["initial_quantity"] == trade.amount
        assert record["initial_entry_price"] == trade.entry_price
        assert record["gross_pnl"] == trade.pnl
        assert record["net_pnl"] == trade.pnl - trade.fees - trade.funding_fee


def test_the_published_equity_is_the_curve_the_run_marked(tmp_path):
    _engine, _trades, equity, published = _run_and_publish(tmp_path)

    records = _records(published.artifact_path, "equity")

    assert len(records) == len(equity)
    for record, (_timestamp, row) in zip(records, equity.iterrows(), strict=True):
        assert record["equity"] == row["equity"]
        assert record["min_equity"] == row["min_equity"]
        assert record["realized_equity"] == row["capital"]


def test_the_equity_record_carries_only_the_canonical_observations(tmp_path):
    # The curve holds columns the canonical record has no key for. Carrying one
    # through would be refused by the writer, and silently renaming it would
    # let a report read an upside excursion as a drawdown bound.
    _engine, _trades, _equity, published = _run_and_publish(tmp_path)

    for record in _records(published.artifact_path, "equity"):
        assert set(record) == {"timestamp", "equity", "min_equity", "realized_equity"}


def test_the_published_costs_report_the_same_charges_the_trades_do(tmp_path):
    # This is the reason the cost stream is read from the filled orders rather
    # than from the ledger the manager keeps: the ledger prices slippage from
    # the already-slipped fill price it is handed, so publishing it would put
    # two disagreeing totals for one run inside one artifact.
    _engine, trades, _equity, published = _run_and_publish(tmp_path)

    costs = _records(published.artifact_path, "costs")
    charged = {"commission": 0.0, "slippage": 0.0}
    for record in costs:
        charged[record["component"]] += record["amount"]

    assert charged["commission"] == pytest.approx(sum(trade.fees for trade in trades), abs=1e-12)
    assert charged["slippage"] == pytest.approx(sum(trade.slippage for trade in trades), abs=1e-12)


def test_every_filled_order_is_charged_including_a_scale_in(tmp_path):
    # A position that scales in is charged twice on the way in. Reading only
    # the opening and closing fills would under-report the run's costs while
    # still reconciling against a single-entry position.
    _engine, trades, _equity, published = _run_and_publish(tmp_path, strategy_cls=_AddingStrategy)
    filled = sum(len([order for order in trade.orders if order.is_filled]) for trade in trades)

    costs = _records(published.artifact_path, "costs")

    assert trades[0].nr_of_successful_entries == 2
    # One commission and one slippage application per filled order.
    assert len(costs) == filled * 2


def test_funding_is_published_even_though_no_order_carries_it(tmp_path):
    # Funding settles against an open position rather than against a fill, so
    # it has no order to be read from. Reading costs from the orders alone
    # would drop it silently, and a perpetual run pays it on every candle.
    perp = "EXAMPLE/USDT:USDT"
    engine = _build(
        _EnterThenExitStrategy,
        [100.0, 100.0, 110.0, 120.0, 120.0],
        pairs=[perp],
        source_cls=_FundingFrameDataSource,
        apply_funding_fee=True,
    )
    trades, equity = engine.run()

    published = _publish(engine, tmp_path, spec=_spec(instruments=(perp,), funding_enabled=True))
    charged = [
        record
        for record in _records(published.artifact_path, "costs")
        if record["component"] == "funding"
    ]

    assert sum(trade.funding_fee for trade in trades) != 0
    assert charged
    assert sum(record["amount"] for record in charged) == pytest.approx(
        sum(trade.funding_fee for trade in trades), abs=1e-12
    )


def test_a_forced_close_is_published_as_a_liquidation(tmp_path):
    engine, trades, _equity, published = _run_and_publish(
        tmp_path,
        strategy_cls=_LeveredStrategy,
        closes=[100.0, 100.0, 100.0, 60.0, 60.0],
    )

    liquidations = _records(published.artifact_path, "liquidations")

    assert trades[0].custom_data.get("exit_tag") == "liquidation"
    assert len(liquidations) == 1
    assert liquidations[0]["instrument_id"] == _PAIR
    assert liquidations[0]["timestamp"].startswith("2026-01-01T03:00:00")


def test_a_run_that_liquidated_nothing_publishes_an_empty_liquidation_stream(tmp_path):
    # Present and empty, not absent: "this run forced no close" is a different
    # fact from "nobody wrote the forced closes down", and a report rebuilt
    # from the artifact has to be able to tell them apart.
    from ohlryn.backtest import ArtifactReader, DatasetState, build_generic_summary

    _engine, _trades, _equity, published = _run_and_publish(tmp_path)

    model = ArtifactReader().read(published.artifact_path)
    summary = build_generic_summary(model)

    assert model.liquidations_availability.state is DatasetState.PRESENT
    assert model.liquidations == ()
    assert summary.metrics["liquidation_count"].state is DatasetState.PRESENT
    assert summary.metrics["liquidation_count"].value == 0


def test_a_report_built_from_the_run_reads_its_costs_and_forced_closes(tmp_path):
    # Before a producer existed these two metrics were reported as unavailable
    # on a run's own artifact, so a report could not tell "this run paid
    # nothing and liquidated nothing" from "nobody wrote it down".
    from ohlryn.backtest import ArtifactReader, DatasetState, build_generic_summary

    _engine, trades, _equity, published = _run_and_publish(
        tmp_path,
        strategy_cls=_LeveredStrategy,
        closes=[100.0, 100.0, 100.0, 60.0, 60.0],
    )

    model = ArtifactReader().read(published.artifact_path)
    summary = build_generic_summary(model)

    assert summary.metrics["liquidation_count"].state is DatasetState.PRESENT
    assert summary.metrics["liquidation_count"].value == 1
    assert summary.metrics["cost_total"].state is DatasetState.PRESENT
    assert summary.metrics["cost_total"].value == pytest.approx(
        sum(trade.fees + trade.slippage + trade.funding_fee for trade in trades)
    )


def test_the_published_artifact_reads_back_through_the_canonical_reader(tmp_path):
    from ohlryn.backtest import ArtifactReader

    _engine, trades, equity, published = _run_and_publish(tmp_path)

    model = ArtifactReader().read(published.artifact_path)

    assert len(model.trades) == len(trades)
    assert len(model.equity) == len(equity)
    assert model.trades[0].instrument_id == _PAIR


def test_a_run_published_inside_a_capsule_carries_its_build_attestation(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OHLRYN_RUNTIME_CAPSULE_DIGEST", "c" * 64)
    monkeypatch.setenv("OHLRYN_RUNTIME_GIT_REF", "a" * 40)
    monkeypatch.setenv("OHLRYN_RUNTIME_WHEEL_SHA256", "d" * 64)

    _engine, _trades, _equity, published = _run_and_publish(tmp_path)

    manifest = json.loads((published.artifact_path / "manifest.json").read_text())
    assert manifest["build_attestation"] == {
        "capsule_digest": "c" * 64,
        "git_ref": "a" * 40,
        "wheel_sha256": "d" * 64,
    }


def test_a_run_published_with_a_partial_capsule_environment_is_refused(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OHLRYN_RUNTIME_CAPSULE_DIGEST", raising=False)
    monkeypatch.setenv("OHLRYN_RUNTIME_GIT_REF", "a" * 40)
    monkeypatch.setenv("OHLRYN_RUNTIME_WHEEL_SHA256", "d" * 64)
    engine = _build(_EnterThenExitStrategy, [100.0, 100.0, 110.0, 120.0, 120.0])
    engine.run()

    with pytest.raises(EngineArtifactError, match="partial build attestation"):
        _publish(engine, tmp_path)


def test_a_specification_naming_an_instrument_the_run_never_traded_is_refused(tmp_path):
    engine = _build(_EnterThenExitStrategy, [100.0, 100.0, 110.0, 120.0, 120.0])
    trades, equity = engine.run()

    with pytest.raises(EngineArtifactError, match="stated but not executed"):
        _publish(engine, tmp_path, spec=_spec(instruments=(_PAIR, _OTHER_PAIR)))


def test_a_specification_omitting_an_instrument_the_run_traded_is_refused(tmp_path):
    engine = _build(
        _EnterThenExitStrategy, [100.0, 100.0, 110.0, 120.0, 120.0], pairs=[_PAIR, _OTHER_PAIR]
    )
    trades, equity = engine.run()

    with pytest.raises(EngineArtifactError, match="executed but not stated"):
        _publish(engine, tmp_path, spec=_spec(instruments=(_PAIR,)))


def test_a_specification_naming_a_strategy_the_run_never_ran_is_refused(tmp_path):
    engine = _build(_EnterThenExitStrategy, [100.0, 100.0, 110.0, 120.0, 120.0])
    trades, equity = engine.run()

    with pytest.raises(EngineArtifactError, match="strategy membership"):
        _publish(engine, tmp_path, spec=_spec(strategy_ids=("example", "other")))


def test_the_data_fingerprint_attests_the_candles_the_run_actually_read(tmp_path):
    # A digest that did not depend on the values would attest nothing, so the
    # same specification over different prices has to produce a different one.
    _engine, _trades, _equity, first = _run_and_publish(tmp_path)
    _engine, _trades, _equity, second = _run_and_publish(
        tmp_path, closes=[100.0, 100.0, 111.0, 120.0, 120.0]
    )

    assert (
        first.artifact.manifest.data_fingerprints[_PAIR]
        != second.artifact.manifest.data_fingerprints[_PAIR]
    )


class _OpenInterestSource(_FrameDataSource):
    """Serve one open-interest series alongside the prices."""

    scale = 1.0

    def load_oi_data(self, pair: str, timeframe: str) -> pd.DataFrame:
        key = (pair, timeframe, "oi")
        if key not in self.dataframes:
            self.dataframes[key] = pd.DataFrame(
                {
                    "date": self._frame["date"],
                    "open_interest": [
                        (index + 1) * self.scale for index in range(len(self._frame))
                    ],
                }
            )
        return self.dataframes[key]


class _OpenInterestStrategy(_EnterThenExitStrategy):
    """Read the open-interest series the run serves before signalling on it."""

    async def calculate_indicators(self, pair, dataframe):
        self.dp.load_oi_data(pair, self.timeframe)
        return dataframe.copy()


def test_a_non_price_series_the_run_read_is_attested(tmp_path):
    # A run's result depends on these values as much as on its candles, so an
    # artifact that recorded only the candles would attest half of what decided
    # the outcome.
    def publish(scale):
        source_cls = type("_Source", (_OpenInterestSource,), {"scale": scale})
        engine = _build(
            _OpenInterestStrategy,
            [100.0, 100.0, 110.0, 120.0, 120.0],
            source_cls=source_cls,
        )
        trades, equity = engine.run()
        return _publish(engine, tmp_path)

    key = f"{_PAIR}:open_interest:1h"
    first = publish(1.0)
    second = publish(2.0)

    assert set(first.artifact.manifest.series_fingerprints) == {key}
    # A digest that did not depend on the observations would attest nothing.
    assert (
        first.artifact.manifest.series_fingerprints[key]
        != second.artifact.manifest.series_fingerprints[key]
    )


def test_different_funding_files_produce_different_series_fingerprints(tmp_path):
    # Config, candles and strategy stay fixed. The observed funding file is the
    # only input that moves, so the manifest must identify which one decided the
    # run instead of attesting both runs as the same input set.
    perp = "EXAMPLE/USDT:USDT"

    def publish(rate: float, output_name: str):
        source_cls = type(
            f"_FundingAt{rate}",
            (_FundingFrameDataSource,),
            {"rate": rate},
        )
        engine = _build(
            _EnterThenExitStrategy,
            [100.0, 100.0, 110.0, 120.0, 120.0],
            pairs=[perp],
            source_cls=source_cls,
            apply_funding_fee=True,
        )
        engine.run()
        return _publish(
            engine,
            tmp_path / output_name,
            spec=_spec(instruments=(perp,), funding_enabled=True),
        )

    key = f"{perp}:funding:8h"
    first = publish(0.0001, "first")
    second = publish(-0.0002, "second")

    assert set(first.artifact.manifest.series_fingerprints) == {key}
    assert (
        first.artifact.manifest.series_fingerprints[key]
        != second.artifact.manifest.series_fingerprints[key]
    )


def test_an_empty_funding_file_is_attested_as_present(tmp_path):
    # A zero-row file is the affirmative answer "there were no settlements".
    # Omitting it would collapse that answer back into an absent input.
    perp = "EXAMPLE/USDT:USDT"
    engine = _build(
        _EnterThenExitStrategy,
        [100.0, 100.0, 110.0, 120.0, 120.0],
        pairs=[perp],
        source_cls=_EmptyFundingFrameDataSource,
        apply_funding_fee=True,
    )
    engine.run()

    published = _publish(engine, tmp_path, spec=_spec(instruments=(perp,), funding_enabled=True))

    assert set(published.artifact.manifest.series_fingerprints) == {f"{perp}:funding:8h"}


def test_disabled_funding_publishes_without_a_series_file_or_attestation(tmp_path):
    perp = "EXAMPLE/USDT:USDT"
    engine = _build(
        _EnterThenExitStrategy,
        [100.0, 100.0, 110.0, 120.0, 120.0],
        pairs=[perp],
        apply_funding_fee=False,
    )
    engine.run()

    published = _publish(engine, tmp_path, spec=_spec(instruments=(perp,)))
    manifest = json.loads(published.artifact.serialized_files()["manifest.json"])

    assert "series_fingerprints" not in manifest


def test_a_run_that_read_no_series_omits_the_attestation_entirely(tmp_path):
    # Absent rather than empty: a run that never opened one of these axes stays
    # byte-identical to the same run before the axis existed.
    engine = _build(_EnterThenExitStrategy, [100.0, 100.0, 110.0, 120.0, 120.0])
    engine.run()

    published = _publish(engine, tmp_path)
    manifest = json.loads(published.artifact.serialized_files()["manifest.json"])

    assert "series_fingerprints" not in manifest


class _EmptySeriesSource(_FrameDataSource):
    """Answer the open-interest enquiry the way a missing file does."""

    def load_oi_data(self, pair: str, timeframe: str) -> pd.DataFrame:
        return pd.DataFrame()


def test_a_series_the_strategy_asked_for_and_did_not_get_is_not_attested(tmp_path):
    # A file that is absent reads as an empty frame rather than an error, so a
    # strategy consuming this axis runs on nothing and the artifact says only
    # that the axis was never read. Nothing here distinguishes that from a run
    # whose strategy never asked.
    engine = _build(
        _OpenInterestStrategy,
        [100.0, 100.0, 110.0, 120.0, 120.0],
        source_cls=_EmptySeriesSource,
    )
    engine.run()

    published = _publish(engine, tmp_path)

    assert published.artifact.manifest.series_fingerprints == {}


class _InformativeSource(_FrameDataSource):
    """Serve a second, coarser price series for the same instrument."""

    informative = (10.0, 11.0, 12.0)

    def load_ohlcv_data(self, pair: str, timeframe: str) -> pd.DataFrame:
        if timeframe == _TIMEFRAME:
            return super().load_ohlcv_data(pair, timeframe)
        key = (pair, timeframe)
        if key not in self.dataframes:
            self.dataframes[key] = _frame(list(self.informative), step_hours=4)
        return super(_FrameDataSource, self).load_ohlcv_data(pair, timeframe)


class _InformativeStrategy(_EnterThenExitStrategy):
    """Read a second timeframe for the instrument it trades."""

    async def calculate_indicators(self, pair, dataframe):
        self.dp.load_ohlcv_data(pair, "4h")
        return dataframe.copy()


def test_an_instrument_read_at_two_timeframes_is_attested_by_both(tmp_path):
    # A strategy may ask for an informative series alongside the one it trades,
    # and both decided the result. A digest covering only the traded timeframe
    # would leave the other free to change without the fingerprint moving.
    def publish(informative_closes):
        source_cls = type(
            "_Source", (_InformativeSource,), {"informative": tuple(informative_closes)}
        )
        engine = _build(
            _InformativeStrategy,
            [100.0, 100.0, 110.0, 120.0, 120.0],
            source_cls=source_cls,
            informative_timeframes=("4h",),
        )
        trades, equity = engine.run()
        return _publish(engine, tmp_path)

    first = publish([10.0, 11.0, 12.0])
    second = publish([10.0, 11.0, 13.0])

    assert (
        first.artifact.manifest.data_fingerprints[_PAIR]
        != second.artifact.manifest.data_fingerprints[_PAIR]
    )


def test_the_strategy_fingerprint_attests_the_source_that_produced_the_signals(tmp_path):
    _engine, _trades, _equity, plain = _run_and_publish(tmp_path)
    _engine, _trades, _equity, levered = _run_and_publish(
        tmp_path, strategy_cls=_LeveredStrategy, closes=[100.0, 100.0, 110.0, 120.0, 120.0]
    )

    assert (
        plain.artifact.manifest.strategy_fingerprints["example"]
        != levered.artifact.manifest.strategy_fingerprints["example"]
    )


def test_an_unnamed_run_is_named_and_the_manifest_records_the_name(tmp_path):
    # Reproducing a run reads the manifest, so a caller with no name of its own
    # does not have to invent one to stay reproducible.
    _engine, _trades, _equity, published = _run_and_publish(tmp_path)

    manifest = json.loads((published.artifact_path / "manifest.json").read_text("utf-8"))

    assert manifest["run_id"] == published.artifact.manifest.run_id
    assert published.artifact_path.name == manifest["run_id"]


def test_a_stated_identity_is_carried_through_unchanged(tmp_path):
    moment = datetime(2026, 5, 4, 3, 2, 1, 123456, tzinfo=UTC)
    engine = _build(_EnterThenExitStrategy, [100.0, 100.0, 110.0, 120.0, 120.0])
    trades, equity = engine.run()

    published = _publish(engine, tmp_path, run_id="stated-run", created_at=moment)

    manifest = json.loads((published.artifact_path / "manifest.json").read_text("utf-8"))
    assert manifest["run_id"] == "stated-run"
    assert manifest["created_at"] == "2026-05-04T03:02:01.123456Z"


def test_the_run_summary_names_no_runtime(tmp_path):
    # Which engine ran is a fact about the installation rather than about the
    # run, and the manifest already records the engine version that produced
    # the artifact.
    _engine, _trades, _equity, published = _run_and_publish(tmp_path)

    assert set(published.report) == {
        "run_id",
        "status",
        "trade_count",
        "initial_cash",
        "final_cash",
        "gross_profit",
        "commission_total",
        "slippage_total",
        "funding_total",
        "net_profit",
    }


def test_a_second_run_does_not_overwrite_the_first(tmp_path):
    engine = _build(_EnterThenExitStrategy, [100.0, 100.0, 110.0, 120.0, 120.0])
    trades, equity = engine.run()
    _publish(engine, tmp_path, run_id="taken")

    with pytest.raises(EngineArtifactError, match="already exists"):
        _publish(engine, tmp_path, run_id="taken")


def test_the_publisher_takes_no_results_from_its_caller():
    # The datasets are read off the engine rather than passed alongside it, so
    # there is no way to hand this one run's provenance and another run's
    # numbers. A parameter reintroducing that would reopen the hole.
    import inspect

    parameters = inspect.signature(publish_engine_run).parameters

    assert list(parameters)[0] == "engine"
    assert "trades" not in parameters
    assert "equity" not in parameters
    assert all(
        parameter.kind is inspect.Parameter.KEYWORD_ONLY
        for name, parameter in parameters.items()
        if name != "engine"
    )


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("initial_cash", 999_999.0, "initial_cash"),
        ("commission_rate", 0.9, "commission rate"),
        ("slippage_rate", 0.8, "slippage rate"),
        ("maintenance_margin_rate", 0.5, "maintenance_margin_rate"),
        ("margin_policy", "isolated", "margin policy"),
        ("max_leverage", 99, "max_leverage"),
        ("max_leverage", None, "max_leverage"),
        ("short_enabled", False, "short_enabled"),
    ],
)
def test_a_specification_disagreeing_with_the_run_about_a_number_is_refused(
    tmp_path, field, value, message
):
    # Matching instrument and strategy names is not enough. A report reads
    # capital and cost rates from the manifest, so a specification claiming
    # money the run never had would publish a run whose own summary contradicts
    # its manifest with nothing reporting an error.
    engine = _build(_EnterThenExitStrategy, [100.0, 100.0, 110.0, 120.0, 120.0])
    engine.run()

    with pytest.raises(EngineArtifactError, match=message):
        _publish(engine, tmp_path, spec=_spec(**{field: value}))


def test_a_published_manifest_attests_no_seed_and_no_build(tmp_path):
    # The loop consumes no randomness and this layer knows no release identity,
    # so neither field exists to be filled in. Their absence from the manifest
    # is the statement; a value would have been one nothing could have used.
    _engine, _trades, _equity, published = _run_and_publish(tmp_path)

    manifest = json.loads((published.artifact_path / "manifest.json").read_text("utf-8"))
    assert "seed" not in manifest
    assert "build_version" not in manifest


def test_every_published_trade_field_describes_the_position_it_came_from(tmp_path):
    _engine, trades, _equity, published = _run_and_publish(tmp_path)

    record = _records(published.artifact_path, "trades")[0]
    trade = trades[0]

    assert record["trade_id"].endswith(":trade:00000000")
    assert record["side"] == "long"
    assert record["quantity"] == pytest.approx(trade.amount, abs=1e-12)
    assert record["entry_time"] == _timestamp_of(trade.entry_date)
    assert record["exit_time"] == _timestamp_of(trade.exit_date)
    assert record["exit_reason"] == "signal"


class _NeverExitingStrategy(_EnterThenExitStrategy):
    """Enters and never signals an exit, so the run's candles end around it."""

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = 0
        return rows


def test_a_position_the_data_outlived_is_not_published_as_a_signal_exit(tmp_path):
    """The run flattens what is still open on its last candle.

    That close is a fact about the input, not a decision the strategy made.
    Published as `signal` it is indistinguishable from an exit the strategy
    asked for, so a reader counting exit reasons -- or judging whether a
    strategy closes its own positions -- is counting the engine's own cleanup.
    """

    _engine, trades, _equity, published = _run_and_publish(
        tmp_path, strategy_cls=_NeverExitingStrategy
    )

    assert [trade.exit_date is not None for trade in trades] == [True]
    assert _records(published.artifact_path, "trades")[0]["exit_reason"] == "end_of_data"


def test_a_scaled_in_position_reports_everything_it_entered(tmp_path):
    # `quantity` is the round trip's aggregate, so a position that added to
    # itself has to exceed what it opened with. Reporting only the opening fill
    # would understate exposure without changing any other field.
    _engine, trades, _equity, published = _run_and_publish(tmp_path, strategy_cls=_AddingStrategy)

    record = _records(published.artifact_path, "trades")[0]

    assert trades[0].nr_of_successful_entries == 2
    assert record["quantity"] > record["initial_quantity"]


def test_a_liquidation_names_the_position_by_the_id_the_trade_dataset_gives_it(tmp_path):
    # Two positions are liquidated, so a record naming a constant, or naming the
    # instrument and strategy the way a re-entering run would repeat, cannot
    # pass: each liquidation has to land on its own trade, and the instrument
    # the trade names has to be the one the liquidation names.
    _engine, _trades, _equity, published = _run_and_publish(
        tmp_path,
        strategy_cls=_LeveredStrategy,
        closes=[100.0, 100.0, 100.0, 60.0, 60.0],
        pairs=[_PAIR, _OTHER_PAIR],
        spec_instruments=(_PAIR, _OTHER_PAIR),
    )

    liquidations = _records(published.artifact_path, "liquidations")
    instrument_by_trade_id = {
        record["trade_id"]: record["instrument_id"]
        for record in _records(published.artifact_path, "trades")
    }

    assert len(liquidations) == 2
    assert len({record["position_id"] for record in liquidations}) == 2
    for record in liquidations:
        assert instrument_by_trade_id[record["position_id"]] == record["instrument_id"]


def test_a_liquidated_trade_reports_the_stage_that_closed_it(tmp_path):
    _engine, _trades, _equity, published = _run_and_publish(
        tmp_path,
        strategy_cls=_LeveredStrategy,
        closes=[100.0, 100.0, 100.0, 60.0, 60.0],
    )

    assert _records(published.artifact_path, "trades")[0]["exit_reason"] == "liquidation"


def test_the_summary_reconciles_with_the_account_the_run_ended_on(tmp_path):
    engine, trades, _equity, published = _run_and_publish(tmp_path)

    report = published.report

    assert report["status"] == "completed"
    assert report["final_cash"] == engine.executor.current_capital
    assert report["initial_cash"] == 1_000
    assert report["gross_profit"] == pytest.approx(sum(t.pnl for t in trades), abs=1e-12)
    assert report["commission_total"] == pytest.approx(sum(t.fees for t in trades), abs=1e-12)
    assert report["slippage_total"] == pytest.approx(sum(t.slippage for t in trades), abs=1e-12)
    assert report["net_profit"] == pytest.approx(
        report["gross_profit"] - report["commission_total"] - report["funding_total"],
        abs=1e-12,
    )


def test_a_run_that_lost_its_account_is_summarized_as_stopped(tmp_path):
    # The loop wipes a cross-margined account to exactly zero when it runs
    # through its maintenance margin, which is what this reads.
    engine, _trades, _equity, published = _run_and_publish(
        tmp_path,
        strategy_cls=_LeveredStrategy,
        closes=[100.0, 100.0, 100.0, 1.0, 1.0],
    )

    assert engine.executor.current_capital == 0
    assert published.report["status"] == "account_stopped"


def test_a_parameter_schedule_is_attested(tmp_path):
    # A schedule takes its values from a document the configuration only names,
    # so an unattested one leaves a run whose parameters cannot be rebuilt.
    def publish(window):
        # One class throughout, so nothing but the schedule can move the digest.
        # The schedule is given per instrument rather than set on the class, so
        # it cannot leak into another test.
        engine = _build(
            _ScheduledStrategy,
            [100.0, 100.0, 110.0, 120.0, 120.0],
            pair_params={_PAIR: {"param_schedule": _schedule(window)}},
        )
        engine.run()
        return _publish(engine, tmp_path)

    first = publish(5)
    second = publish(9)

    assert set(first.artifact.manifest.schedule_fingerprints) == {"example"}
    assert (
        first.artifact.manifest.schedule_fingerprints["example"]
        != second.artifact.manifest.schedule_fingerprints["example"]
    )


def test_an_unscheduled_run_attests_no_schedule(tmp_path):
    _engine, _trades, _equity, published = _run_and_publish(tmp_path)

    assert published.artifact.manifest.schedule_fingerprints == {}


def test_the_strategy_fingerprint_covers_the_classes_it_inherits_from(tmp_path):
    # Signal logic put on a base class would otherwise be free to change while
    # the fingerprint of the named class stood still. The two leaves below are
    # byte-identical and share a name, so only the base can move the digest --
    # which is what makes this fail if the digest stops walking the chain.
    import importlib
    import inspect
    import linecache
    import sys

    module_root = tmp_path / "sources"
    module_root.mkdir()
    sys.path.insert(0, str(module_root))

    def publish(house_view):
        (module_root / "housed_strategy.py").write_text(
            "from test_engine_run_artifact import _EnterThenExitStrategy\n"
            "\n"
            "\n"
            "class Base(_EnterThenExitStrategy):\n"
            f"    _house_view = {house_view}\n"
            "\n"
            "\n"
            "class Leaf(Base):\n"
            '    """A leaf that adds nothing of its own."""\n',
            encoding="utf-8",
        )
        sys.modules.pop("housed_strategy", None)
        importlib.invalidate_caches()
        linecache.clearcache()
        leaf = importlib.import_module("housed_strategy").Leaf
        engine = _build(leaf, [100.0, 100.0, 110.0, 120.0, 120.0])
        engine.run()
        return inspect.getsource(leaf), _publish(engine, tmp_path)

    try:
        first_source, first = publish(1.0)
        second_source, second = publish(2.0)
    finally:
        sys.path.remove(str(module_root))
        sys.modules.pop("housed_strategy", None)

    assert first_source == second_source
    assert (
        first.artifact.manifest.strategy_fingerprints["example"]
        != second.artifact.manifest.strategy_fingerprints["example"]
    )


def test_two_strategies_written_in_one_file_are_attested_apart(tmp_path):
    # The digest covers the whole file, which two classes in that file share.
    # Only their names separate them, so this fails if the digest stops naming
    # the class -- and an artifact that attested both with one value could not
    # say which source decided which trades.
    import importlib
    import linecache
    import sys

    module_root = tmp_path / "sources"
    module_root.mkdir()
    (module_root / "paired_strategies.py").write_text(
        "from test_engine_run_artifact import _EnterThenExitStrategy\n"
        "\n"
        "\n"
        "class Alpha(_EnterThenExitStrategy):\n"
        '    """One of two written together."""\n'
        "\n"
        "\n"
        "class Beta(_EnterThenExitStrategy):\n"
        '    """The other."""\n',
        encoding="utf-8",
    )
    sys.path.insert(0, str(module_root))
    try:
        sys.modules.pop("paired_strategies", None)
        importlib.invalidate_caches()
        linecache.clearcache()
        module = importlib.import_module("paired_strategies")
        engine = _build(module.Alpha, [100.0, 100.0, 110.0, 120.0, 120.0])
        engine.run()
        first = _publish(engine, tmp_path / "a")

        other = _build(module.Beta, [100.0, 100.0, 110.0, 120.0, 120.0])
        other.run()
        second = _publish(other, tmp_path / "b")
    finally:
        sys.path.remove(str(module_root))
        sys.modules.pop("paired_strategies", None)

    assert (
        first.artifact.manifest.strategy_fingerprints["example"]
        != second.artifact.manifest.strategy_fingerprints["example"]
    )


def test_a_strategy_class_with_no_readable_source_is_refused(tmp_path):
    # Assembled at runtime, so it inherits `__module__` from this file and a
    # file can be located for it -- one that never mentions it. Attesting that
    # file would digest source the run never executed.
    strategy_cls = type("_Generated", (_EnterThenExitStrategy,), {})
    engine = _build(strategy_cls, [100.0, 100.0, 110.0, 120.0, 120.0])
    engine.run()

    with pytest.raises(EngineArtifactError, match="no source file that defines it"):
        _publish(engine, tmp_path)


class _UnknownSeriesSource(_FrameDataSource):
    """Read a series this layer has no canonical kind for."""

    def load_ohlcv_data(self, pair: str, timeframe: str) -> pd.DataFrame:
        self.dataframes[(pair, timeframe, "sentiment")] = pd.DataFrame(
            {"date": self._frame["date"], "sentiment": [1.0] * len(self._frame)}
        )
        return super().load_ohlcv_data(pair, timeframe)


def test_a_series_this_layer_cannot_attest_is_refused_not_skipped(tmp_path):
    # A series that decided the result and went unattested is the failure an
    # artifact exists to rule out, so an unknown one has to stop publication
    # rather than fall through the recognizer.
    engine = _build(
        _EnterThenExitStrategy,
        [100.0, 100.0, 110.0, 120.0, 120.0],
        source_cls=_UnknownSeriesSource,
    )
    engine.run()

    with pytest.raises(EngineArtifactError, match="no canonical series kind"):
        _publish(engine, tmp_path)


def test_an_observation_the_canonical_record_refuses_is_reported_as_a_publish_failure(
    tmp_path,
):
    # The canonical vocabulary is narrower than what the engine holds: it floors
    # a close mark at zero. A run producing one below it must fail as a
    # publishing error rather than let a foreign exception type escape.
    engine = _build(_EnterThenExitStrategy, [100.0, 100.0, 110.0, 120.0, 120.0])
    engine.run()
    engine.executor.equity_curve[1]["equity"] = -5.0

    with pytest.raises(EngineArtifactError, match="cannot be recorded canonically"):
        _publish(engine, tmp_path)


def _timestamp_of(value) -> str:
    return (
        pd.Timestamp(value)
        .to_pydatetime()
        .isoformat(timespec="microseconds")
        .replace("+00:00", "Z")
    )


class _ScheduledStrategy(_EnterThenExitStrategy):
    """A strategy whose window is set by a parameter schedule."""

    runtime_only_param_keys = ["window"]
    window = 1
    param_schedule: list = []


def _schedule(window: int) -> list[dict]:
    return [
        {
            "start": _EPOCH,
            "end": _EPOCH + timedelta(days=1),
            "params": {"window": window},
        }
    ]


class _ShortStrategy(_EnterThenExitStrategy):
    """Enter short on the second candle and cover on the fourth."""

    can_short = True

    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["enter_short"] = [int(position == 1) for position in range(len(rows))]
        return rows

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_short"] = [int(position == 3) for position in range(len(rows))]
        return rows


def test_a_short_position_is_published_as_one(tmp_path):
    # The published side has to follow the position rather than being the one
    # side every other case in this file happens to take.
    _engine, trades, _equity, published = _run_and_publish(
        tmp_path, strategy_cls=_ShortStrategy, closes=[100.0, 100.0, 90.0, 80.0, 80.0]
    )

    assert trades
    assert _records(published.artifact_path, "trades")[0]["side"] == "short"


class _StopLossStrategy(_EnterThenExitStrategy):
    """State a stop when the position opens."""

    async def custom_stop_loss(self, current_time, trade, current_rate, side, context, **kwargs):
        return current_rate * 0.5


def test_a_stated_opening_stop_is_recorded(tmp_path):
    # The stop is written even when null, so a projection that always wrote null
    # would be indistinguishable from a producer that records no stops at all.
    _engine, trades, _equity, published = _run_and_publish(tmp_path, strategy_cls=_StopLossStrategy)

    record = _records(published.artifact_path, "trades")[0]

    assert trades[0].initial_stop_loss is not None
    assert record["initial_stop_loss"] == trades[0].initial_stop_loss


def test_a_specification_disagreeing_about_funding_is_refused(tmp_path):
    # A run that charged funding under a specification saying funding was off
    # publishes a summary whose funding total contradicts its own manifest.
    perp = "EXAMPLE/USDT:USDT"
    engine = _build(
        _EnterThenExitStrategy,
        [100.0, 100.0, 110.0, 120.0, 120.0],
        pairs=[perp],
        source_cls=_FundingFrameDataSource,
        apply_funding_fee=True,
    )
    engine.run()

    with pytest.raises(EngineArtifactError, match="funding enabled"):
        _publish(engine, tmp_path, spec=_spec(instruments=(perp,), funding_enabled=False))


def test_something_other_than_a_specification_is_refused_as_a_publish_failure(tmp_path):
    engine = _build(_EnterThenExitStrategy, [100.0, 100.0, 110.0, 120.0, 120.0])
    engine.run()

    with pytest.raises(EngineArtifactError, match="against a BacktestSpec"):
        _publish(engine, tmp_path, spec={"schema_version": 1})


def test_one_strategy_name_over_two_definitions_is_refused(tmp_path):
    # A single name cannot be attested by either definition: the artifact would
    # name a source that decided only some of the run's trades.
    engine = _build(
        _EnterThenExitStrategy,
        [100.0, 100.0, 110.0, 120.0, 120.0],
        pairs=[_PAIR, _OTHER_PAIR],
    )
    engine.run()
    engine.strategy_map[(_OTHER_PAIR, "example")] = _LeveredStrategy(
        timeframe=_TIMEFRAME,
        data_provider=engine.data_provider,
        trade_executor=engine.executor,
        filters=None,
        repository=engine.repository,
    )

    with pytest.raises(EngineArtifactError, match="more than one class"):
        _publish(engine, tmp_path, spec=_spec(instruments=(_PAIR, _OTHER_PAIR)))


def test_one_strategy_running_two_schedules_attests_both(tmp_path):
    # A per-instrument parameter override gives that instrument its own
    # instance, so one strategy can run on two schedules. Both decided the run,
    # so both have to move the digest -- attesting only the first would leave
    # the second free to change silently.
    def publish(first_window, second_window):
        engine = _build(
            _ScheduledStrategy,
            [100.0, 100.0, 110.0, 120.0, 120.0],
            pairs=[_PAIR, _OTHER_PAIR],
            pair_params={
                _PAIR: {"param_schedule": _schedule(first_window)},
                _OTHER_PAIR: {"param_schedule": _schedule(second_window)},
            },
        )
        engine.run()
        return _publish(engine, tmp_path, spec=_spec(instruments=(_PAIR, _OTHER_PAIR)))

    def digest(publication):
        return publication.artifact.manifest.schedule_fingerprints["example"]

    baseline = publish(1, 2)

    assert set(baseline.artifact.manifest.schedule_fingerprints) == {"example"}
    # Moving either schedule has to move the digest, and the two variations are
    # chosen to move opposite ends of the sorted set: one raises the highest
    # schedule text, the other lowers the lowest. A projection covering only one
    # end survives a pair that both move the same end.
    assert digest(publish(1, 3)) != digest(baseline)
    assert digest(publish(0, 2)) != digest(baseline)


def test_costs_charged_at_one_instant_are_ordered_the_way_they_were_charged():
    # Order ids are issued in charging order and are numeric, so comparing them
    # as text would put order 10 ahead of order 9 and publish a row order that
    # is not the order the run charged in.
    from ohlryn.backtest.accounting import CostComponent
    from ohlryn.backtest.engine.artifact import _cost_ordering_key
    from ohlryn.models.trade import Order, OrderType, PositionEffect, PositionSide

    def key(order_id):
        return _cost_ordering_key(
            Order(
                order_id=order_id,
                client_order_id=order_id,
                timestamp=_EPOCH,
                order_type=OrderType.MARKET,
                position_effect=PositionEffect.OPEN,
                symbol=_PAIR,
                side=PositionSide.LONG,
                price=1.0,
                avg_price=1.0,
                amount=1.0,
                stake_amount=1.0,
            ),
            CostComponent.COMMISSION,
        )

    assert sorted(key(str(number)) for number in (2, 10, 9)) == [
        key("2"),
        key("9"),
        key("10"),
    ]


def test_one_duration_under_two_spellings_is_refused(tmp_path):
    # The reader these are read back through is duration-keyed, so one spelling
    # would answer every read and the other would vanish. Publishing either as
    # though it were the frame the run used would attest a choice nothing
    # recorded.
    engine = _build(_EnterThenExitStrategy, [100.0, 100.0, 110.0, 120.0, 120.0])
    engine.run()
    engine.data_provider.dataframes[(_PAIR, "60m")] = _frame([1.0, 2.0, 3.0])

    with pytest.raises(EngineArtifactError, match="more than one spelling"):
        _publish(engine, tmp_path)


def _fill(trade, effect, price, amount, hour, order_id):
    """Apply one fill to a trade the way the engine's position manager does."""

    from datetime import UTC, datetime

    from ohlryn.models.trade import Order, OrderType

    order = Order(
        order_id=order_id,
        client_order_id=order_id,
        timestamp=datetime(2026, 1, 1, hour, tzinfo=UTC),
        order_type=OrderType.MARKET,
        position_effect=effect,
        symbol=trade.pair,
        side=trade.side,
        price=price,
        avg_price=price,
        amount=amount,
        stake_amount=price * amount,
    )
    trade.add_order(order)
    return order


def _scaled_and_reduced_trade():
    """A position that opened, partly closed, scaled in at a new price, then closed."""

    from datetime import UTC, datetime

    from ohlryn.models.trade import PositionEffect, PositionSide, Trade

    trade = Trade(
        pair="EXAMPLE/USDT",
        entry_date=datetime(2026, 1, 1, 1, tzinfo=UTC),
        entry_price=100.0,
        side=PositionSide.LONG,
        stake_amount=1_000.0,
        amount=10.0,
        leverage=1,
        strategy_id="example",
    )
    _fill(trade, PositionEffect.OPEN, 100.0, 10.0, 1, "1")
    _fill(trade, PositionEffect.REDUCE, 120.0, 4.0, 2, "2")
    _fill(trade, PositionEffect.ADD, 200.0, 5.0, 3, "3")
    _fill(trade, PositionEffect.CLOSE, 210.0, 11.0, 4, "4")
    return trade


def test_the_trade_record_states_the_cost_the_position_carried_not_its_opening_price() -> None:
    from ohlryn.backtest.engine.artifact import _trade_records

    record = _trade_records("run", [_scaled_and_reduced_trade()])[0]

    # Opened 10 at 100, sold 4, then added 5 at 200. The remaining 6 still cost
    # 100 each, so the position went on carrying (6*100 + 5*200) / 11.
    assert record["initial_entry_price"] == 100.0
    assert record["entry_execution_price"] == pytest.approx((6 * 100.0 + 5 * 200.0) / 11)
    assert record["entry_execution_price"] != record["initial_entry_price"]
    # And it is not the entry notional over the round trip's size: that would be
    # (10*100 + 5*200) / 15, which this trade never paid.
    assert record["entry_execution_price"] != pytest.approx((10 * 100.0 + 5 * 200.0) / 15)


def test_every_fill_the_run_banked_sums_to_the_trade_it_belongs_to() -> None:
    from collections import defaultdict

    from ohlryn.backtest.engine.artifact import _order_records, _trade_records

    trades = [_scaled_and_reduced_trade()]
    orders = _order_records("run", trades)
    records = _trade_records("run", trades)

    banked: dict[str, float] = defaultdict(float)
    for order in orders:
        banked[order["trade_id"]] += order["realized_pnl"]

    # The contract the order stream is published on: a fill's result is priced
    # against the average the position held at that moment, so the fills of a
    # trade add up to that trade exactly. Re-pricing them against an average the
    # position only reached later would not reconcile.
    assert [order["effect"] for order in orders] == ["open", "reduce", "add", "close"]
    for record in records:
        assert banked[record["trade_id"]] == pytest.approx(record["gross_pnl"])


def test_fills_at_one_instant_are_numbered_by_order_rather_than_by_text() -> None:
    from datetime import UTC, datetime

    from ohlryn.backtest.engine.artifact import _order_records
    from ohlryn.models.trade import PositionEffect, PositionSide, Trade

    trade = Trade(
        pair="EXAMPLE/USDT",
        entry_date=datetime(2026, 1, 1, 1, tzinfo=UTC),
        entry_price=100.0,
        side=PositionSide.LONG,
        stake_amount=100.0,
        amount=1.0,
        leverage=1,
        strategy_id="example",
    )
    _fill(trade, PositionEffect.OPEN, 100.0, 1.0, 1, "9")
    for identifier in range(10, 21):
        _fill(trade, PositionEffect.ADD, 100.0, 1.0, 1, str(identifier))

    effects = [order["effect"] for order in _order_records("run", [trade])]

    # Twelve fills share one instant, so only the id breaks the tie. Compared as
    # text, order "10" sorts before order "9" and the run's opening fill would be
    # published last, after every scale-in it preceded.
    assert effects == ["open"] + ["add"] * 11


def test_projecting_a_run_reads_the_same_datasets_publishing_would_have_written(
    tmp_path: Path,
) -> None:
    """A score computed without writing must equal one computed from the artifact.

    A walk-forward search runs one backtest per candidate per window and needs
    each only long enough to compare it. Reading those results through a second
    projection would let the number a search selected on disagree with the
    number a published report shows for the same run.
    """

    from ohlryn.backtest import ArtifactReader
    from ohlryn.backtest.engine.artifact import project_engine_run

    engine = _build(_EnterThenExitStrategy, [100.0, 100.0, 110.0, 120.0, 120.0])
    engine.run()
    spec = _spec()

    published = _publish(engine, tmp_path, spec=spec, run_id="published-run")
    from_artifact = ArtifactReader().read(published.artifact_path)
    projected = project_engine_run(engine, spec=spec, run_id="published-run")

    assert projected.trades == from_artifact.trades
    # Both are columns now, which compare by identity; the observations are
    # what has to agree.
    assert tuple(projected.equity) == tuple(from_artifact.equity)
    for name in ("timestamps", "equity", "min_equity", "realized_equity"):
        assert np.array_equal(
            getattr(projected.equity_columns(), name),
            getattr(from_artifact.equity_columns(), name),
        ), name
    assert projected.costs == from_artifact.costs
    assert projected.liquidations == from_artifact.liquidations
    assert projected.orders == from_artifact.orders


def test_a_projected_run_says_it_attests_nothing(tmp_path: Path) -> None:
    """Nothing was written, so there is no content to fingerprint.

    Carrying a digest of something that does not exist would let a projected
    result be quoted as if it had been published.
    """

    from ohlryn.backtest.engine.artifact import project_engine_run

    engine = _build(_EnterThenExitStrategy, [100.0, 100.0, 110.0, 120.0, 120.0])
    engine.run()

    projected = project_engine_run(engine, spec=_spec(), run_id="unpublished")

    assert not projected.source.published
    assert projected.source.artifact_content_fingerprint == ""
    assert projected.source.run_id == "unpublished"
    assert projected.source.reporting_currency == "USDT"


def test_a_published_run_still_says_it_attests_something(tmp_path: Path) -> None:
    from ohlryn.backtest import ArtifactReader

    engine = _build(_EnterThenExitStrategy, [100.0, 100.0, 110.0, 120.0, 120.0])
    engine.run()

    model = ArtifactReader().read(_publish(engine, tmp_path).artifact_path)

    assert model.source.published


def test_artifact_rejects_quantity_constraints_different_from_executed_registry():
    from dataclasses import replace

    from ohlryn.backtest.engine.artifact import EngineArtifactError, _require_same_configuration

    spec = _spec()
    engine = _build(_EnterThenExitStrategy, [100, 100, 100])
    instrument = replace(spec.instruments[0], quantity_step=0.001, min_notional=5)
    changed = replace(spec, instruments=(instrument,))
    with pytest.raises(EngineArtifactError, match="quantity_step"):
        _require_same_configuration(changed, engine)


def test_the_engine_publishes_equity_as_columns(tmp_path):
    from ohlryn.backtest import ArtifactEquityColumns

    _engine, _trades, equity, published = _run_and_publish(tmp_path)
    manifest = json.loads((published.artifact_path / "manifest.json").read_bytes())

    assert type(published.artifact.equity) is ArtifactEquityColumns
    assert manifest["datasets"]["equity"]["path"] == "data/equity.parquet"
    assert manifest["datasets"]["equity"]["row_count"] == len(equity)


def test_the_published_equity_is_the_curve_bit_for_bit(tmp_path):
    from ohlryn.backtest.artifact_equity import decode_equity_parquet

    engine = _build(_EnterThenExitStrategy, [100.0, 100.0, 110.0, 120.0, 120.0])
    engine.run()
    published = _publish(engine, tmp_path)
    decoded = decode_equity_parquet(
        (published.artifact_path / "data" / "equity.parquet").read_bytes(),
        row_count=len(engine.executor.equity_curve),
    )
    curve = engine.executor.equity_curve

    assert [_timestamp_of(row["timestamp"]) for row in curve] == [
        record["timestamp"] for record in decoded.records
    ]
    for column, key in (
        ("equity", "equity"),
        ("min_equity", "min_equity"),
        ("realized_equity", "capital"),
    ):
        expected = np.array([float(row[key]) for row in curve])
        assert getattr(decoded, column).view(np.uint64).tolist() == (
            expected.view(np.uint64).tolist()
        ), column


def test_a_projection_scores_an_equity_path_publishing_would_refuse(tmp_path):
    """A walk-forward candidate whose account ran below zero is scored, not refused.

    Publishing holds the equity record contract; a projection never has, and a
    search that aborted on one such candidate would lose every other score.
    """

    from ohlryn.backtest.engine.artifact import project_engine_run

    engine = _build(_EnterThenExitStrategy, [100.0, 100.0, 110.0, 120.0, 120.0])
    engine.run()
    curve = engine.executor.equity_curve
    curve[1]["equity"] = -5.0
    curve[2]["timestamp"] = curve[1]["timestamp"]
    del curve[3]["min_equity"]

    projected = project_engine_run(engine, spec=_spec(), run_id="scored")

    assert projected.equity.equity[1] == -5.0
    assert projected.equity.min_equity is None
    assert projected.equity.realized_equity is not None
    with pytest.raises(EngineArtifactError):
        _publish(engine, tmp_path)
