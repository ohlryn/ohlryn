"""A backtest that names main sources reads the layered stock view and says so."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd
import pytest

from ohlryn.backtest.engine.artifact import build_engine_artifact
from ohlryn.backtest.engine.checkpoint import _identity
from ohlryn.backtest.engine.data import MissingSeriesError
from ohlryn.config import SpecValidationError, load_backtest_spec
from ohlryn.data.equity_store import source_file, unlabeled_file
from tests.test_engine_assembly import _STRATEGY, _build, _spec_document

_SOURCES = {"bars": "eodhd", "splits": "eodhd", "dividends": "eodhd"}


def _bars(days: list[str], closes: list[float]) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "date": pd.to_datetime(days, utc=True),
            "open": closes,
            "high": [c + 1 for c in closes],
            "low": [c - 1 for c in closes],
            "close": closes,
            "volume": [10.0] * len(closes),
        }
    )


def _legacy_bars() -> pd.DataFrame:
    """A research file of the old layout, which always carried its own adjustment."""

    frame = _bars(["2026-01-02", "2026-01-05"], [100.0, 101.0])
    frame["adjusted_close"] = frame["close"]
    return frame


def _write(frame: pd.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    frame.to_parquet(path, index=False)


def _dividends(ex_date: str, amount: float) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "ex_date": pd.to_datetime([ex_date], utc=True),
            "kind": ["regular"],
            "amount": [amount],
            "currency": ["USD"],
            "observed_at": pd.to_datetime(["2026-10-15"], utc=True),
        }
    )


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    strategies = tmp_path / "workspace" / "strategies"
    strategies.mkdir(parents=True)
    (strategies / "example.py").write_text(_STRATEGY, encoding="utf-8")
    data = tmp_path / "data"
    _write(
        _bars(["2026-01-02", "2026-01-05", "2026-01-06"], [100.0, 101.0, 102.0]),
        source_file(data, "eodhd", "us", "1d", "AAPL"),
    )
    _write(
        _bars(["2026-01-06", "2026-01-07"], [102.0, 103.0]),
        source_file(data, "kis", "us", "1d", "AAPL"),
    )
    _write(
        pd.DataFrame(
            {
                "ex_date": pd.Series(dtype="datetime64[ns, UTC]"),
                "ratio": pd.Series(dtype="float64"),
                "observed_at": pd.Series(dtype="datetime64[ns, UTC]"),
            }
        ),
        source_file(data, "eodhd", "us", "splits", "AAPL"),
    )
    _write(_dividends("2026-01-07", 1.02), source_file(data, "eodhd", "us", "dividends", "AAPL"))
    _write(_dividends("2026-01-05", 0.5), source_file(data, "eodhd", "us", "dividends", "SPY"))
    return tmp_path


def _stock_document(*, sources: dict | None = _SOURCES, dividends: list[str] = ()) -> dict:
    document = _spec_document()
    document["account"]["settlement_currency"] = "USD"
    document["data"] = {"exchange": "us", **({"sources": sources} if sources else {})}
    document["strategies"][0].update(
        {
            "timeframe": "1d",
            "instruments": [
                {"id": "AAPL", "currency": "AAPL", "settlement_currency": "USD", "type": "spot"}
            ],
            **({"dividends": list(dividends)} if dividends else {}),
        }
    )
    return document


async def test_a_run_naming_sources_reads_the_layered_view_and_records_its_inputs(
    workspace: Path,
) -> None:
    document = _stock_document()
    engine = _build(workspace, document)

    # The window spans every layer: the main source's first day to the fill's last.
    assert engine.start_date == datetime(2026, 1, 2, tzinfo=UTC)
    bars = engine.data_provider.load_ohlcv_data("AAPL", "1d")
    # One dividend, ex the 7th, adjusts every earlier bar against the 6th's close.
    assert list(bars["close"]) == pytest.approx([100.0 * 0.99, 101.0 * 0.99, 102.0 * 0.99, 103.0])

    await engine.run_async()
    artifact = build_engine_artifact(
        engine,
        spec=load_backtest_spec(json.dumps(document)),
        run_id="layered-stock-run",
        created_at=datetime(2026, 1, 8, tzinfo=UTC),
    )

    receipt = artifact.manifest.input_sources["AAPL:1d"]
    assert receipt["main"] == "eodhd"
    assert [(layer["source"], layer["rows"]) for layer in receipt["layers"]] == [
        ("eodhd", 3),
        ("kis", 1),
    ]
    assert receipt["adjustment"] == "ledger"
    assert receipt["overlaps"][0]["compared"] == 1
    manifest = json.loads(artifact.serialized_files()["manifest.json"])
    assert manifest["input_sources"]["AAPL:1d"]["layers"][0]["path"] == "eodhd/us/1d/AAPL.parquet"


async def test_a_run_naming_no_sources_reads_the_old_layout_and_writes_no_receipt(
    workspace: Path,
) -> None:
    data = workspace / "data"
    _write(_legacy_bars(), unlabeled_file(data, "us", "1d", "AAPL"))
    document = _stock_document(sources=None)
    engine = _build(workspace, document)

    assert list(engine.data_provider.load_ohlcv_data("AAPL", "1d")["close"]) == [100.0, 101.0]
    await engine.run_async()
    artifact = build_engine_artifact(
        engine,
        spec=load_backtest_spec(json.dumps(document)),
        run_id="legacy-stock-run",
        created_at=datetime(2026, 1, 8, tzinfo=UTC),
    )
    assert "input_sources" not in json.loads(artifact.serialized_files()["manifest.json"])


def test_naming_sources_changes_the_checkpoint_identity_and_naming_none_does_not(
    workspace: Path,
) -> None:
    data = workspace / "data"
    _write(_legacy_bars(), unlabeled_file(data, "us", "1d", "AAPL"))
    legacy = _build(workspace, _stock_document(sources=None))
    identity = _identity(legacy)
    # Before sources could be named the engine had no such argument at all.
    del legacy._constructor_arguments["data_sources"]
    assert _identity(legacy) == identity

    assert _identity(_build(workspace, _stock_document())) != identity


def test_a_strategy_reads_the_dividends_it_declared_and_no_others(workspace: Path) -> None:
    engine = _build(workspace, _stock_document(dividends=["SPY"]))
    view = engine.strategy_map[("AAPL", "example")].dp

    # Outside a candle's decision the history answers only reads naming a moment.
    history = view.load_dividends("SPY")
    with pytest.raises(ValueError, match="visible_through"):
        history.current()
    assert history.visible_through(datetime(2026, 1, 6, tzinfo=UTC)).empty
    assert history.visible_through(datetime(2026, 1, 6, tzinfo=UTC), include_unattested=True)[
        "amount"
    ].tolist() == [0.5]
    # Asked for once at the read, the opt-in carries to the history's own reads.
    opted = view.load_dividends("SPY", include_unattested=True)
    assert opted.visible_through(datetime(2026, 1, 6, tzinfo=UTC))["amount"].tolist() == [0.5]
    assert engine.data_provider.input_receipts["SPY:dividends"]["layers"][0]["source"] == "eodhd"

    with pytest.raises(ValueError, match="were not declared"):
        view.load_dividends("AAPL")

    # Inside the loop a read is bounded to the active candle's moment.
    view._set_market_time(datetime(2026, 1, 6, tzinfo=UTC))
    assert view.load_dividends("SPY").current().empty
    bounded = view.load_dividends("SPY", include_unattested=True)
    assert bounded.current()["amount"].tolist() == [0.5]
    view._set_market_time(datetime(2026, 1, 4, tzinfo=UTC))
    assert view.load_dividends("SPY", include_unattested=True).versions.empty


def test_declared_dividends_no_source_holds_are_refused(workspace: Path) -> None:
    engine = _build(workspace, _stock_document(dividends=["QQQ"]))

    with pytest.raises(MissingSeriesError, match="dividends for QQQ"):
        engine.strategy_map[("AAPL", "example")].dp.load_dividends("QQQ")


def test_a_run_naming_no_sources_reads_dividends_from_the_old_layout_alone(
    workspace: Path,
) -> None:
    """A source directory another run downloaded into the root is not this run's input."""

    data = workspace / "data"
    _write(_legacy_bars(), unlabeled_file(data, "us", "1d", "AAPL"))
    moment = datetime(2026, 1, 6, tzinfo=UTC)

    # Only the fixture's ``eodhd`` layer holds SPY, so the undeclared run has none.
    engine = _build(workspace, _stock_document(sources=None, dividends=["SPY"]))
    with pytest.raises(MissingSeriesError, match="dividends for SPY"):
        engine.strategy_map[("AAPL", "example")].dp.load_dividends("SPY")

    _write(_dividends("2026-01-02", 0.25), unlabeled_file(data, "us", "dividends", "SPY"))
    engine = _build(workspace, _stock_document(sources=None, dividends=["SPY"]))
    history = engine.strategy_map[("AAPL", "example")].dp.load_dividends(
        "SPY", include_unattested=True
    )
    assert history.visible_through(moment)["amount"].tolist() == [0.25]
    receipt = engine.data_provider.input_receipts["SPY:dividends"]
    assert [layer["source"] for layer in receipt["layers"]] == ["unlabeled"]


def test_an_unknown_source_kind_is_refused_when_the_config_is_read(workspace: Path) -> None:
    with pytest.raises(SpecValidationError, match="unknown kind"):
        _build(workspace, _stock_document(sources={"prices": "eodhd"}))


def test_a_layered_stock_with_no_file_in_any_source_is_refused_before_it_runs(
    workspace: Path,
) -> None:
    document = _stock_document()
    document["strategies"][0]["data"] = {"exchange": "us"}
    document["strategies"][0]["instruments"].append(
        {"id": "MSFT", "currency": "MSFT", "settlement_currency": "USD", "type": "spot"}
    )

    # AAPL's layers alone would give the run a window; MSFT is what is missing.
    with pytest.raises(Exception, match="instrument 'MSFT'"):
        _build(workspace, document)


def test_a_strategy_reads_the_macro_series_it_declared_and_no_others(workspace: Path) -> None:
    day = pd.to_datetime(["2026-01-01"], utc=True)
    _write(
        pd.DataFrame(
            {"date": day, "value": [4.1], "released_date": day, "release_attested": [True]}
        ),
        workspace / "data" / "fred" / "macro" / "UNRATE-1mo.parquet",
    )
    document = _stock_document()
    document["strategies"][0]["macro"] = ["FRED:UNRATE:1mo"]
    engine = _build(workspace, document)
    view = engine.strategy_map[("AAPL", "example")].dp

    series = view.load_macro_series("FRED:UNRATE:1mo")
    assert series.visible_through(datetime(2026, 1, 3, tzinfo=UTC))["value"].tolist() == [4.1]
    receipt = engine.data_provider.input_receipts["FRED:UNRATE:1mo:macro"]
    assert receipt["layers"][0]["path"] == "fred/macro/UNRATE-1mo.parquet"
    with pytest.raises(ValueError, match="was not declared"):
        view.load_macro_series("FRED:T10Y2Y:1d")


def test_a_macro_series_spelled_wrong_is_refused_when_the_config_is_read(workspace: Path) -> None:
    document = _stock_document()
    document["strategies"][0]["macro"] = ["UNRATE"]

    with pytest.raises(Exception, match="SOURCE:CODE:CADENCE"):
        _build(workspace, document)


def test_inside_a_candles_decision_a_macro_frame_holds_only_what_was_published(
    workspace: Path,
) -> None:
    days = pd.to_datetime(["2026-01-01", "2026-01-05"], utc=True)
    _write(
        pd.DataFrame(
            {
                "date": days,
                "value": [4.1, 4.3],
                "released_date": pd.to_datetime(["2026-01-01", "2026-01-06"], utc=True),
                "release_attested": [True, True],
            }
        ),
        workspace / "data" / "fred" / "macro" / "UNRATE-1mo.parquet",
    )
    document = _stock_document()
    document["strategies"][0]["macro"] = ["FRED:UNRATE:1mo"]
    view = _build(workspace, document).strategy_map[("AAPL", "example")].dp

    view._set_market_time(datetime(2026, 1, 3, tzinfo=UTC))
    assert view.load_macro_series("FRED:UNRATE:1mo").observations["value"].tolist() == [4.1]
