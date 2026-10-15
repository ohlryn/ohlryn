"""Reference acceptance is about the configured bot and actual candle coverage."""

import json
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path

from ohlryn.reference import build_reference_identity


def bot_document():
    return {
        "schema_version": 1,
        "venue": {"exchange": "bybit", "market": "futures"},
        "account": {"initial_cash": 1000},
        "cost_model": {"commission": {"rate": 0.0005}},
        "strategies": [
            {
                "id": "strategy-a",
                "class_name": "StrategyA",
                "strategy_params": {"gap": 2},
                "timeframe": "1h",
                "informative_timeframes": [],
                "instruments": ["XRP/USDT:USDT"],
                "capital_weight": 0.5,
            }
        ],
    }


def test_same_strategy_name_in_different_bots_or_venues_cannot_share_reference():
    doc = bot_document()
    expected = build_reference_identity(doc, "bot-a", "strategy-a")
    assert expected != build_reference_identity(doc, "bot-b", "strategy-a")
    other = deepcopy(doc)
    other["venue"]["exchange"] = "binance"
    assert expected != build_reference_identity(other, "bot-a", "strategy-a")


def test_a_fixed_list_identity_is_unchanged_by_the_released_cohort():
    """Pinned at fa4cb41, before selector-only cohorts came from the release.

    The document states 0: when that fingerprint was taken an absent setting
    was recorded as 0, and it now records the default it loads.
    """

    document = bot_document()
    document["strategies"][0]["required_history_bars"] = 0
    identity = build_reference_identity(document, "bot-a", "strategy-a")
    assert identity["fingerprint"] == (
        "98765acc8c00d38b986b3c420463a1248699213275cefa4d424cd0cb4f077fd6"
    )


def test_an_absent_history_setting_is_identified_by_the_default_it_loads():
    """A Reference loads different candles for nothing stated and for a stated 0."""

    absent = bot_document()
    stated = bot_document()
    stated["strategies"][0]["required_history_bars"] = 0
    default = bot_document()
    default["strategies"][0]["required_history_bars"] = 1000

    identity = build_reference_identity(absent, "bot-a", "strategy-a")
    assert identity == build_reference_identity(default, "bot-a", "strategy-a")
    assert identity != build_reference_identity(stated, "bot-a", "strategy-a")


def test_settings_change_invalidates_but_paths_do_not():
    doc = bot_document()
    expected = build_reference_identity(doc, "bot-a", "strategy-a")
    relocated = deepcopy(doc)
    relocated.update(runtime={"orders": "disabled"}, workspace={"path": "/new/release"})
    relocated["venue"]["credentials"] = {"api_key_env": "DIFFERENT_ENV"}
    relocated["strategies"][0].update(verified_run="/new/receipt")
    assert build_reference_identity(relocated, "bot-a", "strategy-a") == expected
    for changed in ("strategy_params", "pair_params", "parameter_schedule", "capital_weight"):
        other = deepcopy(doc)
        other["strategies"][0][changed] = {"changed": True}
        assert build_reference_identity(other, "bot-a", "strategy-a") != expected


def test_synthetic_22_instances_have_seven_structural_mismatches_and_no_identity():
    capture = json.loads(
        (Path(__file__).parent / "fixtures/reference/synthetic-22-instances.json").read_text()
    )
    rows = capture["instances"]
    assert len(rows) == 22
    assert len({row["bot"] for row in rows}) == 10
    mismatched = []
    identities = []
    for row in rows:
        legacy, strategy = row["legacy"], row["strategy"]
        reasons = []
        if (legacy["exchange"] or "binance") != row["venue"]["exchange"]:
            reasons.append("venue")
        if (legacy["strategy_params"] or {}) != strategy.get("strategy_params", {}):
            reasons.append("params")
        if "instrument_universe" in strategy:
            reasons.append("historical-universe-unattested")
        assert reasons == row["expected_mismatches"]
        if reasons:
            mismatched.append(row)
        else:
            assert legacy["strategy_name"] == strategy["class_name"]
            assert legacy["timeframe"] == strategy["data_requirements"]["primary_timeframe"]
            assert sorted(legacy["pairs"]) == sorted(strategy["instruments"])
        requirements = strategy.pop("data_requirements")
        strategy["timeframe"] = requirements.pop("primary_timeframe")
        strategy.update(requirements)
        identities.append(
            build_reference_identity(
                {"venue": row["venue"], "strategies": [strategy]}, row["serving_id"], strategy["id"]
            )
        )
    assert len(mismatched) == 7
    assert len({(i["runtime_id"], i["strategy_id"]) for i in identities}) == 22


def reference_document():
    return {
        "schema_version": 2,
        "identity": build_reference_identity(bot_document(), "bot-a", "strategy-a"),
        "generated_at": "2026-09-21T02:10:00+00:00",
        "data_start": "2026-01-01T00:00:00+00:00",
        "data_end": "2026-09-21T02:00:00+00:00",
        "coverage": {
            "complete": True,
            "series": [
                {
                    "pair": "XRP/USDT:USDT",
                    "timeframe": "1h",
                    "complete": True,
                    "last_open": "2026-09-21T01:00:00+00:00",
                    "last_close": "2026-09-21T02:00:00+00:00",
                }
            ],
        },
        "trades": [],
    }


def test_no_recent_trades_is_fresh_but_old_candles_are_stale_even_if_generated_now():
    from ohlryn.reference import assess_reference

    now = datetime(2026, 9, 21, 3, 15, tzinfo=UTC)
    doc = reference_document()
    identity = doc["identity"]
    assert assess_reference(doc, identity, now=now) == ("available", None)
    doc["data_end"] = "2026-09-14T07:00:00+00:00"
    doc["coverage"]["series"][0].update(
        last_open="2026-09-14T06:00:00+00:00", last_close=doc["data_end"]
    )
    assert assess_reference(doc, identity, now=now) == ("stale", "reference-data-stale")


def test_legacy_mismatched_incomplete_and_missing_coverage_are_not_performance():
    from ohlryn.reference import assess_reference

    now = datetime(2026, 9, 21, 3, 15, tzinfo=UTC)
    original = reference_document()
    expected = original["identity"]
    assert (
        assess_reference({"trades": [], "data_end": original["data_end"]}, expected, now=now)[0]
        == "unverified"
    )
    changed = deepcopy(original)
    changed["identity"]["exchange"] = "binance"
    assert assess_reference(changed, expected, now=now)[0] == "mismatch"
    incomplete = deepcopy(original)
    incomplete["coverage"]["complete"] = False
    assert assess_reference(incomplete, expected, now=now)[0] == "unavailable"
    incomplete["coverage"] = {"complete": True, "series": []}
    assert assess_reference(incomplete, expected, now=now)[1] == "reference-coverage-missing"


def test_hourly_grace_expires_and_forming_candles_never_count():
    from ohlryn.reference import assess_reference

    doc = reference_document()
    assert (
        assess_reference(doc, doc["identity"], now=datetime(2026, 9, 21, 4, 15, tzinfo=UTC))[0]
        == "stale"
    )
    doc["coverage"]["series"][0]["last_close"] = "2026-09-21T05:00:00+00:00"
    assert (
        assess_reference(doc, doc["identity"], now=datetime(2026, 9, 21, 4, 15, tzinfo=UTC))[0]
        == "unavailable"
    )


def test_funding_enabled_reference_requires_source_observation_not_a_recent_settlement():
    from ohlryn.reference import assess_reference

    doc = reference_document()
    now = datetime(2026, 9, 21, 3, 15, tzinfo=UTC)
    bot = bot_document()
    bot["cost_model"]["funding"] = {"enabled": True}
    doc["identity"] = build_reference_identity(bot, "bot-a", "strategy-a")
    assert (
        assess_reference(doc, doc["identity"], now=now)[1] == "reference-funding-coverage-missing"
    )
    doc["coverage"]["funding"] = [
        {
            "pair": "XRP/USDT:USDT",
            "complete": True,
            "observed_through": doc["data_end"],
            "first_observed": doc["data_start"],
        }
    ]
    assert assess_reference(doc, doc["identity"], now=now) == ("available", None)
    doc["coverage"]["funding"][0]["complete"] = False
    assert assess_reference(doc, doc["identity"], now=now)[0] == "unavailable"


def test_funding_boolean_shorthand_is_supported():
    from ohlryn.reference import assess_reference

    doc = reference_document()
    bot = bot_document()
    bot["cost_model"]["funding"] = False
    doc["identity"] = build_reference_identity(bot, "bot-a", "strategy-a")
    assert assess_reference(doc, doc["identity"], now=datetime(2026, 9, 21, 3, 15, tzinfo=UTC)) == (
        "available",
        None,
    )


def test_dynamic_reference_attests_its_released_cohort_and_retired_boundaries():
    import hashlib

    from ohlryn.reference import assess_reference

    doc = reference_document()
    bot = bot_document()
    s = bot["strategies"][0]
    s.pop("instruments")
    s.setdefault("live", {})["instrument_universe"] = {
        "source": "exchange",
        "quote": "USDT",
        "contract": "perpetual",
        "status": "trading",
        "refresh_interval_seconds": 3600,
    }
    doc["identity"] = build_reference_identity(bot, "bot-a", "strategy-a")
    now = datetime(2026, 9, 21, 3, 15, tzinfo=UTC)
    assert (
        assess_reference(doc, doc["identity"], now=now)[1]
        == "reference-historical-universe-missing"
    )
    active, retired = "XRP/USDT:USDT", "OLD/USDT:USDT"
    digest = hashlib.sha256(
        json.dumps(sorted([active, retired]), separators=(",", ":")).encode()
    ).hexdigest()
    # The listing-file cohort is not a basis this producer writes any more.
    doc["coverage"]["universe"] = {
        "basis": "historical-candle-cohort-v1",
        "active": [active],
        "delisted": [retired],
        "source": {"active": {"sha256": "a" * 64}, "delisted": {"sha256": "b" * 64}},
        "cohort_sha256": digest,
    }
    assert (
        assess_reference(doc, doc["identity"], now=now)[1]
        == "reference-historical-universe-missing"
    )
    doc["coverage"]["universe"] = {
        "basis": "candidate-membership-cohort-v1",
        "members": [retired, active],
        "source": {"document": "candidate/universe-membership.json", "strategy": "strategy-a"},
        "cohort_sha256": digest,
    }
    # Every member is covered, a retired one through its historical end.
    assert assess_reference(doc, doc["identity"], now=now)[1] == "reference-coverage-missing"
    doc["coverage"]["series"].append(
        {
            "pair": retired,
            "timeframe": "1h",
            "complete": True,
            "last_open": "2026-09-01T00:00:00+00:00",
            "last_close": "2026-09-01T01:00:00+00:00",
            "historical_end": "2026-09-01T01:00:00+00:00",
        }
    )
    assert assess_reference(doc, doc["identity"], now=now) == ("available", None)
    for broken in (
        {"cohort_sha256": "bad"},
        {"members": [retired, active, active]},
    ):
        tampered = json.loads(json.dumps(doc))
        tampered["coverage"]["universe"].update(broken)
        assert (
            assess_reference(tampered, doc["identity"], now=now)[1]
            == "reference-historical-universe-invalid"
        )


def test_a_delisted_instrument_is_closed_early_only_if_it_trails_by_the_backtest_rule():
    from ohlryn.reference import assess_reference

    now = datetime(2026, 9, 21, 3, 15, tzinfo=UTC)
    bot = bot_document()
    bot["strategies"][0]["instruments"] = ["XRP/USDT:USDT", "OLD/USDT:USDT"]
    doc = reference_document()
    doc["identity"] = build_reference_identity(bot, "bot-a", "strategy-a")
    retired = {
        "pair": "OLD/USDT:USDT",
        "timeframe": "1h",
        "complete": True,
        "last_open": "2026-09-01T00:00:00+00:00",
        "last_close": "2026-09-01T01:00:00+00:00",
        "historical_end": "2026-09-01T01:00:00+00:00",
    }
    doc["coverage"]["series"].append(retired)
    assert assess_reference(doc, doc["identity"], now=now) == ("available", None)

    # Four hours behind is a pair the refresh did not reach, not a delisting.
    retired.update(
        last_open="2026-09-20T21:00:00+00:00",
        last_close="2026-09-20T22:00:00+00:00",
        historical_end="2026-09-20T22:00:00+00:00",
    )
    assert assess_reference(doc, doc["identity"], now=now) == (
        "unavailable",
        "reference-historical-end-invalid",
    )


def test_a_source_gap_is_accepted_only_between_published_candles():
    from ohlryn.reference import assess_reference

    now = datetime(2026, 9, 21, 3, 15, tzinfo=UTC)
    doc = reference_document()
    row = doc["coverage"]["series"][0]
    row["first_open"] = "2026-01-01T00:00:00+00:00"
    row["source_gaps"] = [["2026-04-17T00:00:00+00:00", "2026-04-17T01:00:00+00:00"]]
    assert assess_reference(doc, doc["identity"], now=now) == ("available", None)

    # Reaching the last candle, it is a tail that was not fetched.
    row["source_gaps"] = [["2026-09-21T00:00:00+00:00", "2026-09-21T01:00:00+00:00"]]
    assert assess_reference(doc, doc["identity"], now=now) == (
        "unavailable",
        "reference-source-gap-invalid",
    )


def test_malformed_metadata_returns_unavailable_without_crashing_other_strategies():
    from ohlryn.reference import assess_reference

    for field, value in [("data_end", None), ("coverage", {"complete": True, "series": [None]})]:
        doc = reference_document()
        doc[field] = value
        assert assess_reference(doc, doc["identity"])[0] == "unavailable"


def test_a_selector_only_strategy_is_identified_by_its_selector_and_a_fixed_one_is_not():
    selector = {
        "source": "exchange",
        "quote": "USDT",
        "contract": "perpetual",
        "status": "trading",
        "refresh_interval_seconds": 3600,
    }
    fixed = bot_document()
    fixed["strategies"][0]["live"] = {"instrument_universe": selector}
    before = build_reference_identity(bot_document(), "bot-a", "strategy-a")
    # A fixed list is the reference's history; its live selector is not.
    assert build_reference_identity(fixed, "bot-a", "strategy-a") == before

    selector_only = deepcopy(fixed)
    del selector_only["strategies"][0]["instruments"]
    legacy = deepcopy(selector_only)
    legacy["strategies"][0]["instrument_universe"] = legacy["strategies"][0].pop("live")[
        "instrument_universe"
    ]
    identity = build_reference_identity(selector_only, "bot-a", "strategy-a")
    assert identity["settings"]["strategy"]["instrument_universe"] == selector
    assert identity == build_reference_identity(legacy, "bot-a", "strategy-a")
