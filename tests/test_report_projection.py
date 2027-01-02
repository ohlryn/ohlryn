"""The local viewer projects the canonical ledger with explicit accounting bases."""

import pytest
from test_multi_config import EXAMPLE, split_configs

from ohlryn.backtest import REPORT_DEFINITIONS
from ohlryn.backtest.report_projection import ReportProjection
from ohlryn.cli import main


@pytest.fixture(scope="module")
def report(tmp_path_factory):
    root = tmp_path_factory.mktemp("projection")
    paths, _ = split_configs(root)
    assert (
        main(
            [
                "backtest",
                "--config",
                *map(str, paths),
                "--data",
                str(EXAMPLE / "data"),
                "--output",
                str(root / "runs"),
                "--run-id",
                "report",
                "--no-report",
            ]
        )
        == 0
    )
    return ReportProjection(root / "runs/report", data_dir=EXAMPLE / "data")


def test_summary_annual_r_and_trade_details_retain_canonical_basis(report):
    summary = report.query("summary", {})
    assert summary["yearly_r_multiple"] == summary["annualized_r_multiple"]
    scores = {r["trade_id"]: r["r_multiple"] for r in summary["trade_r_multiples"]}
    for t in report.query("trades", {})["data"]:
        assert t["r_multiple"] == scores[t["trade_id"]]
        assert t["pnl_pct"] == pytest.approx(t["pnl"] / t["entry_equity"] * 100)
        assert t["gross_return_pct"] == pytest.approx(t["gross_pnl"] / t["entry_equity"] * 100)


def test_engine_run_reconciles_recorded_trade_and_order_costs(report):
    trades = report.query("trades", {})["data"]
    assert any(t["funding_fee"] for t in trades)
    assert any(t["funding_fee"] == 0 for t in trades)
    for t in trades:
        assert t["commission"] == pytest.approx(sum(o["fees"] for o in t["orders"]))
        assert t["total_cost"] == pytest.approx(t["commission"] + t["funding_fee"])
        assert all(o["slippage"] > 0 for o in t["orders"])


def _simultaneous_trades(tmp_path, *, recorded_costs):
    from test_run_artifact import _equity, _manifest

    from ohlryn.backtest import ArtifactDataset, LocalRunArtifactStore, RunArtifact

    opened, closed = "2026-07-18T00:00:00.000000Z", "2026-07-18T01:00:00.000000Z"
    costs = {"first": (1.0, 0.25, 0.0), "second": (4.0, 0.5, -3.0)}
    trades, orders = [], []
    for name, (commission, slippage, funding) in costs.items():
        trades.append(
            {
                "trade_id": name,
                "strategy_id": "alpha",
                "instrument_id": "BTC-USDT",
                "side": "long",
                "entry_time": opened,
                "exit_time": closed,
                "gross_pnl": 20.0,
                "net_pnl": 20.0 - 2 * commission - funding,
            }
            | ({"funding": funding} if recorded_costs else {})
        )
        for effect, moment in (("open", opened), ("close", closed)):
            orders.append(
                {
                    "trade_id": name,
                    "timestamp": moment,
                    "effect": effect,
                    "requested_price": 100.0,
                    "fill_price": 100.5,
                    "quantity": 1.0,
                    "realized_pnl": 0.0,
                }
                | ({"commission": commission, "slippage": slippage} if recorded_costs else {})
            )
    orders.sort(key=lambda order: order["timestamp"])
    artifact = RunArtifact(
        _manifest(),
        trades=ArtifactDataset.present(trades),
        orders=ArtifactDataset.present(
            [{"event_id": f"order-{index}", **order} for index, order in enumerate(orders)]
        ),
        equity=_equity(10000, 10040),
    )
    projection = ReportProjection(LocalRunArtifactStore(tmp_path).write(artifact))
    return {t["trade_id"]: t for t in projection.query("trades", {})["data"]}


def test_simultaneous_trades_keep_their_own_costs(tmp_path):
    trades = _simultaneous_trades(tmp_path, recorded_costs=True)
    assert {
        name: (t["total_cost"], t["commission"], t["funding_fee"]) for name, t in trades.items()
    } == {"first": (2.0, 2.0, 0.0), "second": (5.0, 8.0, -3.0)}
    assert [o["slippage"] for o in trades["first"]["orders"]] == [0.25, 0.25]
    assert [o["fees"] for o in trades["second"]["orders"]] == [4.0, 4.0]


def test_run_without_trade_cost_fields_keeps_only_the_provable_total(tmp_path):
    trades = _simultaneous_trades(tmp_path, recorded_costs=False)
    assert {name: t["total_cost"] for name, t in trades.items()} == {"first": 2.0, "second": 5.0}
    for t in trades.values():
        assert t["commission"] is None
        assert t["funding_fee"] is None
        assert all(o["fees"] is None and o["slippage"] is None for o in t["orders"])


def test_yearly_risk_rows_use_calendar_equity_and_closed_trade_counts(report):
    rows = report.query("yearly-detail", {})
    canonical = REPORT_DEFINITIONS.build("annual-drawdown-profile", report.model).metrics
    expected = {r["period"]: r["drawdown"] for r in canonical["annual_mtm_drawdown"].value}
    for row in rows:
        assert row["mdd_pct"] == expected[row["period"]]
    assert sum(r["trade_count"] for r in rows) == sum(
        t.closed_at is not None for t in report.model.trades
    )


@pytest.mark.parametrize(
    "scope",
    [
        {"pairs": ["DEMO/USDT"]},
        {"strategies": ["crossover-spot"]},
        {"pairs": ["DEMOPERP/USDT:USDT"], "strategies": ["crossover-perp"]},
    ],
)
def test_selected_curve_reconciles_net_ledger_and_preserves_original_r(report, scope):
    summary = report.query("summary", scope)
    trades = report.query("trades", scope)["data"]
    equity = report.query("equity", scope)
    assert equity["state"] == "present"
    assert equity["basis"] == "closed_trade_net_contribution"
    initial = report.spec["account"]["initial_cash"]
    assert equity["points"][0]["equity"] == initial
    net = sum(t["pnl"] for t in trades)
    assert equity["points"][-1]["equity"] == pytest.approx(initial + net)
    assert summary["roi"] == pytest.approx(net / initial * 100)
    assert summary["trade_count"] == len(trades)
    assert summary["trade_cost_total"] == pytest.approx(
        sum(t["gross_pnl"] - t["pnl"] for t in trades)
    )
    originals = {t["trade_id"]: t for t in report.trades}
    scores = summary["trade_r_multiples"]
    assert [r["r_multiple"] for r in scores] == [
        originals[r["trade_id"]]["r_multiple"] for r in scores
    ]
    assert summary["avg_trade_return"] == pytest.approx(
        sum(t["gross_return_pct"] for t in trades) / len(trades)
    )
    mdd = report.query("mdd", scope)
    assert mdd["points"]
    assert mdd["max_drawdown_pct"] == pytest.approx(summary["mdd"])
    assert report.query("mdd", {**scope, "mode": ["lowest"]})["points"] == []
    assert report.query("summary", {})["accounting"] != summary["accounting"]


def test_auto_drawdown_chart_bounds_points_and_keeps_worst_episode_evidence(tmp_path):
    import numpy as np
    from test_run_artifact import _equity, _manifest

    from ohlryn.backtest import ArtifactDataset, LocalRunArtifactStore, RunArtifact

    values = 10_000 + np.arange(24_000) * 0.2 + np.sin(np.arange(24_000) / 500) * 1000
    values[12_000] = 2000
    artifact = RunArtifact(
        _manifest(),
        trades=ArtifactDataset.present([]),
        equity=_equity(*values, min_equity=values * 0.9, realized_equity=values),
    )
    path = LocalRunArtifactStore(tmp_path).write(artifact)
    p = ReportProjection(path)
    raw = p.query("mdd", {"resolution": ["raw"]})
    auto = p.query("mdd", {})
    assert len(auto["points"]) <= 2000
    assert auto["points"][0] == raw["points"][0]
    assert auto["points"][-1] == raw["points"][-1]
    worst = min(raw["points"], key=lambda p: p["drawdown_pct"])
    assert worst in auto["points"]
    episode = min(raw["periods"], key=lambda p: p["drawdown_pct"])
    stamps = {p["timestamp"] for p in auto["points"]}
    assert episode["start"] in stamps and episode["trough"] in stamps
    assert episode["recovery"] is None or episode["recovery"] in stamps


def test_empty_intersection_and_all_selection_roundtrip(report):
    full = report.query("summary", {})
    all_scope = {"pairs": report.manifest["pairs"], "strategies": report.manifest["strategies"]}
    assert report.query("summary", all_scope) == full
    empty = {"pairs": ["DEMO/USDT"], "strategies": ["crossover-perp"]}
    summary = report.query("summary", empty)
    equity = report.query("equity", empty)
    assert summary["trade_count"] == 0
    assert summary["roi"] == 0
    assert summary["mean_r_multiple"] is None
    assert equity["points"][0]["equity"] == equity["points"][-1]["equity"]


def test_open_trade_declines_contribution_without_losing_recorded_trade_metrics(tmp_path):
    from dataclasses import replace

    from test_run_artifact import _equity, _manifest

    from ohlryn.backtest import ArtifactDataset, LocalRunArtifactStore, RunArtifact, StrategyConfig

    manifest = _manifest()
    manifest = replace(
        manifest,
        spec=replace(
            manifest.spec,
            strategies=(StrategyConfig({"id": "alpha"}), StrategyConfig({"id": "beta"})),
        ),
        strategy_fingerprints={"alpha": "a" * 64, "beta": "b" * 64},
    )
    artifact = RunArtifact(
        manifest,
        trades=ArtifactDataset.present(
            [
                {
                    "trade_id": "open",
                    "strategy_id": "alpha",
                    "instrument_id": "BTC-USDT",
                    "entry_time": "2026-07-18T00:00:00Z",
                    "gross_pnl": 12,
                    "net_pnl": 10,
                }
            ]
        ),
        equity=_equity(10000, 10100),
    )
    projection = ReportProjection(LocalRunArtifactStore(tmp_path).write(artifact))
    scope = {"strategies": ["alpha"]}
    summary = projection.query("summary", scope)
    assert summary["trade_count"] == 1
    assert summary["net_pnl_total"] == 10
    assert summary["trade_cost_total"] == 2
    assert summary["avg_trade_return"] == 0.12
    assert summary["roi"] is None
    assert "open-trade" in summary["availability"]["roi"]["reason"]
    assert projection.query("equity", scope)["state"] == "unavailable"


def test_selected_first_loss_of_new_year_is_in_annual_drawdown(tmp_path):
    from dataclasses import replace

    import numpy as np
    from test_run_artifact import _manifest

    from ohlryn.backtest import (
        ArtifactDataset,
        ArtifactEquityColumns,
        LocalRunArtifactStore,
        RunArtifact,
        StrategyConfig,
    )

    manifest = _manifest()
    manifest = replace(
        manifest,
        spec=replace(
            manifest.spec,
            strategies=(StrategyConfig({"id": "alpha"}), StrategyConfig({"id": "beta"})),
        ),
        strategy_fingerprints={"alpha": "a" * 64, "beta": "b" * 64},
    )
    equity = ArtifactEquityColumns(
        timestamps=np.array(
            ["2025-12-30", "2026-01-01", "2026-01-15", "2026-02-01"], dtype="datetime64[us]"
        ),
        equity=np.array([10000.0, 10000.0, 9000.0, 9000.0]),
        realized_equity=np.array([10000.0, 10000.0, 9000.0, 9000.0]),
    )
    artifact = RunArtifact(
        manifest,
        trades=ArtifactDataset.present(
            [
                {
                    "trade_id": "loss",
                    "strategy_id": "alpha",
                    "instrument_id": "BTC-USDT",
                    "entry_time": "2025-12-31T00:00:00Z",
                    "exit_time": "2026-01-15T00:00:00Z",
                    "gross_pnl": -1000,
                    "net_pnl": -1000,
                }
            ]
        ),
        equity=equity,
    )
    projection = ReportProjection(LocalRunArtifactStore(tmp_path).write(artifact))
    row = next(
        r
        for r in projection.query("yearly-detail", {"strategies": ["alpha"]})
        if r["period"] == "2026"
    )
    assert row["return_pct"] == pytest.approx(-10)
    assert row["mdd_pct"] == pytest.approx(-10)
    assert row["trade_mdd_pct"] == pytest.approx(-10)


def test_lowest_sampling_keeps_exact_high_water_mark_instant(tmp_path):
    import numpy as np
    from test_run_artifact import _equity, _manifest

    from ohlryn.backtest import ArtifactDataset, LocalRunArtifactStore, RunArtifact

    close = np.full(24000, 10000.0)
    lowest = np.full(24000, 8000.0)
    close[20053] = 30000.0
    lowest[20053] = 4000.0
    lowest[20055] = 3000.0
    lowest[20100] = 100.0
    artifact = RunArtifact(
        _manifest(), trades=ArtifactDataset.present([]), equity=_equity(*close, min_equity=lowest)
    )
    projection = ReportProjection(LocalRunArtifactStore(tmp_path).write(artifact))
    raw = projection.query("mdd", {"mode": ["lowest"], "resolution": ["raw"]})
    sampled = projection.query("mdd", {"mode": ["lowest"]})
    peak = max(raw["points"], key=lambda point: point["hwm"])
    assert peak in sampled["points"]
    assert min(raw["points"], key=lambda point: point["drawdown_pct"]) in sampled["points"]
    assert len(sampled["points"]) <= 2000
