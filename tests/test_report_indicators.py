"""Charts come from the producer's actual analyzed frames, including schedules."""

import json
import shutil

import pytest
from test_multi_config import EXAMPLE, split_configs

from ohlryn.backtest.report_projection import ReportProjection
from ohlryn.cli import main


def test_python_producer_preserves_charts_values_and_schedule_windows(tmp_path):
    paths, _ = split_configs(tmp_path)
    workspace = tmp_path / "workspace"
    shutil.copytree(EXAMPLE / "workspace", workspace)
    source = workspace / "strategies/crossover.py"
    text = source.read_text().replace(
        "    can_short = False",
        """    charts = {
        'main_plot': {'fast_ma': {'color': 'blue', 'type': 'line', 'width': 2}},
        'sub_plots': {'slow': {'slow_ma': {'color': 'orange', 'type': 'scatter'}}},
    }
    can_short = False""",
        1,
    )
    source.write_text(text)
    for path in paths:
        doc = json.loads(path.read_text())
        doc["workspace"]["path"] = str(workspace)
        path.write_text(json.dumps(doc))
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
                "indicators",
                "--no-report",
            ]
        )
        == 0
    )
    artifact = tmp_path / "runs/indicators"
    projection = ReportProjection(artifact, data_dir=EXAMPLE / "data")
    data = projection.candles(
        {"pair": ["DEMO/USDT"], "strategy": ["crossover-spot"], "limit": ["1000"]}
    )
    assert data["charts"]["main_plot"]["fast_ma"]["width"] == 2
    assert data["charts"]["sub_plots"]["slow"]["slow_ma"]["type"] == "scatter"
    import pandas as pd

    prices = pd.read_feather(EXAMPLE / "data/demo-venue/DEMO_USDT-1d.feather").set_index("date")
    for row in data["data"]:
        date = pd.Timestamp(row["timestamp"])
        period = 10 if date < pd.Timestamp("2026-04-01", tz="UTC") else 5
        expected = prices["close"].rolling(period).mean().loc[date]
        if pd.notna(expected):
            assert row["fast_ma"] == pytest.approx(expected)
    # Stored snapshots need neither the workspace nor strategy execution to reopen.
    source.write_text(text.replace("rolling(self.fast)", "rolling(1)"))
    reopened = ReportProjection(artifact, data_dir=EXAMPLE / "data").candles(
        {"pair": ["DEMO/USDT"], "strategy": ["crossover-spot"], "limit": ["1000"]}
    )
    assert reopened["data"] == data["data"]


def test_chart_schedule_uses_base_in_gap_and_final_window_after_end():
    import numpy as np
    import pandas as pd

    from ohlryn.backtest.report_chart_data import capture_chart_data

    dates = pd.date_range("2026-01-01", periods=6, tz="UTC")
    base = pd.DataFrame({"date": dates, "signal": [1.0] * 6})
    first = base.assign(signal=2.0)
    last = base.assign(signal=3.0)
    chart = capture_chart_data(
        "s",
        "DEMO/USDT",
        "1d",
        {"main_plot": {"signal": {"type": "line"}}},
        base,
        [(dates[1], dates[2], first), (dates[3], dates[4], last)],
    )
    np.testing.assert_array_equal(chart.values["signal"], [1.0, 2.0, 1.0, 3.0, 3.0, 3.0])


def test_saved_chart_hash_refuses_tampering(tmp_path):
    import numpy as np

    from ohlryn._validation import SpecValidationError
    from ohlryn.backtest.report_chart_data import ChartData, read_chart_data

    chart = ChartData(
        "s",
        "DEMO/USDT",
        "1d",
        {"main_plot": {"signal": {}}},
        np.array(["2026-01-01"], dtype="datetime64[us]"),
        {"signal": np.array([2.0])},
        {},
    )
    payload = chart.encoded()
    descriptor = chart.descriptor(payload)
    path = tmp_path / descriptor["path"]
    path.parent.mkdir()
    path.write_bytes(payload)
    assert read_chart_data(tmp_path, descriptor).values["signal"][0] == 2.0
    path.write_bytes(payload[:-1] + bytes([payload[-1] ^ 1]))
    with pytest.raises(SpecValidationError, match="digest"):
        read_chart_data(tmp_path, descriptor)


def test_legacy_restore_rejects_dependency_version_change(tmp_path):
    from ohlryn.backtest.report_chart_restore import _verify_dependency_lock

    original = tmp_path / "original.lock"
    resolved = tmp_path / "resolved.lock"
    original.write_text("""[[package]]
name = "indicator-library"
version = "1.0.0"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "original"
""")
    resolved.write_text(original.read_text())
    _verify_dependency_lock(original, resolved)
    resolved.write_text(original.read_text().replace("1.0.0", "1.1.0"))
    with pytest.raises(ValueError, match="dependency lock changed"):
        _verify_dependency_lock(original, resolved)
    resolved.write_text(
        original.read_text().replace('checksum = "original"', 'checksum = "changed"')
    )
    with pytest.raises(ValueError, match="dependency lock changed"):
        _verify_dependency_lock(original, resolved)


def test_legacy_restore_rejects_redirected_dependency_edge(tmp_path):
    from ohlryn.backtest.report_chart_restore import _verify_dependency_lock

    original = tmp_path / "original.lock"
    resolved = tmp_path / "resolved.lock"
    original.write_text("""[[package]]
name = "strategy"
version = "1.0.0"
dependencies = ["indicator-library"]
[[package]]
name = "indicator-library"
version = "1.0.0"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "original"
""")
    resolved.write_text(
        original.read_text().replace('["indicator-library"]', '["indicator-library 1.1.0"]')
        + """[[package]]
name = "indicator-library"
version = "1.1.0"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "new"
"""
    )
    with pytest.raises(ValueError, match="dependency lock changed"):
        _verify_dependency_lock(original, resolved)


def test_legacy_restore_accepts_original_python_binding_dependency(tmp_path):
    from ohlryn.backtest.report_chart_restore import _verify_dependency_lock

    original = tmp_path / "original.lock"
    resolved = tmp_path / "resolved.lock"
    original.write_text("""[[package]]
name = "ohlryn-provider"
version = "0.1.0"
source = "git+original"
dependencies = ["pyo3"]
[[package]]
name = "pyo3"
version = "0.25.0"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "original"
""")
    resolved.write_text(original.read_text().replace('source = "git+original"\n', ""))
    _verify_dependency_lock(original, resolved)
