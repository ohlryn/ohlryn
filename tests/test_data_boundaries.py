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


def test_trading_layers_never_depend_on_the_server_transport() -> None:
    package = Path(__file__).parents[1] / "ohlryn"
    roots = ("application", "backtest", "data", "live", "models", "strategy")

    violations = [
        str(path.relative_to(package))
        for root in roots
        for path in (package / root).rglob("*.py")
        if "ohlryn.server" in path.read_text(encoding="utf-8")
    ]

    assert violations == []
