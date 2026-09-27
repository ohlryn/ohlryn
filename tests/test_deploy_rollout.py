"""What deploying one bot does, as a plan read before anything runs.

Nothing here reaches a network. The plan is a list of commands with labels, so
the tests are about the plan: what is shipped, what names the release, what the
unit says, and the one ordering that matters -- the new release is checked while
the old process is still running, so a bundle that does not assemble never
becomes a stopped bot.
"""

from __future__ import annotations

import hashlib
import json
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest
from _bot_configs import SERVING, bot, write_manifest, write_split_bot

from ohlryn.application.live.deploy import load_deploy_manifest
from ohlryn.application.live.errors import LiveConfigError
from ohlryn.application.live.rollout import _verify_bundle, build_bundle, build_deploy_plan
from ohlryn.application.root import OHLRYN_ROOT_ENV

_SERVERS = {
    "server1": {
        "host": "ops@10.0.1.20",
        "release_root": "/srv/ohlryn/releases",
        "service_user": "ohlryn",
        "ohlryn": "/srv/ohlryn/venv/bin/ohlryn",
    }
}


def _manifest(tmp_path: Path, **entry_fields) -> Path:
    """One deployable bot, with its documents and workspace under the manifest."""

    workspace = tmp_path / "workspace"
    (workspace / "strategies").mkdir(parents=True)
    (workspace / "strategies" / "demo.py").write_text("# strategy\n", encoding="utf-8")
    (workspace / "__pycache__").mkdir()
    (workspace / "__pycache__" / "stale.pyc").write_bytes(b"\x00")
    _strategy, live = write_split_bot(
        tmp_path, bot(workspace={"source": "external", "path": "workspace"})
    )
    # 원장은 번들 밖에 산다. 배포는 그것을 요구하고, 그 이유를 고정하는 테스트가
    # 아래에 따로 있다 -- 여기서는 다른 것을 보려고 조건을 맞춘다.
    document = json.loads(live.read_text(encoding="utf-8"))
    document["runtime"]["directory"] = str(tmp_path.parent / f"state-{tmp_path.name}")
    live.write_text(json.dumps(document), encoding="utf-8")
    entry = {
        "config": "strategy.jsonc",
        "live": "live.jsonc",
        "server": "server1",
        "serving": SERVING,
        **entry_fields,
    }
    return write_manifest(tmp_path, bots={"bot-a": entry}, servers=_SERVERS)


def _plan(tmp_path: Path, **entry_fields):
    return build_deploy_plan(load_deploy_manifest(_manifest(tmp_path, **entry_fields)), "bot-a")


def _labels(plan) -> list[str]:
    return [step.label for step in plan.steps]


def test_the_bundle_is_the_manifest_its_documents_and_the_workspace(tmp_path: Path) -> None:
    """한 봇이 뜨는 데 필요한 것 전부가 한 번에 간다 -- 그리고 그것만 간다."""

    plan = _plan(tmp_path)

    shipped = {entry.relative.as_posix() for entry in plan.bundle.files}
    assert shipped == {
        "ohlryn-deploy.jsonc",
        "strategy.jsonc",
        "live.jsonc",
        "workspace/strategies/demo.py",
    }


def test_package_sources_are_shipped_with_the_strategy_workspace(tmp_path: Path) -> None:
    package = tmp_path / "consumer_package"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "helper.py").write_text("VALUE = 1\n", encoding="utf-8")

    plan = _plan(tmp_path, sources=["consumer_package"])

    shipped = {entry.relative.as_posix() for entry in plan.bundle.files}
    assert "consumer_package/__init__.py" in shipped
    assert "consumer_package/helper.py" in shipped


def test_explicit_source_files_do_not_ship_local_cache_files(tmp_path: Path) -> None:
    package = tmp_path / "consumer_package"
    package.mkdir()
    (package / "helper.py").write_text("VALUE = 1\n", encoding="utf-8")
    (package / ".mypy_cache").mkdir()
    (package / ".mypy_cache" / "local.json").write_text("{}", encoding="utf-8")

    plan = _plan(tmp_path, sources=["consumer_package/helper.py"])

    shipped = {entry.relative.as_posix() for entry in plan.bundle.files}
    assert "consumer_package/helper.py" in shipped
    assert "consumer_package/.mypy_cache/local.json" not in shipped


def test_package_sources_cannot_escape_the_bundle(tmp_path: Path) -> None:
    outside = tmp_path.parent / f"outside-{tmp_path.name}.py"
    outside.write_text("SECRET = 1\n", encoding="utf-8")
    package = tmp_path / "consumer_package"
    package.mkdir()
    (package / "outside.py").symlink_to(outside)

    with pytest.raises(LiveConfigError, match="outside"):
        _plan(tmp_path, sources=["consumer_package"])


def test_pycache_is_not_shipped(tmp_path: Path) -> None:
    """빌드 산출물은 릴리스의 내용이 아니다.

    담기면 같은 소스가 기계마다 다른 다이제스트를 내고, 다이제스트는 내용을
    가리킨다는 성질을 잃는다.
    """

    plan = _plan(tmp_path)

    assert not any("__pycache__" in entry.relative.as_posix() for entry in plan.bundle.files)


def test_the_digest_names_the_contents(tmp_path: Path) -> None:
    """디스크 위 내용의 함수다 -- 두 번 읽으면 같고, 한 바이트가 달라지면 다르다."""

    path = _manifest(tmp_path)
    manifest = load_deploy_manifest(path)

    first = build_bundle(manifest, "bot-a").digest
    again = build_bundle(manifest, "bot-a").digest
    (tmp_path / "workspace" / "strategies" / "demo.py").write_text("# edited\n", encoding="utf-8")
    edited = build_bundle(manifest, "bot-a").digest

    assert first == again
    assert edited != first


def test_the_digest_covers_the_paths_as_well_as_the_bytes(tmp_path: Path) -> None:
    """같은 바이트가 다른 경로에 있으면 다른 배포다.

    워크스페이스 파일 하나를 내용 그대로 다른 디렉터리로 옮긴다. 담기는 내용의
    수도 순서도 그대로이므로, 다이제스트가 **경로를 덮지 않으면 두 배포가 같은
    이름으로 발행된다.** 매니페스트는 워크스페이스 파일을 이름으로 부르지 않아서
    다른 무엇도 바뀌지 않는다 -- 이 성질만 시험한다.
    """

    path = _manifest(tmp_path)
    manifest = load_deploy_manifest(path)
    strategies = tmp_path / "workspace" / "strategies"
    (strategies / "demo.py").unlink()
    (strategies / "one.py").write_text("# only file\n", encoding="utf-8")
    before = build_bundle(manifest, "bot-a")
    # 옮기기 전에 읽어 둔다: BundleFile 은 경로를 들고 있고, 옮긴 뒤에 읽으면
    # 사라진 파일을 읽는다.
    before_bytes = [entry.source.read_bytes() for entry in before.files]

    (strategies / "one.py").unlink()
    moved_into = tmp_path / "workspace" / "lib"
    moved_into.mkdir()
    (moved_into / "one.py").write_text("# only file\n", encoding="utf-8")
    moved = build_bundle(manifest, "bot-a")

    assert before_bytes == [entry.source.read_bytes() for entry in moved.files]
    assert moved.digest != before.digest


def test_the_release_is_named_after_the_digest(tmp_path: Path) -> None:
    """편집한 파일을 재시작이 집어들 수 없다 -- 편집하면 사는 곳이 바뀐다."""

    plan = _plan(tmp_path)

    assert plan.release.as_posix() == f"/srv/ohlryn/releases/bot-a/{plan.bundle.digest}"


def test_the_release_is_published_only_after_every_file_arrives(tmp_path: Path) -> None:
    """반쯤 실린 릴리스가 완전한 것처럼 보이면, 다음 배포가 그것을 찾아 아무것도 안 싣는다."""

    plan = _plan(tmp_path)
    labels = _labels(plan)
    publish = labels.index("publish the release under its digest")

    assert all(
        labels.index(f"copy {entry.relative.as_posix()}") < publish for entry in plan.bundle.files
    )
    incoming = [step for step in plan.steps if ".incoming" in " ".join(step.argv)]
    assert incoming, "files are staged under a name that is not the release"
    # 이미 있는 다이제스트는 덮지 않는다 -- 도는 프로세스가 읽는 파일을 같은
    # 내용으로 다시 쓰는 것은 이득 없는 위험이다.
    assert any("test -d" in " ".join(step.argv) for step in plan.steps)


def test_transferred_bytes_are_checked_before_the_release_can_run(tmp_path: Path) -> None:
    plan = _plan(tmp_path)
    labels = _labels(plan)

    assert (
        labels.index("verify transferred bundle bytes")
        < labels.index("publish the release under its digest")
        < labels.index("verify published bundle bytes")
        < labels.index("assemble the new release without running it")
    )
    source = next(
        entry for entry in plan.bundle.files if entry.relative.as_posix() == "strategy.jsonc"
    )
    transfer_check = next(
        step for step in plan.steps if step.label == "verify transferred bundle bytes"
    )
    assert source.sha256 in transfer_check.argv[-1]


def test_managed_environment_is_installed_and_verified_before_doctor(tmp_path: Path) -> None:
    source = tmp_path.parent / f"{tmp_path.name}-bot.env"
    source.write_text('API_KEY="secret-value"\n', encoding="utf-8")
    source.chmod(0o600)
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    target = f"/etc/ohlryn-bots/secrets/bot-a/{digest}.env"
    manifest = load_deploy_manifest(_manifest(tmp_path, env_files=[target]))

    plan = build_deploy_plan(manifest, "bot-a", environment_files=[source])

    labels = _labels(plan)
    assert labels.index("install managed environment") < labels.index(
        "assemble the new release without running it"
    )
    assert labels.index("verify managed environment") < labels.index(
        "assemble the new release without running it"
    )
    managed = plan.environment_files[0]
    assert managed.source == source
    assert managed.target.as_posix() == target
    assert managed.sha256 == digest
    assert all(entry.source != source for entry in plan.bundle.files)
    assert f"EnvironmentFile={target}" in plan.unit_text
    doctor = next(
        step for step in plan.steps if step.label == "assemble the new release without running it"
    )
    assert f"--property=EnvironmentFile={target}" in doctor.argv[2]
    assert "secret-value" not in "\n".join(
        argument for step in plan.steps for argument in step.argv
    )
    install = next(step for step in plan.steps if step.label == "install managed environment")
    assert 'stat -c %a /etc/ohlryn-bots/secrets/bot-a)" = 700' in install.argv[-1]
    assert 'stat -c %U:%G /etc/ohlryn-bots/secrets/bot-a)" = ohlryn:ohlryn' in install.argv[-1]


def test_managed_environment_refuses_a_locally_readable_secret_file(tmp_path: Path) -> None:
    source = tmp_path.parent / f"{tmp_path.name}-bot.env"
    source.write_text('API_KEY="secret-value"\n', encoding="utf-8")
    source.chmod(0o644)
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    manifest = load_deploy_manifest(
        _manifest(
            tmp_path,
            env_files=[f"/etc/ohlryn-bots/secrets/bot-a/{digest}.env"],
        )
    )

    with pytest.raises(LiveConfigError, match="mode 0600"):
        build_deploy_plan(manifest, "bot-a", environment_files=[source])


def test_managed_environment_requires_a_content_addressed_remote_path(tmp_path: Path) -> None:
    source = tmp_path.parent / f"{tmp_path.name}-bot.env"
    source.write_text('API_KEY="secret-value"\n', encoding="utf-8")
    source.chmod(0o600)
    manifest = load_deploy_manifest(
        _manifest(tmp_path, env_files=["/etc/ohlryn-bots/secrets/bot-a/current.env"])
    )

    with pytest.raises(LiveConfigError, match="must include its SHA-256"):
        build_deploy_plan(manifest, "bot-a", environment_files=[source])


def test_managed_environment_requires_one_source_for_each_remote_file(tmp_path: Path) -> None:
    source = tmp_path.parent / f"{tmp_path.name}-bot.env"
    source.write_text('API_KEY="secret-value"\n', encoding="utf-8")
    source.chmod(0o600)
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    manifest = load_deploy_manifest(
        _manifest(
            tmp_path,
            env_files=[
                f"/etc/ohlryn-bots/secrets/bot-a/{digest}.env",
                f"/etc/ohlryn-bots/secrets/bot-a/{digest}-console.env",
            ],
        )
    )

    with pytest.raises(LiveConfigError, match="2 remote environment files but 1 local"):
        build_deploy_plan(manifest, "bot-a", environment_files=[source])


def test_transferred_byte_check_rejects_a_changed_file(tmp_path: Path) -> None:
    manifest = load_deploy_manifest(_manifest(tmp_path))
    bundle = build_bundle(manifest, "bot-a")
    copied = tmp_path / "copied"
    for entry in bundle.files:
        target = copied / entry.relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(entry.source, target)
    command = _verify_bundle(manifest.servers["server1"], copied, bundle, "verify").argv[-1]

    assert subprocess.run(["sh", "-c", command], check=False, capture_output=True).returncode == 0
    (copied / "strategy.jsonc").write_text("changed", encoding="utf-8")
    assert subprocess.run(["sh", "-c", command], check=False, capture_output=True).returncode != 0


def test_the_new_release_is_checked_before_anything_is_restarted(tmp_path: Path) -> None:
    """이 순서가 이 명령의 핵심이다.

    doctor 는 런타임 디렉터리를 잠그지 않으므로 옛 프로세스가 도는 동안 새
    릴리스를 조립해 볼 수 있다. 조립 안 되는 번들을 찾는 비용이 0인 유일한
    순간이고, 순서가 뒤집히면 그 비용은 멈춰 있는 봇이 된다.
    """

    labels = _labels(_plan(tmp_path))

    assert labels.index("assemble the new release without running it") < labels.index(
        "restart the bot on the new release"
    )


def test_the_check_uses_the_unit_user_and_environment_files(tmp_path: Path) -> None:
    """재시작 전 검사도 실제 unit과 같은 사용자와 환경을 받아야 한다."""

    step = next(
        step
        for step in _plan(
            tmp_path,
            env_files=["/etc/ohlryn/bot-a.env", "/etc/ohlryn/bot-a-console.env"],
        ).steps
        if step.label.startswith("assemble the new")
    )

    assert "sudo -n systemd-run" in step.argv[2]
    assert "--uid=ohlryn" in step.argv[2]
    assert "--property=EnvironmentFile=/etc/ohlryn/bot-a.env" in step.argv[2]
    assert "--property=EnvironmentFile=/etc/ohlryn/bot-a-console.env" in step.argv[2]
    assert "--property=Environment=OHLRYN_ROOT=/var/lib/ohlryn" in step.argv[2]
    assert " OHLRYN_ROOT=/var/lib/ohlryn " in step.argv[2]
    assert "/srv/ohlryn/venv/bin/ohlryn live doctor" in step.argv[2]


def test_the_unit_runs_the_release_and_nothing_else(tmp_path: Path) -> None:
    """설정값이 전부 문서에 있으므로 명령줄은 릴리스만 가리킨다."""

    plan = _plan(tmp_path)

    assert (
        f"ExecStart=/usr/bin/env PYTHONPATH={plan.release} OHLRYN_ROOT=/var/lib/ohlryn "
        f"/srv/ohlryn/venv/bin/ohlryn live run "
        f"--deploy {plan.release}/ohlryn-deploy.jsonc --bot bot-a" in plan.unit_text
    )
    assert "User=ohlryn" in plan.unit_text
    assert f"WorkingDirectory={plan.release}" in plan.unit_text
    assert 'Environment="OHLRYN_ROOT=/var/lib/ohlryn"' in plan.unit_text


def test_an_existing_ohlryn_bot_unit_is_the_one_deployed(tmp_path: Path) -> None:
    plan = _plan(tmp_path, unit_name="ohlryn-bot-bot-a.service")

    assert plan.unit_name == "ohlryn-bot-bot-a.service"
    assert any(
        "systemctl restart ohlryn-bot-bot-a.service" in " ".join(step.argv) for step in plan.steps
    )
    assert not any(
        "systemctl restart ohlryn-bot-a.service" in " ".join(step.argv) for step in plan.steps
    )
    assert _labels(plan)[0] == "refuse a competing Ohlryn unit"


def test_competing_unit_check_proceeds_when_systemctl_has_never_heard_of_it(
    tmp_path: Path,
) -> None:
    """A brand-new host's ``systemctl is-enabled`` on a unit that was never
    installed prints nothing to stdout (the error goes to stderr) and exits
    non-zero -- it does not print the literal string ``not-found`` this
    guard's case pattern originally only accepted. Found rehearsing a real
    deploy against a container that had never run this unit before: the
    guard refused every deploy on a genuinely clean host, which is exactly
    the host this check exists to allow."""

    plan = _plan(tmp_path)
    remote_command = plan.steps[0].argv[2]
    assert remote_command.startswith("sh -c ")

    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir()
    (fake_bin / "systemctl").write_text(
        "#!/bin/sh\n"
        'if [ "$1" = is-active ]; then echo inactive; exit 0; fi\n'
        'if [ "$1" = is-enabled ]; then '
        'echo "Failed to get unit file state: No such file or directory" >&2; exit 1; fi\n'
    )
    (fake_bin / "systemctl").chmod(0o755)

    import os

    result = subprocess.run(
        ["sh", "-c", remote_command],
        env={**os.environ, "PATH": f"{fake_bin}:{os.environ['PATH']}"},
    )

    assert result.returncode == 0


def test_new_release_is_checked_before_the_live_unit_is_replaced(tmp_path: Path) -> None:
    labels = _labels(_plan(tmp_path, unit_name="ohlryn-bot-bot-a.service"))

    assert labels.index("assemble the new release without running it") < labels.index(
        "install the unit"
    )


def test_replaced_unit_is_saved_for_manual_rollback(tmp_path: Path) -> None:
    plan = _plan(tmp_path, unit_name="ohlryn-bot-bot-a.service")
    backup = next(step for step in plan.steps if step.label == "preserve the previous unit")
    labels = _labels(plan)

    assert (
        labels.index("assemble the new release without running it")
        < labels.index("preserve the previous unit")
        < labels.index("install the unit")
    )
    assert "/etc/systemd/system/ohlryn-bot-bot-a.service" in " ".join(backup.argv)
    assert f"ohlryn-bot-bot-a.service.before-{plan.bundle.digest}" in " ".join(backup.argv)


def test_redeploying_an_old_bundle_saves_the_unit_it_actually_replaces(tmp_path: Path) -> None:
    plan = _plan(tmp_path, unit_name="ohlryn-bot-bot-a.service")
    backup = next(step for step in plan.steps if step.label == "preserve the previous unit")
    command = shlex.split(backup.argv[-1])[-1].replace("/etc/systemd/system", str(tmp_path))
    current = tmp_path / plan.unit_name
    saved = tmp_path / f"{plan.unit_name}.before-{plan.bundle.digest}"
    current.write_text("first unit", encoding="utf-8")

    subprocess.run(["sh", "-c", command], check=True)
    assert saved.read_text(encoding="utf-8") == "first unit"
    current.write_text("later unit", encoding="utf-8")
    subprocess.run(["sh", "-c", command], check=True)
    assert saved.read_text(encoding="utf-8") == "later unit"


def test_bundle_root_is_on_the_new_process_and_doctor_import_path(tmp_path: Path) -> None:
    plan = _plan(tmp_path)
    doctor = next(
        step for step in plan.steps if step.label == "assemble the new release without running it"
    )

    assert f"ExecStart=/usr/bin/env PYTHONPATH={plan.release}" in plan.unit_text
    assert f"PYTHONPATH={plan.release}" in doctor.argv[2]


def test_an_unrelated_unit_name_cannot_be_taken_over(tmp_path: Path) -> None:
    with pytest.raises(LiveConfigError, match="unit_name"):
        _plan(tmp_path, unit_name="important.service")


def test_the_unit_stops_the_run_with_the_signal_it_handles(tmp_path: Path) -> None:
    """SIGINT 라야 실행이 틱을 끝내고 런타임 디렉터리를 놓는다.

    기본값 SIGTERM 이면 커널이 기술자를 닫을 때까지 잠금이 남는다.
    """

    unit = _plan(tmp_path).unit_text

    assert "KillSignal=SIGINT" in unit
    assert "TimeoutStopSec=30" in unit


def test_env_files_reach_the_unit(tmp_path: Path) -> None:
    """systemd 가 프로세스 전에 읽는다 -- 프로세스는 그 파일을 보지 않으므로 순환이 없다."""

    unit = _plan(
        tmp_path,
        env_files=["/etc/ohlryn/bot-a.env", "/etc/ohlryn/bot-a-console.env"],
    ).unit_text

    assert "EnvironmentFile=/etc/ohlryn/bot-a.env\n" in unit
    assert "EnvironmentFile=/etc/ohlryn/bot-a-console.env\n" in unit


def test_a_relative_env_file_is_refused(tmp_path: Path) -> None:
    """상대 경로는 systemd 가 어느 디렉터리에 있었는지에 따라 달라진다."""

    with pytest.raises(LiveConfigError, match="must be an absolute path"):
        load_deploy_manifest(_manifest(tmp_path, env_files=["bot-a.env"]))


def test_a_disabled_bot_is_disabled_at_boot_rather_than_enabled(tmp_path: Path) -> None:
    """꺼둔 선언은 재부팅을 넘어 지켜져야 한다 -- 안 그러면 다음 부팅에 살아난다."""

    labels = _labels(_plan(tmp_path, enabled=False))

    assert "disable at boot" in labels
    assert "enable at boot" not in labels


def test_a_bot_with_no_server_says_how_to_run_it_here(tmp_path: Path) -> None:
    """여기에 배포한다는 것은 그냥 여기서 돌리는 것이다 -- 반쪽 기능을 만들지 않는다."""

    write_split_bot(tmp_path)
    path = write_manifest(tmp_path, bots={"local": {"config": "strategy.jsonc"}})

    with pytest.raises(LiveConfigError, match="ohlryn live run --deploy"):
        build_deploy_plan(load_deploy_manifest(path), "local")


def test_a_server_without_a_release_root_cannot_receive_a_bundle(tmp_path: Path) -> None:
    """어디에 둘지 모르는 배포는 조용히 기본 경로를 고르면 안 된다."""

    write_split_bot(tmp_path)
    path = write_manifest(
        tmp_path,
        bots={"bot-a": {"config": "strategy.jsonc", "server": "server1"}},
        servers={"server1": {"host": "ops@10.0.1.20"}},
    )

    with pytest.raises(LiveConfigError, match="needs release_root"):
        build_deploy_plan(load_deploy_manifest(path), "bot-a")


def test_a_document_outside_the_manifests_directory_is_refused(tmp_path: Path) -> None:
    """번들의 뿌리는 매니페스트의 디렉터리다.

    밖의 문서를 평평하게 눌러 담으면 경로가 바뀌고, 그 경로 위에서 잡힌
    다이제스트가 가리키는 것이 달라진다.
    """

    outside = tmp_path / "outside"
    write_split_bot(outside)
    inside = tmp_path / "bundle"
    inside.mkdir()
    path = write_manifest(
        inside,
        bots={"bot-a": {"config": "../outside/strategy.jsonc", "server": "server1"}},
        servers=_SERVERS,
    )

    with pytest.raises(LiveConfigError, match="outside it"):
        build_deploy_plan(load_deploy_manifest(path), "bot-a")


def test_every_remote_argument_is_quoted(tmp_path: Path) -> None:
    """원격 셸에 넘기는 것은 전부 인용된다 -- 경로 하나가 명령이 되지 않게."""

    import shlex

    root = tmp_path / "odd name"
    path = _manifest(root)

    plan = build_deploy_plan(load_deploy_manifest(path), "bot-a")

    for step in plan.steps:
        if step.argv[0] == "ssh":
            # 원격 명령은 한 문자열이고, 그것을 다시 쪼갤 수 있어야 한다.
            assert shlex.split(step.argv[2])


# ---------------------------------------------------------------------------
# The command. Nothing below runs ssh: `subprocess.run` is replaced, and the
# first thing each test asserts is that it was not called at all.
# ---------------------------------------------------------------------------


@pytest.fixture
def recorded(monkeypatch, tmp_path):
    """Every command the deploy would run, without running one."""

    calls: list[tuple[tuple[str, ...], str | None]] = []
    exits = {"code": 0, "fail_at": None}

    class _Completed:
        def __init__(self, returncode: int) -> None:
            self.returncode = returncode

    def _run(argv, *, input=None, text=None, check=None):
        calls.append((tuple(argv), input))
        if exits["fail_at"] is not None and len(calls) == exits["fail_at"]:
            return _Completed(1)
        return _Completed(0)

    monkeypatch.setattr("subprocess.run", _run)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    return calls, exits


def test_the_plan_is_printed_and_nothing_runs_without_yes(tmp_path: Path, recorded, capsys) -> None:
    """이 명령은 살아 있는 계좌를 든 프로세스를 멈춘다 -- 말하는 것이 하는 것만큼 값어치가 있다."""

    from ohlryn.cli import main

    calls, _ = recorded
    manifest = _manifest(tmp_path)

    assert main(["deploy", "--deploy", str(manifest), "--bot", "bot-a"]) == 0

    assert calls == []
    out = capsys.readouterr().out
    assert "bot bot-a -> server server1" in out
    assert "assemble the new release without running it" in out
    assert "server unchanged: pass --yes to run this plan" in out


def test_deploy_preview_is_concise_and_records_its_plan(tmp_path: Path, recorded, capsys) -> None:
    from ohlryn.cli import main

    manifest = _manifest(tmp_path)
    receipts = tmp_path / "receipts"
    assert (
        main(
            ["deploy", "--deploy", str(manifest), "--bot", "bot-a", "--receipt-dir", str(receipts)]
        )
        == 0
    )

    output = capsys.readouterr().out
    assert "assemble the new release without running it" in output
    assert "ssh " not in output
    assert "plan " in output
    receipt_path = next(receipts.glob("*.json"))
    receipt = json.loads(receipt_path.read_text())
    assert receipt["status"] == "planned"
    assert receipt["bundle_digest"] in output
    assert receipt["unit"] == "ohlryn-bot-a.service"
    assert receipt["completed_steps"] == []
    assert receipt["planned_steps"][-1] == "verify it is running"
    assert receipt["rollback_unit"] in output


def test_deploy_receipt_defaults_to_the_machine_root(
    tmp_path: Path, recorded, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ohlryn.cli import main

    root = tmp_path / "ohlryn"
    monkeypatch.setenv(OHLRYN_ROOT_ENV, str(root))

    assert main(["deploy", "--deploy", str(_manifest(tmp_path)), "--bot", "bot-a"]) == 0

    receipt = json.loads(next((root / "deploy-records").glob("*.json")).read_text())
    assert receipt["status"] == "planned"


def test_deploy_preview_records_a_managed_environment_without_its_values(
    tmp_path: Path, recorded, capsys
) -> None:
    from ohlryn.cli import main

    source = tmp_path.parent / f"{tmp_path.name}-bot.env"
    source.write_text('API_KEY="secret-value"\n', encoding="utf-8")
    source.chmod(0o600)
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    target = f"/etc/ohlryn-bots/secrets/bot-a/{digest}.env"
    manifest = _manifest(tmp_path, env_files=[target])
    receipts = tmp_path / "receipts"

    assert (
        main(
            [
                "deploy",
                "--deploy",
                str(manifest),
                "--bot",
                "bot-a",
                "--environment-file",
                str(source),
                "--receipt-dir",
                str(receipts),
            ]
        )
        == 0
    )

    output = capsys.readouterr().out
    receipt = json.loads(next(receipts.glob("*.json")).read_text())
    assert f"environment {digest[:12]} -> {target}" in output
    assert receipt["environment_files"] == {target: digest}
    assert "secret-value" not in output
    assert "secret-value" not in json.dumps(receipt)


def test_deploy_receipt_names_the_verified_run(tmp_path: Path, recorded) -> None:
    from ohlryn.cli import main

    manifest = _manifest(tmp_path)
    config = tmp_path / "strategy.jsonc"
    document = json.loads(config.read_text())
    document["strategies"][0]["verified_run"] = "/var/lib/ohlryn/verified/bot-a/reviewed"
    config.write_text(json.dumps(document))
    receipts = tmp_path / "receipts"

    assert (
        main(
            ["deploy", "--deploy", str(manifest), "--bot", "bot-a", "--receipt-dir", str(receipts)]
        )
        == 0
    )

    receipt = json.loads(next(receipts.glob("*.json")).read_text())
    assert receipt["verified_runs"] == {"demo-momentum": "/var/lib/ohlryn/verified/bot-a/reviewed"}


def test_deploy_shows_commands_only_when_requested(tmp_path: Path, recorded, capsys) -> None:
    from ohlryn.cli import main

    manifest = _manifest(tmp_path)
    assert (
        main(
            [
                "deploy",
                "--deploy",
                str(manifest),
                "--bot",
                "bot-a",
                "--show-commands",
                "--receipt-dir",
                str(tmp_path / "receipts"),
            ]
        )
        == 0
    )
    assert "ssh " in capsys.readouterr().out


def test_receipt_failure_prevents_remote_deploy(
    tmp_path: Path, recorded, monkeypatch, capsys
) -> None:
    from ohlryn.cli import main

    manifest = _manifest(tmp_path)
    calls, _ = recorded
    monkeypatch.setattr(
        "ohlryn.application.live.deploy_receipt.create_deploy_receipt",
        lambda *args: (_ for _ in ()).throw(OSError("disk full")),
    )

    assert main(["deploy", "--deploy", str(manifest), "--bot", "bot-a", "--yes"]) == 2
    assert calls == []
    assert "cannot write plan receipt" in capsys.readouterr().err


def test_deploy_receipt_records_success_and_failure(tmp_path: Path, recorded) -> None:
    from ohlryn.cli import main

    manifest = _manifest(tmp_path)
    calls, exits = recorded
    receipts = tmp_path / "receipts"
    args = [
        "deploy",
        "--deploy",
        str(manifest),
        "--bot",
        "bot-a",
        "--yes",
        "--receipt-dir",
        str(receipts),
    ]

    exits["fail_at"] = 3
    assert main(args) == 1
    failed = json.loads(next(receipts.glob("*.json")).read_text())
    assert failed["status"] == "failed"
    assert len(failed["completed_steps"]) == 2
    assert failed["failed_step"]["index"] == 3
    assert failed["failed_step"]["exit_code"] == 1

    calls.clear()
    exits["fail_at"] = None
    assert main(args) == 0
    all_receipts = [json.loads(path.read_text()) for path in receipts.glob("*.json")]
    deployed = next(row for row in all_receipts if row["status"] == "deployed")
    assert len(deployed["completed_steps"]) == len(
        build_deploy_plan(load_deploy_manifest(manifest), "bot-a").steps
    )


def test_yes_runs_every_step_in_order(tmp_path: Path, recorded, capsys) -> None:
    """계획에 적힌 것이 실행되는 것이고, 순서도 같다."""

    from ohlryn.cli import main

    calls, _ = recorded
    manifest = _manifest(tmp_path)
    plan = build_deploy_plan(load_deploy_manifest(manifest), "bot-a")

    assert main(["deploy", "--deploy", str(manifest), "--bot", "bot-a", "--yes"]) == 0

    assert [argv for argv, _ in calls] == [step.argv for step in plan.steps]
    assert "deployed" in capsys.readouterr().out


def test_the_unit_is_fed_on_stdin_and_never_written_locally(tmp_path: Path, recorded) -> None:
    """운영자 디스크에 렌더된 유닛을 남길 이유가 없다."""

    from ohlryn.cli import main

    calls, _ = recorded
    manifest = _manifest(tmp_path)
    plan = build_deploy_plan(load_deploy_manifest(manifest), "bot-a")

    main(["deploy", "--deploy", str(manifest), "--bot", "bot-a", "--yes"])

    with_input = [(argv, text) for argv, text in calls if text is not None]
    assert len(with_input) == 1
    assert with_input[0][1] == plan.unit_text
    assert not list(tmp_path.glob("*.service"))


def test_a_failed_step_stops_the_deploy_there(tmp_path: Path, recorded, capsys) -> None:
    """실패한 뒤에도 계속 밀면, 재시작은 실려 있지 않은 릴리스를 가리킨다."""

    from ohlryn.cli import main

    calls, exits = recorded
    exits["fail_at"] = 3
    manifest = _manifest(tmp_path)

    assert main(["deploy", "--deploy", str(manifest), "--bot", "bot-a", "--yes"]) == 1

    assert len(calls) == 3
    assert "deploy stopped at step 3" in capsys.readouterr().err


def test_a_manifest_that_does_not_resolve_is_a_refusal_not_a_traceback(
    tmp_path: Path, recorded, capsys
) -> None:
    """배포 명령의 거절은 종료 코드여야 한다 -- 스크립트가 읽는 것이 그것이다."""

    from ohlryn.cli import main

    calls, _ = recorded

    assert main(["deploy", "--deploy", str(tmp_path / "absent.jsonc"), "--bot", "bot-a"]) == 2

    assert calls == []
    assert "deploy error:" in capsys.readouterr().err


def test_a_runtime_directory_inside_the_bundle_is_refused_for_a_deployed_bot(
    tmp_path: Path,
) -> None:
    """릴리스가 번들을 교체하므로, 번들 안의 원장은 배포마다 새로 시작한다.

    체크포인트와 이벤트 로그와 봇 자기 로그가 함께 간다 -- 그 릴리스가 왜
    필요했는지 기록한 로그까지. 가이드가 경고하는 그것을 계획이 실제로
    거절하는지 본다.
    """

    workspace = tmp_path / "workspace" / "strategies"
    workspace.mkdir(parents=True)
    (workspace / "demo.py").write_text("# strategy\n", encoding="utf-8")
    _strategy, live = write_split_bot(
        tmp_path, bot(workspace={"source": "external", "path": "workspace"})
    )
    document = json.loads(live.read_text(encoding="utf-8"))
    document["runtime"]["directory"] = "runtime"  # 문서 옆, 곧 번들 안
    live.write_text(json.dumps(document), encoding="utf-8")
    path = write_manifest(
        tmp_path,
        bots={
            "bot-a": {
                "config": "strategy.jsonc",
                "live": "live.jsonc",
                "server": "server1",
                "serving": SERVING,
            }
        },
        servers=_SERVERS,
    )

    with pytest.raises(LiveConfigError, match="inside the bundle"):
        build_deploy_plan(load_deploy_manifest(path), "bot-a")


def test_the_same_layout_is_fine_for_a_bot_that_runs_here(tmp_path: Path) -> None:
    """번들 안으로 풀리는 것은 사람이 자기 기계에서 돌릴 때의 올바른 답이다.

    committed example 이 정확히 그렇게 한다. 배포될 때만 문제이므로 배포될 때만
    거절한다.
    """

    workspace = tmp_path / "workspace" / "strategies"
    workspace.mkdir(parents=True)
    (workspace / "demo.py").write_text("# strategy\n", encoding="utf-8")
    write_split_bot(tmp_path, bot(workspace={"source": "external", "path": "workspace"}))
    path = write_manifest(
        tmp_path,
        bots={"here": {"config": "strategy.jsonc", "live": "live.jsonc", "serving": SERVING}},
    )

    assert load_deploy_manifest(path).bot("here").is_local


@pytest.mark.parametrize(
    ("release_root", "refusal"),
    [("releases", "absolute path"), ("/", "filesystem root")],
)
def test_a_release_root_a_deploy_should_not_act_on_is_refused(
    tmp_path: Path, release_root: str, refusal: str
) -> None:
    """계획은 이 아래에 디렉터리를 만들고 staging 하나를 rm -rf 로 지운다.

    상대 경로는 ssh 세션이 시작된 디렉터리를 기준으로 읽히므로 릴리스가 아무도
    고르지 않은 곳에 내린다. 파일시스템 뿌리는 수행할 값이 아니라 거절할 오타다.
    """

    workspace = tmp_path / "workspace" / "strategies"
    workspace.mkdir(parents=True)
    (workspace / "demo.py").write_text("# strategy\n", encoding="utf-8")
    _strategy, live = write_split_bot(
        tmp_path, bot(workspace={"source": "external", "path": "workspace"})
    )
    # 원장을 번들 밖으로 옮긴다. 안에 두면 이 테스트가 release_root 가 아니라
    # 그 검사에 걸려 통과한다 -- 그 메시지도 "absolute path" 를 담고 있어서
    # match 가 맞아 버린다.
    document = json.loads(live.read_text(encoding="utf-8"))
    document["runtime"]["directory"] = str(tmp_path.parent / f"state-{tmp_path.name}")
    live.write_text(json.dumps(document), encoding="utf-8")
    path = write_manifest(
        tmp_path,
        bots={
            "bot-a": {
                "config": "strategy.jsonc",
                "live": "live.jsonc",
                "server": "server1",
                "serving": SERVING,
            }
        },
        servers={"server1": {"host": "ops@10.0.1.20", "release_root": release_root}},
    )

    with pytest.raises(LiveConfigError, match=refusal):
        build_deploy_plan(load_deploy_manifest(path), "bot-a")
