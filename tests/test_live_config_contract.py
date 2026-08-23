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
from ohlryn.application.live.errors import LiveApplicationError

_REPOSITORY = Path(__file__).parents[1]
_EXAMPLE = _REPOSITORY / "examples" / "live-walkthrough"
_SHARED_SCHEMAS = (
    "shared-contracts.schema.json",
    "live-account-profile.schema.json",
    "release-lock.schema.json",
)


def _schema(*parts: str) -> dict[str, Any]:
    value = json.loads(files("ohlryn").joinpath("schemas", *parts).read_text(encoding="utf-8"))
    assert isinstance(value, dict)
    return value


def _registry() -> Registry:
    resources = [
        (schema["$id"], DRAFT202012.create_resource(schema))
        for schema in (
            _schema("live", "v1", "live-run-config.schema.json"),
            *[_schema("shared", "v1", name) for name in _SHARED_SCHEMAS],
        )
    ]
    return Registry().with_resources(resources)


def _validator(*parts: str) -> Draft202012Validator:
    return Draft202012Validator(_schema(*parts), registry=_registry())


def _example_document() -> dict[str, Any]:
    from ohlryn.config import parse_jsonc

    document = parse_jsonc((_EXAMPLE / "config.jsonc").read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    return document


def test_the_published_live_schema_is_a_valid_one() -> None:
    """스키마 자체가 유효하지 않으면 그것을 따른 설정도 보증되지 않는다."""

    schema = _schema("live", "v1", "live-run-config.schema.json")
    Draft202012Validator.check_schema(schema)


def test_every_reference_the_live_schema_makes_resolves_offline() -> None:
    """스키마 ID는 네트워크 주소가 아니다. 참조는 패키징된 리소스로 풀려야 한다."""

    validator = _validator("live", "v1", "live-run-config.schema.json")
    # 참조가 풀리지 않으면 여기서 RefResolutionError로 터진다.
    assert validator.is_valid(_example_document())


def test_the_committed_example_satisfies_both_the_schema_and_the_parser() -> None:
    """가이드가 실행하라고 하는 설정이 두 계약을 모두 통과해야 한다."""

    _validator("live", "v1", "live-run-config.schema.json").validate(_example_document())
    config = load_live_run_config(_EXAMPLE / "config.jsonc")

    assert [declaration.strategy_id for declaration in config.strategies] == ["demo"]
    assert config.orders.mode == "disabled"


def test_the_committed_account_profile_satisfies_the_published_profile_schema() -> None:
    """계좌 프로필은 이미 발행된 LiveAccountProfile 계약을 쓴다. 어휘를 새로 만들지 않는다."""

    from ohlryn.application.live.account import load_live_account_profile
    from ohlryn.config import parse_jsonc

    document = parse_jsonc((_EXAMPLE / "account.jsonc").read_text(encoding="utf-8"))
    _validator("shared", "v1", "live-account-profile.schema.json").validate(document)

    profile = load_live_account_profile(_EXAMPLE / "account.jsonc")
    assert profile.account_id == "demo-account"
    assert profile.credentials["api_key_env"] == "OHLRYN_DEMO_API_KEY"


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
        entry = dict(strategies[0])
        entry.update(changes)
        return mutate(strategies=[entry])

    return [
        ("a version this runtime never agreed to", mutate(schema_version=2)),
        ("a field nothing reads", mutate(unknown_field="value")),
        ("no runtime directory", mutate(runtime={"tick_interval_seconds": 1})),
        (
            "a tick interval of zero",
            mutate(runtime={"directory": "runtime", "tick_interval_seconds": 0}),
        ),
        ("no account", without("account")),
        ("an account field nothing reads", mutate(account={"profile": "a.jsonc", "id": "x"})),
        ("no strategies at all", mutate(strategies=[])),
        ("a strategy with no source", strategy(strategy=None)),
        ("a strategy with no instruments", strategy(instrument_ids=[])),
        (
            "the same instrument twice",
            strategy(instrument_ids=["BTC/USDT:USDT", "BTC/USDT:USDT"]),
        ),
        ("an order mode that is neither", mutate(orders={"mode": "maybe"})),
        ("orders enabled with no release lock", mutate(orders={"mode": "enabled"})),
        ("a plugin object that names nothing", mutate(plugins={})),
        ("a plugin reference with no attribute", mutate(connector="demo_venue")),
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

    validator = _validator("live", "v1", "live-run-config.schema.json")
    assert not validator.is_valid(document), f"the schema accepted {description}"

    path = tmp_path / "live.jsonc"
    path.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(LiveApplicationError):
        load_live_run_config(path)


def test_a_resolved_credential_never_appears_in_a_report_or_a_refusal(
    monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """preflight는 무엇을 찾았는지 말하는 명령이라, 값이 새기 가장 쉬운 자리다."""

    from ohlryn.application.live.account import load_live_account_profile, resolve_credentials
    from ohlryn.cli import main

    monkeypatch.setenv("OHLRYN_DEMO_API_KEY", "leak-me-key")
    monkeypatch.setenv("OHLRYN_DEMO_SECRET_KEY", "leak-me-secret")

    profile = load_live_account_profile(_EXAMPLE / "account.jsonc")
    credentials = resolve_credentials(profile)

    for secret in credentials.values():
        assert "leak-me" not in repr(secret)
        assert "leak-me" not in str(secret)
    assert "leak-me" not in repr(profile)
    assert "leak-me" not in repr(credentials)

    assert main(["live", "doctor", "--config", str(_EXAMPLE / "config.jsonc")]) == 0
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

    assert main(["live", "doctor", "--config", str(_EXAMPLE / "config.jsonc")]) == 1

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
