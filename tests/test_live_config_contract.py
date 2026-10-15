"""The live authoring contract: one published shape, one runtime that agrees.

A schema nobody validates against drifts from the parser, and a reader who
followed it would write a config that resolves in an editor and is refused by
the command. So the checks here are agreement checks: what the schema refuses,
the parser refuses, and the committed example satisfies both.

The other half is the credential boundary. A preflight is the easiest place in
the system to leak a key, because its whole job is to say what it found.
"""

from __future__ import annotations

import ast
import json
from importlib.resources import files
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from referencing import Registry
from referencing.jsonschema import DRAFT202012

from ohlryn.application.live.config import load_live_run_config
from ohlryn.application.live.errors import LiveApplicationError, LiveConfigError

_REPOSITORY = Path(__file__).parents[1]
_EXAMPLE = _REPOSITORY / "examples" / "live-walkthrough"
_LIVE_FIXTURES = _REPOSITORY / "tests" / "fixtures" / "live"
_SHARED_SCHEMAS = ("shared-contracts.schema.json",)

#: One document, so the live schema composes the backtest's own profile fields
#: rather than restating them. Registered here for the same reason.
_BACKTEST_SCHEMAS = ("common.schema.json",)


def _schema(*parts: str) -> dict[str, Any]:
    value = json.loads(files("ohlryn").joinpath("schemas", *parts).read_text(encoding="utf-8"))
    assert isinstance(value, dict)
    return value


def _registry() -> Registry:
    resources = [
        (schema["$id"], DRAFT202012.create_resource(schema))
        for schema in (
            _schema("live", "v1", "bot-config.schema.json"),
            _schema("live", "v1", "strategy-config.schema.json"),
            *[_schema("shared", "v1", name) for name in _SHARED_SCHEMAS],
            *[_schema("backtest", "v1", name) for name in _BACKTEST_SCHEMAS],
        )
    ]
    # Relative references resolve against the schema that makes them, and these
    # cross directories, so each is registered under the path it is written as
    # well as under its own id.
    relative = [
        (
            "./bot-config.schema.json",
            DRAFT202012.create_resource(_schema("live", "v1", "bot-config.schema.json")),
        ),
        (
            "../../backtest/v1/common.schema.json",
            DRAFT202012.create_resource(_schema("backtest", "v1", "common.schema.json")),
        ),
        (
            "../../shared/v1/shared-contracts.schema.json",
            DRAFT202012.create_resource(_schema("shared", "v1", "shared-contracts.schema.json")),
        ),
    ]
    return Registry().with_resources(resources + relative)


def _validator(*parts: str) -> Draft202012Validator:
    return Draft202012Validator(_schema(*parts), registry=_registry())


def _example_document() -> dict[str, Any]:
    from ohlryn.config import parse_jsonc

    document = parse_jsonc((_EXAMPLE / "bot.jsonc").read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    return document


def test_the_published_live_schema_is_a_valid_one() -> None:
    """스키마 자체가 유효하지 않으면 그것을 따른 설정도 보증되지 않는다."""

    schema = _schema("live", "v1", "bot-config.schema.json")
    Draft202012Validator.check_schema(schema)


def test_every_reference_the_live_schema_makes_resolves_offline() -> None:
    """스키마 ID는 네트워크 주소가 아니다. 참조는 패키징된 리소스로 풀려야 한다."""

    validator = _validator("live", "v1", "bot-config.schema.json")
    # 참조가 풀리지 않으면 여기서 RefResolutionError로 터진다.
    assert validator.is_valid(_example_document())


def test_the_committed_example_satisfies_both_the_schema_and_the_parser() -> None:
    """가이드가 실행하라고 하는 설정이 두 계약을 모두 통과해야 한다."""

    _validator("live", "v1", "bot-config.schema.json").validate(_example_document())
    config = load_live_run_config(_EXAMPLE / "bot.jsonc")

    # The run states where the strategy is declared; what comes back is that
    # document, which is where the id is stated.
    assert [shared.strategy_id for shared in config.strategies] == ["demo-momentum"]
    assert [shared.requirements.primary_timeframe for shared in config.strategies] == ["1h"]
    assert not config.orders_requested


def test_strategy_owned_venue_stop_example_is_accepted_by_schema_and_parser(tmp_path: Path) -> None:
    document = _example_document()
    document["strategies"][0].setdefault("live", {})["stop_loss"] = "venue"
    document["strategies"][0]["live"]["entry_target"] = "local"
    path = tmp_path / "bot.json"
    path.write_text(json.dumps(document), encoding="utf-8")

    _validator("live", "v1", "bot-config.schema.json").validate(document)
    config = load_live_run_config(path)
    assert config.strategies[0].stop_loss_placement == "venue"
    assert config.strategies[0].entry_target_placement == "local"


@pytest.mark.parametrize("field", ["stop_loss", "take_profit", "entry_target"])
def test_the_retired_both_placement_is_refused_and_told_to_use_venue(
    tmp_path: Path, field: str
) -> None:
    """``both`` -- a venue order and a local watch racing for one quantity -- is gone."""

    import jsonschema

    document = _example_document()
    document["strategies"][0].setdefault("live", {})[field] = "both"
    path = tmp_path / "bot.json"
    path.write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(jsonschema.ValidationError):
        _validator("live", "v1", "bot-config.schema.json").validate(document)
    with pytest.raises(LiveConfigError, match="'both' is no longer supported; state 'venue'"):
        load_live_run_config(path)


def test_a_combined_document_accepts_strategy_owned_cost_models(tmp_path: Path) -> None:
    document = _example_document()
    document["strategies"][0]["cost_model"] = {
        "commission": {"enabled": True, "model": "proportional", "rate": 0.002},
        "slippage": {"enabled": False, "model": "none", "rate": 0},
        "funding": {"enabled": True},
    }
    path = tmp_path / "bot.json"
    path.write_text(json.dumps(document), encoding="utf-8")

    _validator("live", "v1", "bot-config.schema.json").validate(document)
    config = load_live_run_config(path)

    assert [strategy.strategy_id for strategy in config.strategies] == ["demo-momentum"]


def test_mixed_historical_sources_load_without_changing_live_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    import copy

    from _bot_configs import demo_venue_class

    from ohlryn.cli import main
    from ohlryn.config import load_backtest_spec

    document = _example_document()
    document["workspace"]["path"] = str(_EXAMPLE / "workspace")
    document["runtime"]["directory"] = str(tmp_path / "runtime")
    document["data"] = {"exchange": "binance"}
    grid = document["strategies"][0]
    grid["id"] = "grid"
    wfa = copy.deepcopy(grid)
    wfa.update(id="wfa", instruments=["ETH/USDT:USDT"], data={"exchange": " bybit "})
    document["strategies"].append(wfa)
    path = tmp_path / "bot.json"
    path.write_text(json.dumps(document), encoding="utf-8")

    config = load_live_run_config(path)

    assert config.candle_store is not None
    assert config.candle_store.exchange == "binance"
    assert config.venue.exchange == "demo"
    assert config.strategies[0].historical_data_exchange is None
    assert config.strategies[1].historical_data_exchange == "bybit"
    _validator("live", "v1", "bot-config.schema.json").validate(document)

    snapshot = load_backtest_spec(json.dumps(document)).snapshot()
    assert snapshot["data"]["exchange"] == "binance"
    assert "data" not in snapshot["strategies"][0]
    assert snapshot["strategies"][1]["data"] == {"exchange": "bybit"}

    async def refuse_network(*args, **kwargs):
        raise AssertionError("offline doctor must not connect")

    monkeypatch.setattr(demo_venue_class(monkeypatch), "initialize", refuse_network)
    monkeypatch.setenv("OHLRYN_DEMO_API_KEY", "synthetic-key")
    monkeypatch.setenv("OHLRYN_DEMO_SECRET_KEY", "synthetic-secret")
    assert main(["live", "doctor", "--config", str(path)]) == 0
    output = capsys.readouterr().out
    assert output.count("  connector ") == 1
    assert "venue: demo" in output
    assert "strategy 'grid'" in output
    assert "strategy 'wfa'" in output


@pytest.mark.parametrize(
    "override",
    [
        None,
        {},
        "bybit",
        [],
        {"exchange": ""},
        {"exchange": " "},
        {"exchange": 1},
        {"exchange": False},
        {"venue": "bybit"},
        {"exchange": "bybit", "start": "2026-01-01T00:00:00Z"},
    ],
)
def test_historical_override_is_strict_in_authored_and_resolved_configs(
    tmp_path: Path, override: object
) -> None:
    from ohlryn.application.live.shared_config import strategy_settings
    from ohlryn.backtest.spec import SpecValidationError
    from ohlryn.config import load_backtest_spec

    document = _example_document()
    entry = document["strategies"][0]
    entry["data"] = override
    path = tmp_path / "bot.json"
    path.write_text(json.dumps(document), encoding="utf-8")

    assert not _validator("live", "v1", "bot-config.schema.json").is_valid(document)
    with pytest.raises(LiveConfigError, match="data"):
        load_live_run_config(path)
    with pytest.raises(SpecValidationError, match="data"):
        load_backtest_spec(json.dumps(document))

    resolved = dict(entry)
    resolved["instrument_ids"] = resolved.pop("instruments")
    with pytest.raises(LiveConfigError, match="data"):
        strategy_settings(document, resolved, root=tmp_path, config_path=path, manifest=True)


@pytest.mark.parametrize("version", [None, 1, 2])
def test_a_bot_document_reads_the_same_with_or_without_the_old_version_field(
    version: int | None, tmp_path: Path
) -> None:
    """Earlier bot documents carried ``schema_version: 1``; it is ignored, not required."""

    document = _example_document()
    assert "schema_version" not in document
    if version is not None:
        document["schema_version"] = version
    path = tmp_path / "bot.json"
    path.write_text(json.dumps(document), encoding="utf-8")

    _validator("live", "v1", "bot-config.schema.json").validate(document)
    config = load_live_run_config(path)

    assert [strategy.strategy_id for strategy in config.strategies] == ["demo-momentum"]


def test_the_production_contract_fixture_satisfies_schema_and_runtime_parser() -> None:
    path = _REPOSITORY / "tests" / "fixtures" / "live" / "production-config-contract.json"
    document = json.loads(path.read_text(encoding="utf-8"))

    _validator("live", "v1", "bot-config.schema.json").validate(document)
    resolved = load_live_run_config(path)

    assert resolved.strategies[0].instrument_universe is not None
    assert resolved.execution_policy is not None


def test_a_run_level_instrument_registry_loads_beside_a_dynamic_strategy(
    tmp_path: Path,
) -> None:
    """The backtest-only registry travels in the same document without tripping live.

    A lone ``instrument_universe`` strategy needs a run-level ``instruments``
    registry for the backtest half to resolve against (``ohlryn.config``); the
    live half never reads it, since a live run re-resolves its universe from
    the venue's own catalog on every refresh. Both surfaces still have to admit
    the field, because splitting it into a second document would restate the
    strategy this document already states once.
    """

    path = _REPOSITORY / "tests" / "fixtures" / "live" / "production-config-contract.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    document["instruments"] = [
        {
            "id": "BTC/USDT:USDT",
            "currency": "BTC",
            "settlement_currency": "USDT",
            "type": "perpetual",
        }
    ]
    config_path = tmp_path / "bot.json"
    config_path.write_text(json.dumps(document), encoding="utf-8")

    _validator("live", "v1", "bot-config.schema.json").validate(document)
    resolved = load_live_run_config(config_path)

    assert resolved.strategies[0].instrument_universe is not None


@pytest.mark.parametrize("selector", [True, False])
def test_a_strategy_states_a_fixed_list_a_selector_or_is_refused(
    tmp_path: Path, selector: bool
) -> None:
    """A selector alone is a complete declaration; stating neither is not.

    The selector's historical cohort is resolved from local evidence and its
    live membership from the venue, so a fixed list beside it is optional.
    """

    path = _REPOSITORY / "tests" / "fixtures" / "live" / "production-config-contract.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    strategy = document["strategies"][0]
    del strategy["instruments"]
    if not selector:
        del strategy["live"]["instrument_universe"]
    config_path = tmp_path / "bot.json"
    config_path.write_text(json.dumps(document), encoding="utf-8")

    assert _validator("live", "v1", "bot-config.schema.json").is_valid(document) is selector
    if selector:
        resolved = load_live_run_config(config_path).strategies[0]
        assert resolved.instrument_ids == ()
        assert resolved.instrument_universe is not None
    else:
        with pytest.raises(LiveConfigError, match="must state instruments or live.instrument"):
            load_live_run_config(config_path)


def test_a_strategy_override_resolves_before_the_bot_default() -> None:
    """The override keeps its own policy while the sibling inherits the bot policy."""

    path = _LIVE_FIXTURES / "binance-mixed-policy.json"
    document = json.loads(path.read_text(encoding="utf-8"))

    _validator("live", "v1", "bot-config.schema.json").validate(document)
    config = load_live_run_config(path)
    override, sibling = config.strategies

    assert config.execution_policy is not None
    assert config.execution_policy.order_type.value == "MARKET"
    assert override.execution_policy is not None
    assert override.execution_policy.order_type.value == "LIMIT"
    assert override.execution_policy.time_in_force.value == "GTC"
    assert override.execution_policy.timeout_seconds == 45
    assert sibling.execution_policy == config.execution_policy


def test_no_stated_policy_keeps_the_existing_driver_default() -> None:
    """A bot and strategies that never selected a policy still resolve to no override."""

    path = _LIVE_FIXTURES / "bybit-default-policy.json"
    document = json.loads(path.read_text(encoding="utf-8"))

    _validator("live", "v1", "bot-config.schema.json").validate(document)
    config = load_live_run_config(path)

    assert config.execution_policy is None
    assert [strategy.execution_policy for strategy in config.strategies] == [None, None]


def test_the_schema_and_parser_accept_the_same_timeframe_history_map(tmp_path: Path) -> None:
    document = _example_document()
    document["strategies"][0]["informative_timeframes"] = ["4h"]
    document["strategies"][0]["required_history_bars"] = {"1h": 200, "4h": 80}
    _validator("live", "v1", "bot-config.schema.json").validate(document)
    path = tmp_path / "bot.json"
    path.write_text(json.dumps(document), encoding="utf-8")

    requirements = load_live_run_config(path).strategies[0].requirements

    assert dict(requirements.required_history_bars) == {"1h": 200, "4h": 80}


def test_history_stated_in_the_live_block_is_refused_with_where_it_moved(tmp_path: Path) -> None:
    document = _example_document()
    strategy = document["strategies"][0]
    strategy.setdefault("live", {})["required_history_bars"] = strategy.pop("required_history_bars")
    path = tmp_path / "bot.json"
    path.write_text(json.dumps(document), encoding="utf-8")

    assert not _validator("live", "v1", "bot-config.schema.json").is_valid(document)
    with pytest.raises(LiveApplicationError, match="now a strategy setting"):
        load_live_run_config(path)


@pytest.mark.parametrize(
    "budgets",
    [
        {"1h": 200},
        {"1h": 200, "4h": 80, "1d": 40},
    ],
)
def test_runtime_closes_the_history_key_relation_json_schema_cannot_express(
    tmp_path: Path,
    budgets: dict[str, int],
) -> None:
    """Structural schema success never bypasses the pre-connector semantic check."""

    document = _example_document()
    document["strategies"][0]["informative_timeframes"] = ["4h"]
    document["strategies"][0]["required_history_bars"] = budgets
    assert _validator("live", "v1", "bot-config.schema.json").is_valid(document)
    path = tmp_path / "bot.json"
    path.write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(LiveApplicationError):
        load_live_run_config(path)


def test_the_audit_ceiling_is_the_one_its_own_reason_implies() -> None:
    """The bound is derived, so the constants it is derived from must agree.

    They live in three modules and the config loader cannot import two of them
    without a cycle, so it mirrors their values and this test is what holds the
    copies together. Shorten the funding window or lengthen a stand-down
    elsewhere and the published bound silently stops being safe, with nothing
    to say so — the symptom is a funding fee attributed to no trade, which only
    shows up as reported cost being quietly short.
    """

    from ohlryn.application.live.bot_config import (
        _CONGESTION_WINDOW_SECONDS,
        _CONGESTION_WINDOWS_SPENT,
        _FUNDING_EVIDENCE_WINDOW_SECONDS,
        _MAX_ACCOUNT_AUDIT_SECONDS,
    )
    from ohlryn.application.live.runner import (
        _RATE_LIMIT_OBSERVATION_GRACE_WINDOWS,
        _RATE_LIMIT_OBSERVATION_STAND_DOWN,
    )
    from ohlryn.application.live.trade_store import _MAX_FUNDING_EVIDENCE_DISTANCE

    assert _FUNDING_EVIDENCE_WINDOW_SECONDS == _MAX_FUNDING_EVIDENCE_DISTANCE.total_seconds()
    assert _CONGESTION_WINDOW_SECONDS == _RATE_LIMIT_OBSERVATION_STAND_DOWN
    # The counted refusal stands down too, so it is spent even though it is not
    # forgiven.
    assert _CONGESTION_WINDOWS_SPENT == _RATE_LIMIT_OBSERVATION_GRACE_WINDOWS + 1

    spent = _CONGESTION_WINDOWS_SPENT * _CONGESTION_WINDOW_SECONDS

    # The published ceiling is the limit as the tick approaches zero. It is not
    # on its own a safe setting: the audit fires on the first tick at or past
    # each deadline, so a real tick adds one of itself per attempt on top.
    assert _MAX_ACCOUNT_AUDIT_SECONDS + spent == _FUNDING_EVIDENCE_WINDOW_SECONDS


def test_the_widest_audit_gap_counts_the_stand_downs_the_audit_waits_out(tmp_path: Path) -> None:
    """The bound counts a congested spell: the interval plus the minutes stood down.

    The audit is a timer of its own, so nothing else lengthens the gap; what
    does is the venue refusing it for request rate, a minute at a time.
    """

    document = _example_document()
    document["runtime"] = {
        **document["runtime"],
        # Inside the published ceiling, and still too long once a congested
        # spell is counted: 180 + 120 = 300s is the whole budget, 181 is over.
        "account_audit_interval_seconds": 181,
    }
    path = tmp_path / "bot.jsonc"
    path.write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(LiveConfigError) as caught:
        load_live_run_config(path)

    assert "is too long" in str(caught.value)


def test_a_tick_interval_is_refused_by_name(tmp_path: Path) -> None:
    """A document from before the periodic tick was removed is told what to drop."""

    document = _example_document()
    document["runtime"] = {**document["runtime"], "tick_interval_seconds": 5}
    path = tmp_path / "bot.jsonc"
    path.write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(LiveConfigError, match="tick_interval_seconds is no longer supported"):
        load_live_run_config(path)


def test_an_audit_interval_that_would_orphan_funding_fees_is_refused(tmp_path: Path) -> None:
    """A long interval is a plausible answer to rate limits and a wrong one.

    It reads as the fix for the problem the audit's own cadence exists to
    solve, so it has to be refused where the operator can still see why.
    """

    document = _example_document()
    document["runtime"] = {**document["runtime"], "account_audit_interval_seconds": 600}
    path = tmp_path / "bot.jsonc"
    path.write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(LiveConfigError) as caught:
        load_live_run_config(path)

    assert "funding fee belongs to" in str(caught.value)


def test_every_runtime_field_the_schema_publishes_is_one_the_loader_admits() -> None:
    """The schema and the closed-field set have to name the same runtime block.

    They are two lists of the same thing kept in two files, which is a pairing
    that drifts silently in the direction that hurts: a field the schema
    accepts and the loader's closed set omits is refused at load with "a field
    nothing reads", after a validator has just said the document is valid. The
    operator is told their config is both correct and wrong.

    Nothing in this suite enumerated them before, so a field registered in one
    place and not the other would have shipped.
    """

    from ohlryn.application.live.bot_config import _RUNTIME_FIELDS

    schema = json.loads(
        (files("ohlryn.schemas.live.v1") / "bot-config.schema.json").read_text(encoding="utf-8")
    )
    published = set(schema["$defs"]["runtime"]["properties"])

    assert published == set(_RUNTIME_FIELDS)


def test_every_runtime_field_the_loader_admits_reaches_the_settings_it_builds() -> None:
    """A field the loader accepts and never stores is a field nothing reads.

    Some are renamed or flattened on the way through and cannot be matched by
    name, so they are listed with the reason rather than excused silently.
    """

    from dataclasses import fields

    from ohlryn.application.live.bot_config import _RUNTIME_FIELDS, RuntimeSettings

    stored = {field.name for field in fields(RuntimeSettings)}
    reshaped = {
        "directory",  # resolved against the config file, kept as `directory`
        "orders",  # a mode word, stored as the boolean `orders_enabled`
        "plugins",  # flattened to `repository`, `event_sink`, `notifier`
        "safety",  # flattened to the two `*_threshold` fields
        "notifier",  # read with `plugins.notifier` into `telegram`
    }

    assert (set(_RUNTIME_FIELDS) - reshaped) <= stored
    assert reshaped <= set(_RUNTIME_FIELDS), "this list outlived the fields it excuses"


def test_runtime_safety_triggers_are_disabled_until_positive_thresholds_are_stated(
    tmp_path: Path,
) -> None:
    """숨은 기본 threshold는 운영 정책을 엔진 안에 몰래 만든다."""

    document = _example_document()
    document["runtime"] = {
        **document["runtime"],
        "safety": {
            "account_observation_failure_threshold": 3,
            "order_command_refusal_threshold": 2,
        },
    }
    path = tmp_path / "bot.jsonc"
    path.write_text(json.dumps(document), encoding="utf-8")

    configured = load_live_run_config(path)
    defaults = load_live_run_config(_EXAMPLE / "bot.jsonc")

    assert configured.runtime.account_observation_failure_threshold == 3
    assert configured.runtime.order_command_refusal_threshold == 2
    assert defaults.runtime.account_observation_failure_threshold is None
    assert defaults.runtime.order_command_refusal_threshold is None


def test_every_strategy_field_the_bot_schema_publishes_loads_in_both_modes() -> None:
    """봇 문서 하나로 두 모드를 돌린다면, 두 모드가 그 문서를 모두 읽을 수 있어야 한다.

    라이브 전용 필드를 시뮬레이션이 거부하면 저자는 문서를 두 개로 되돌리게 된다.
    필드를 하나 더 열 때 이 목록 갱신을 잊는 것이 그 방식의 실패 지점이므로,
    스키마가 발행하는 것과 엔진이 읽는 것을 직접 대조한다.
    """

    from ohlryn.backtest.engine.assembly import (
        _OPTIONAL_STRATEGY_FIELDS,
        _REQUIRED_STRATEGY_FIELDS,
    )

    published = set(
        _schema("live", "v1", "bot-config.schema.json")["$defs"]["strategy"]["properties"]
    )
    # ``instruments`` is the one authored field the backtest side never sees by
    # that name: ``ohlryn.config`` resolves it into the registry and rewrites
    # the strategy's own ``instrument_ids`` before assembly ever reads the
    # payload, the same way ``calendar`` is read off the strategy but recorded
    # only on the resolved spec.
    accepted = _REQUIRED_STRATEGY_FIELDS | _OPTIONAL_STRATEGY_FIELDS | {"instruments", "live"}

    assert not published - accepted, (
        f"the backtest refuses bot-document strategy fields: {sorted(published - accepted)}"
    )


def _mutations() -> list[tuple[str, dict[str, Any]]]:
    """One broken document per rule, each of which both surfaces must refuse."""

    def mutate(**changes: Any) -> dict[str, Any]:
        document = _example_document()
        document.update(changes)
        return document

    def without(key: str) -> dict[str, Any]:
        document = _example_document()
        del document[key]
        return document

    strategies = _example_document()["strategies"]

    def strategy(**changes: Any) -> dict[str, Any]:
        entry = json.loads(json.dumps(strategies[0]))
        live_fields = {
            "informative_timeframes",
            "instrument_universe",
            "safety_limits",
            "verified_run",
            "stop_loss",
            "take_profit",
            "entry_target",
            "entry_lead_seconds",
            "execution_policy",
        }
        entry.update({key: value for key, value in changes.items() if key not in live_fields})
        entry.setdefault("live", {}).update(
            {key: value for key, value in changes.items() if key in live_fields}
        )
        return mutate(strategies=[entry])

    def dynamic_strategy(**changes: Any) -> dict[str, Any]:
        return strategy(**changes)

    return [
        ("a field nothing reads", mutate(unknown_field="value")),
        ("no runtime directory", mutate(runtime={})),
        ("no venue", without("venue")),
        (
            "a venue field nothing reads",
            mutate(venue={**_example_document()["venue"], "region": "eu"}),
        ),
        (
            "a venue that names no credential variables",
            mutate(
                venue={k: v for k, v in _example_document()["venue"].items() if k != "credentials"}
            ),
        ),
        ("no strategies at all", mutate(strategies=[])),
        ("a strategy with no class", strategy(class_name=None)),
        ("a strategy with no instruments", strategy(instruments=[])),
        (
            "the same instrument twice",
            strategy(instruments=["BTC/USDT:USDT", "BTC/USDT:USDT"]),
        ),
        (
            "an order mode that is neither",
            mutate(runtime={**_example_document()["runtime"], "orders": "maybe"}),
        ),
        (
            "a non-positive automatic safety threshold",
            mutate(
                runtime={
                    **_example_document()["runtime"],
                    "safety": {"account_observation_failure_threshold": 0},
                }
            ),
        ),
        (
            "a strategy field nothing reads",
            strategy(unread_field="value"),
        ),
        (
            "a strategy execution policy with no order override",
            strategy(execution_policy={}),
        ),
        (
            "a strategy execution policy field nothing reads",
            strategy(
                execution_policy={
                    "orders": {"order_type": "MARKET", "timeout_seconds": 60},
                    "retry": True,
                }
            ),
        ),
        (
            "a strategy execution policy with another event order",
            strategy(
                execution_policy={
                    "event_order": "future_event_order_v2",
                    "orders": {"order_type": "MARKET", "timeout_seconds": 60},
                }
            ),
        ),
        (
            "an instrument universe field nothing reads",
            dynamic_strategy(
                instrument_universe={
                    "source": "exchange",
                    "quote": "USDT",
                    "contract": "perpetual",
                    "status": "trading",
                    "refresh_interval_seconds": 300,
                    "pair_universe": "legacy",
                },
            ),
        ),
        (
            "a capital weight of zero",
            strategy(capital_weight=0),
        ),
        (
            "a history map key that is not a timeframe",
            strategy(
                required_history_bars={
                    "hourly": 200,
                }
            ),
        ),
        (
            "an empty history map",
            strategy(required_history_bars={}),
        ),
        ("dividends that are not a list", strategy(dividends="SPY")),
        ("dividends naming a symbol twice", strategy(dividends=["SPY", "SPY"])),
        ("dividends naming no symbol", strategy(dividends=[""])),
        ("dividends naming no ticker", strategy(dividends=["S P Y"])),
        ("dividends naming a path", strategy(dividends=["A/../x"])),
        *(
            (
                f"portfolio limit orders stating {stated}",
                mutate(
                    runtime={**_example_document()["runtime"], "portfolio_limit_orders": stated}
                ),
            )
            for stated in (
                {"offset_steps_bps": []},
                {"offset_steps_bps": [0]},
                {"offset_steps_bps": [10, 10_000]},
                {"offset_steps_bps": ["10"]},
                {"offset_steps_bps": 30},
                {"requote_seconds": 0},
                {"requote_seconds": 1.5},
                # The single offset and the quote count the steps replaced.
                {"offset_bps": 30},
                {"max_quotes": 3},
                {"retry": True},
            )
        ),
    ]


@pytest.mark.parametrize(
    "description, document",
    _mutations(),
    ids=lambda value: value if isinstance(value, str) else "",
)
def test_the_schema_and_the_parser_refuse_the_same_documents(
    description: str, document: dict[str, Any], tmp_path: Path
) -> None:
    """한쪽만 거부하면 에디터가 통과시킨 설정을 명령이 거부한다."""

    validator = _validator("live", "v1", "bot-config.schema.json")
    assert not validator.is_valid(document), f"the schema accepted {description}"

    path = tmp_path / "live.jsonc"
    path.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(LiveApplicationError):
        load_live_run_config(path)


def test_a_resolved_credential_never_appears_in_a_report_or_a_refusal(
    monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """preflight는 무엇을 찾았는지 말하는 명령이라, 값이 새기 가장 쉬운 자리다."""

    from ohlryn.application.live.account import resolve_credentials
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.cli import main

    monkeypatch.setenv("OHLRYN_DEMO_API_KEY", "leak-me-key")
    monkeypatch.setenv("OHLRYN_DEMO_SECRET_KEY", "leak-me-secret")

    venue = load_live_run_config(_EXAMPLE / "bot.jsonc").venue
    credentials = resolve_credentials(venue.credential_envs)

    for secret in credentials.values():
        assert "leak-me" not in repr(secret)
        assert "leak-me" not in str(secret)
    # The document holds names, so printing what it holds cannot print a value.
    assert "leak-me" not in repr(venue)
    assert "leak-me" not in repr(credentials)

    assert main(["live", "doctor", "--config", str(_EXAMPLE / "bot.jsonc")]) == 0
    captured = capsys.readouterr()
    assert "leak-me" not in captured.out
    assert "leak-me" not in captured.err
    # 이름은 말한다. 값은 말하지 않는다.
    assert "OHLRYN_DEMO_API_KEY" in captured.out


def test_a_missing_credential_is_refused_by_name_before_anything_opens(
    monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """배포가 변수를 빠뜨렸으면 첫 인증 실패가 아니라 preflight에서 알아야 한다."""

    monkeypatch.delenv("OHLRYN_DEMO_API_KEY", raising=False)
    monkeypatch.setenv("OHLRYN_DEMO_SECRET_KEY", "demo-secret")

    from ohlryn.cli import main

    assert main(["live", "doctor", "--config", str(_EXAMPLE / "bot.jsonc")]) == 1

    out = capsys.readouterr().out
    assert "OHLRYN_DEMO_API_KEY" in out
    assert "status: error" in out


def test_ohlryn_never_imports_its_consumers(tmp_path: Path) -> None:
    """의존 방향은 소비자 → Ohlryn이다. 반대 방향 import 하나가 공개 엔진을 사설로 만든다."""

    forbidden = ("vector_backtester", "vector")
    offenders: list[str] = []
    for source in sorted((_REPOSITORY / "ohlryn").rglob("*.py")):
        tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            for name in names:
                if name.partition(".")[0] in forbidden:
                    offenders.append(f"{source.relative_to(_REPOSITORY)}: {name}")
    assert not offenders, offenders


def test_only_the_order_gate_hands_a_run_a_write_capable_venue() -> None:
    """능력 경계는 build_venue 하나를 통과해야만 열린다.

    application 레이어의 다른 자리가 connector를 직접 조립해 coordinator에
    넘기면, 그 경로에는 게이트가 없다.
    """

    application = _REPOSITORY / "ohlryn" / "application"
    allowed = {"orders.py", "composition.py"}
    offenders: list[str] = []
    for source in sorted(application.rglob("*.py")):
        if source.name in allowed:
            continue
        text = source.read_text(encoding="utf-8")
        for name in ("BinanceFuturesClient", "BybitFuturesClient"):
            if name in text:
                offenders.append(f"{source.relative_to(_REPOSITORY)}: {name}")
    assert not offenders, offenders


@pytest.mark.parametrize(
    "settings,custom,valid",
    [
        (
            {
                "type": "telegram",
                "token_env": "TOKEN",
                "chat_id_env": "CHAT",
                "server_name_env": "SERVER",
            },
            False,
            True,
        ),
        (
            {
                "type": "telegram",
                "token_env": "TOKEN",
                "chat_id_env": "CHAT",
                "server_name_env": "SERVER",
            },
            True,
            False,
        ),
        (
            {
                "type": "telegram",
                "token_env": "secret-token",
                "chat_id_env": "CHAT",
                "server_name_env": "SERVER",
            },
            False,
            False,
        ),
        (
            {
                "type": "other",
                "token_env": "TOKEN",
                "chat_id_env": "CHAT",
                "server_name_env": "SERVER",
            },
            False,
            False,
        ),
        ({"type": "telegram", "token_env": "TOKEN", "chat_id_env": "CHAT"}, False, False),
        (
            {
                "type": "telegram",
                "token_env": "TOKEN",
                "chat_id_env": "CHAT",
                "server_name_env": "SERVER",
                "token": "secret",
            },
            False,
            False,
        ),
    ],
)
def test_telegram_selection_schema_and_runtime_agree(tmp_path, settings, custom, valid):
    from ohlryn.application.live.bot_config import read_runtime

    document = _example_document()
    document["runtime"]["notifier"] = settings
    if custom:
        document["runtime"]["plugins"] = {"notifier": "custom:factory"}
    assert _validator("live", "v1", "bot-config.schema.json").is_valid(document) == valid
    if valid:
        runtime = read_runtime(document, tmp_path)
        assert runtime.telegram.token_env == "TOKEN"
        assert runtime.notifier is None
    else:
        with pytest.raises(LiveApplicationError):
            read_runtime(document, tmp_path)


def test_a_plugin_refusal_names_what_the_factory_was_called_with() -> None:
    """무엇을 안 받았는지 말하는 대신 무엇으로 불렀는지도 말한다.

    잘못된 signature 가 내는 예외는 완결된 문장이면서 쓸모가 없다 --
    "takes no arguments" 는 받지 *못한* 것만 말하고 건넨 것은 말하지 않는다.
    이 계약에서 건네는 것은 `runtime_directory` 하나이고, 그것을 읽는 사람이
    고칠 수 있는 정보다. 실제로 이 메시지가 없어서 `SilentNotifier` 를
    `runtime.plugins.notifier` 에 적은 문서가 왜 기동에서 죽는지 찾는 데
    시간이 들었다.
    """
    from ohlryn.application.live.errors import LivePluginError
    from ohlryn.application.live.notify import SilentNotifier
    from ohlryn.application.live.plugins import call_plugin

    reference = f"{SilentNotifier.__module__}:{SilentNotifier.__qualname__}"
    with pytest.raises(LivePluginError) as refusal:
        call_plugin(reference, label="live notifier", runtime_directory=Path("/tmp"))

    message = str(refusal.value)
    assert reference in message
    assert "called with runtime_directory" in message


def test_the_stream_safety_net_defaults_to_five_minutes_and_must_be_positive(
    tmp_path: Path,
) -> None:
    document = _example_document()
    path = tmp_path / "bot.jsonc"
    path.write_text(json.dumps(document), encoding="utf-8")
    assert load_live_run_config(path).runtime.stream_safety_net_seconds == 300.0

    for value in (0, -1, True, "300"):
        document["runtime"] = {**document["runtime"], "stream_safety_net_seconds": value}
        path.write_text(json.dumps(document), encoding="utf-8")
        with pytest.raises(LiveConfigError, match="stream_safety_net_seconds"):
            load_live_run_config(path)


def test_portfolio_limit_orders_take_their_defaults_field_by_field(tmp_path: Path) -> None:
    from ohlryn.application.live.bot_config import PortfolioLimitOrders

    document = _example_document()
    path = tmp_path / "bot.jsonc"
    path.write_text(json.dumps(document), encoding="utf-8")
    # Not stated is not the default: whether a venue needs quoting is the venue's to say.
    assert load_live_run_config(path).runtime.portfolio_limit_orders is None

    document["runtime"] = {**document["runtime"], "portfolio_limit_orders": {"requote_seconds": 30}}
    assert _validator("live", "v1", "bot-config.schema.json").is_valid(document)
    path.write_text(json.dumps(document), encoding="utf-8")
    assert load_live_run_config(path).runtime.portfolio_limit_orders == PortfolioLimitOrders(
        offset_steps_bps=(10.0, 30.0, 50.0), requote_seconds=30
    )

    document["runtime"] = {
        **document["runtime"],
        "portfolio_limit_orders": {"offset_steps_bps": [15, 45]},
    }
    path.write_text(json.dumps(document), encoding="utf-8")
    stated = load_live_run_config(path).runtime.portfolio_limit_orders
    assert stated == PortfolioLimitOrders(offset_steps_bps=(15.0, 45.0), requote_seconds=60)
    assert stated.ceiling_bps == 45.0


@pytest.mark.parametrize("steps", [[30, 10], [10, 30, 30], [10, True]])
def test_portfolio_limit_steps_must_widen(tmp_path: Path, steps) -> None:
    """What the schema cannot say: a ladder that does not widen is not a ladder."""

    document = _example_document()
    document["runtime"] = {
        **document["runtime"],
        "portfolio_limit_orders": {"offset_steps_bps": steps},
    }
    path = tmp_path / "bot.jsonc"
    path.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(LiveConfigError, match="offset_steps_bps must be a non-empty list"):
        load_live_run_config(path)


def test_a_strategys_dividends_load_in_both_modes(tmp_path: Path) -> None:
    from ohlryn.config import load_backtest_spec

    document = _example_document()
    document["strategies"][0]["dividends"] = ["SPY"]
    assert _validator("live", "v1", "bot-config.schema.json").is_valid(document)
    path = tmp_path / "bot.jsonc"
    path.write_text(json.dumps(document), encoding="utf-8")

    (strategy,) = load_live_run_config(path).strategies
    assert strategy.requirements.dividends == ("SPY",)
    load_backtest_spec(json.dumps(document))
