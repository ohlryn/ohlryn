from pathlib import Path


def test_data_core_has_no_backtest_application_server_or_monitor_imports() -> None:
    root = Path(__file__).parents[1] / "ohlryn" / "data"
    forbidden = ("ohlryn.backtest", "ohlryn.application", "ohlryn.server", "apps.monitor")

    violations = {
        str(path.relative_to(root)): dependency
        for path in root.rglob("*.py")
        for dependency in forbidden
        if dependency in path.read_text(encoding="utf-8")
    }

    assert violations == {}
