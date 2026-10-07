from __future__ import annotations

import json
from urllib.request import urlopen

from test_multi_config import EXAMPLE, split_configs

from ohlryn.cli import main


def test_report_http_reads_completed_portfolio_and_actual_price_inputs(tmp_path):
    from ohlryn.backtest.report_session import ReportSession

    paths, _ = split_configs(tmp_path)
    assert (
        main(
            [
                "backtest",
                "--config",
                *map(str, paths),
                "--data",
                str(EXAMPLE / "data"),
                "--output",
                str(tmp_path / "runs"),
                "--run-id",
                "report",
                "--no-report",
            ]
        )
        == 0
    )
    artifact = tmp_path / "runs/report"
    before = {
        str(p.relative_to(artifact)): p.read_bytes() for p in artifact.rglob("*") if p.is_file()
    }
    with ReportSession(artifact, data_dir=EXAMPLE / "data") as session:

        def get(route):
            with urlopen(session.url + "api/" + route) as response:
                return json.load(response)

        manifest = get("manifest")
        assert manifest["strategies"] == ["crossover-spot", "crossover-perp"]
        assert get("summary")["trade_count"] == 5
        trades = get("trades?strategies=crossover-spot")
        assert 0 < trades["total"] < 5
        assert all(t["strategy_id"] == "crossover-spot" for t in trades["data"])
        candles = get("candles?pair=DEMO%2FUSDT&strategy=crossover-spot&limit=20")
        assert candles["data"] and candles["trades"]
        assert candles["trades"][0]["orders"]
        assert get("mdd")["points"]
        assert get("periods?period=monthly")
        assert get("summary?strategies=crossover-spot")["availability"]["roi"]["state"] == "present"
        with urlopen(session.url) as response:
            assert b'<div id="root">' in response.read()
    assert before == {
        str(p.relative_to(artifact)): p.read_bytes() for p in artifact.rglob("*") if p.is_file()
    }


def test_report_reopen_and_http_refusals_do_not_need_strategy_workspace(tmp_path, monkeypatch):
    import shutil
    from urllib.error import HTTPError
    from urllib.request import Request

    import pytest

    from ohlryn.backtest.report_session import ReportSession

    paths, _ = split_configs(tmp_path)
    assert (
        main(
            [
                "backtest",
                "--config",
                *map(str, paths),
                "--data",
                str(EXAMPLE / "data"),
                "--output",
                str(tmp_path / "runs"),
                "--run-id",
                "report",
                "--no-report",
            ]
        )
        == 0
    )
    artifact = tmp_path / "runs/report"
    relocated = tmp_path / "moved artifact"
    shutil.copytree(artifact, relocated)

    def forbidden(*args, **kwargs):
        raise AssertionError("viewer must not load strategy code")

    monkeypatch.setattr("ohlryn.strategy.StrategyLoader.load", forbidden)
    with ReportSession(relocated) as session:
        assert session.server.server_address[0] == "127.0.0.1"
        for url, headers, status in [
            (session.url + "../manifest.json", {}, 404),
            (session.url.replace(session.token, "wrong") + "api/summary", {}, 404),
            (session.url + "api/summary", {"Host": "attacker.invalid"}, 403),
            (session.url + "api/summary", {"Origin": "https://attacker.invalid"}, 403),
            (session.url + "api/trades?limit=0", {}, 400),
            (session.url + "api/summary?strategies=unknown", {}, 400),
            (session.url + "api/candles?pair=DEMO%2FUSDT&strategy=crossover-spot", {}, 400),
        ]:
            with pytest.raises(HTTPError) as error:
                urlopen(Request(url, headers=headers))
            assert error.value.code == status
        with urlopen(session.url + "api/export") as response:
            payload = response.read()
            assert response.headers["Content-Disposition"].startswith("attachment;")
            assert b"strategy_params" not in payload and b"workspace" not in payload
        thread = session.thread
    assert not thread.is_alive()
    assert session.stopped.is_set()


def test_browser_opener_failure_closes_session_and_headless_skips_opener(
    tmp_path, monkeypatch, capsys
):
    import pytest

    import ohlryn.backtest.report_session as module

    paths, _ = split_configs(tmp_path)
    assert (
        main(
            [
                "backtest",
                "--config",
                *map(str, paths),
                "--data",
                str(EXAMPLE / "data"),
                "--output",
                str(tmp_path / "runs"),
                "--run-id",
                "report",
                "--no-report",
            ]
        )
        == 0
    )
    artifact = tmp_path / "runs/report"
    created = []
    actual = module.ReportSession

    class ImmediateSession(actual):
        def start(self):
            created.append(self)
            super().start()
            self.stopped.set()
            return self

    monkeypatch.setattr(module, "ReportSession", ImmediateSession)
    monkeypatch.setattr(module.sys, "platform", "darwin")
    with pytest.raises(OSError, match="declined"):
        module.open_report_session(artifact, browser_opener=lambda url: False)
    assert not created[-1].thread.is_alive()
    monkeypatch.setattr(module.sys, "platform", "linux")
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    module.open_report_session(artifact, browser_opener=lambda url: pytest.fail("headless opener"))
    assert "Browser opening skipped" in capsys.readouterr().out
    assert not created[-1].thread.is_alive()


def test_price_receipt_rejects_changed_input_and_mdd_resolution_preserves_worst_point(tmp_path):
    import shutil

    import pandas as pd
    import pytest

    from ohlryn.backtest.report_projection import ReportProjection

    paths, _ = split_configs(tmp_path)
    assert (
        main(
            [
                "backtest",
                "--config",
                *map(str, paths),
                "--data",
                str(EXAMPLE / "data"),
                "--output",
                str(tmp_path / "runs"),
                "--run-id",
                "report",
                "--no-report",
            ]
        )
        == 0
    )
    data = tmp_path / "data"
    shutil.copytree(EXAMPLE / "data", data)
    path = data / "demo-venue/DEMO_USDT-1d.feather"
    frame = pd.read_feather(path)
    frame.loc[5, "volume"] += 1
    frame.to_feather(path)
    projection = ReportProjection(tmp_path / "runs/report", data_dir=data)
    with pytest.raises(ValueError, match="does not match"):
        projection.candles({"pair": ["DEMO/USDT"], "strategy": ["crossover-spot"]})
    raw = projection.query("mdd", {"resolution": ["raw"]})
    yearly = projection.query("mdd", {"resolution": ["1y"]})
    assert yearly["max_drawdown_pct"] == raw["max_drawdown_pct"]
    assert len(yearly["points"]) < len(raw["points"])
    assert min(p["drawdown_pct"] for p in yearly["points"]) == raw["max_drawdown_pct"]


def test_price_pages_move_forward_from_the_viewed_trade_window(tmp_path):
    from ohlryn.backtest.report_projection import ReportProjection

    paths, _ = split_configs(tmp_path)
    assert (
        main(
            [
                "backtest",
                "--config",
                *map(str, paths),
                "--data",
                str(EXAMPLE / "data"),
                "--output",
                str(tmp_path / "runs"),
                "--run-id",
                "report",
                "--no-report",
            ]
        )
        == 0
    )
    projection = ReportProjection(tmp_path / "runs/report", data_dir=EXAMPLE / "data")
    scope = {"pair": ["DEMO/USDT"], "strategy": ["crossover-spot"], "limit": ["4"]}
    early = projection.candles({**scope, "before": ["2026-02-01T00:00:00Z"]})
    later = projection.candles({**scope, "after": [early["data"][-1]["timestamp"]]})
    assert later["data"][0]["timestamp"] > early["data"][-1]["timestamp"]
    assert later["data"][-1]["timestamp"] < "2026-02-08T00:00:00+00:00"
    assert early["has_newer"] and early["next_after"] == early["data"][-1]["timestamp"]


def test_warm_legacy_candle_paging_reuses_analysis_and_timestamp_index(tmp_path, monkeypatch):
    from types import SimpleNamespace

    import numpy as np
    import pandas as pd

    from ohlryn.backtest.report_chart_data import ChartData
    from ohlryn.backtest.report_projection import ReportProjection

    paths, _ = split_configs(tmp_path)
    assert (
        main(
            [
                "backtest",
                "--config",
                *map(str, paths),
                "--data",
                str(EXAMPLE / "data"),
                "--output",
                str(tmp_path / "runs"),
                "--run-id",
                "paging",
                "--no-report",
            ]
        )
        == 0
    )
    projection = ReportProjection(
        tmp_path / "runs/paging", data_dir=EXAMPLE / "data", workspace=EXAMPLE / "workspace"
    )
    scope = {"pair": ["DEMO/USDT"], "strategy": ["crossover-spot"], "limit": ["10"]}
    # Real receipt-verified price path, with the already-restored chart frame at its boundary.
    prices = projection._load_prices("DEMO/USDT", projection.strategies["crossover-spot"])
    times = (
        pd.DatetimeIndex([row["timestamp"] for row in prices])
        .tz_convert(None)
        .as_unit("us")
        .to_numpy()
    )
    chart = ChartData(
        "crossover-spot",
        "DEMO/USDT",
        "1d",
        {"main_plot": {"signal": {}}},
        times,
        {"signal": np.arange(len(times), dtype=float)},
        {},
    )
    projection.legacy_charts = SimpleNamespace(read=lambda *_: chart)
    first = projection.candles(scope)
    assert first["data"][-1]["signal"] == len(times) - 1

    def repeated_merge(*_):
        raise AssertionError("warm paging repeated full-history indicator merge")

    monkeypatch.setattr(ChartData, "merge", repeated_merge)
    original_timestamp = pd.Timestamp
    parses = []

    def count_timestamp(*args, **kwargs):
        parses.append(args)
        return original_timestamp(*args, **kwargs)

    monkeypatch.setattr(pd, "Timestamp", count_timestamp)
    older = projection.candles({**scope, "before": [first["data"][0]["timestamp"]]})
    assert len(parses) < 25, "warm paging reparsed the complete candle history"
    assert {k: v for k, v in older["data"][-1].items() if k != "signal"} == prices[-11]
    assert older["data"][-1]["signal"] == len(times) - 11
    newer = projection.candles({**scope, "after": [older["data"][-1]["timestamp"]]})
    assert newer["data"] == first["data"]
