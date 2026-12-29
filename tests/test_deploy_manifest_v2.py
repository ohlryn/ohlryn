from __future__ import annotations

import copy
import json
import os
from pathlib import Path

import pytest
from _bot_configs import BOT

from ohlryn.application.live.bot_document import assemble_bot_document
from ohlryn.application.live.config import load_live_run_config
from ohlryn.application.live.deploy import check_deployments, load_deploy_manifest
from ohlryn.application.live.errors import LiveConfigError

_ENVIRONMENT = {
    "EXCHANGE": "binance",
    "BINANCE_API_KEY": "test-key",
    "BINANCE_SECRET_KEY": "test-secret",
    "WEB_USERNAME": "operator",
    "WEB_PASSWORD": "password",
    "TELEGRAM_TOKEN": "telegram-token",
    "TELEGRAM_CHAT_ID": "telegram-chat",
    "SERVER_NAME": "test-server",
}

_ELEVEN_BOT_SHAPES = {
    f"bot_{number:02d}": (
        "binance" if number % 2 else "bybit",
        tuple(f"bot_{number:02d}_strategy_{index:02d}" for index in range(1, count + 1)),
    )
    for number, count in enumerate((2, 2, 4, 4, 2, 1, 2, 2, 1, 1, 2), start=1)
}


def _write_environment(path: Path, values: dict[str, str] | None = None) -> None:
    selected = _ENVIRONMENT if values is None else values
    path.write_text(
        "".join(f"{name}={value}\n" for name, value in selected.items()),
        encoding="utf-8",
    )
    path.chmod(0o600)


def _strategy_document(strategy_id: str, *, initial_cash: int = 1_000) -> dict:
    document = copy.deepcopy(BOT)
    document.pop("venue")
    document.pop("runtime")
    document["workspace"] = {"source": "external", "path": "workspace"}
    document["account"]["initial_cash"] = initial_cash
    document["data"]["exchange"] = "binance"
    document["strategies"][0]["id"] = strategy_id
    return document


def _deployment(tmp_path: Path, *, second_initial_cash: int = 1_000) -> Path:
    repository = tmp_path / "repository"
    repository.mkdir(parents=True)
    (repository / "workspace").mkdir()
    (repository / "one.json").write_text(json.dumps(_strategy_document("one")), encoding="utf-8")
    second = _strategy_document("two", initial_cash=second_initial_cash)
    second["cost_model"]["commission"]["rate"] = 0.002
    (repository / "two.json").write_text(json.dumps(second), encoding="utf-8")
    _write_environment(tmp_path / "bot.env")
    path = tmp_path / "deploy.toml"
    path.write_text(
        f'''schema_version = 2
repository = "{repository}"

[monitor]
host = "127.0.0.1"
allow_origin = "http://127.0.0.1:5173,http://localhost:5173"

[servers.prod]
host = "ohlryn@prod.example"

[bots.alpha_bot]
server = "prod"
strategies = ["one.json", "two.json"]
environment_file = "bot.env"
monitor_port = 8010
''',
        encoding="utf-8",
    )
    return path


def test_toml_manifest_resolves_only_placement_inputs(tmp_path: Path) -> None:
    manifest = load_deploy_manifest(_deployment(tmp_path))
    bot = manifest.bot("alpha_bot")

    assert manifest.repository == (tmp_path / "repository").resolve()
    assert bot.server == "prod"
    assert bot.runtime_id == "alpha-bot"
    assert [path.name for path in bot.strategies] == ["one.json", "two.json"]
    assert bot.environment_file == (tmp_path / "bot.env").resolve()
    assert bot.serving is not None
    assert bot.serving.username_env == "WEB_USERNAME"
    assert bot.serving.token_env is None


def test_deploy_manifest_loads_without_schema_version(tmp_path: Path) -> None:
    path = _deployment(tmp_path)
    path.write_text(
        path.read_text(encoding="utf-8").replace("schema_version = 2\n", ""),
        encoding="utf-8",
    )

    manifest = load_deploy_manifest(path)

    assert manifest.bot("alpha_bot").server == "prod"


@pytest.mark.parametrize("old_value", ["1", "false", '"obsolete"', "[1, 2]"])
def test_deploy_manifest_ignores_legacy_schema_version_value(
    tmp_path: Path, old_value: str
) -> None:
    path = _deployment(tmp_path)
    path.write_text(
        path.read_text(encoding="utf-8").replace(
            "schema_version = 2", f"schema_version = {old_value}"
        ),
        encoding="utf-8",
    )

    manifest = load_deploy_manifest(path)

    assert manifest.bot("alpha_bot").server == "prod"


def test_deploy_manifest_still_rejects_unknown_top_level_fields(tmp_path: Path) -> None:
    path = _deployment(tmp_path)
    path.write_text(
        path.read_text(encoding="utf-8").replace("schema_version = 2", "unexpected = true"),
        encoding="utf-8",
    )

    with pytest.raises(LiveConfigError, match="unknown deploy manifest field: unexpected"):
        load_deploy_manifest(path)


def test_jsonc_and_legacy_candidate_fields_are_rejected(tmp_path: Path) -> None:
    legacy = tmp_path / "deploy.jsonc"
    legacy.write_text('{"schema_version": 1, "bots": {}}', encoding="utf-8")
    with pytest.raises(LiveConfigError, match="cannot read deploy manifest"):
        load_deploy_manifest(legacy)

    path = _deployment(tmp_path / "new")
    with path.open("a", encoding="utf-8") as stream:
        stream.write('candidate_digest = "' + "a" * 64 + '"\n')
    with pytest.raises(LiveConfigError, match="unknown deploy manifest bots.alpha_bot field"):
        load_deploy_manifest(path)


def test_server_account_is_the_ssh_login_user(tmp_path: Path) -> None:
    """The bot runs as the account ssh logs in as."""

    manifest = load_deploy_manifest(_deployment(tmp_path))
    assert manifest.servers["prod"].service_user == "ohlryn"


def test_server_is_required_and_local_is_reserved(tmp_path: Path) -> None:
    path = _deployment(tmp_path)
    path.write_text(path.read_text().replace('server = "prod"\n', ""), encoding="utf-8")
    with pytest.raises(LiveConfigError, match="bots.alpha_bot.server"):
        load_deploy_manifest(path)

    path = _deployment(tmp_path / "reserved")
    text = path.read_text().replace("[servers.prod]", "[servers.local]")
    path.write_text(text, encoding="utf-8")
    with pytest.raises(LiveConfigError, match="servers.local is reserved"):
        load_deploy_manifest(path)


def test_invalid_local_root_is_a_manifest_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _deployment(tmp_path)
    monkeypatch.setenv("OHLRYN_ROOT", "relative/state")

    with pytest.raises(LiveConfigError, match="OHLRYN_ROOT must be an absolute path"):
        load_deploy_manifest(path)


def test_bot_names_must_not_collapse_to_one_runtime_id(tmp_path: Path) -> None:
    path = _deployment(tmp_path)
    _write_environment(
        tmp_path / "other.env",
        {**_ENVIRONMENT, "BINANCE_API_KEY": "other-key"},
    )
    with path.open("a", encoding="utf-8") as stream:
        stream.write(
            """
[bots."alpha-bot"]
server = "prod"
strategies = ["one.json"]
environment_file = "other.env"
monitor_port = 8011
"""
        )

    with pytest.raises(LiveConfigError, match="same runtime id 'alpha-bot'"):
        load_deploy_manifest(path)


def test_assembly_keeps_initial_cash_shared_and_costs_per_strategy(tmp_path: Path) -> None:
    manifest = load_deploy_manifest(_deployment(tmp_path))
    bot = manifest.bot("alpha_bot")
    document = assemble_bot_document(bot, server=manifest.server("prod"))
    path = tmp_path / "assembled.json"
    path.write_text(json.dumps(document), encoding="utf-8")

    assert document["account"]["initial_cash"] == 1_000
    assert document["strategies"][0]["cost_model"]["commission"]["rate"] == 0.0005
    assert document["strategies"][1]["cost_model"]["commission"]["rate"] == 0.002
    assert "source" not in document["strategies"][0].get("parameter_schedule", [{}])[0]
    assert [item.strategy_id for item in load_live_run_config(path).strategies] == ["one", "two"]


def test_the_environment_exchange_decides_the_data_a_strategy_is_verified_on(
    tmp_path: Path,
) -> None:
    """One strategy document serves a bot on each exchange.

    A document names the exchange it was researched on; the bot trades on the
    exchange its environment file declares. The assembled document -- which the
    candidate verifies and the bot runs -- reads that exchange's data, so what is verified is what
    trades. Found moving a bot whose strategies were researched on one exchange
    and trade on another: the old deploy did this, and refusing it left each
    such strategy needing a copy per exchange.
    """

    path = _deployment(tmp_path)
    repository = tmp_path / "repository"
    for name in ("one.json", "two.json"):
        document = json.loads((repository / name).read_text(encoding="utf-8"))
        document["data"]["exchange"] = "bybit"
        (repository / name).write_text(json.dumps(document), encoding="utf-8")
    manifest = load_deploy_manifest(path)

    document = assemble_bot_document(manifest.bot("alpha_bot"), server=manifest.server("prod"))

    assert document["data"]["exchange"] == "binance"
    assert document["venue"]["exchange"] == "binance"


def test_manifest_refuses_the_removed_account_field(tmp_path: Path) -> None:
    path = _deployment(tmp_path)
    path.write_text(path.read_text(encoding="utf-8") + 'account = "account.json"\n')
    with pytest.raises(LiveConfigError, match="unknown deploy manifest bots.alpha_bot field"):
        load_deploy_manifest(path)


def test_assembly_trades_on_the_exchange_the_environment_file_declares(tmp_path: Path) -> None:
    path = _deployment(tmp_path)
    _write_environment(
        tmp_path / "bot.env",
        {"EXCHANGE": "bybit", "BYBIT_API_KEY": "k", "BYBIT_SECRET_KEY": "s"},
    )
    manifest = load_deploy_manifest(path)

    document = assemble_bot_document(manifest.bot("alpha_bot"), server=manifest.server("prod"))

    assert document["venue"]["exchange"] == "bybit"
    assert document["venue"]["credentials"] == {
        "api_key_env": "BYBIT_API_KEY",
        "secret_key_env": "BYBIT_SECRET_KEY",
    }
    assert document["data"]["exchange"] == "bybit"


@pytest.mark.parametrize("exchange", [None, "", "kraken"])
def test_assembly_refuses_a_missing_or_unsupported_exchange_without_exposing_secrets(
    tmp_path: Path, exchange: str | None
) -> None:
    path = _deployment(tmp_path)
    environment = {name: value for name, value in _ENVIRONMENT.items() if name != "EXCHANGE"}
    if exchange is not None:
        environment["EXCHANGE"] = exchange
    _write_environment(tmp_path / "bot.env", environment)
    manifest = load_deploy_manifest(path)

    with pytest.raises(LiveConfigError, match="EXCHANGE") as refused:
        assemble_bot_document(manifest.bot("alpha_bot"), server=manifest.server("prod"))

    message = str(refused.value)
    assert "bot.env" in message
    for secret in ("test-key", "test-secret", "password", "telegram-token", "kraken"):
        assert secret not in message


def test_assembled_margin_is_exactly_what_the_strategy_documents_declare(tmp_path: Path) -> None:
    """The deploy supplies no leverage ceiling; only a strategy document may."""

    path = _deployment(tmp_path)
    manifest = load_deploy_manifest(path)
    declared = assemble_bot_document(manifest.bot("alpha_bot"), server=manifest.server("prod"))
    assert declared["account"]["margin"]["max_leverage"] == 1

    for name in ("one.json", "two.json"):
        strategy_path = tmp_path / "repository" / name
        strategy = json.loads(strategy_path.read_text(encoding="utf-8"))
        del strategy["account"]["margin"]["max_leverage"]
        strategy_path.write_text(json.dumps(strategy), encoding="utf-8")
    undeclared = assemble_bot_document(manifest.bot("alpha_bot"), server=manifest.server("prod"))

    assert "max_leverage" not in undeclared["account"]["margin"]


def test_deploy_check_requires_the_credentials_of_the_declared_exchange(tmp_path: Path) -> None:
    path = _deployment(tmp_path)
    _write_environment(tmp_path / "bot.env", {**_ENVIRONMENT, "EXCHANGE": "bybit"})

    findings = check_deployments(load_deploy_manifest(path))

    assert len(findings) == 1
    assert "BYBIT_API_KEY, BYBIT_SECRET_KEY" in findings[0]
    assert "test-key" not in findings[0]


def test_assembly_reads_old_versioned_strategies_and_writes_no_version(tmp_path: Path) -> None:
    """Strategy documents on disk may still carry ``schema_version: 1``; it is not carried on."""

    path = _deployment(tmp_path)
    for name in ("one.json", "two.json"):
        strategy_path = tmp_path / "repository" / name
        strategy = json.loads(strategy_path.read_text(encoding="utf-8"))
        strategy_path.write_text(json.dumps({"schema_version": 1, **strategy}), encoding="utf-8")
    manifest = load_deploy_manifest(path)

    document = assemble_bot_document(manifest.bot("alpha_bot"), server=manifest.server("prod"))

    assert "schema_version" not in document
    assembled = tmp_path / "assembled.json"
    assembled.write_text(json.dumps(document), encoding="utf-8")
    assert [item.strategy_id for item in load_live_run_config(assembled).strategies] == [
        "one",
        "two",
    ]


def test_assembly_preserves_an_explicit_strategy_cost_override(tmp_path: Path) -> None:
    path = _deployment(tmp_path)
    second_path = tmp_path / "repository" / "two.json"
    second = json.loads(second_path.read_text(encoding="utf-8"))
    second["strategies"][0]["cost_model"] = copy.deepcopy(second["cost_model"])
    second["strategies"][0]["cost_model"]["commission"]["rate"] = 0.003
    second_path.write_text(json.dumps(second), encoding="utf-8")
    manifest = load_deploy_manifest(path)

    document = assemble_bot_document(manifest.bot("alpha_bot"), server=manifest.server("prod"))

    assert document["strategies"][1]["cost_model"]["commission"]["rate"] == 0.003


def test_eleven_bot_shape_fixture_uses_one_thousand_and_strategy_costs(
    tmp_path: Path,
) -> None:
    repository = tmp_path / "repository"
    (repository / "workspace").mkdir(parents=True)
    manifest_lines = [
        f"repository = {json.dumps(str(repository))}",
        "",
        "[monitor]",
        'host = "127.0.0.1"',
        'allow_origin = "http://127.0.0.1:5173"',
        "",
        "[servers.prod]",
        'host = "ohlryn@prod.example"',
    ]
    expected_costs: dict[str, dict[str, float]] = {}
    for bot_index, (bot_name, (exchange, strategy_ids)) in enumerate(_ELEVEN_BOT_SHAPES.items()):
        environment_name = f"{bot_name}.env"
        key_prefix = "BINANCE" if exchange == "binance" else "BYBIT"
        _write_environment(
            tmp_path / environment_name,
            {
                "EXCHANGE": exchange,
                f"{key_prefix}_API_KEY": f"{bot_name}-key",
                f"{key_prefix}_SECRET_KEY": f"{bot_name}-secret",
                "WEB_USERNAME": "operator",
                "WEB_PASSWORD": "password",
            },
        )
        strategy_paths: list[str] = []
        costs: dict[str, float] = {}
        for strategy_index, strategy_id in enumerate(strategy_ids):
            source = _strategy_document(strategy_id, initial_cash=1_000)
            source["data"]["exchange"] = exchange
            rate = 0.0001 * (strategy_index + 1)
            source["cost_model"]["commission"]["rate"] = rate
            relative = f"{bot_name}-{strategy_index}.json"
            (repository / relative).write_text(json.dumps(source), encoding="utf-8")
            strategy_paths.append(relative)
            costs[strategy_id] = rate
        expected_costs[bot_name] = costs
        manifest_lines.extend(
            [
                "",
                f"[bots.{json.dumps(bot_name)}]",
                'server = "prod"',
                f"strategies = {json.dumps(strategy_paths)}",
                f"environment_file = {json.dumps(environment_name)}",
                f"monitor_port = {8100 + bot_index}",
                'notifications = "none"',
            ]
        )
    manifest_path = tmp_path / "deploy.toml"
    manifest_path.write_text("\n".join(manifest_lines) + "\n", encoding="utf-8")

    manifest = load_deploy_manifest(manifest_path)

    assert set(manifest.bots) == set(_ELEVEN_BOT_SHAPES)
    for bot_name, (_exchange, strategy_ids) in _ELEVEN_BOT_SHAPES.items():
        document = assemble_bot_document(manifest.bot(bot_name), server=manifest.server("prod"))
        assert document["account"]["initial_cash"] == 1_000
        assert [strategy["id"] for strategy in document["strategies"]] == list(strategy_ids)
        assert {
            strategy["id"]: strategy["cost_model"]["commission"]["rate"]
            for strategy in document["strategies"]
        } == expected_costs[bot_name]


def test_assembly_rejects_different_initial_cash(tmp_path: Path) -> None:
    manifest = load_deploy_manifest(_deployment(tmp_path, second_initial_cash=20_000))
    with pytest.raises(LiveConfigError, match="account.initial_cash differs"):
        assemble_bot_document(manifest.bot("alpha_bot"), server=manifest.server("prod"))


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        (("account", "margin", "policy"), "isolated", "account.margin.policy differs"),
        (("account", "margin", "max_leverage"), 5, "account.margin.max_leverage differs"),
        (
            ("account", "margin", "short_enabled"),
            True,
            "account.margin.short_enabled differs",
        ),
        (
            ("account", "fx_conversion"),
            {"source": "USDT", "target": "USD", "rate": 1.0},
            "account.fx_conversion differs",
        ),
        (
            ("execution_policy", "event_order"),
            "candle_event_order_v2",
            "execution_policy differs",
        ),
        (("mark_policy", "policy"), "underlying_netting", "mark_policy differs"),
        (
            ("liquidation_policy", "maintenance_margin_rate"),
            0.01,
            "liquidation_policy differs",
        ),
    ],
)
def test_assembly_rejects_different_shared_risk_policy(
    tmp_path: Path, field: tuple[str, ...], value: object, message: str
) -> None:
    path = _deployment(tmp_path)
    second_path = tmp_path / "repository" / "two.json"
    second = json.loads(second_path.read_text(encoding="utf-8"))
    target = second
    for part in field[:-1]:
        target = target[part]
    target[field[-1]] = value
    second_path.write_text(json.dumps(second), encoding="utf-8")
    manifest = load_deploy_manifest(path)

    with pytest.raises(LiveConfigError, match=message):
        assemble_bot_document(manifest.bot("alpha_bot"), server=manifest.server("prod"))


def test_assembly_inlines_schedule_file_and_preserves_capital_weights(tmp_path: Path) -> None:
    path = _deployment(tmp_path)
    repository = tmp_path / "repository"
    schedule = [
        {
            "start": "2026-01-01T00:00:00Z",
            "end": "2026-02-01T00:00:00Z",
            "params": {"lookback": 30},
            "source": "wfa",
        }
    ]
    (repository / "schedule.json").write_text(json.dumps(schedule), encoding="utf-8")
    first_path = repository / "one.json"
    first = json.loads(first_path.read_text(encoding="utf-8"))
    first["strategies"][0]["capital_weight"] = 0.25
    first["strategies"][0]["parameter_schedule"] = {"file": "schedule.json"}
    first_path.write_text(json.dumps(first), encoding="utf-8")
    second_path = repository / "two.json"
    second = json.loads(second_path.read_text(encoding="utf-8"))
    second["strategies"][0]["capital_weight"] = 0.75
    second_path.write_text(json.dumps(second), encoding="utf-8")
    manifest = load_deploy_manifest(path)

    document = assemble_bot_document(manifest.bot("alpha_bot"), server=manifest.server("prod"))

    assert [strategy["capital_weight"] for strategy in document["strategies"]] == [
        0.25,
        0.75,
    ]
    assert document["strategies"][0]["parameter_schedule"] == [
        {
            "start": "2026-01-01T00:00:00Z",
            "end": "2026-02-01T00:00:00Z",
            "params": {"lookback": 30},
        }
    ]


def test_assembly_rejects_duplicate_strategy_ids(tmp_path: Path) -> None:
    path = _deployment(tmp_path)
    second_path = tmp_path / "repository" / "two.json"
    second = json.loads(second_path.read_text(encoding="utf-8"))
    second["strategies"][0]["id"] = "one"
    second_path.write_text(json.dumps(second), encoding="utf-8")
    manifest = load_deploy_manifest(path)

    with pytest.raises(LiveConfigError, match="duplicate strategy id: one"):
        assemble_bot_document(manifest.bot("alpha_bot"), server=manifest.server("prod"))


def test_notifications_none_omits_the_runtime_notifier(tmp_path: Path) -> None:
    path = _deployment(tmp_path)
    path.write_text(
        path.read_text(encoding="utf-8") + 'notifications = "none"\n',
        encoding="utf-8",
    )
    manifest = load_deploy_manifest(path)

    document = assemble_bot_document(manifest.bot("alpha_bot"), server=manifest.server("prod"))

    assert "notifier" not in document["runtime"]


def test_local_live_command_loads_the_declared_environment_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ohlryn.cli import _live_inputs, build_parser

    path = _deployment(tmp_path)
    path.write_text(path.read_text().replace('server = "prod"', 'server = "local"'))
    monkeypatch.delenv("BINANCE_API_KEY", raising=False)
    args = build_parser().parse_args(["live", "run", "--deploy", str(path), "--bot", "alpha_bot"])

    _live_inputs(args)

    assert os.environ["BINANCE_API_KEY"] == "test-key"


def test_live_run_serves_the_monitor_its_command_line_names(tmp_path: Path) -> None:
    """A deployed unit runs one sealed document with no manifest beside it, so
    the monitor it serves has to be stated on its command line."""

    from ohlryn.application.live.deploy import ServingSettings
    from ohlryn.cli import _live_inputs, build_parser

    args = build_parser().parse_args(
        [
            "live",
            "run",
            "--config",
            str(tmp_path / "bot.json"),
            "--serve-id",
            "alpha-bot",
            "--serve-host",
            "0.0.0.0",
            "--serve-port",
            "8015",
            "--allow-origin",
            "http://127.0.0.1:5173,http://localhost:5173",
        ]
    )

    assert _live_inputs(args).serving == ServingSettings(
        id="alpha-bot",
        host="0.0.0.0",
        port=8015,
        allow_origins=("http://127.0.0.1:5173", "http://localhost:5173"),
        token_env=None,
        username_env="WEB_USERNAME",
        password_env="WEB_PASSWORD",
        operator_writes=False,
    )


@pytest.mark.parametrize(
    "extra",
    [
        ["--serve-port", "8015"],
        ["--serve-id", "alpha-bot", "--serve-host", "0.0.0.0", "--serve-port", "8015"],
    ],
)
def test_live_run_refuses_a_partial_monitor(tmp_path: Path, extra: list[str]) -> None:
    from ohlryn.cli import _live_inputs, build_parser

    args = build_parser().parse_args(
        ["live", "run", "--config", str(tmp_path / "bot.json"), *extra]
    )

    with pytest.raises(LiveConfigError, match="--serve-id, --serve-host, --serve-port"):
        _live_inputs(args)


def test_live_run_refuses_monitor_flags_beside_a_manifest(tmp_path: Path) -> None:
    from ohlryn.cli import _live_inputs, build_parser

    args = build_parser().parse_args(
        ["live", "run", "--deploy", str(_deployment(tmp_path)), "--bot", "alpha_bot"]
        + ["--serve-port", "8015"]
    )

    with pytest.raises(LiveConfigError, match="--deploy already names the monitor"):
        _live_inputs(args)


def test_enabled_bots_with_the_same_api_key_are_rejected_without_exposing_it(
    tmp_path: Path,
) -> None:
    path = _deployment(tmp_path)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(
            """
[bots.beta]
server = "local"
strategies = ["one.json"]
environment_file = "bot.env"
monitor_port = 8011
"""
        )
    findings = check_deployments(load_deploy_manifest(path))

    assert len(findings) == 1
    assert "same binance API key" in findings[0]
    assert "test-key" not in findings[0]


@pytest.mark.parametrize(
    "missing",
    [
        "EXCHANGE",
        "BINANCE_API_KEY",
        "BINANCE_SECRET_KEY",
        "WEB_USERNAME",
        "WEB_PASSWORD",
        "TELEGRAM_TOKEN",
        "TELEGRAM_CHAT_ID",
        "SERVER_NAME",
    ],
)
def test_deploy_check_requires_every_derived_environment_name(tmp_path: Path, missing: str) -> None:
    path = _deployment(tmp_path)
    _write_environment(
        tmp_path / "bot.env",
        {name: value for name, value in _ENVIRONMENT.items() if name != missing},
    )

    findings = check_deployments(load_deploy_manifest(path))

    assert len(findings) == 1
    assert missing in findings[0]


def test_notifications_none_does_not_require_telegram_environment(tmp_path: Path) -> None:
    path = _deployment(tmp_path)
    path.write_text(
        path.read_text(encoding="utf-8") + 'notifications = "none"\n',
        encoding="utf-8",
    )
    _write_environment(
        tmp_path / "bot.env",
        {
            name: value
            for name, value in _ENVIRONMENT.items()
            if not name.startswith("TELEGRAM_") and name != "SERVER_NAME"
        },
    )

    assert check_deployments(load_deploy_manifest(path)) == []


def test_disabled_bot_may_share_an_enabled_bots_api_key(tmp_path: Path) -> None:
    path = _deployment(tmp_path)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(
            """
[bots.beta]
server = "local"
strategies = ["one.json"]
environment_file = "bot.env"
monitor_port = 8011
enabled = false
"""
        )

    assert check_deployments(load_deploy_manifest(path)) == []


_SELECTOR = {
    "source": "exchange",
    "quote": "USDT",
    "contract": "perpetual",
    "status": "trading",
    "refresh_interval_seconds": 300,
}


def _selector_only_deployment(tmp_path: Path) -> Path:
    path = _deployment(tmp_path)
    repository = tmp_path / "repository"
    for name in ("one.json", "two.json"):
        document = json.loads((repository / name).read_text(encoding="utf-8"))
        strategy = document["strategies"][0]
        del strategy["instruments"]
        strategy["live"]["instrument_universe"] = _SELECTOR
        (repository / name).write_text(json.dumps(document), encoding="utf-8")
    return path


def test_a_selector_only_bot_assembles_on_a_host_without_its_history(
    tmp_path: Path, monkeypatch
) -> None:
    """A server starts the live half from its release, with no history to resolve.

    Its data holds candles but no classification observations, so resolving
    the selectors there would refuse every selector-only bot at startup.
    """

    path = _selector_only_deployment(tmp_path)
    empty = tmp_path / "server-root"
    empty.mkdir()
    monkeypatch.setenv("OHLRYN_ROOT", str(empty))
    manifest = load_deploy_manifest(path)

    document = assemble_bot_document(manifest.bot("alpha_bot"), server=manifest.server("prod"))

    assert all("instruments" not in strategy for strategy in document["strategies"])


def test_assembly_still_validates_the_backtest_half_of_a_selector_only_bot(
    tmp_path: Path,
) -> None:
    path = _selector_only_deployment(tmp_path)
    repository = tmp_path / "repository"
    document = json.loads((repository / "one.json").read_text(encoding="utf-8"))
    document["strategies"][0]["required_history_bars"] = -5
    (repository / "one.json").write_text(json.dumps(document), encoding="utf-8")
    manifest = load_deploy_manifest(path)

    with pytest.raises(LiveConfigError, match="assembled bot 'alpha_bot' is invalid"):
        assemble_bot_document(manifest.bot("alpha_bot"), server=manifest.server("prod"))


_KEYLESS = {
    **{name: value for name, value in _ENVIRONMENT.items() if not name.startswith("BINANCE_")},
    "ACCOUNT": "paper",
}


def _paper_deployment(tmp_path: Path, environment: dict[str, str] | None = None) -> Path:
    """A bot whose environment file declares a paper account."""

    path = _deployment(tmp_path)
    _write_environment(tmp_path / "bot.env", _KEYLESS if environment is None else environment)
    return path


def test_a_paper_bot_assembles_a_keyless_paper_document(tmp_path: Path) -> None:
    manifest = load_deploy_manifest(_paper_deployment(tmp_path))
    document = assemble_bot_document(manifest.bot("alpha_bot"), server=manifest.server("prod"))
    path = tmp_path / "assembled.json"
    path.write_text(json.dumps(document), encoding="utf-8")

    assert document["runtime"]["orders"] == "enabled"
    assert document["venue"]["paper"] == {}
    assert "credentials" not in document["venue"]
    assert load_live_run_config(path).order_mode == "paper"


def test_a_bot_whose_file_states_no_account_trades_the_keys_account(tmp_path: Path) -> None:
    manifest = load_deploy_manifest(_deployment(tmp_path))
    document = assemble_bot_document(manifest.bot("alpha_bot"), server=manifest.server("prod"))

    assert document["runtime"]["orders"] == "enabled"
    assert "paper" not in document["venue"]
    assert document["venue"]["credentials"] == {
        "api_key_env": "BINANCE_API_KEY",
        "secret_key_env": "BINANCE_SECRET_KEY",
    }


def test_a_paper_bot_needs_no_keys_and_owns_no_account(tmp_path: Path) -> None:
    path = _paper_deployment(tmp_path)
    with path.open("a", encoding="utf-8") as stream:
        # A second keyless paper bot on the same file: no account to share.
        stream.write(
            """
[bots.beta]
server = "local"
strategies = ["one.json"]
environment_file = "bot.env"
monitor_port = 8011
"""
        )

    assert check_deployments(load_deploy_manifest(path)) == []


def test_a_paper_bot_still_needs_its_monitor_login(tmp_path: Path) -> None:
    path = _paper_deployment(
        tmp_path, {name: value for name, value in _KEYLESS.items() if name != "WEB_PASSWORD"}
    )

    findings = check_deployments(load_deploy_manifest(path))

    assert len(findings) == 1 and "WEB_PASSWORD" in findings[0]


def test_a_paper_bot_with_keys_reads_none_and_claims_no_account(tmp_path: Path) -> None:
    """키가 있는 env로도 paper 봇은 통과하고, 같은 키의 실계좌 봇과 충돌하지 않는다."""

    path = _paper_deployment(tmp_path, {**_ENVIRONMENT, "ACCOUNT": "paper"})
    _write_environment(tmp_path / "funded.env")
    with path.open("a", encoding="utf-8") as stream:
        stream.write(
            """
[bots.funded]
server = "local"
strategies = ["one.json"]
environment_file = "funded.env"
monitor_port = 8011
"""
        )
    manifest = load_deploy_manifest(path)

    assert check_deployments(manifest) == []
    document = assemble_bot_document(manifest.bot("alpha_bot"), server=manifest.server("prod"))
    assert "credentials" not in document["venue"]


@pytest.mark.parametrize("account", ["papper", "keys", "enabled"])
def test_an_account_other_than_paper_is_refused_not_guessed(tmp_path: Path, account: str) -> None:
    findings = check_deployments(
        load_deploy_manifest(_paper_deployment(tmp_path, {**_KEYLESS, "ACCOUNT": account}))
    )

    assert len(findings) == 1 and "ACCOUNT must be 'paper' or unset" in findings[0]


def _with_data(tmp_path: Path, name: str, **data: str) -> None:
    path = tmp_path / "repository" / name
    document = json.loads(path.read_text(encoding="utf-8"))
    document["data"] = {**document["data"], **data}
    path.write_text(json.dumps(document), encoding="utf-8")


def test_a_stated_history_start_bounds_the_assembled_bot(tmp_path: Path) -> None:
    path = _deployment(tmp_path)
    for name in ("one.json", "two.json"):
        _with_data(tmp_path, name, start="2026-09-01T00:00:00Z", end="2026-09-30T00:00:00Z")
    manifest = load_deploy_manifest(path)

    document = assemble_bot_document(manifest.bot("alpha_bot"), server=manifest.server("prod"))

    # The start bounds verification and every reference refresh; an end would
    # stop the reference at a candle that has long closed, so it is not carried.
    assert document["data"] == {"exchange": "binance", "start": "2026-09-01T00:00:00Z"}


def test_strategy_documents_of_one_bot_state_one_history_start(tmp_path: Path) -> None:
    path = _deployment(tmp_path)
    _with_data(tmp_path, "one.json", start="2026-09-01T00:00:00Z")
    manifest = load_deploy_manifest(path)

    with pytest.raises(LiveConfigError, match="data.start differs"):
        assemble_bot_document(manifest.bot("alpha_bot"), server=manifest.server("prod"))


def test_an_unbounded_bot_states_only_its_exchange(tmp_path: Path) -> None:
    manifest = load_deploy_manifest(_deployment(tmp_path))

    document = assemble_bot_document(manifest.bot("alpha_bot"), server=manifest.server("prod"))

    assert document["data"] == {"exchange": "binance"}


# ---- KIS: a cash stock account behind the same deploy -----------------------

_KIS_ENVIRONMENT = {
    "EXCHANGE": "kis",
    "KIS_APP_KEY": "kis-app-key",
    "KIS_APP_SECRET": "kis-app-secret",
    "KIS_ACCOUNT_NO": "12345678-01",
    "WEB_USERNAME": "operator",
    "WEB_PASSWORD": "password",
    "TELEGRAM_TOKEN": "telegram-token",
    "TELEGRAM_CHAT_ID": "telegram-chat",
    "SERVER_NAME": "test-server",
}


def _kis_deployment(tmp_path: Path, environment: dict[str, str] | None = None) -> Path:
    """The two-strategy deployment, researched on US stocks and placed on KIS."""

    path = _deployment(tmp_path)
    for name in ("one.json", "two.json"):
        strategy_path = tmp_path / "repository" / name
        strategy = json.loads(strategy_path.read_text(encoding="utf-8"))
        strategy["account"]["settlement_currency"] = "USD"
        strategy["account"]["margin"] = {"policy": "cash"}
        strategy["liquidation_policy"] = {"maintenance_margin_rate": 0}
        strategy["data"]["exchange"] = "us"
        strategy["strategies"][0]["instruments"] = [
            {"id": "SPY", "currency": "SPY", "settlement_currency": "USD", "type": "spot"}
        ]
        strategy_path.write_text(json.dumps(strategy), encoding="utf-8")
    _write_environment(
        tmp_path / "bot.env", _KIS_ENVIRONMENT if environment is None else environment
    )
    return path


def test_a_kis_bot_assembles_as_a_cash_stock_account_with_kis_credentials(
    tmp_path: Path,
) -> None:
    manifest = load_deploy_manifest(_kis_deployment(tmp_path))

    assert check_deployments(manifest) == []
    document = assemble_bot_document(manifest.bot("alpha_bot"), server=manifest.server("prod"))

    assert document["venue"] == {
        "exchange": "kis",
        "market": "stock",
        "position_mode": "one-way",
        "testnet": False,
        "credentials": {
            "app_key_env": "KIS_APP_KEY",
            "app_secret_env": "KIS_APP_SECRET",
            "account_no_env": "KIS_ACCOUNT_NO",
        },
    }
    assert document["account"]["margin"] == {"policy": "cash"}
    # US stock history lives in the ``us`` store whichever broker trades it.
    assert document["data"] == {"exchange": "us"}
    assembled = tmp_path / "assembled.json"
    assembled.write_text(json.dumps(document), encoding="utf-8")
    config = load_live_run_config(assembled)
    assert config.venue.exchange == "kis"
    assert dict(config.venue.credential_envs) == document["venue"]["credentials"]
    # No secret value is ever written into the document.
    for secret in ("kis-app-key", "kis-app-secret", "12345678-01"):
        assert secret not in json.dumps(document)


_SOURCES = {"bars": "eodhd", "splits": "eodhd", "dividends": "massive"}


def test_a_kis_bot_carries_the_sources_its_strategies_state(tmp_path: Path) -> None:
    path = _kis_deployment(tmp_path)
    for name in ("one.json", "two.json"):
        _with_data(tmp_path, name, sources=_SOURCES)
    manifest = load_deploy_manifest(path)

    document = assemble_bot_document(manifest.bot("alpha_bot"), server=manifest.server("prod"))

    # What the reference refreshes from the vendors, and the view the bot reads.
    assert document["data"] == {"exchange": "us", "sources": _SOURCES}
    assembled = tmp_path / "assembled.json"
    assembled.write_text(json.dumps(document), encoding="utf-8")
    store = load_live_run_config(assembled).candle_store
    assert store is not None and store.sources is not None
    assert store.sources.main("SPY", "dividends") == "massive"
    # The deploy check asks the environment file for the keys of those sources.
    assert check_deployments(manifest) == [
        "bots.alpha_bot: environment file requires EODHD_API_KEY, MASSIVE_API_KEY for the "
        "data sources its strategies name"
    ]


def test_strategy_documents_of_one_bot_state_one_set_of_sources(tmp_path: Path) -> None:
    path = _kis_deployment(tmp_path)
    _with_data(tmp_path, "one.json", sources=_SOURCES)
    manifest = load_deploy_manifest(path)

    with pytest.raises(LiveConfigError, match="data.sources differs"):
        assemble_bot_document(manifest.bot("alpha_bot"), server=manifest.server("prod"))


def test_a_kis_bot_names_the_hts_id_only_when_its_file_holds_one(tmp_path: Path) -> None:
    manifest = load_deploy_manifest(
        _kis_deployment(tmp_path, {**_KIS_ENVIRONMENT, "KIS_HTS_ID": "hts-id"})
    )

    document = assemble_bot_document(manifest.bot("alpha_bot"), server=manifest.server("prod"))

    assert document["venue"]["credentials"]["hts_id_env"] == "KIS_HTS_ID"


def test_the_assembled_kis_venue_composes_into_the_kis_connector(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What deploy assembles is what the connector's constructor accepts."""

    from _bot_configs import with_strategy, write_bot

    from ohlryn.application.live.composition import compose_live_run

    manifest = load_deploy_manifest(
        _kis_deployment(tmp_path, {**_KIS_ENVIRONMENT, "KIS_HTS_ID": "hts-id"})
    )
    assembled = assemble_bot_document(manifest.bot("alpha_bot"), server=manifest.server("prod"))
    for name in ("KIS_APP_KEY", "KIS_APP_SECRET", "KIS_ACCOUNT_NO", "KIS_HTS_ID"):
        monkeypatch.setenv(name, _KIS_ENVIRONMENT.get(name, "hts-id"))
    # The demo strategy and its workspace, behind the venue and account deploy built.
    document = with_strategy()
    document["venue"] = assembled["venue"]
    document["account"] = assembled["account"]

    (tmp_path / "run").mkdir()
    composition = compose_live_run(load_live_run_config(write_bot(tmp_path / "run", document)))

    assert "KisUsStockClient" in composition.venue_reference


@pytest.mark.parametrize("missing", ["KIS_APP_KEY", "KIS_APP_SECRET", "KIS_ACCOUNT_NO"])
def test_deploy_check_requires_every_kis_credential(tmp_path: Path, missing: str) -> None:
    path = _kis_deployment(
        tmp_path, {name: value for name, value in _KIS_ENVIRONMENT.items() if name != missing}
    )

    findings = check_deployments(load_deploy_manifest(path))

    assert len(findings) == 1
    assert missing in findings[0]
    assert "for kis" in findings[0]
    assert "12345678-01" not in findings[0]


def test_a_kis_paper_bot_holds_the_app_keys_and_no_account(tmp_path: Path) -> None:
    """KIS signs its quotes, so a paper bot reads the market with the app's keys."""

    environment = {**_KIS_ENVIRONMENT, "ACCOUNT": "paper"}
    del environment["KIS_ACCOUNT_NO"]
    path = _kis_deployment(tmp_path, environment)
    manifest = load_deploy_manifest(path)

    assert check_deployments(manifest) == []
    document = assemble_bot_document(manifest.bot("alpha_bot"), server=manifest.server("prod"))
    assert document["venue"]["paper"] == {}
    assert document["venue"]["credentials"] == {
        "app_key_env": "KIS_APP_KEY",
        "app_secret_env": "KIS_APP_SECRET",
    }


def test_the_kis_connector_is_built_for_a_paper_run_with_the_app_keys_alone() -> None:
    """The real connector accepts being built without the account, and assembly
    holds a paper run's keys to what it declares reading the market takes."""

    from ohlryn.application.live.composition import _venue
    from ohlryn.live import Secret

    keys = {"app_key": Secret("kis-app-key"), "app_secret": Secret("kis-app-secret")}
    venue = _venue("ohlryn.live:KisUsStockClient", keys, testnet=False, public_only=True)

    assert venue.public_only
    with pytest.raises(LiveConfigError, match="and no others"):
        _venue(
            "ohlryn.live:KisUsStockClient",
            {**keys, "account_no": Secret("12345678-01")},
            testnet=False,
            public_only=True,
        )


def test_a_paper_book_on_a_stock_venue_keeps_the_exchange_hours(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from ohlryn.application.live.composition import _paper_book
    from ohlryn.calendar import CalendarId

    def book(market: str):
        config = SimpleNamespace(
            venue=SimpleNamespace(paper=object(), market=market),
            runtime=SimpleNamespace(directory=tmp_path),
        )
        return _paper_book(config, SimpleNamespace(paper=True))

    assert book("stock").calendar.id is CalendarId.NYSE_RTH
    assert book("futures").calendar is None


def test_a_kis_paper_bot_whose_file_holds_the_account_number_is_refused(tmp_path: Path) -> None:
    findings = check_deployments(
        load_deploy_manifest(_kis_deployment(tmp_path, {**_KIS_ENVIRONMENT, "ACCOUNT": "paper"}))
    )

    assert len(findings) == 1
    assert "holds KIS_ACCOUNT_NO, which a paper bot on kis must not" in findings[0]
    assert "12345678-01" not in findings[0]


def test_a_kis_paper_bot_on_a_funded_bots_app_is_refused(tmp_path: Path) -> None:
    path = _kis_deployment(tmp_path)
    paper = {**_KIS_ENVIRONMENT, "ACCOUNT": "paper"}
    del paper["KIS_ACCOUNT_NO"]
    _write_environment(tmp_path / "paper.env", paper)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(
            """
[bots.beta]
server = "local"
strategies = ["one.json"]
environment_file = "paper.env"
monitor_port = 8011
"""
        )

    findings = check_deployments(load_deploy_manifest(path))

    assert len(findings) == 1
    assert "bots.beta and bots.alpha_bot use the same kis app key" in findings[0]
    assert "kis-app-key" not in findings[0]
    _write_environment(tmp_path / "paper.env", {**paper, "KIS_APP_KEY": "paper-app-key"})
    assert check_deployments(load_deploy_manifest(path)) == []


def test_a_kis_paper_bot_without_the_app_keys_is_refused(tmp_path: Path) -> None:
    environment = {**_KIS_ENVIRONMENT, "ACCOUNT": "paper"}
    del environment["KIS_APP_SECRET"]
    findings = check_deployments(load_deploy_manifest(_kis_deployment(tmp_path, environment)))

    assert len(findings) == 1
    assert "KIS_APP_SECRET" in findings[0]


def test_two_enabled_kis_bots_on_one_account_number_are_refused(tmp_path: Path) -> None:
    path = _kis_deployment(tmp_path)
    # A different app key, the same account: still one account.
    _write_environment(tmp_path / "other.env", {**_KIS_ENVIRONMENT, "KIS_APP_KEY": "other-key"})
    with path.open("a", encoding="utf-8") as stream:
        stream.write(
            """
[bots.beta]
server = "local"
strategies = ["one.json"]
environment_file = "other.env"
monitor_port = 8011
"""
        )

    findings = check_deployments(load_deploy_manifest(path))

    assert len(findings) == 1
    assert "same kis account number" in findings[0]
    assert "12345678-01" not in findings[0]


def test_a_kis_bot_refuses_strategies_verified_on_a_margin_account(tmp_path: Path) -> None:
    path = _kis_deployment(tmp_path)
    for name in ("one.json", "two.json"):
        strategy_path = tmp_path / "repository" / name
        strategy = json.loads(strategy_path.read_text(encoding="utf-8"))
        strategy["account"]["margin"] = {"policy": "cross", "max_leverage": 1}
        strategy_path.write_text(json.dumps(strategy), encoding="utf-8")
    manifest = load_deploy_manifest(path)

    with pytest.raises(LiveConfigError, match="account.margin.policy must be 'cash', not 'cross'"):
        assemble_bot_document(manifest.bot("alpha_bot"), server=manifest.server("prod"))


def test_a_kis_bot_reference_refresh_reads_its_own_history_and_says_what_it_cannot(
    tmp_path: Path,
) -> None:
    """A deployed KIS bot's refresh takes the broker path, which keeps daily history.

    This deployment's strategies read hourly candles, which KIS does not keep
    for a reference, so the timer fails out loud rather than publishing from
    whatever the host holds. (The daily path itself: ``test_reference_broker``.)
    """

    import hashlib

    from ohlryn.application.reference.producer import refresh_bot

    manifest = load_deploy_manifest(_kis_deployment(tmp_path))
    document = assemble_bot_document(manifest.bot("alpha_bot"), server=manifest.server("prod"))
    payload = {
        "ohlryn_engine_version": "a" * 64,
        "reference_runner_version": "b" * 64,
        "strategy_source_fingerprint": "strategy",
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    producer = {**payload, "fingerprint": hashlib.sha256(encoded).hexdigest()}
    reference_dir = tmp_path / "reference"

    outcomes = refresh_bot(
        document,
        "alpha-bot",
        reference_dir,
        config_root=tmp_path / "repository",
        producers={"one": producer, "two": producer},
    )

    assert outcomes == {"one": False, "two": False}
    failure = json.loads((reference_dir / "one.failure.json").read_text(encoding="utf-8"))
    assert "reference-unavailable: venue 'kis' keeps daily history only" in failure["reason"]


def test_deploy_check_requires_the_key_of_every_data_source_the_strategies_name(
    tmp_path: Path,
) -> None:
    path = _deployment(tmp_path)
    one = tmp_path / "repository" / "one.json"
    document = json.loads(one.read_text(encoding="utf-8"))
    document["data"]["sources"] = {"bars": "eodhd", "symbols": {"SPY": {"dividends": "massive"}}}
    document["strategies"][0]["macro"] = ["FRED:UNRATE:1mo"]
    one.write_text(json.dumps(document), encoding="utf-8")

    findings = check_deployments(load_deploy_manifest(path))

    assert len(findings) == 1
    assert "EODHD_API_KEY, FRED_API_KEY, MASSIVE_API_KEY" in findings[0]

    _write_environment(
        tmp_path / "bot.env",
        {**_ENVIRONMENT, "EODHD_API_KEY": "e", "MASSIVE_API_KEY": "m", "FRED_API_KEY": "f"},
    )
    assert check_deployments(load_deploy_manifest(path)) == []


def test_keep_rollbacks_is_off_unless_the_server_states_a_number(tmp_path: Path) -> None:
    path = _deployment(tmp_path)
    assert load_deploy_manifest(path).servers["prod"].keep_rollbacks is None
    text = path.read_text(encoding="utf-8")

    path.write_text(text.replace("[servers.prod]", "[servers.prod]\nkeep_rollbacks = 2"))
    assert load_deploy_manifest(path).servers["prod"].keep_rollbacks == 2

    for refused in ("0", "-1", "true", "1.5", '"2"'):
        path.write_text(
            text.replace("[servers.prod]", f"[servers.prod]\nkeep_rollbacks = {refused}")
        )
        with pytest.raises(LiveConfigError, match="keep_rollbacks must be a whole number"):
            load_deploy_manifest(path)


@pytest.mark.parametrize(
    ("table", "backtest"),
    [("", True), ("[candidate]\n", True), ("[candidate]\nbacktest = false\n", False)],
)
def test_a_project_chooses_whether_a_candidate_is_backtested(
    tmp_path: Path, table: str, backtest: bool
) -> None:
    path = _deployment(tmp_path)
    path.write_text(path.read_text(encoding="utf-8") + table, encoding="utf-8")

    assert load_deploy_manifest(path).candidate_backtest is backtest


@pytest.mark.parametrize("line", ['backtest = "no"', "backtest = 0", "backtests = false"])
def test_a_backtest_choice_that_is_not_one_is_refused(tmp_path: Path, line: str) -> None:
    path = _deployment(tmp_path)
    path.write_text(path.read_text(encoding="utf-8") + f"[candidate]\n{line}\n", encoding="utf-8")

    with pytest.raises(LiveConfigError, match="candidate"):
        load_deploy_manifest(path)
