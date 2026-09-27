"""What a deploy manifest states, and the collisions only it can see.

The manifest is the third document: the strategy document says what is traded,
the live document says which account, and this says where the process runs and
who may watch it. The property worth protecting is that it stays the third --
it names the other two and never restates what they hold, so the values a run
trades on come from the files a backtest verified.

The other half is collisions. Two bots are the one thing no single document can
be asked about, and the expensive case is two of them on one account.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from _bot_configs import SERVING, write_manifest, write_split_bot

from ohlryn.application.live.deploy import (
    DEFAULT_SERVING_HOST,
    check_deployments,
    load_deploy_manifest,
)
from ohlryn.application.live.errors import LiveConfigError


def _one_bot(tmp_path: Path, **overrides) -> Path:
    write_split_bot(tmp_path / "docs")
    entry = {"config": "docs/strategy.jsonc", "live": "docs/live.jsonc", **overrides}
    return write_manifest(tmp_path, bots={"bot-a": entry})


def test_the_manifest_names_the_documents_and_resolves_them_against_itself(
    tmp_path: Path,
) -> None:
    """상대 경로는 매니페스트 자신을 기준으로 잡힌다 -- 명령을 어디서 쳤는지와 무관하게."""

    manifest = load_deploy_manifest(_one_bot(tmp_path, serving=SERVING))
    bot = manifest.bot("bot-a")

    assert bot.config == (tmp_path / "docs" / "strategy.jsonc").resolve()
    assert bot.live == (tmp_path / "docs" / "live.jsonc").resolve()


def test_a_bot_without_a_server_is_the_local_one(tmp_path: Path) -> None:
    """server 없는 봇은 불완전한 봇이 아니라 사람이 자기 기계에서 돌리는 그 봇이다."""

    manifest = load_deploy_manifest(_one_bot(tmp_path, serving=SERVING))

    assert manifest.bot("bot-a").is_local


def test_a_server_may_state_a_root_for_candidate_mode(tmp_path: Path) -> None:
    strategy, live = write_split_bot(tmp_path / "docs")
    path = write_manifest(
        tmp_path,
        bots={"bot-a": {"config": "docs/strategy.jsonc", "live": "docs/live.jsonc"}},
        servers={
            "server1": {"host": "ops@10.0.1.20", "root": "/srv/ohlryn"},
        },
    )

    server = load_deploy_manifest(path).servers["server1"]

    assert str(server.managed_root) == "/srv/ohlryn/runtime"
    assert str(server.reference_root) == "/srv/ohlryn/reference"
    assert str(server.data_root) == "/srv/ohlryn/data"


def test_a_server_with_no_root_gets_the_default_root(tmp_path: Path) -> None:
    strategy, live = write_split_bot(tmp_path / "docs")
    path = write_manifest(
        tmp_path,
        bots={
            "bot-a": {
                "config": "docs/strategy.jsonc",
                "live": "docs/live.jsonc",
                "server": "server1",
            }
        },
        servers={"server1": {"host": "ops@10.0.1.20"}},
    )

    server = load_deploy_manifest(path).servers["server1"]

    assert str(server.managed_root) == "/var/lib/ohlryn/runtime"
    assert str(server.reference_root) == "/var/lib/ohlryn/reference"
    assert str(server.data_root) == "/var/lib/ohlryn/data"


@pytest.mark.parametrize("root", ["srv/ohlryn", "/"])
def test_a_server_root_must_be_an_absolute_directory_below_the_filesystem_root(
    tmp_path: Path, root: str
) -> None:
    write_split_bot(tmp_path / "docs")
    path = write_manifest(
        tmp_path,
        bots={"bot-a": {"config": "docs/strategy.jsonc", "live": "docs/live.jsonc"}},
        servers={"server1": {"host": "ops@10.0.1.20", "root": root}},
    )

    with pytest.raises(LiveConfigError, match="absolute path|filesystem root"):
        load_deploy_manifest(path)


_DIGEST = "a" * 64


def test_a_bot_may_name_a_local_store_and_which_candidate_to_deploy(tmp_path: Path) -> None:
    strategy, live = write_split_bot(tmp_path / "docs")
    path = write_manifest(
        tmp_path,
        bots={
            "bot-a": {
                "config": "docs/strategy.jsonc",
                "live": "docs/live.jsonc",
                "server": "server1",
                "candidate_root": "build/store",
                "candidate_digest": _DIGEST,
            }
        },
        servers={"server1": {"host": "ops@10.0.1.20", "root": "/srv/ohlryn"}},
    )

    bot = load_deploy_manifest(path).bot("bot-a")

    assert bot.candidate_root == (tmp_path / "build" / "store").resolve()
    assert bot.candidate_digest == _DIGEST


def test_a_bot_without_a_candidate_root_states_neither(tmp_path: Path) -> None:
    bot = load_deploy_manifest(_one_bot(tmp_path)).bot("bot-a")

    assert bot.candidate_root is None
    assert bot.candidate_digest is None


def test_a_bot_may_name_a_candidate_root_with_no_digest_yet(tmp_path: Path) -> None:
    """Build-capable but not yet deployable: ``ohlryn build-candidate`` only
    needs somewhere to publish into, not a digest to deploy -- that decision
    comes later, once a person has read the backtest summary it prints."""

    manifest = load_deploy_manifest(_one_bot(tmp_path, candidate_root="build/store"))

    bot = manifest.bot("bot-a")
    assert bot.candidate_root is not None
    assert bot.candidate_digest is None


def test_a_bot_cannot_name_a_candidate_digest_without_a_root(tmp_path: Path) -> None:
    with pytest.raises(LiveConfigError, match="candidate_root to look up candidate_digest in"):
        load_deploy_manifest(_one_bot(tmp_path, candidate_digest=_DIGEST))


def test_a_candidate_digest_must_be_a_sha256_hex_string(tmp_path: Path) -> None:
    with pytest.raises(LiveConfigError, match="sha256 digest"):
        load_deploy_manifest(
            _one_bot(tmp_path, candidate_root="build/store", candidate_digest="not-a-digest")
        )


def test_a_bot_may_declare_how_to_build_its_capsule_from_source_roots(tmp_path: Path) -> None:
    path = _one_bot(
        tmp_path,
        capsule_build={
            "project": ".",
            "source_roots": ["src/my_strategy"],
            "engine": {"repository": "engine-repo", "git_ref": "a" * 40},
        },
    )

    build = load_deploy_manifest(path).bot("bot-a").capsule_build

    assert build is not None
    assert build.project == tmp_path.resolve()
    assert build.source_roots == ("src/my_strategy",)
    assert build.strategy_wheel is None
    assert build.engine.repository == (tmp_path / "engine-repo").resolve()
    assert build.engine.git_ref == "a" * 40


def test_a_bot_may_declare_how_to_build_its_capsule_from_a_strategy_wheel(tmp_path: Path) -> None:
    path = _one_bot(
        tmp_path,
        capsule_build={
            "project": ".",
            "strategy_wheel": "dist/my_strategy.whl",
            "engine": {"wheel": "dist/ohlryn.whl", "git_ref": "b" * 40},
        },
    )

    build = load_deploy_manifest(path).bot("bot-a").capsule_build

    assert build is not None
    assert build.source_roots == ()
    assert build.strategy_wheel == (tmp_path / "dist" / "my_strategy.whl").resolve()
    assert build.engine.wheel == (tmp_path / "dist" / "ohlryn.whl").resolve()


def test_a_bot_without_a_build_declaration_states_none(tmp_path: Path) -> None:
    bot = load_deploy_manifest(_one_bot(tmp_path)).bot("bot-a")

    assert bot.capsule_build is None


def test_capsule_build_needs_exactly_one_of_source_roots_or_strategy_wheel(tmp_path: Path) -> None:
    with pytest.raises(LiveConfigError, match="source_roots or strategy_wheel"):
        load_deploy_manifest(
            _one_bot(
                tmp_path,
                capsule_build={
                    "project": ".",
                    "source_roots": ["src"],
                    "strategy_wheel": "dist/x.whl",
                    "engine": {"repository": "engine", "git_ref": "a" * 40},
                },
            )
        )


def test_capsule_build_engine_needs_exactly_one_of_repository_or_wheel(tmp_path: Path) -> None:
    with pytest.raises(LiveConfigError, match="repository or wheel"):
        load_deploy_manifest(
            _one_bot(
                tmp_path,
                capsule_build={
                    "project": ".",
                    "source_roots": ["src"],
                    "engine": {
                        "repository": "engine",
                        "wheel": "dist/ohlryn.whl",
                        "git_ref": "a" * 40,
                    },
                },
            )
        )


def test_serving_defaults_to_loopback_and_the_bots_own_name(tmp_path: Path) -> None:
    """네트워크에 열리는 것은 적어서 정하는 결정이다 -- 빠뜨려서 되는 것이 아니다."""

    serving = load_deploy_manifest(_one_bot(tmp_path, serving=SERVING)).bot("bot-a").serving

    assert serving is not None
    assert serving.host == DEFAULT_SERVING_HOST == "127.0.0.1"
    assert serving.id == "bot-a"


def test_serving_without_any_credential_is_refused(tmp_path: Path) -> None:
    """자격 증명 없는 서빙은 가벼운 배포가 아니라 열린 배포다.

    기본값을 주면 아무도 안 본 곳에서 정확히 그 보호가 없다.
    """

    with pytest.raises(LiveConfigError, match="requires token_env"):
        load_deploy_manifest(_one_bot(tmp_path, serving={"port": 8014, "auth": {}}))


def test_a_username_without_a_password_is_refused(tmp_path: Path) -> None:
    """반쪽 운영자는 없다 -- 아무도 로그인 못 하면서 읽기는 거부하는 표면이 된다."""

    serving = {"port": 8014, "auth": {"username_env": "CONSOLE_USER"}}

    with pytest.raises(LiveConfigError, match="username_env and password_env together"):
        load_deploy_manifest(_one_bot(tmp_path, serving=serving))


@pytest.mark.parametrize("port", [0, 65536, "8014", True])
def test_a_port_that_is_not_a_port_is_refused(tmp_path: Path, port: object) -> None:
    """실행이 아니라 문서를 읽는 시점에 거절한다."""

    with pytest.raises(LiveConfigError, match="must be a TCP port"):
        load_deploy_manifest(_one_bot(tmp_path, serving={**SERVING, "port": port}))


@pytest.mark.parametrize("origin", ["10.0.1.20:5173", "http://10.0.1.20:5173/", "ftp://host"])
def test_an_origin_that_is_not_an_origin_is_refused(tmp_path: Path, origin: str) -> None:
    """브라우저 origin 은 스킴이 있고 끝에 슬래시가 없다."""

    serving = {**SERVING, "allow_origins": [origin]}

    with pytest.raises(LiveConfigError, match="must be an http\\(s\\) origin"):
        load_deploy_manifest(_one_bot(tmp_path, serving=serving))


def test_the_manifest_cannot_restate_what_the_documents_hold(tmp_path: Path) -> None:
    """매니페스트가 전략·계좌·venue·runtime 을 적을 수 있으면 세 번째 문서가 아니다."""

    strategy, live = write_split_bot(tmp_path / "docs")
    for field in ("strategies", "account", "venue", "runtime"):
        path = write_manifest(
            tmp_path,
            bots={"bot-a": {"config": "docs/strategy.jsonc", field: {}}},
            name=f"deploy-{field}.jsonc",
        )
        with pytest.raises(
            LiveConfigError, match=f"unknown deploy manifest bots.bot-a field: {field}"
        ):
            load_deploy_manifest(path)


def test_two_bots_on_one_machine_cannot_serve_one_port(tmp_path: Path) -> None:
    """이 파일만으로 답할 수 있으므로 이 파일을 읽을 때 답한다."""

    write_split_bot(tmp_path / "docs")
    path = write_manifest(
        tmp_path,
        bots={
            "bot-a": {"config": "docs/strategy.jsonc", "serving": SERVING},
            "bot-b": {"config": "docs/strategy.jsonc", "serving": SERVING},
        },
    )

    with pytest.raises(LiveConfigError, match="which bots.bot-a already serves"):
        load_deploy_manifest(path)


def test_a_disabled_bot_does_not_hold_a_port(tmp_path: Path) -> None:
    """꺼둔 봇은 설정을 지키면서 돌지 않는 것이다 -- 포트를 붙잡고 있을 이유가 없다."""

    write_split_bot(tmp_path / "docs")
    path = write_manifest(
        tmp_path,
        bots={
            "bot-a": {"config": "docs/strategy.jsonc", "serving": SERVING, "enabled": False},
            "bot-b": {"config": "docs/strategy.jsonc", "serving": SERVING},
        },
    )

    assert load_deploy_manifest(path).bot("bot-b").serving is not None


def test_two_bots_reading_one_account_is_the_collision_nothing_else_sees(
    tmp_path: Path,
) -> None:
    """flock 은 디렉터리를 지킨다 -- 디렉터리가 다르고 계좌가 같으면 둘 다 뜬다.

    둘 다 주문장을 자기 것으로 믿고 서로가 낸 것을 다시 낸다. 두 봇을 함께
    이름 붙이는 곳이 여기뿐이므로 여기서만 보인다.
    """

    strategy, first = write_split_bot(tmp_path / "docs", live_name="live-a.jsonc")
    second = tmp_path / "docs" / "live-b.jsonc"
    document = json.loads(first.read_text(encoding="utf-8"))
    document["runtime"]["directory"] = str(tmp_path / "runtime-b")
    second.write_text(json.dumps(document), encoding="utf-8")
    path = write_manifest(
        tmp_path,
        bots={
            "bot-a": {"config": "docs/strategy.jsonc", "live": "docs/live-a.jsonc"},
            "bot-b": {"config": "docs/strategy.jsonc", "live": "docs/live-b.jsonc"},
        },
    )

    findings = check_deployments(load_deploy_manifest(path))

    assert len(findings) == 1
    assert "read the same credentials" in findings[0]
    assert "own the order book" in findings[0]


def test_two_bots_on_one_runtime_directory_is_reported_before_shipping(
    tmp_path: Path,
) -> None:
    """flock 이 기동을 거부하는 것을, 배송 전에 답으로 바꾼다."""

    strategy, first = write_split_bot(tmp_path / "docs", live_name="live-a.jsonc")
    second = tmp_path / "docs" / "live-b.jsonc"
    document = json.loads(first.read_text(encoding="utf-8"))
    document["venue"]["credentials"]["api_key_env"] = "OHLRYN_B_API_KEY"
    second.write_text(json.dumps(document), encoding="utf-8")
    path = write_manifest(
        tmp_path,
        bots={
            "bot-a": {"config": "docs/strategy.jsonc", "live": "docs/live-a.jsonc"},
            "bot-b": {"config": "docs/strategy.jsonc", "live": "docs/live-b.jsonc"},
        },
    )

    findings = check_deployments(load_deploy_manifest(path))

    assert len(findings) == 1
    assert "share the runtime directory" in findings[0]


def test_a_document_this_host_does_not_have_is_a_finding_not_a_stop(
    tmp_path: Path,
) -> None:
    """한 봇의 문서가 이 호스트에 없다고 나머지에 대한 답을 포기하지 않는다."""

    write_split_bot(tmp_path / "docs")
    path = write_manifest(
        tmp_path,
        bots={
            "bot-a": {"config": "docs/strategy.jsonc", "live": "docs/live.jsonc"},
            "elsewhere": {"config": "docs/absent.jsonc"},
        },
    )

    findings = check_deployments(load_deploy_manifest(path))

    assert len(findings) == 1
    assert findings[0].startswith("bots.elsewhere:")


def test_a_server_a_bot_names_has_to_be_declared(tmp_path: Path) -> None:
    """선언 안 한 서버를 가리키면 오타가 조용히 로컬 배포가 된다."""

    write_split_bot(tmp_path / "docs")
    path = write_manifest(
        tmp_path,
        bots={"bot-a": {"config": "docs/strategy.jsonc", "server": "typo"}},
        servers={"server1": {"host": "ops@10.0.1.20"}},
    )

    with pytest.raises(LiveConfigError, match="not a declared server: server1"):
        load_deploy_manifest(path)


def test_an_unknown_bot_name_says_which_names_exist(tmp_path: Path) -> None:
    """오타를 낸 사람에게 필요한 것은 파일을 다시 여는 일이 아니다."""

    manifest = load_deploy_manifest(_one_bot(tmp_path))

    with pytest.raises(LiveConfigError, match="it states: bot-a"):
        manifest.bot("bot-b")


def test_the_manifest_is_held_to_this_engine_version(tmp_path: Path) -> None:
    """세 문서가 같은 버전을 말한다 -- 어느 것도 엉뚱한 엔진이 읽을 수 없다."""

    path = _one_bot(tmp_path)
    document = json.loads(path.read_text(encoding="utf-8"))
    document["schema_version"] = 2
    path.write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(LiveConfigError, match="deploy manifest requires schema_version 1"):
        load_deploy_manifest(path)


def test_a_manifest_with_no_bots_is_refused(tmp_path: Path) -> None:
    """봇이 없는 매니페스트는 빈 배포가 아니라 쓰다 만 파일이다."""

    with pytest.raises(LiveConfigError, match="at least one bot"):
        load_deploy_manifest(write_manifest(tmp_path))
