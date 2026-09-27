from datetime import UTC, datetime
from types import SimpleNamespace

from ohlryn.server.console.capital import certified_initial, with_capital


def evidence(scope="full_history"):
    return {
        "account": {
            "basis": {
                "amount": 1000,
                "effective_at": "2026-01-01T00:00:00+00:00",
                "history_scope": scope,
                "certified": True,
            },
            "metrics": {"profit_on_baseline_pct": 4.5, "from": "2026-01-01T00:00:00Z"},
        },
        "strategies": [
            {
                "strategy_id": "alpha",
                "basis": {
                    "amount": 200,
                    "effective_at": "2026-01-01T00:00:00+00:00",
                    "history_scope": scope,
                    "certified": True,
                },
            }
        ],
    }


def test_monitor_window_is_not_a_lifetime_trade_denominator():
    report = {"initial_capital": None, "roi_pct": None, "net_pnl": 20, "availability": {}}
    value = with_capital(report, evidence("since_baseline"), [])
    assert value["initial_capital"] is None
    assert value["roi_pct"] is None
    assert value["account_capital"]["metrics"]["profit_on_baseline_pct"] == 4.5


def test_the_screen_is_sent_the_latest_equity_point_not_the_whole_series():
    # A live account records a point every tick: 17k points, 3.6MB, for a
    # screen that reads the current drawdown off the last one.
    series = [{"timestamp": f"t{i}", "drawdown_pct": float(i)} for i in range(5)]
    capital = evidence()
    capital["account"]["equity_history"] = series
    report = {"initial_capital": None, "roi_pct": None, "net_pnl": 20, "availability": {}}
    value = with_capital(report, capital, [])
    assert value["account_capital"]["equity_history"] == [series[-1]]
    assert value["account_capital"]["metrics"] == capital["account"]["metrics"]
    assert len(capital["account"]["equity_history"]) == 5
    capital["account"]["equity_history"] = []
    assert with_capital(report, capital, [])["account_capital"]["equity_history"] == []


def test_certified_strategy_basis_does_not_use_the_whole_account_or_a_late_baseline():
    trade = SimpleNamespace(entry_date=datetime(2026, 1, 2, tzinfo=UTC), strategy_id="alpha")
    assert certified_initial(evidence(), [trade], strategy_id="alpha") == 200
    trade.entry_date = datetime(2025, 12, 31, tzinfo=UTC)
    assert certified_initial(evidence(), [trade], strategy_id="alpha") is None


def test_full_history_roi_uses_known_net_costs_and_scoped_capital():
    report = {"initial_capital": None, "roi_pct": None, "net_pnl": 20, "availability": {}}
    value = with_capital(report, evidence(), [], strategy_ids=["alpha"])
    assert value["initial_capital"] == 200
    assert value["roi_pct"] == 10
    assert "account_capital" not in value
    assert with_capital({**report, "net_pnl": None}, evidence(), [])["roi_pct"] is None
    assert with_capital(report, evidence(), [], pairs=["BTC/USDT:USDT"])["initial_capital"] is None
