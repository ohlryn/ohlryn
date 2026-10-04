from ohlryn.warmup import DEFAULT_WARMUP_BARS, resolve_warmup_budget


def test_budget_preserves_large_declarations_over_the_floor_per_timeframe():
    assert DEFAULT_WARMUP_BARS == 1000
    assert resolve_warmup_budget("1h", ("4h",), 50) == {"1h": 1000, "4h": 1000}
    assert resolve_warmup_budget("1h", ("4h",), 2500) == {"1h": 2500, "4h": 2500}
    assert resolve_warmup_budget("1h", ("4h",), {"1h": 1500, "4h": 3000}) == {
        "1h": 1500,
        "4h": 3000,
    }
