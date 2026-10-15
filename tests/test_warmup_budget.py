from ohlryn.warmup import DEFAULT_WARMUP_BARS, resolve_warmup_budget


def test_budget_is_the_declared_count_per_timeframe():
    assert resolve_warmup_budget("1h", ("4h",), 50) == {"1h": 50, "4h": 50}
    assert resolve_warmup_budget("1h", ("4h",), 2500) == {"1h": 2500, "4h": 2500}
    assert resolve_warmup_budget("1h", ("4h", "1d"), {"1h": 200, "4h": 150, "1d": 80}) == {
        "1h": 200,
        "4h": 150,
        "1d": 80,
    }
    assert resolve_warmup_budget("1h", ("4h",), {"1h": 1500, "4h": 3000}) == {
        "1h": 1500,
        "4h": 3000,
    }


def test_an_absent_setting_takes_the_default():
    assert DEFAULT_WARMUP_BARS == 1000
    assert resolve_warmup_budget("1h", ("4h",)) == {"1h": 1000, "4h": 1000}


def test_a_stated_zero_is_zero():
    assert resolve_warmup_budget("1h", ("4h",), 0) == {"1h": 0, "4h": 0}
    assert resolve_warmup_budget("1h", ("4h",), {"1h": 80, "4h": 0}) == {"1h": 80, "4h": 0}
