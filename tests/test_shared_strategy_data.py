"""All consumers must honor the strategy's common candle declaration."""

from copy import deepcopy
from datetime import UTC, datetime

import pytest

from ohlryn.reference import assess_reference, build_reference_identity


def document():
    return {
        "venue": {"exchange": "bybit", "market": "futures"},
        "strategies": [
            {
                "id": "donchian",
                "class_name": "Donchian",
                "timeframe": "15m",
                "informative_timeframes": ["1h", "4h"],
                "required_history_bars": {"15m": 2500, "1h": 1000, "4h": 1000},
                "instruments": ["XLM/USDT:USDT"],
            }
        ],
    }


def artifact(bot):
    return {
        "schema_version": 2,
        "identity": build_reference_identity(bot, "beta", "donchian"),
        "generated_at": "2026-10-06T08:15:00Z",
        "data_start": "2026-10-01T00:00:00Z",
        "data_end": "2026-10-06T08:00:00Z",
        "coverage": {
            "complete": True,
            "series": [
                {
                    "pair": "XLM/USDT:USDT",
                    "timeframe": "15m",
                    "complete": True,
                    "last_open": "2026-10-06T07:45:00Z",
                    "last_close": "2026-10-06T08:00:00Z",
                }
            ],
        },
    }


def test_reference_rejects_missing_informative_with_fresh_primary():
    ref = artifact(document())
    assert assess_reference(ref, ref["identity"], now=datetime(2026, 10, 6, 8, 15, tzinfo=UTC)) == (
        "unavailable",
        "reference-coverage-missing",
    )


def test_reference_marks_stale_informative_with_fresh_primary():
    ref = artifact(document())
    for tf, opened, closed in [
        ("1h", "2026-10-05T07:00:00Z", "2026-10-05T08:00:00Z"),
        ("4h", "2026-10-05T04:00:00Z", "2026-10-05T08:00:00Z"),
    ]:
        ref["coverage"]["series"].append(
            {
                "pair": "XLM/USDT:USDT",
                "timeframe": tf,
                "complete": True,
                "last_open": opened,
                "last_close": closed,
            }
        )
    assert assess_reference(ref, ref["identity"], now=datetime(2026, 10, 6, 8, 15, tzinfo=UTC)) == (
        "stale",
        "reference-data-stale",
    )


def test_informative_change_invalidates_identity_but_live_options_do_not():
    bot = document()
    original = build_reference_identity(bot, "beta", "donchian")
    changed = deepcopy(bot)
    changed["strategies"][0]["live"] = {"entry_lead_seconds": 5}
    assert build_reference_identity(changed, "beta", "donchian") == original
    changed["strategies"][0]["informative_timeframes"].append("1d")
    changed["strategies"][0]["required_history_bars"]["1d"] = 1000
    assert build_reference_identity(changed, "beta", "donchian") != original


def test_live_backtest_and_candidate_use_the_same_series(tmp_path):
    from _bot_configs import with_strategy, write_bot

    from ohlryn.application.live.candidate_data import _requirements
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.backtest.engine.assembly import declared_history_bars
    from ohlryn.config import load_backtest_spec_file

    entry = document()["strategies"][0]
    bot = with_strategy(**entry)
    path = write_bot(tmp_path, bot)
    live = load_live_run_config(path).strategies[0].requirements
    (resolved,) = load_backtest_spec_file(path).strategies
    assert live.timeframes == ("15m", "1h", "4h")
    assert declared_history_bars(resolved.payload) == dict(live.required_history_bars)
    candles, *_ = _requirements(bot, {})
    assert set(candles) == {(entry["instruments"][0], tf) for tf in live.timeframes}


@pytest.mark.parametrize(
    "change, message",
    [
        ({"live": {"informative_timeframes": ["1h", "4h"]}}, "beside timeframe"),
        ({"data_requirements": {"primary_timeframe": "15m"}}, "remove data_requirements"),
        ({"informative_timeframes": ["1h", "1h"]}, "must not repeat"),
        ({"informative_timeframes": ["15m"]}, "primary timeframe"),
        ({"informative_timeframes": ["1h", "60m"]}, "same duration"),
        ({"informative_timeframes": "1h"}, "must be an array"),
        ({"timeframe": "0h"}, "must be spelled"),
        ({"required_history_bars": {"15m": 2000}}, "requires timeframe"),
        ({"required_history_bars": {"15m": 2000, "1h": 1000, "4h": 1000, "1d": 10}}, "undeclared"),
        ({"required_history_bars": True}, "non-negative integer"),
        ({"required_history_bars": {"15m": 1, "1h": -1, "4h": 0}}, "non-negative integer"),
        ({"event_timing": "forming-candle"}, "closed-candle-only"),
        ({"session_bars_from": "15m"}, "must be finer than the timeframe"),
        ({"session_bars_from": "5 m"}, "must be spelled"),
        ({"after_close_fill": "later"}, "after_close_fill must be one of"),
    ],
)
def test_live_and_backtest_refuse_invalid_or_duplicate_declarations(tmp_path, change, message):
    import json

    from _bot_configs import with_strategy, write_bot

    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.errors import LiveConfigError
    from ohlryn.config import SpecValidationError, load_backtest_spec

    bot = with_strategy(**document()["strategies"][0])
    bot["strategies"][0].update(change)
    path = write_bot(tmp_path, bot)
    with pytest.raises(LiveConfigError, match=message):
        load_live_run_config(path)
    with pytest.raises(SpecValidationError, match=message):
        load_backtest_spec(json.dumps(bot))


def test_common_requirements_change_forces_full_refresh_before_cadence():
    from ohlryn.application.reference.producer import (
        ReferenceRefreshContext,
        plan_reference_refresh,
    )

    bot = document()
    ref = artifact(bot)
    ref["producer"] = {"fingerprint": "producer"}
    ref["refresh"] = {"cadence_slot": "2026-10-06T08:00:00Z"}
    bot["strategies"][0]["required_history_bars"]["1h"] = 2000
    expected = build_reference_identity(bot, "beta", "donchian")
    plan = plan_reference_refresh(
        ReferenceRefreshContext(
            runtime_id="beta",
            strategy_id="donchian",
            primary_timeframe="15m",
            as_of=datetime(2026, 10, 6, 8, 15, tzinfo=UTC),
            expected_identity=expected,
            expected_producer=ref["producer"],
            current_artifact=ref,
        )
    )
    assert (plan.mode, plan.reason) == ("full", "FULL_IDENTITY_MISMATCH")
