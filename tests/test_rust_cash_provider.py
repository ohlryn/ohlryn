"""Real compiled provider: account rules and every published record match Python."""

import copy
import importlib
import json
import sys
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from ohlryn.backtest import backends
from ohlryn.backtest.backends import BackendError, run_backtest
from ohlryn.config import load_backtest_spec
from ohlryn.provider_build import build

pytestmark = pytest.mark.integration
SOURCE = Path(__file__).parent / "fixtures" / "cash-provider"


@pytest.fixture(scope="module")
def cash_provider(tmp_path_factory):
    root = tmp_path_factory.mktemp("cash-provider")
    wheel = build(SOURCE, install=False, out=root / "dist")
    site = root / "site"
    with zipfile.ZipFile(wheel) as archive:
        archive.extractall(site)
    sys.path.insert(0, str(site))
    try:
        yield importlib.import_module("cash_parity_rust_provider.backend").Backend
    finally:
        sys.path.remove(str(site))
        for name in [n for n in sys.modules if n.startswith("cash_parity_rust_provider")]:
            del sys.modules[name]


@pytest.fixture
def account_run(cash_provider, monkeypatch, tmp_path):
    monkeypatch.setattr(
        backends.metadata,
        "entry_points",
        lambda **kw: (SimpleNamespace(load=lambda: cash_provider),),
    )
    data = tmp_path / "data" / "cash-test"
    data.mkdir(parents=True)
    dates = pd.date_range("2025-12-30", "2026-01-14", freq="1D", tz="UTC")
    for index, pair in enumerate(("AAA", "BBB")):
        opens = np.array(
            [100, 100, 100, 100, 110, 120, 95, 80, 100, 130, 120, 110, 100, 90, 95, 100]
        )
        opens = opens * (index + 1)
        pd.DataFrame(
            {
                "date": dates,
                "open": opens,
                "high": opens * 1.01,
                "low": opens * 0.0005,
                "close": opens * 1.002,
                "volume": 1000.0,
            }
        ).to_feather(data / f"{pair}_USD-1d.feather")
    document = {
        "account": {
            "settlement_currency": "USD",
            "initial_cash": 1000,
            "margin": {"policy": "cash"},
        },
        "cost_model": {"commission": 0.001, "slippage": 0.0005, "funding": False},
        "execution_policy": {"event_order": "candle_event_order_v1"},
        "mark_policy": "position_worst",
        "liquidation_policy": 0,
        "data": {
            "exchange": "cash-test",
            "start": "2026-01-01T00:00:00Z",
            "end": "2026-01-14T00:00:00Z",
        },
        "workspace": {"source": "external", "path": str(SOURCE)},
        "strategies": [
            {
                "id": "probe",
                "class_name": "CashSignals",
                "timeframe": "1d",
                "calendar": "always_open",
                "instruments": ["AAA/USD", "BBB/USD"],
                "required_history_bars": 2,
                "strategy_params": {"stake": 1000.0},
            }
        ],
    }

    def run(doc, engine, label=""):
        return run_backtest(
            load_backtest_spec(json.dumps(doc)),
            config_root=SOURCE,
            data_dir=tmp_path / "data",
            output_root=tmp_path / (engine + label),
            engine=engine,
            run_id="parity",
            created_at=datetime(2026, 10, 18, tzinfo=UTC),
        ).artifact

    return document, run


def assert_records_equal(python, rust):
    for name in ("trades", "equity", "orders", "costs", "liquidations"):
        actual, expected = getattr(rust, name).records, getattr(python, name).records
        assert len(actual) == len(expected), name
        for index, (left, right) in enumerate(zip(actual, expected, strict=True)):
            assert dict(left) == pytest.approx(dict(right), rel=1e-9, abs=1e-8), (name, index)


@pytest.mark.parametrize("portfolio", [False, True], ids=["signals", "portfolio"])
@pytest.mark.parametrize("policy", ["cash", "cross", "isolated"])
def test_long_only_execution_of_a_short_capable_strategy_matches(account_run, portfolio, policy):
    document, run = account_run
    document["account"]["margin"] = {"policy": policy, "short_enabled": False, "max_leverage": 1}
    if policy != "cash":
        document["liquidation_policy"] = 0.005
    if portfolio:
        document["strategies"][0]["class_name"] = "CashPortfolio"
    python, rust = run(document, "python"), run(document, "rust")
    assert python.orders.records
    assert_records_equal(python, rust)
    if policy == "cash":
        assert not python.liquidations.records


@pytest.mark.parametrize("portfolio", [False, True], ids=["signals", "portfolio"])
@pytest.mark.parametrize("policy", ["cash", "cross", "isolated"])
def test_actual_short_entry_requires_account_permission_on_both_engines(
    account_run, portfolio, policy
):
    document, run = account_run
    document["account"]["margin"] = {"policy": policy, "short_enabled": False}
    if policy != "cash":
        document["liquidation_policy"] = 0.005
    document["strategies"][0]["strategy_params"]["short"] = True
    if portfolio:
        document["strategies"][0]["class_name"] = "CashPortfolio"
    for engine in ("python", "rust"):
        with pytest.raises((BackendError, ValueError), match="short_enabled"):
            run(document, engine)


def test_cash_is_shared_and_reused_after_closing(account_run):
    document, run = account_run
    second = copy.deepcopy(document["strategies"][0])
    second["id"] = "second"
    second["capital_weight"] = 0.3
    document["strategies"][0]["capital_weight"] = 0.7
    document["strategies"].append(second)
    python, rust = run(document, "python"), run(document, "rust")
    assert_records_equal(python, rust)
    assert len(python.trades.records) > 1
    # The first strategy spends the shared cash, including fees after the fill.
    first = min(row["entry_time"] for row in python.trades.records)
    opening = [row for row in python.trades.records if row["entry_time"] == first]
    assert len(opening) == 1
    assert opening[0]["strategy_id"] == "probe"


@pytest.mark.parametrize("override", [None, False, True])
def test_cash_funding_checks_the_effective_strategy_model(account_run, override):
    document, run = account_run
    document["cost_model"]["funding"] = True
    if override is not None:
        document["strategies"][0]["cost_model"] = {
            "commission": 0.001,
            "slippage": 0.0005,
            "funding": override,
        }
    if override is False:
        assert_records_equal(run(document, "python"), run(document, "rust"))
    else:
        for engine in ("python", "rust"):
            with pytest.raises((BackendError, ValueError), match="settles no funding"):
                run(document, engine)


@pytest.mark.parametrize("policy", ["cross", "isolated"])
def test_margin_default_still_permits_actual_short_entries(account_run, policy):
    document, run = account_run
    document["account"]["margin"] = {"policy": policy}
    document["liquidation_policy"] = 0.005
    document["strategies"][0]["strategy_params"]["short"] = True
    python, rust = run(document, "python"), run(document, "rust")
    assert {row["side"] for row in python.trades.records} == {"short"}
    assert_records_equal(python, rust)


def test_increase_retry_preserves_mirror_costs_and_debits_actual_fees(account_run, tmp_path):
    document, run = account_run
    entry = document["strategies"][0]
    entry["instruments"] = ["AAA/USD"]
    entry["strategy_params"] = {"stake": 546.8352088856309, "add": 452.6179559054834}
    source = tmp_path / "data/cash-test/AAA_USD-1d.feather"
    frame = pd.read_feather(source).astype({"open": float, "close": float})
    frame.loc[frame["date"] == pd.Timestamp("2026-01-06", tz="UTC"), ["open", "close"]] = (
        121.64724219333291
    )
    frame.loc[frame["date"] >= pd.Timestamp("2026-01-07", tz="UTC"), ["open", "close"]] = (
        94.54791499234807
    )
    frame["high"] = frame["open"] * 1.01
    frame["low"] = frame["open"] * 0.99
    frame.to_feather(source)
    python, rust = run(document, "python"), run(document, "rust")
    assert_records_equal(python, rust)
    for artifact in (python, rust):
        add = next(row for row in artifact.orders.records if row["effect"] == "add")
        assert add["quantity"] == 4.784788322510251
        published = next(
            row
            for row in artifact.costs.records
            if row["timestamp"] == add["timestamp"] and row["component"] == "commission"
        )
        # Non-FX artifact costs are the trade mirror; account cash settles
        # the smaller actual fill. Both streams preserve Python's convention.
        assert published["amount"] == 0.4526179559054835
        equity = next(
            row for row in artifact.equity.records if row["timestamp"] == add["timestamp"]
        )
        assert (
            equity["realized_equity"]
            == 1000 - 0.5468352088856309 - 94.59518894984424 * add["quantity"] * 0.001
        )
