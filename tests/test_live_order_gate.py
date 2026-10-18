"""The gate in front of an order write, proved at the boundary itself.

The runner also refuses to route an order command on a read-only run, and that
belt is worth having -- but a test that only exercises the runner cannot tell a
capability boundary from a well-behaved caller. So these ask the boundary
directly: what does the object the run holds do when it is asked to write, and
what does the gate decide for each combination of the three things that have to
agree.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from _bot_configs import demo_venue_class, with_strategy, write_bot

from ohlryn.application.live.composition import compose_live_run
from ohlryn.application.live.config import load_live_run_config
from ohlryn.application.live.errors import LiveConfigError, OrdersNotEnabledError
from ohlryn.application.live.orders import OrderAuthorization, decide_order_gate
from ohlryn.cli import main

_EXAMPLE = Path(__file__).parents[1] / "examples" / "live-walkthrough"
_DIGEST = "b" * 64


pytestmark = pytest.mark.usefixtures("demo_credentials")


def _gate(*, config: bool, verified: bool) -> object:
    return decide_order_gate(
        account_id="demo", mode="enabled" if config else "disabled", verified=verified
    )


def test_neither_gate_alone_opens_the_order_path() -> None:
    """둘 중 하나만으로는 어떤 조합이어도 열리지 않는다.

    이 표가 없으면 「관문 둘」은 우연히 둘인 상태가 된다. 한 관문의 판정을
    지워도 나머지가 늘 함께 참인 테스트만 있으면 아무것도 깨지지 않기 때문이다.

    셋에서 둘이 된 것은 하나가 사라졌기 때문이 아니라, 사라진 하나가 의도의
    사본이었기 때문이다. 배포된 봇은 한 번 쓰인 유닛 파일이 띄우므로 매번
    타이핑하는 플래그는 그 파일에 살았고, 항상 만족되는 관문은 의례다.
    """

    assert not _gate(config=False, verified=False).orders_enabled
    assert not _gate(config=True, verified=False).orders_enabled
    assert not _gate(config=False, verified=True).orders_enabled

    # 무엇이 닫았는지도 말한다. 이유를 보지 않으면 관문 하나를 지워도 다른
    # 관문이 늘 함께 닫혀 있어 표가 통과해 버린다.
    unverified = _gate(config=True, verified=False)
    assert unverified.reasons == ("no strategy was held against the run that verified it",)
    assert _gate(config=False, verified=False).reasons == (
        "config states runtime.orders 'disabled'",
        "no strategy was held against the run that verified it",
    )

    opened = _gate(config=True, verified=True)
    assert opened.orders_enabled
    assert opened.reasons == ()
    assert isinstance(opened.authorization, OrderAuthorization)


def test_an_authorization_cannot_be_built_outside_the_gate() -> None:
    """능력의 증거를 아무 데서나 만들 수 있으면 그것은 증거가 아니다."""

    with pytest.raises(TypeError, match="decide_order_gate"):
        OrderAuthorization(account_id="demo")


def test_composition_refuses_strategy_sizing_above_the_account_ceiling(tmp_path: Path) -> None:
    """The bot-wide account limit is a hard ceiling on resolved strategy sizing."""

    document = with_strategy(strategy_params={"custom_leverage": 20})
    document["account"]["margin"]["max_leverage"] = 10
    config = write_bot(tmp_path, document)

    with pytest.raises(
        LiveConfigError,
        match=r"strategy 'demo-momentum'.*resolved sizing leverage 20.*account ceiling 10",
    ):
        compose_live_run(load_live_run_config(config))


@pytest.mark.parametrize("ceiling", [20, None])
def test_composition_accepts_strategy_sizing_at_the_ceiling_or_without_one(
    tmp_path: Path, ceiling: int | None
) -> None:
    document = with_strategy(strategy_params={"custom_leverage": 20})
    document["account"]["margin"]["max_leverage"] = ceiling

    composition = compose_live_run(load_live_run_config(write_bot(tmp_path, document)))

    assert composition.strategies[0].sizing_leverage == 20


def test_a_venue_ceiling_applies_when_the_operator_states_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """현금 계좌에서 운영자가 상한을 안 적어도 검사가 사라지지 않는다."""

    monkeypatch.setattr(demo_venue_class(monkeypatch), "MAX_ACCOUNT_LEVERAGE", 1)
    document = with_strategy(strategy_params={"custom_leverage": 3})
    document["account"]["margin"]["max_leverage"] = None

    # 이전에는 상한이 config 에만 있어서, 적지 않으면 아무도 검사하지 않았다.
    with pytest.raises(
        LiveConfigError,
        match=r"resolved sizing leverage 3.*account ceiling 1",
    ):
        compose_live_run(load_live_run_config(write_bot(tmp_path, document)))


def test_a_strategy_within_the_venue_ceiling_still_assembles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(demo_venue_class(monkeypatch), "MAX_ACCOUNT_LEVERAGE", 1)
    document = with_strategy(strategy_params={"custom_leverage": 1})
    document["account"]["margin"]["max_leverage"] = None

    composition = compose_live_run(load_live_run_config(write_bot(tmp_path, document)))

    assert composition.strategies[0].sizing_leverage == 1


def test_a_config_asking_for_more_than_the_venue_allows_is_a_contradiction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """3 을 1 로 조용히 조이지 않는다 -- 운영자의 오해가 그대로 남는다."""

    monkeypatch.setattr(demo_venue_class(monkeypatch), "MAX_ACCOUNT_LEVERAGE", 1)
    document = with_strategy(strategy_params={"custom_leverage": 1})
    document["account"]["margin"]["max_leverage"] = 3

    with pytest.raises(
        LiveConfigError,
        match=r"account ceiling 3.*venue allows \(1\)",
    ):
        compose_live_run(load_live_run_config(write_bot(tmp_path, document)))


def test_a_config_may_tighten_what_the_venue_allows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(demo_venue_class(monkeypatch), "MAX_ACCOUNT_LEVERAGE", 10)
    document = with_strategy(strategy_params={"custom_leverage": 20})
    document["account"]["margin"]["max_leverage"] = 5

    with pytest.raises(LiveConfigError, match=r"account ceiling 5"):
        compose_live_run(load_live_run_config(write_bot(tmp_path, document)))


def test_a_venue_stating_no_ceiling_leaves_the_existing_judgement_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """크립토 venue 는 계좌 상한을 선언하지 않는다 -- 기존 판정이 그대로다."""

    assert demo_venue_class(monkeypatch).MAX_ACCOUNT_LEVERAGE is None
    document = with_strategy(strategy_params={"custom_leverage": 20})
    document["account"]["margin"]["max_leverage"] = None

    composition = compose_live_run(load_live_run_config(write_bot(tmp_path, document)))

    assert composition.strategies[0].sizing_leverage == 20


def test_a_venue_that_cannot_short_does_not_refuse_a_strategy_that_declares_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """can_short 는 기본값이 참이라, 선언으로 막으면 숏을 안 쓰는 전략까지 막힌다."""

    monkeypatch.setattr(demo_venue_class(monkeypatch), "SHORT_SELLING_SUPPORTED", False)

    composition = compose_live_run(load_live_run_config(write_bot(tmp_path)))

    assert composition.strategies


def test_doctor_refuses_strategy_sizing_above_the_account_ceiling(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    document = with_strategy(strategy_params={"custom_leverage": 20})
    document["account"]["margin"]["max_leverage"] = 10
    config = write_bot(tmp_path, document)

    assert main(["live", "doctor", "--config", str(config)]) == 1
    assert (
        "strategy 'demo-momentum' resolved sizing leverage 20.0 above account ceiling 10.0"
        in capsys.readouterr().out
    )


def test_composition_refuses_instrument_sizing_above_the_account_ceiling(
    tmp_path: Path,
) -> None:
    instrument_id = "BTC/USDT:USDT"
    document = with_strategy(
        strategy_params={"custom_leverage": 5},
        pair_params={instrument_id: {"custom_leverage": 20}},
    )
    document["account"]["margin"]["max_leverage"] = 10
    config = write_bot(tmp_path, document)

    with pytest.raises(
        LiveConfigError,
        match=(
            r"strategy 'demo-momentum'.*instrument 'BTC/USDT:USDT'.*"
            r"resolved sizing leverage 20.*account ceiling 10"
        ),
    ):
        compose_live_run(load_live_run_config(config))


@pytest.mark.parametrize(
    ("ceiling", "instrument_leverage"),
    [(10, 10), (10, 8), (None, 20)],
)
def test_composition_accepts_configured_instrument_sizing_within_or_without_a_ceiling(
    tmp_path: Path, ceiling: int | None, instrument_leverage: int
) -> None:
    instrument_id = "BTC/USDT:USDT"
    document = with_strategy(
        strategy_params={"custom_leverage": 5},
        pair_params={instrument_id: {"custom_leverage": instrument_leverage}},
    )
    document["account"]["margin"]["max_leverage"] = ceiling

    composition = compose_live_run(load_live_run_config(write_bot(tmp_path, document)))

    assert composition.strategies[0].sizing_leverage_for(instrument_id) == instrument_leverage


def test_composition_checks_configured_overrides_before_dynamic_universe_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    instrument_id = "ETH/USDT:USDT"
    document = with_strategy(
        strategy_params={"custom_leverage": 5},
        pair_params={instrument_id: {"custom_leverage": 20}},
    )
    document["strategies"][0]["live"]["instrument_universe"] = {
        "source": "exchange",
        "quote": "USDT",
        "contract": "perpetual",
        "status": "trading",
        "refresh_interval_seconds": 300,
    }
    document["account"]["margin"]["max_leverage"] = 10
    monkeypatch.setattr(demo_venue_class(monkeypatch), "INSTRUMENT_CATALOG_SUPPORTED", True)

    with pytest.raises(
        LiveConfigError,
        match=r"instrument 'ETH/USDT:USDT'.*sizing leverage 20.*account ceiling 10",
    ):
        compose_live_run(load_live_run_config(write_bot(tmp_path, document)))


async def test_a_read_only_run_is_handed_a_venue_that_cannot_write() -> None:
    """실행이 쥔 객체 자체가 쓰기를 못 해야 한다.

    runner가 주문 명령을 라우팅하지 않는다는 사실만으로는, 능력 경계와
    「행실 바른 호출자」를 구분할 수 없다.
    """

    composition = compose_live_run(load_live_run_config(_EXAMPLE / "bot.jsonc"))

    assert not composition.gate.orders_enabled
    with pytest.raises(OrdersNotEnabledError):
        await composition.venue.create_order("BTC/USDT:USDT", "buy", "market", 0.01)
    with pytest.raises(OrdersNotEnabledError):
        await composition.venue.cancel_all_open_orders("BTC/USDT:USDT")
    # 읽기는 그대로다. 거부는 능력의 부재이지 연결의 부재가 아니다.
    assert await composition.venue.get_current_price("BTC/USDT:USDT") == 100.0


class _ProbingHandler:
    """Tries to write straight at the venue it was handed, and records what happened.

    Constructed here rather than loaded from a config, because a config cannot
    name a tick handler: the only thing it can name is a strategy, and a
    strategy never sees a venue at all. What is under test is the runner's own
    promise -- that whatever it drives is handed the read-only view.
    """

    strategy_id = "probe"

    def __init__(self, symbol: str) -> None:
        self.symbol = symbol
        self.outcome: str | None = None

    async def start(self, context) -> None:
        return None

    async def on_candle_close(self, context) -> tuple:
        try:
            await context.market.create_order(self.symbol, "buy", "market", 0.01)
        except Exception as error:
            self.outcome = type(error).__name__
        else:
            self.outcome = "accepted"
        return ()

    async def stop(self) -> None:
        return None


def test_even_an_authorized_run_hands_what_it_drives_a_read_only_venue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """주문이 열린 실행에서도 구동 대상은 직접 쓸 수 없다.

    주문 식별과 누적 체결 워터마크는 coordinator의 것이다. 직접 쓰면 화해되지
    않는 두 번째 장부가 생긴다.
    """

    import asyncio
    import dataclasses

    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.live import SystemClock

    composition = _authorized_composition(tmp_path)
    probe = _ProbingHandler("BTC/USDT:USDT")

    application = LiveApplication(
        dataclasses.replace(composition, strategies=(probe,)), clock=SystemClock()
    )
    summary = asyncio.run(application.run(rounds=1))

    assert composition.gate.orders_enabled
    assert summary.tasks >= 1
    assert probe.outcome == "OrdersNotEnabledError"


def _authorized_composition(
    tmp_path: Path,
    *,
    strategy_execution_policy: dict | None = None,
    build_attestation: dict | None = None,
    workspace_layout: str = "nested",
):
    """One composition whose order path is open, from one document.

    Authorized means both gates agreed: the document asks for orders, and the
    strategy still matches the run named as verifying it. So a run artifact is
    written here too -- attesting the very class this workspace holds, which is
    what the binding compares against.
    """

    from ohlryn import __version__
    from ohlryn.application.live.fingerprints import resolve_fingerprints

    workspace = tmp_path / "workspace"
    strategies_dir = workspace if workspace_layout == "direct" else workspace / "strategies"
    strategies_dir.mkdir(parents=True, exist_ok=True)
    (strategies_dir / "probe.py").write_text(
        "from ohlryn.strategy import IStrategy\n\n\n"
        "class Probe(IStrategy):\n"
        "    can_short = False\n\n"
        "    async def calculate_indicators(self, pair, dataframe):\n"
        "        return dataframe\n\n"
        "    async def calculate_entry_trend(self, pair, dataframe):\n"
        "        return dataframe\n\n"
        "    async def calculate_exit_trend(self, pair, dataframe):\n"
        "        return dataframe\n",
        encoding="utf-8",
    )
    (workspace / "probe_venue.py").write_text(
        (_EXAMPLE / "workspace" / "demo_venue.py").read_text(encoding="utf-8"), encoding="utf-8"
    )

    run = tmp_path / "runs" / "verified"
    document = with_strategy(id="probe", class_name="Probe", strategy_params={})
    document["workspace"] = {
        "source": "external",
        "path": str(workspace),
        "layout": workspace_layout,
    }
    document["venue"] = {**document["venue"], "connector": "probe_venue:make_connector"}
    document["runtime"] = {**document["runtime"], "orders": "enabled"}
    document["strategies"][0]["live"]["verified_run"] = str(run)
    if strategy_execution_policy is not None:
        document["strategies"][0]["live"]["execution_policy"] = strategy_execution_policy
    config = write_bot(tmp_path, document)

    # The manifest that run would have written, attesting this very class. A
    # resolved backtest spec records ``instrument_ids``, not the raw document's
    # own ``instruments`` -- the same substitution ``ohlryn.config`` makes.
    resolved = load_live_run_config(config)
    attested = resolve_fingerprints(
        resolved.strategies[0], resolved.workspace, workspace_layout=workspace_layout
    )
    attested_strategy = dict(document["strategies"][0])
    attested_strategy.pop("live", None)
    attested_strategy["instrument_ids"] = attested_strategy.pop("instruments")
    run.mkdir(parents=True, exist_ok=True)
    (run / "manifest.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "run_id": "verified",
                "engine_version": __version__,
                "strategy_fingerprints": {"probe": attested.source_only},
                "spec": {"strategies": [attested_strategy]},
                **({"build_attestation": build_attestation} if build_attestation else {}),
            }
        ),
        encoding="utf-8",
    )
    return compose_live_run(load_live_run_config(config))


def test_direct_workspace_uses_the_same_source_for_live_and_verification(tmp_path):
    assert _authorized_composition(tmp_path, workspace_layout="direct").gate.orders_enabled


def test_verified_run_accepts_valid_historical_source_metadata(tmp_path: Path) -> None:
    composition = _authorized_composition(tmp_path)
    path = composition.config.config_path
    document = json.loads(path.read_text())
    document["strategies"][0]["data"] = {"exchange": " bybit "}
    path.write_text(json.dumps(document))
    manifest_path = tmp_path / "runs" / "verified" / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["spec"]["strategies"][0]["data"] = {"exchange": "bybit"}
    manifest_path.write_text(json.dumps(manifest))

    resolved = load_live_run_config(path)
    assert resolved.strategies[0].historical_data_exchange == "bybit"
    assert compose_live_run(resolved).gate.orders_enabled

    manifest["spec"]["strategies"][0]["data"] = {}
    manifest_path.write_text(json.dumps(manifest))
    from ohlryn.application.live.errors import LiveVerificationError

    with pytest.raises(LiveVerificationError, match="data must contain only exchange"):
        compose_live_run(resolved)


def test_verified_identity_includes_resolved_strategy_and_pair_parameters(tmp_path: Path) -> None:
    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.errors import LiveVerificationError

    composition = _authorized_composition(tmp_path)
    path = composition.config.config_path
    document = json.loads(path.read_text(encoding="utf-8"))
    document["strategies"][0]["pair_params"] = {"BTC/USDT:USDT": {"custom_leverage": 2}}
    path.write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(LiveVerificationError, match="resolved parameters"):
        compose_live_run(load_live_run_config(path))


def test_live_order_policy_is_not_part_of_the_backtest_attestation(tmp_path: Path) -> None:
    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config

    composition = _authorized_composition(
        tmp_path,
        strategy_execution_policy={"orders": {"order_type": "MARKET", "timeout_seconds": 60}},
    )
    path = composition.config.config_path
    document = json.loads(path.read_text(encoding="utf-8"))
    document["strategies"][0]["live"]["execution_policy"]["orders"]["timeout_seconds"] = 30
    path.write_text(json.dumps(document), encoding="utf-8")

    assert compose_live_run(load_live_run_config(path)).gate.orders_enabled


@pytest.mark.parametrize(
    ("change", "refused"),
    [
        ({"calendar": "cme_globex"}, True),
        ({"data_requirements": {"primary_timeframe": "4h", "required_history_bars": 200}}, True),
        ({"data_requirements": {"primary_timeframe": "1h", "required_history_bars": 400}}, True),
        (
            {
                "data_requirements": {
                    "primary_timeframe": "1h",
                    "informative_timeframes": ["4h"],
                    "required_history_bars": 200,
                }
            },
            True,
        ),
    ],
    ids=["calendar", "primary-timeframe", "history", "informative-timeframe"],
)
def test_backtest_attestation_covers_calendar_and_all_data_requirements(
    tmp_path: Path, change: dict, refused: bool
) -> None:
    from ohlryn.application.live.errors import LiveVerificationError

    composition = _authorized_composition(tmp_path)
    path = composition.config.config_path
    document = json.loads(path.read_text())
    requirements = change.pop("data_requirements", None)
    document["strategies"][0].update(change)
    if requirements is not None:
        document["strategies"][0]["timeframe"] = requirements["primary_timeframe"]
        document["strategies"][0]["required_history_bars"] = requirements["required_history_bars"]
        document["strategies"][0]["informative_timeframes"] = requirements.get(
            "informative_timeframes", []
        )
    path.write_text(json.dumps(document))

    if refused:
        with pytest.raises(LiveVerificationError, match="data requirements or calendar"):
            compose_live_run(load_live_run_config(path))
    else:
        assert compose_live_run(load_live_run_config(path)).gate.orders_enabled


def test_a_legacy_run_requires_reverification_after_data_contract_migration(tmp_path: Path) -> None:
    from ohlryn.application.live.errors import LiveVerificationError

    composition = _authorized_composition(tmp_path)
    path = tmp_path / "runs" / "verified" / "manifest.json"
    manifest = json.loads(path.read_text())
    (entry,) = manifest["spec"]["strategies"]
    entry["live"] = {"required_history_bars": entry.pop("required_history_bars")}
    path.write_text(json.dumps(manifest))

    with pytest.raises(LiveVerificationError, match="back-test this bot document again"):
        compose_live_run(composition.config)


_INFORMATIVE = ["4h", "1d"]
_HISTORY_MAP = {"1h": 6000, "4h": 150, "1d": 80}


def _with_informative_history(tmp_path: Path, budget: int | dict[str, int]):
    """An authorized run and bot declaring identical common informative inputs."""

    composition = _authorized_composition(tmp_path)
    path = composition.config.config_path
    document = json.loads(path.read_text())
    document["strategies"][0]["required_history_bars"] = budget
    document["strategies"][0]["informative_timeframes"] = _INFORMATIVE
    path.write_text(json.dumps(document))
    manifest_path = tmp_path / "runs" / "verified" / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    (entry,) = manifest["spec"]["strategies"]
    entry["required_history_bars"] = budget
    entry["informative_timeframes"] = _INFORMATIVE
    manifest_path.write_text(json.dumps(manifest))
    return path, manifest_path


def test_a_timeframe_map_budget_resolves_against_the_live_informative_series(
    tmp_path: Path,
) -> None:
    path, _ = _with_informative_history(tmp_path, _HISTORY_MAP)

    assert compose_live_run(load_live_run_config(path)).gate.orders_enabled


def test_a_scalar_budget_with_informative_series_still_verifies(tmp_path: Path) -> None:
    path, _ = _with_informative_history(tmp_path, 1000)

    assert compose_live_run(load_live_run_config(path)).gate.orders_enabled


def test_a_timeframe_map_run_is_still_refused_when_a_compared_setting_differs(
    tmp_path: Path,
) -> None:
    from ohlryn.application.live.errors import LiveVerificationError

    path, manifest_path = _with_informative_history(tmp_path, _HISTORY_MAP)
    manifest = json.loads(manifest_path.read_text())
    (entry,) = manifest["spec"]["strategies"]
    entry["strategy_params"] = {**entry["strategy_params"], "lookback": 21}
    manifest_path.write_text(json.dumps(manifest))

    with pytest.raises(LiveVerificationError, match="resolved parameters"):
        compose_live_run(load_live_run_config(path))


def test_orders_require_a_manifest_with_strategy_settings(tmp_path: Path) -> None:
    from ohlryn.application.live.errors import LiveVerificationError

    composition = _authorized_composition(tmp_path)
    path = tmp_path / "runs" / "verified" / "manifest.json"
    manifest = json.loads(path.read_text())
    del manifest["spec"]
    path.write_text(json.dumps(manifest))

    with pytest.raises(LiveVerificationError, match="resolved spec.*back-test"):
        compose_live_run(composition.config)


def test_orders_accept_equivalent_history_and_calendar_defaults(tmp_path: Path) -> None:
    composition = _authorized_composition(tmp_path)
    path = composition.config.config_path
    document = json.loads(path.read_text())
    strategy = document["strategies"][0]
    del strategy["calendar"]  # implicit always_open
    strategy["required_history_bars"] = {"1h": 200}
    path.write_text(json.dumps(document))

    assert compose_live_run(load_live_run_config(path)).gate.orders_enabled


_MALFORMED_VENUE = '''
"""A connector whose declaration means nothing, which is a fault in the connector."""

import sys, os
sys.path.insert(0, os.environ["OHLRYN_TEST_EXAMPLE_WORKSPACE"])
from demo_venue import DemoVenue


class MalformedVenue(DemoVenue):
    __DECLARATION__ = __VALUE__


def make_connector(**credentials):
    return MalformedVenue(**credentials)
'''


@pytest.mark.parametrize(
    ("constant", "value"),
    [
        # Read by `missing_credentials`, which runs before every other read --
        # so it wins the race whenever two declarations are wrong, and its raise
        # sat outside every handler.
        ("REQUIRED_CREDENTIALS", "app_key"),
        ("MAX_ACCOUNT_LEVERAGE", "1"),
        ("MARGIN_SUPPORTED", "yes"),
    ],
)
def test_a_declaration_that_means_nothing_names_the_connector_rather_than_crashing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, constant: str, value: object
) -> None:
    """`MAX_ACCOUNT_LEVERAGE = "1"` is truthy, and truthy used to mean a ceiling.

    Refusing it is right. Refusing it as a bare `TypeError` is not: neither the
    `doctor` nor the `run` boundary catches that, so it reaches an operator as a
    traceback -- which says Ohlryn is broken rather than that their connector
    is. This codebase already wraps connector faults in `LivePluginError`.
    """

    from _bot_configs import BOT

    from ohlryn.application.live.errors import LivePluginError
    from ohlryn.live.exchange.declarations import VenueDeclarationError

    workspace = tmp_path / "workspace"
    (workspace / "strategies").mkdir(parents=True, exist_ok=True)
    example = Path(BOT["workspace"]["path"])
    (workspace / "demo_venue.py").write_text(
        (example / "demo_venue.py").read_text(encoding="utf-8"), encoding="utf-8"
    )
    for strategy in (example / "strategies").glob("*.py"):
        (workspace / "strategies" / strategy.name).write_text(
            strategy.read_text(encoding="utf-8"), encoding="utf-8"
        )
    # A module per case: `sys.modules` caches by name, so one shared
    # `malformed_venue` would hand every parameter the first one's declaration
    # and two of the three would pass on the wrong venue.
    module = f"malformed_{constant.lower()}"
    (workspace / f"{module}.py").write_text(
        _MALFORMED_VENUE.replace("__DECLARATION__", constant).replace("__VALUE__", repr(value)),
        encoding="utf-8",
    )
    monkeypatch.setenv("OHLRYN_TEST_EXAMPLE_WORKSPACE", str(example))

    document = with_strategy()
    document["workspace"] = {"source": "external", "path": str(workspace)}
    document["venue"] = {**document["venue"], "connector": f"{module}:make_connector"}

    with pytest.raises(LivePluginError) as caught:
        compose_live_run(load_live_run_config(write_bot(tmp_path, document)))

    assert f"{module}:make_connector" in str(caught.value)
    assert constant in str(caught.value)
    # The chain survives. `from None` would leave the sentence and delete every
    # trace of which read produced it, which matters most for the declaration
    # read first, since it wins whenever two are wrong.
    assert isinstance(caught.value.__cause__, VenueDeclarationError), (
        "the refusal discarded what caused it"
    )


_CRASHING_VENUE = '''
"""A connector whose own property crashes -- a different fault from a bad declaration."""

import os
import sys

sys.path.insert(0, os.environ["OHLRYN_TEST_EXAMPLE_WORKSPACE"])
from demo_venue import DemoVenue


class CrashingVenue(DemoVenue):
    @property
    def MAX_ACCOUNT_LEVERAGE(self):
        return None / 1


def make_connector(**credentials):
    return CrashingVenue(**credentials)
'''


def test_a_connectors_own_crash_keeps_its_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Composition catches the refusals this codebase wrote, not every `TypeError`.

    A connector's property raising on its own is a crash whose traceback is the
    only evidence of where it came from. Spliced into "live connector 'x'
    declares unsupported operand type(s) for /", that evidence is gone and the
    sentence blames a declaration the connector never made.
    """

    from _bot_configs import BOT

    from ohlryn.live.exchange.declarations import VenueDeclarationError

    workspace = tmp_path / "workspace"
    (workspace / "strategies").mkdir(parents=True, exist_ok=True)
    example = Path(BOT["workspace"]["path"])
    (workspace / "demo_venue.py").write_text(
        (example / "demo_venue.py").read_text(encoding="utf-8"), encoding="utf-8"
    )
    for strategy in (example / "strategies").glob("*.py"):
        (workspace / "strategies" / strategy.name).write_text(
            strategy.read_text(encoding="utf-8"), encoding="utf-8"
        )
    (workspace / "crashing_venue.py").write_text(_CRASHING_VENUE, encoding="utf-8")
    monkeypatch.setenv("OHLRYN_TEST_EXAMPLE_WORKSPACE", str(example))

    document = with_strategy()
    document["workspace"] = {"source": "external", "path": str(workspace)}
    document["venue"] = {**document["venue"], "connector": "crashing_venue:make_connector"}

    with pytest.raises(TypeError) as caught:
        compose_live_run(load_live_run_config(write_bot(tmp_path, document)))

    assert not isinstance(caught.value, VenueDeclarationError)
    assert "declares" not in str(caught.value), (
        "a connector's own crash was reported as a declaration it never made"
    )


def test_external_backend_artifact_without_candidate_evidence_cannot_verify_live(
    tmp_path: Path,
) -> None:
    from ohlryn.application.live.errors import LiveVerificationError
    from ohlryn.application.live.verified import require_verified

    composition = _authorized_composition(tmp_path)
    assert composition.gate.orders_enabled
    path = tmp_path / "runs" / "verified" / "manifest.json"
    manifest = json.loads(path.read_text())
    manifest["backend"] = {"name": "test.native", "version": "1"}
    path.write_text(json.dumps(manifest))
    # Keep every source/settings fingerprint identical: backend alone must close it.
    config = load_live_run_config(tmp_path / "bot.jsonc")
    with pytest.raises(LiveVerificationError, match="external backend and no sealed candidate"):
        require_verified(config.strategies, config.workspace)


_CAPSULE_DIGEST = "c" * 64
_GIT_REF = "a" * 40
_WHEEL_SHA256 = "d" * 64


def _set_build_attestation_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OHLRYN_RUNTIME_CAPSULE_DIGEST", _CAPSULE_DIGEST)
    monkeypatch.setenv("OHLRYN_RUNTIME_GIT_REF", _GIT_REF)
    monkeypatch.setenv("OHLRYN_RUNTIME_WHEEL_SHA256", _WHEEL_SHA256)


def test_a_run_with_a_matching_build_attestation_verifies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run built inside a capsule is held to that exact build, and it can match."""

    _set_build_attestation_env(monkeypatch)
    composition = _authorized_composition(
        tmp_path,
        build_attestation={
            "capsule_digest": _CAPSULE_DIGEST,
            "git_ref": _GIT_REF,
            "wheel_sha256": _WHEEL_SHA256,
        },
    )
    assert composition.gate.orders_enabled


def test_a_different_exact_build_is_refused_even_with_the_same_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gap Q2 closes: the same package version tag, a different real build."""
    from ohlryn.application.live.errors import LiveVerificationError
    from ohlryn.application.live.verified import require_verified

    _set_build_attestation_env(monkeypatch)
    composition = _authorized_composition(
        tmp_path,
        build_attestation={
            "capsule_digest": _CAPSULE_DIGEST,
            "git_ref": _GIT_REF,
            "wheel_sha256": _WHEEL_SHA256,
        },
    )
    assert composition.gate.orders_enabled
    path = tmp_path / "runs" / "verified" / "manifest.json"
    manifest = json.loads(path.read_text())
    manifest["build_attestation"]["capsule_digest"] = "e" * 64
    path.write_text(json.dumps(manifest))
    config = load_live_run_config(tmp_path / "bot.jsonc")
    with pytest.raises(LiveVerificationError, match="different exact build"):
        require_verified(config.strategies, config.workspace)


def test_an_attested_run_refuses_a_process_outside_any_capsule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run demanding exact-build proof cannot be waved through by a bare process."""
    from ohlryn.application.live.errors import LiveVerificationError
    from ohlryn.application.live.verified import require_verified

    _set_build_attestation_env(monkeypatch)
    composition = _authorized_composition(
        tmp_path,
        build_attestation={
            "capsule_digest": _CAPSULE_DIGEST,
            "git_ref": _GIT_REF,
            "wheel_sha256": _WHEEL_SHA256,
        },
    )
    assert composition.gate.orders_enabled
    monkeypatch.delenv("OHLRYN_RUNTIME_CAPSULE_DIGEST", raising=False)
    monkeypatch.delenv("OHLRYN_RUNTIME_GIT_REF", raising=False)
    monkeypatch.delenv("OHLRYN_RUNTIME_WHEEL_SHA256", raising=False)
    config = load_live_run_config(tmp_path / "bot.jsonc")
    with pytest.raises(LiveVerificationError, match="not running inside a materialized capsule"):
        require_verified(config.strategies, config.workspace)


def test_an_attested_run_refuses_a_process_with_a_partial_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A half-set launcher environment must not escape as the gate's own error type."""
    from ohlryn.application.live.errors import LiveVerificationError
    from ohlryn.application.live.verified import require_verified

    _set_build_attestation_env(monkeypatch)
    composition = _authorized_composition(
        tmp_path,
        build_attestation={
            "capsule_digest": _CAPSULE_DIGEST,
            "git_ref": _GIT_REF,
            "wheel_sha256": _WHEEL_SHA256,
        },
    )
    assert composition.gate.orders_enabled
    monkeypatch.delenv("OHLRYN_RUNTIME_CAPSULE_DIGEST", raising=False)
    config = load_live_run_config(tmp_path / "bot.jsonc")
    with pytest.raises(LiveVerificationError, match="environment is invalid"):
        require_verified(config.strategies, config.workspace)


def test_a_malformed_build_attestation_is_refused(tmp_path: Path) -> None:
    from ohlryn.application.live.errors import LiveVerificationError
    from ohlryn.application.live.verified import require_verified

    _authorized_composition(tmp_path)
    path = tmp_path / "runs" / "verified" / "manifest.json"
    manifest = json.loads(path.read_text())
    manifest["build_attestation"] = {"capsule_digest": _CAPSULE_DIGEST}
    path.write_text(json.dumps(manifest))
    config = load_live_run_config(tmp_path / "bot.jsonc")
    with pytest.raises(LiveVerificationError, match="invalid build attestation"):
        require_verified(config.strategies, config.workspace)


def test_an_explicit_null_build_attestation_is_refused_not_waved_through(
    tmp_path: Path,
) -> None:
    """A present but null key is a malformed manifest, not "no attestation"."""
    from ohlryn.application.live.errors import LiveVerificationError
    from ohlryn.application.live.verified import require_verified

    _authorized_composition(tmp_path)
    path = tmp_path / "runs" / "verified" / "manifest.json"
    manifest = json.loads(path.read_text())
    manifest["build_attestation"] = None
    path.write_text(json.dumps(manifest))
    config = load_live_run_config(tmp_path / "bot.jsonc")
    with pytest.raises(LiveVerificationError, match="invalid build attestation"):
        require_verified(config.strategies, config.workspace)


def test_a_matching_build_attestation_does_not_waive_the_version_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gate this closes: attestation must add to the version check, not replace it."""
    from ohlryn.application.live.errors import LiveVerificationError
    from ohlryn.application.live.verified import require_verified

    _set_build_attestation_env(monkeypatch)
    composition = _authorized_composition(
        tmp_path,
        build_attestation={
            "capsule_digest": _CAPSULE_DIGEST,
            "git_ref": _GIT_REF,
            "wheel_sha256": _WHEEL_SHA256,
        },
    )
    assert composition.gate.orders_enabled
    path = tmp_path / "runs" / "verified" / "manifest.json"
    manifest = json.loads(path.read_text())
    manifest["engine_version"] = "0.0.0-other"
    path.write_text(json.dumps(manifest))
    config = load_live_run_config(tmp_path / "bot.jsonc")
    with pytest.raises(LiveVerificationError, match="was verified by Ohlryn"):
        require_verified(config.strategies, config.workspace)


def test_a_run_without_a_build_attestation_still_falls_back_to_the_version_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Compatibility mode is not bricked by a process that happens to run in a capsule."""

    _set_build_attestation_env(monkeypatch)
    composition = _authorized_composition(tmp_path)
    assert composition.gate.orders_enabled
