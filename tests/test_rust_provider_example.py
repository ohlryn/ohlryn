"""The shipped example provider, built for real, runs the guide's run as Python does.

``ohlryn provider build`` compiles ``examples/rust-provider/strategies`` with
``crates/ohlryn-provider``; the wheel is unpacked rather than installed so the
test environment keeps no ``rust`` provider. The same document then runs on
both engines and every trade, fill, cost, liquidation and equity bar must agree.
"""

from __future__ import annotations

import copy
import importlib
import json
import sys
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from ohlryn.backtest import backends
from ohlryn.backtest.backends import BackendError, BacktestRequest, run_backtest
from ohlryn.backtest.engine.assembly import EngineAssemblyError
from ohlryn.config import load_backtest_spec, parse_jsonc
from ohlryn.provider_build import build

pytestmark = pytest.mark.integration

EXAMPLE = Path(__file__).parents[1] / "examples" / "rust-provider"
DATA = EXAMPLE.parent / "guide-walkthrough" / "data"
CREATED = datetime(2026, 10, 5, tzinfo=UTC)


@pytest.fixture(scope="module")
def provider(tmp_path_factory):
    """The example's provider factory, from a wheel built by ``ohlryn provider build``."""

    root = tmp_path_factory.mktemp("provider")
    wheel = build(EXAMPLE / "strategies", install=False, out=root / "dist")
    site = root / "site"
    with zipfile.ZipFile(wheel) as archive:
        archive.extractall(site)
    sys.path.insert(0, str(site))
    try:
        yield importlib.import_module("example_rust_provider.backend").Backend
    finally:
        sys.path.remove(str(site))
        for name in [name for name in sys.modules if name.startswith("example_rust_provider")]:
            del sys.modules[name]


@pytest.fixture
def installed(provider, monkeypatch):
    entry = SimpleNamespace(load=lambda: provider)
    monkeypatch.setattr(backends.metadata, "entry_points", lambda **kw: (entry,))
    return provider


def _document() -> dict:
    return parse_jsonc((EXAMPLE / "config.jsonc").read_text(encoding="utf-8"))


def _run(document, output: Path, engine: str):
    return run_backtest(
        load_backtest_spec(json.dumps(document)),
        config_root=EXAMPLE,
        data_dir=DATA,
        output_root=output,
        engine=engine,
        run_id="parity",
        created_at=CREATED,
    ).artifact


def test_the_example_provider_was_compiled_against_this_ohlryn(installed):
    from ohlryn.provider_build import running_ohlryn_build

    backend = backends.load_backend("rust")
    assert backend.identity.name == "example.rust"
    assert backend._native.OHLRYN_BUILD == running_ohlryn_build()


def test_the_guide_run_agrees_with_python_record_for_record(installed, tmp_path):
    document = _document()
    python = _run(document, tmp_path / "python", "python")
    native = _run(document, tmp_path / "rust", "rust")
    assert native.manifest.backend is not None
    for name in ("trades", "equity", "orders", "costs", "liquidations"):
        actual = getattr(native, name).records
        expected = getattr(python, name).records
        assert len(actual) == len(expected), name
        for left, right in zip(actual, expected, strict=True):
            assert dict(left) == pytest.approx(dict(right), rel=1e-9, abs=1e-8), name
    # The schedule moved the spot averages and the perp read its open interest.
    assert len(python.trades.records) > 0
    assert native.manifest.schedule_fingerprints == python.manifest.schedule_fingerprints
    assert native.manifest.series_fingerprints == python.manifest.series_fingerprints
    # Run the canonical reader and real HTTP price path over the native producer.
    from urllib.parse import urlencode
    from urllib.request import urlopen

    from ohlryn.backtest.report_session import ReportSession

    artifact = tmp_path / "rust" / "parity"
    with ReportSession(artifact, data_dir=DATA) as session:
        for chart in session.projection.manifest["pair_strategies"]:
            with urlopen(session.url + "api/candles?" + urlencode(chart)) as response:
                assert json.load(response)["data"]


@pytest.mark.parametrize("limit", [1, 2.5, 10])
def test_account_leverage_limit_preserves_python_fills(installed, tmp_path, limit):
    document = _document()
    document["account"]["margin"]["max_leverage"] = limit
    python = _run(document, tmp_path / "python", "python")
    native = _run(document, tmp_path / "rust", "rust")
    assert python.trades.records
    for name in ("trades", "equity", "orders", "costs", "liquidations"):
        actual = getattr(native, name).records
        expected = getattr(python, name).records
        assert len(actual) == len(expected), name
        for left, right in zip(actual, expected, strict=True):
            assert dict(left) == pytest.approx(dict(right), rel=1e-9, abs=1e-8), name


def test_cash_account_agrees_with_python_record_for_record(installed, tmp_path):
    document = _document()
    document["account"]["margin"] = {"policy": "cash"}
    document["cost_model"]["funding"] = False
    document["liquidation_policy"] = 0
    python = _run(document, tmp_path / "python", "python")
    native = _run(document, tmp_path / "rust", "rust")
    assert python.trades.records
    for name in ("trades", "equity", "orders", "costs", "liquidations"):
        actual = getattr(native, name).records
        expected = getattr(python, name).records
        assert len(actual) == len(expected), name
        for left, right in zip(actual, expected, strict=True):
            assert dict(left) == pytest.approx(dict(right), rel=1e-9, abs=1e-8), name


def test_a_declaration_under_the_default_is_the_history_both_engines_read(installed, tmp_path):
    # 30 daily bars before a March start reach back to January 30th. The
    # default 1000 would reach before the first candle and read all of them.
    document = _document()
    document["data"]["start"] = "2026-03-01T00:00:00Z"
    for entry in document["strategies"]:
        entry["required_history_bars"] = 30
    python = _run(document, tmp_path / "python", "python")
    native = _run(document, tmp_path / "rust", "rust")

    starts = {
        datetime.fromisoformat(entry["window"]["history_start"])
        for entry in native.manifest.price_inputs
    }
    assert starts == {datetime(2026, 1, 30, tzinfo=UTC)}
    for name in ("trades", "equity"):
        actual = getattr(native, name).records
        expected = getattr(python, name).records
        assert len(actual) == len(expected), name
        for left, right in zip(actual, expected, strict=True):
            assert dict(left) == pytest.approx(dict(right), rel=1e-9, abs=1e-8), name
    assert native.manifest.series_fingerprints == python.manifest.series_fingerprints


def test_research_candidates_from_one_input_equal_separate_runs(installed, tmp_path):
    document = _document()
    perp = copy.deepcopy(document["strategies"][1])
    document["strategies"] = [perp]
    request = BacktestRequest(
        spec=load_backtest_spec(json.dumps(document)),
        data_dir=DATA,
        workspace_path=EXAMPLE.parent / "guide-walkthrough" / "workspace",
        run_id="research",
        created_at=CREATED,
    )
    variants = (
        {"fast": 8, "slow": 30, "stake_amount": 3000.0},
        {"fast": 5, "slow": 20, "stake_amount": 2500.0},
    )
    batch = backends.run_research_batch(request, variants, backend=backends.load_backend("rust"))
    for index, (variant, candidate) in enumerate(zip(variants, batch, strict=True)):
        single = copy.deepcopy(document)
        single["strategies"][0]["strategy_params"] = variant
        artifact = _run(single, tmp_path / str(index), "rust")
        assert [trade["entry_time"] for trade in artifact.trades.records] == [
            trade.opened_at.isoformat(timespec="microseconds").replace("+00:00", "Z")
            for trade in candidate.trades
        ]
        assert np.asarray(candidate.equity) == pytest.approx(
            [row["equity"] for row in artifact.equity.records]
        )


@pytest.mark.parametrize(
    "change, expected",
    [
        (lambda d: d["strategies"][0]["strategy_params"].update(fast=0), "fast cannot be"),
        (lambda d: d["account"]["margin"].update(max_leverage=0.5), "this account permits"),
    ],
    ids=["below_declared_minimum", "account_leverage"],
)
def test_what_the_port_cannot_run_is_refused_before_it_runs(installed, tmp_path, change, expected):
    document = _document()
    change(document)
    with pytest.raises(BackendError) as failure:
        _run(document, tmp_path, "rust")
    assert failure.value.code == "unsupported_spec"
    assert expected in str(failure.value)
    assert not (tmp_path / "parity").exists()


def test_a_calendar_closed_at_every_daily_decision_is_refused_alike_by_both_engines(
    installed, tmp_path
):
    # Python would otherwise run it to no trades, and Rust refuse it only later
    # for a candle opening outside the session.
    document = _document()
    document["strategies"][1]["calendar"] = "nyse_rth"
    refusals = []
    for engine in ("python", "rust"):
        with pytest.raises((BackendError, EngineAssemblyError)) as failure:
            _run(document, tmp_path / engine, engine)
        refusals.append(str(failure.value))
    python, rust = refusals
    assert "strategy 'crossover-perp': its 1d candles open at 00:00 UTC" in python
    assert python in rust
    assert not (tmp_path / "rust" / "parity").exists()


def test_declared_informative_series_are_required_on_both_engines(installed, tmp_path):
    document = _document()
    document["strategies"][0]["informative_timeframes"] = ["4d"]
    for engine in ("python", "rust"):
        with pytest.raises((BackendError, ValueError, FileNotFoundError)):
            _run(document, tmp_path / engine, engine)


def test_informative_inputs_affect_both_engine_attestations(installed, tmp_path):
    import shutil

    import pandas as pd

    from ohlryn.backtest.data_paths import resolve_data_file

    data = tmp_path / "data"
    shutil.copytree(DATA, data)
    document = _document()
    document["strategies"] = [document["strategies"][0]]
    entry = document["strategies"][0]
    entry["informative_timeframes"] = ["4d"]
    entry["required_history_bars"] = {"1d": 1500, "4d": 1200}
    pair = entry["instruments"][0]
    source = resolve_data_file(
        pair, "1d", data_dir=data, exchange="demo-venue", market_type="crypto"
    )
    target = resolve_data_file(
        pair, "4d", data_dir=data, exchange="demo-venue", market_type="crypto"
    )
    frame = pd.read_feather(source).iloc[::4].reset_index(drop=True)
    frame.to_feather(target)

    def run(engine, label):
        return run_backtest(
            load_backtest_spec(json.dumps(document)),
            config_root=EXAMPLE,
            data_dir=data,
            output_root=tmp_path / label,
            engine=engine,
            run_id="parity",
            created_at=CREATED,
        ).artifact

    before = {engine: run(engine, "before-" + engine) for engine in ("python", "rust")}
    frame.loc[0, "close"] += 0.25
    frame.to_feather(target)
    after = {engine: run(engine, "after-" + engine) for engine in ("python", "rust")}
    for engine in before:
        assert before[engine].manifest.data_fingerprints != after[engine].manifest.data_fingerprints
    assert len(before["python"].equity.records) == len(before["rust"].equity.records)
    for left, right in zip(
        before["python"].equity.records, before["rust"].equity.records, strict=True
    ):
        assert dict(left) == pytest.approx(dict(right), rel=1e-9, abs=1e-8)


@pytest.mark.parametrize(
    "asset_classes", [None, ["equity"], ["commodity"], ["crypto", "equity", "commodity"]]
)
@pytest.mark.parametrize("outside_window", [False, True])
def test_selector_only_cli_runs_on_both_backends_with_fixed_cohort_parity(
    installed, tmp_path, outside_window, asset_classes
):
    """Discovery is a host contract; the compiled provider sees the same cohort."""
    from test_historical_universe import classify_test_candles, dynamic_document

    from ohlryn.backtest import ArtifactReader
    from ohlryn.cli import main

    document = dynamic_document()
    data = DATA
    members = ["DEMOPERP/USDT:USDT"]
    if outside_window:
        import shutil

        import pandas as pd

        data = tmp_path / "data"
        shutil.copytree(DATA, data)
        folder = data / "demo-venue/futures"
        original = pd.read_feather(folder / "DEMOPERP_USDT_USDT-1d-futures.feather")
        for name, offset in [("NEW", 730), ("OLD", -4000)]:
            frame = original.copy()
            frame["date"] += pd.Timedelta(days=offset)
            frame.to_feather(folder / f"{name}_USDT_USDT-1d-futures.feather")
            members.append(f"{name}/USDT:USDT")
        document["cost_model"]["funding"] = False
        document["strategies"][0]["class_name"] = "CrossoverStrategy"
        document["data"].update(start="2026-01-01T00:00:00Z", end="2026-07-01T00:00:00Z")
    if outside_window:
        classify_test_candles(data)
    if asset_classes is not None:
        import shutil

        from ohlryn.instrument_classification import store_binance_universe_metadata

        if data == DATA:
            data = tmp_path / "data"
            shutil.copytree(DATA, data)
        folder = data / "demo-venue/futures"
        for base in ("AAPL", "XAU"):
            shutil.copyfile(
                folder / "DEMOPERP_USDT_USDT-1d-futures.feather",
                folder / f"{base}_USDT_USDT-1d-futures.feather",
            )
        raw = json.loads(
            (Path(__file__).parent / "fixtures/binance-universe-exchange-info.json").read_text()
        )
        store_binance_universe_metadata(raw, data_dir=data, venue="demo-venue")
        document["strategies"][0]["live"]["instrument_universe"]["asset_classes"] = asset_classes
        document["strategies"][0]["class_name"] = "CrossoverStrategy"
        document["cost_model"]["funding"] = False
        members = members if "crypto" in asset_classes else []
        if "equity" in asset_classes:
            members.append("AAPL/USDT:USDT")
        if "commodity" in asset_classes:
            members.append("XAU/USDT:USDT")
    members = sorted(members)
    fixed = copy.deepcopy(document)
    fixed["instruments"] = members
    artifacts = {}
    for engine in ("python", "rust"):
        for mode, payload in (("dynamic", document), ("fixed", fixed)):
            config = tmp_path / f"{mode}.json"
            config.write_text(json.dumps(payload))
            output = tmp_path / f"{engine}-{mode}"
            assert (
                main(
                    [
                        "backtest",
                        "--config",
                        str(config),
                        "--engine",
                        engine,
                        "--data",
                        str(data),
                        "--output",
                        str(output),
                        "--run-id",
                        "run",
                        "--created-at",
                        "2026-10-07T00:00:00Z",
                        "--no-report",
                    ]
                )
                == 0
            )
            artifacts[engine, mode] = ArtifactReader().read(output / "run")
            manifest = json.loads((output / "run/manifest.json").read_text())
            assert [i["id"] for i in manifest["spec"]["instruments"]] == members
            assert set(manifest["data_fingerprints"]) == set(members)
            if mode == "dynamic":
                assert manifest["spec"]["universe_sources"]["crossover-perp"]["files"]
        dynamic, explicit = artifacts[engine, "dynamic"], artifacts[engine, "fixed"]
        assert dynamic.trades == explicit.trades
        assert list(dynamic.equity) == list(explicit.equity)
        assert dynamic.costs == explicit.costs
        assert len(dynamic.trades) > 0
    assert np.asarray(artifacts["rust", "dynamic"].equity.equity) == pytest.approx(
        artifacts["python", "dynamic"].equity.equity, rel=1e-9, abs=1e-8
    )


def test_native_run_publishes_actual_indicator_columns_and_dynamic_charts(installed, tmp_path):
    import shutil

    from ohlryn.backtest.report_projection import ReportProjection

    document = _document()
    workspace = tmp_path / "workspace"
    shutil.copytree(EXAMPLE.parent / "guide-walkthrough/workspace", workspace)
    source = workspace / "strategies/crossover.py"
    source.write_text(
        source.read_text().replace(
            "    can_short = False",
            """    async def bot_start(self):
        self.charts = {'main_plot': {'fast_ma': {'type': 'line', 'color': 'blue'}},
                       'sub_plots': {'slow': {'slow_ma': {'type': 'scatter', 'color': 'orange'}}}}
    can_short = False""",
            1,
        )
    )
    document["workspace"]["path"] = str(workspace)
    native = _run(document, tmp_path / "rust", "rust")
    assert native.report_charts
    projection = ReportProjection(tmp_path / "rust/parity", data_dir=DATA)
    payload = projection.candles(
        {"pair": ["DEMO/USDT"], "strategy": ["crossover-spot"], "limit": ["1000"]}
    )
    assert payload["charts"]["main_plot"]["fast_ma"]["color"] == "blue"
    assert any(row.get("fast_ma") is not None for row in payload["data"])
    python = _run(document, tmp_path / "python", "python")
    expected = ReportProjection(tmp_path / "python/parity", data_dir=DATA).candles(
        {"pair": ["DEMO/USDT"], "strategy": ["crossover-spot"], "limit": ["1000"]}
    )
    for actual, want in zip(payload["data"], expected["data"], strict=True):
        assert actual["timestamp"] == want["timestamp"]
        for name in ("fast_ma", "slow_ma"):
            assert actual.get(name) == pytest.approx(want.get(name), nan_ok=True)
    for name in ("trades", "equity", "orders", "costs", "liquidations"):
        for left, right in zip(
            getattr(native, name).records, getattr(python, name).records, strict=True
        ):
            assert dict(left) == pytest.approx(dict(right), rel=1e-9, abs=1e-8)


def test_one_venue_across_timeframes_walks_the_union_on_both_engines(installed, tmp_path):
    # One venue, two timeframe groups: the spot strategy on 2d candles for the
    # whole half year, the perp on 1d candles from mid-February to the end of
    # May. Neither group may cut the other's history, and both engines walk
    # the same window and trade the perp only where it has candles.
    import shutil

    import pandas as pd

    data = tmp_path / "data"
    shutil.copytree(DATA, data)
    venue = data / "demo-venue"
    daily = pd.read_feather(venue / "DEMO_USDT-1d.feather")
    daily.iloc[::2].reset_index(drop=True).to_feather(venue / "DEMO_USDT-2d.feather")
    perp = venue / "futures/DEMOPERP_USDT_USDT-1d-futures.feather"
    frame = pd.read_feather(perp)
    listed = (frame["date"] >= "2026-02-15") & (frame["date"] <= "2026-05-31")
    frame[listed].reset_index(drop=True).to_feather(perp)
    document = _document()
    document["strategies"][0]["timeframe"] = "2d"

    def run(engine):
        return run_backtest(
            load_backtest_spec(json.dumps(document)),
            config_root=EXAMPLE,
            data_dir=data,
            output_root=tmp_path / engine,
            engine=engine,
            run_id="parity",
            created_at=CREATED,
        ).artifact

    python, native = run("python"), run("rust")
    for name in ("trades", "equity", "orders", "costs", "liquidations"):
        actual = getattr(native, name).records
        expected = getattr(python, name).records
        assert len(actual) == len(expected), name
        for left, right in zip(actual, expected, strict=True):
            assert dict(left) == pytest.approx(dict(right), rel=1e-9, abs=1e-8), name
    equity = python.equity.records
    # The intersection would have been 2026-02-15..2026-05-31.
    assert (equity[0]["timestamp"], equity[-1]["timestamp"]) == (
        "2026-01-01T00:00:00.000000Z",
        "2026-06-28T00:00:00.000000Z",
    )
    trades = [dict(trade) for trade in python.trades.records]
    perp_trades = [trade for trade in trades if trade["strategy_id"] == "crossover-perp"]
    assert perp_trades
    assert all(
        "2026-02-15" <= trade["entry_time"] <= "2026-05-31T23:59:59Z" for trade in perp_trades
    )
    # Held past its last candle, the perp is closed at the next step of the run.
    assert perp_trades[-1]["exit_reason"] == "pair_inactive"
    assert perp_trades[-1]["exit_time"] == "2026-06-02T00:00:00.000000Z"


def _hourly_perp(tmp_path: Path, seed: int) -> tuple[Path, object]:
    """The guide's data with hourly perp candles, so a calendar has hours to keep and drop."""
    import shutil

    import pandas as pd

    data = tmp_path / "data"
    shutil.copytree(DATA, data)
    rng = np.random.default_rng(seed)
    hours = pd.date_range("2026-01-01", "2026-06-29 23:00", freq="1h", tz="UTC")
    closes = 43.31 * np.exp(np.cumsum(rng.normal(0.0, 0.006, len(hours))))
    opens = np.concatenate([[43.31], closes[:-1]])
    spread = np.abs(rng.normal(0.0, 0.003, len(hours)))
    pd.DataFrame(
        {
            "date": hours,
            "open": opens,
            "high": np.maximum(opens, closes) * (1 + spread),
            "low": np.minimum(opens, closes) * (1 - spread),
            "close": closes,
            "volume": 1000.0,
        }
    ).to_feather(data / "demo-venue/futures/DEMOPERP_USDT_USDT-1h-futures.feather")
    return data, hours


_PERP = {
    "class_name": "CrossoverStrategy",
    "instruments": ["DEMOPERP/USDT:USDT"],
    "timeframe": "1h",
    "strategy_params": {"fast": 5, "slow": 20, "stake_amount": 3000.0},
}


@pytest.mark.parametrize("both", [False, True], ids=["one_calendar", "two_calendars"])
def test_a_session_calendar_on_a_24_hour_market_runs_alike_on_both_engines(
    installed, tmp_path, both
):
    # The perp trades around the clock and is priced, funded and liquidated on
    # every hourly candle. A cme_globex strategy reads and decides only on the
    # candles inside CME hours -- not in the daily break or over the weekend --
    # and an always-open one beside it on the same instrument decides on all
    # of them.
    data, hours = _hourly_perp(tmp_path, 20261018)
    document = _document()
    document["strategies"] = [{**_PERP, "id": "perp-cme", "calendar": "cme_globex"}]
    if both:
        document["strategies"].append(
            {
                **_PERP,
                "id": "perp-clock",
                "calendar": "always_open",
                "strategy_params": {"fast": 10, "slow": 40, "stake_amount": 3000.0},
            }
        )

    def run(engine):
        return run_backtest(
            load_backtest_spec(json.dumps(document)),
            config_root=EXAMPLE,
            data_dir=data,
            output_root=tmp_path / engine,
            engine=engine,
            run_id="parity",
            created_at=CREATED,
        ).artifact

    python, native = run("python"), run("rust")
    for name in ("trades", "equity", "orders", "costs", "liquidations"):
        actual = getattr(native, name).records
        expected = getattr(python, name).records
        assert len(actual) == len(expected), name
        for left, right in zip(actual, expected, strict=True):
            assert dict(left) == pytest.approx(dict(right), rel=1e-9, abs=1e-8), name
    # Every hour is priced, and the session strategy traded only in session
    # but for the close at the end of the data.
    from ohlryn.calendar import get_calendar, is_order_eligible

    assert len(python.equity.records) == len(hours)
    session = {
        trade["trade_id"]
        for trade in python.trades.records
        if trade["strategy_id"] == "perp-cme" and trade["exit_reason"] != "end_of_data"
    }
    fills = [
        datetime.fromisoformat(order["timestamp"].replace("Z", "+00:00"))
        for order in python.orders.records
        if order["trade_id"] in session
    ]
    assert fills
    assert all(is_order_eligible(get_calendar("cme_globex"), moment) for moment in fills)


def test_portfolio_inputs_are_read_in_the_strategy_calendar(installed, tmp_path, monkeypatch):
    # A Rust portfolio's resolved inputs are prepared in Python from the
    # candles the strategy reads -- those its calendar keeps -- not from the
    # instrument's market candles around the clock.
    from datetime import timedelta

    import pandas as pd

    from ohlryn.backtest import native_provider
    from ohlryn.calendar import get_calendar, intervals_overlap_open
    from ohlryn.strategy import IStrategy

    data, _hours = _hourly_perp(tmp_path, 1)
    document = _document()
    document["strategies"] = [{**_PERP, "id": "portfolio", "calendar": "cme_globex"}]
    # The example port is not a portfolio; stand one in up to the preparation.
    for check in ("_require_same_portfolio_mode", "_require_native_instance"):
        monkeypatch.setattr(native_provider.NativeBackend, check, lambda *args: None)
    read = {}

    def prepare(self, start, end, pairs):
        read["frame"] = self.dp.dataframes[(pairs[0], "1h")]
        raise ValueError("prepared")

    monkeypatch.setattr(IStrategy, "native_portfolio_inputs", prepare, raising=False)
    monkeypatch.setattr(IStrategy, "portfolio_rebalance_enable", True)
    with pytest.raises(BackendError, match="prepared"):
        run_backtest(
            load_backtest_spec(json.dumps(document)),
            config_root=EXAMPLE,
            data_dir=data,
            output_root=tmp_path,
            engine="rust",
            run_id="parity",
            created_at=CREATED,
        )
    opens = pd.DatetimeIndex(read["frame"]["date"])
    assert len(opens)
    assert intervals_overlap_open(get_calendar("cme_globex"), opens, timedelta(hours=1)).all()


def _half_hourly_perp(tmp_path):
    """The guide's data, with the perp's 30-minute candles -- one of them missing."""

    import shutil

    import pandas as pd

    data = tmp_path / "data"
    shutil.copytree(DATA, data)
    rng = np.random.default_rng(7)
    halves = pd.date_range("2026-01-01", "2026-06-29 23:30", freq="30min", tz="UTC")
    closes = 43.31 * np.exp(np.cumsum(rng.normal(0.0, 0.004, len(halves))))
    opens = np.concatenate([[43.31], closes[:-1]])
    spread = np.abs(rng.normal(0.0, 0.002, len(halves)))
    frame = pd.DataFrame(
        {
            "date": halves,
            "open": opens,
            "high": np.maximum(opens, closes) * (1 + spread),
            "low": np.minimum(opens, closes) * (1 - spread),
            "close": closes,
            "volume": 1000.0,
        }
    )
    gap = pd.Timestamp("2026-03-12T15:00Z")
    frame[frame["date"] != gap].reset_index(drop=True).to_feather(
        data / "demo-venue/futures/DEMOPERP_USDT_USDT-30m-futures.feather"
    )
    return data, gap


def _session_document(fill: str) -> dict:
    """A strategy on one candle per NYSE session of the perp, built from 30-minute ones."""

    document = _document()
    document["strategies"] = [
        {
            **_PERP,
            "id": "perp-session",
            "timeframe": "1d",
            "calendar": "nyse_rth",
            "session_bars_from": "30m",
            "after_close_fill": fill,
            "required_history_bars": 20,
            "strategy_params": {"fast": 3, "slow": 10, "stake_amount": 3000.0},
        }
    ]
    return document


@pytest.mark.parametrize("fill", ["next_session_open", "immediate"])
def test_session_candles_of_a_24_hour_market_run_alike_on_both_engines(installed, tmp_path, fill):
    # The perp trades around the clock in 30-minute candles. The strategy
    # reads one candle per NYSE session built from them and decides on each at
    # the close: it fills at the next session's open, or at the close itself.
    # A session missing a source candle has no candle and is reported.
    import pandas as pd

    from ohlryn.calendar import get_calendar, is_order_eligible, session_bounds

    data, gap = _half_hourly_perp(tmp_path)
    document = _session_document(fill)

    def run(engine):
        return run_backtest(
            load_backtest_spec(json.dumps(document)),
            config_root=EXAMPLE,
            data_dir=data,
            output_root=tmp_path / engine,
            engine=engine,
            run_id="parity",
            created_at=CREATED,
        ).artifact

    python, native = run("python"), run("rust")
    for name in ("trades", "equity", "orders", "costs", "liquidations"):
        actual = getattr(native, name).records
        expected = getattr(python, name).records
        assert len(actual) == len(expected), name
        for left, right in zip(actual, expected, strict=True):
            assert dict(left) == pytest.approx(dict(right), rel=1e-9, abs=1e-8), name
    for artifact in (python, native):
        assert artifact.manifest.missing_sessions == {"DEMOPERP/USDT:USDT": ("2026-03-12",)}
    # Every half hour marks the perp; fills land at session opens, or at closes.
    marks = pd.DatetimeIndex([record["timestamp"] for record in python.equity.records])
    steps = pd.Series(marks[1:] - marks[:-1], index=marks[1:])
    assert set(steps.drop(gap + pd.Timedelta(minutes=30))) == {pd.Timedelta(minutes=30)}
    nyse = get_calendar("nyse_rth")
    fills = [
        datetime.fromisoformat(order["timestamp"].replace("Z", "+00:00"))
        for order in python.orders.records
    ][:-1]
    assert fills
    for moment in fills:
        bounds = session_bounds(nyse, moment.astimezone(nyse.timezone).date())
        if fill == "immediate":
            assert bounds is not None and moment == bounds.closes_at
            assert not is_order_eligible(nyse, moment)
        else:
            assert bounds is not None and moment == bounds.opens_at


def test_a_session_candle_candidate_runs_from_its_snapshot_on_both_engines(installed, tmp_path):
    # The candidate's snapshot is all a verification run reads: it holds the
    # 30-minute candles the session candles are built from, and both engines
    # run on it as they do on the store it was taken from.
    from ohlryn.application.live.candidate_data import prepare_candidate_data

    data, _gap = _half_hourly_perp(tmp_path)
    document = _session_document("immediate")
    document["workspace"]["path"] = str(EXAMPLE.parent / "guide-walkthrough" / "workspace")
    config = tmp_path / "candidate.json"
    config.write_text(json.dumps(document))
    snapshot = tmp_path / "snapshot"
    prepared = prepare_candidate_data(config, data_dir=data, snapshot_dir=snapshot, acquire=False)
    assert "demo-venue/futures/DEMOPERP_USDT_USDT-30m-futures.feather" in prepared["files"]

    def run(engine, source):
        return run_backtest(
            load_backtest_spec(json.dumps(document)),
            config_root=EXAMPLE,
            data_dir=source,
            output_root=tmp_path / f"{engine}-{source.name}",
            engine=engine,
            run_id="candidate",
            created_at=CREATED,
        ).artifact

    store = run("python", data)
    assert store.trades.records
    for engine in ("python", "rust"):
        frozen = run(engine, snapshot)
        for name in ("trades", "equity", "orders"):
            actual = getattr(frozen, name).records
            expected = getattr(store, name).records
            assert len(actual) == len(expected), (engine, name)
            for left, right in zip(actual, expected, strict=True):
                assert dict(left) == pytest.approx(dict(right), rel=1e-9, abs=1e-8), (engine, name)
