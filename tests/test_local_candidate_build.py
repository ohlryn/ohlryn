"""Exercise real capsules, local fixture data and backtests; stub only the remote host."""

import io
import json
import shutil
import subprocess
import sys
from dataclasses import replace
from pathlib import Path, PurePosixPath

import pytest
from test_local_candidate_verification import data_identity, target_check

from ohlryn.application.live.build_candidate import build_candidate_for_bot
from ohlryn.application.live.candidate_progress import CandidateProgress
from ohlryn.application.live.deploy import ServerSettings, load_deploy_manifest
from ohlryn.application.live.errors import LiveConfigError
from ohlryn.cli import main
from ohlryn.deployment import EngineWheel, local_store, read_artifact, runtime_target
from ohlryn.deployment.contract import TARGET_IMPORT_CHECK

# Builds the repository's own wheel and locks `ohlryn[deploy]`: the build
# backend and every runtime dependency come from the public index.
pytestmark = [pytest.mark.network, pytest.mark.integration]


@pytest.fixture(scope="module")
def current_engine(tmp_path_factory):
    output = tmp_path_factory.mktemp("local-candidate-engine")
    subprocess.run(
        ["uv", "build", "--wheel", "--out-dir", str(output), str(Path(__file__).parents[1])],
        check=True,
        capture_output=True,
        text=True,
    )
    return EngineWheel.from_path(next(output.glob("*.whl")), git_ref="a" * 40)


def test_remote_candidate_backtests_local_fixture_and_reuses_run_on_server_data_change(
    tmp_path, monkeypatch, current_engine
):
    import ohlryn.application.live.build_candidate as builder

    project = tmp_path / "demo"
    assert main(["init", str(project)]) == 0
    monkeypatch.setenv("OHLRYN_ROOT", str(project))
    bot = load_deploy_manifest(project / "deploy.toml").bot("demo")
    bot = replace(bot, strategies=bot.strategies[:1])

    def resolve_engine(output):
        output.mkdir()
        path = output / current_engine.path.name
        shutil.copy2(current_engine.path, path)
        return EngineWheel.from_path(path, git_ref=current_engine.git_ref), path.as_uri()

    monkeypatch.setattr(builder, "_resolve_installed_engine", resolve_engine)
    backtests = []
    real_popen = subprocess.Popen

    def capture_popen(argv, *args, **kwargs):
        if "backtest" in argv:
            backtests.append(argv)
        return real_popen(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", capture_popen)
    target = {**runtime_target(), "sys_platform": "linux"}
    monkeypatch.setattr(builder, "probe_target_over_ssh", lambda _, **_kwargs: target)
    checks = []

    def remote(_server, directory, *, capsule_digest, config_document, progress=None):
        capsule = read_artifact(directory / "capsule.json")
        assert capsule["digest"] == capsule_digest
        assert config_document in capsule["documents"]
        # Exercise the exact probe script against real captured strategy bytes.
        # The host transport/profile is synthetic; this opens no SSH connection.
        subprocess.run(
            [
                sys.executable,
                "-c",
                TARGET_IMPORT_CHECK,
                str(directory / "payload" / config_document),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        result = target_check(capsule)
        result["inputs"] = data_identity(f"server-{len(checks)}")
        checks.append(result)
        return result

    monkeypatch.setattr(builder, "verify_capsule_over_ssh", remote)
    server = ServerSettings(
        name="test",
        host="never-contact.invalid",
        release_root=None,
        service_user="ohlryn",
        executable="ohlryn",
        managed_root=PurePosixPath("/srv/ohlryn/runtime"),
        reference_root=PurePosixPath("/srv/ohlryn/reference"),
    )
    first_output = io.StringIO()
    first = build_candidate_for_bot(
        bot,
        server=server,
        progress=CandidateProgress(bot.name, stream=first_output, tty=False),
    )
    assert all(f"[{stage}/5]" in first_output.getvalue() for stage in range(1, 6))
    assert "Running backtest simulation" in first_output.getvalue()
    assert "Local backtest verified" in first_output.getvalue()
    output = io.StringIO()
    second = build_candidate_for_bot(
        bot, server=server, progress=CandidateProgress(bot.name, stream=output, tty=False)
    )
    assert all(f"[{stage}/5]" in output.getvalue() for stage in range(1, 6))
    assert "Reused verified local run" in output.getvalue()
    assert "candidate: preparing" not in output.getvalue()
    assert first.candidate_digest != second.candidate_digest
    a = local_store.read_candidate(bot.candidate_root, first.candidate_digest)
    b = local_store.read_candidate(bot.candidate_root, second.candidate_digest)
    assert a["attestation"]["run_digest"] == b["attestation"]["run_digest"]
    assert a["verification"]["local_inputs"] == b["verification"]["local_inputs"]
    assert (
        a["verification"]["target_check"]["inputs"] != b["verification"]["target_check"]["inputs"]
    )
    run = local_store.run_artifact_directory(bot.candidate_root, first.candidate_digest)
    manifest = json.loads((run / "manifest.json").read_text())
    assert manifest["build_attestation"]["capsule_digest"] != first.capsule_digest
    assert manifest["build_attestation"]["capsule_digest"] == a["attestation"]["capsule_digest"]
    assert first.summary == second.summary
    assert len(backtests) == 1

    unpublished = []

    def fail_run_inputs(_root, digest, _inputs):
        unpublished.append(digest)
        raise OSError("cannot publish run inputs")

    monkeypatch.setattr(builder.local_store, "publish_run_inputs", fail_run_inputs)
    failed_output = io.StringIO()
    with pytest.raises(LiveConfigError, match="cannot publish run inputs"):
        build_candidate_for_bot(
            bot,
            server=server,
            progress=CandidateProgress(bot.name, stream=failed_output, tty=False),
        )
    assert len(unpublished) == 1
    assert not local_store.candidate_path(bot.candidate_root, unpublished[0]).exists()
    assert "[5/5] Seal candidate" in failed_output.getvalue()


def test_rust_candidate_runs_the_installed_provider_in_its_capsule_and_never_crosses_reuse(
    tmp_path, monkeypatch, current_engine
):
    from test_build_candidate_cli import install_fake_rust_provider

    import ohlryn.application.live.build_candidate as builder

    project = tmp_path / "demo"
    assert main(["init", str(project)]) == 0
    monkeypatch.setenv("OHLRYN_ROOT", str(project))
    bot = load_deploy_manifest(project / "deploy.toml").bot("demo")
    bot = replace(bot, strategies=bot.strategies[:1])
    assert bot.candidate_root is not None

    def resolve_engine(output):
        output.mkdir()
        path = output / current_engine.path.name
        shutil.copy2(current_engine.path, path)
        return EngineWheel.from_path(path, git_ref=current_engine.git_ref), path.as_uri()

    monkeypatch.setattr(builder, "_resolve_installed_engine", resolve_engine)
    for path in install_fake_rust_provider(tmp_path / "site"):
        monkeypatch.syspath_prepend(str(path))
    backtests = []
    real_popen = subprocess.Popen

    def capture_popen(argv, *args, **kwargs):
        if "backtest" in argv:
            backtests.append(argv)
        return real_popen(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", capture_popen)

    def build(**options):
        progress = CandidateProgress(bot.name, stream=io.StringIO(), tty=False)
        return build_candidate_for_bot(bot, server=None, progress=progress, **options)

    rust = build(backend="rust")
    identity = {"name": "test.rust", "version": "0.1.0"}
    assert rust.summary["backend"] == identity
    assert local_store.read_run_summary(bot.candidate_root, rust.candidate_digest) == rust.summary
    run = local_store.run_artifact_directory(bot.candidate_root, rust.candidate_digest)
    manifest = json.loads((run / "manifest.json").read_text())
    assert manifest["backend"] == identity
    # Stamped by the host inside the release: the provider left it out.
    assert manifest["build_attestation"]["capsule_digest"] == rust.capsule_digest
    assert backtests[-1][-2:] == ["--engine", "rust"]

    python = build()
    assert "backend" not in python.summary
    assert python.candidate_digest != rust.candidate_digest
    assert len(backtests) == 2

    assert build(backend="rust").candidate_digest != rust.candidate_digest
    assert len(backtests) == 3
    assert build().candidate_digest == python.candidate_digest
    assert len(backtests) == 3


def test_remote_python_candidate_never_reuses_a_rust_performance_run(
    tmp_path, monkeypatch, current_engine
):
    from test_build_candidate_cli import install_fake_rust_provider

    import ohlryn.application.live.build_candidate as builder

    project = tmp_path / "demo"
    assert main(["init", str(project)]) == 0
    monkeypatch.setenv("OHLRYN_ROOT", str(project))
    bot = load_deploy_manifest(project / "deploy.toml").bot("demo")
    bot = replace(bot, strategies=bot.strategies[:1])

    def resolve_engine(output):
        output.mkdir()
        path = output / current_engine.path.name
        shutil.copy2(current_engine.path, path)
        return EngineWheel.from_path(path, git_ref=current_engine.git_ref), path.as_uri()

    monkeypatch.setattr(builder, "_resolve_installed_engine", resolve_engine)
    # Editable here, so the release also loads a provider from its source tree.
    for path in install_fake_rust_provider(tmp_path / "site", editable="path"):
        monkeypatch.syspath_prepend(str(path))
    target = {**runtime_target(), "sys_platform": "linux"}
    monkeypatch.setattr(builder, "probe_target_over_ssh", lambda _, **_kwargs: target)

    def remote(_server, directory, *, capsule_digest, config_document, progress=None):
        result = target_check(read_artifact(directory / "capsule.json"))
        result["inputs"] = data_identity("server")
        return result

    monkeypatch.setattr(builder, "verify_capsule_over_ssh", remote)
    backtests = []
    real_popen = subprocess.Popen

    def capture_popen(argv, *args, **kwargs):
        if "backtest" in argv:
            backtests.append(argv)
        return real_popen(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", capture_popen)
    server = ServerSettings(
        name="test",
        host="never-contact.invalid",
        release_root=None,
        service_user="ohlryn",
        executable="ohlryn",
        managed_root=PurePosixPath("/srv/ohlryn/runtime"),
        reference_root=PurePosixPath("/srv/ohlryn/reference"),
    )

    def build(**options):
        progress = CandidateProgress(bot.name, stream=io.StringIO(), tty=False)
        return build_candidate_for_bot(bot, server=server, progress=progress, **options)

    rust = build(backend="rust")
    assert rust.summary["backend"] == {"name": "test.rust", "version": "0.1.0"}
    python = build()
    assert "backend" not in python.summary
    assert len(backtests) == 2


def test_a_selector_only_candidate_carries_its_local_membership_to_the_server(
    tmp_path, monkeypatch, current_engine
):
    """No fixed list: the members resolved here are what the server prepares.

    The demo perpetual is classified locally; the capsule then carries that
    membership, the server check is handed it, and the local performance run
    resolves the same member from the frozen snapshot alone. The reference
    refresh, run with the payload's bot document, finds the same members.
    """

    import ohlryn.application.live.build_candidate as builder
    from ohlryn.application.live.candidate_data import UNIVERSE_MEMBERSHIP_DOCUMENT
    from ohlryn.application.reference.producer import candidate_cohort
    from ohlryn.instrument_classification import store_binance_universe_metadata

    project = tmp_path / "demo"
    assert main(["init", str(project)]) == 0
    monkeypatch.setenv("OHLRYN_ROOT", str(project))
    strategy_path = project / "configs" / "crossover-spot.json"
    document = json.loads(strategy_path.read_text())
    strategy = document["strategies"][0]
    del strategy["instruments"]
    strategy["live"] = {
        "instrument_universe": {
            "source": "exchange",
            "quote": "USDT",
            "contract": "perpetual",
            "status": "trading",
            "refresh_interval_seconds": 300,
        }
    }
    strategy_path.write_text(json.dumps(document))
    store_binance_universe_metadata(
        {
            "symbols": [
                {
                    "symbol": "DEMOPERPUSDT",
                    "baseAsset": "DEMOPERP",
                    "quoteAsset": "USDT",
                    "marginAsset": "USDT",
                    "contractType": "PERPETUAL",
                    "underlyingType": "COIN",
                }
            ]
        },
        data_dir=project / "data",
    )
    bot = load_deploy_manifest(project / "deploy.toml").bot("demo")
    bot = replace(bot, strategies=bot.strategies[:1])

    def resolve_engine(output):
        output.mkdir()
        path = output / current_engine.path.name
        shutil.copy2(current_engine.path, path)
        return EngineWheel.from_path(path, git_ref=current_engine.git_ref), path.as_uri()

    monkeypatch.setattr(builder, "_resolve_installed_engine", resolve_engine)
    target = {**runtime_target(), "sys_platform": "linux"}
    monkeypatch.setattr(builder, "probe_target_over_ssh", lambda _, **_kwargs: target)
    handed: list[object] = []

    def remote(_server, directory, *, capsule_digest, config_document, **options):
        handed.append(options.get("universe_membership"))
        capsule = read_artifact(directory / "capsule.json")
        handed.append(
            json.loads((directory / "payload" / UNIVERSE_MEMBERSHIP_DOCUMENT).read_text())
        )
        # The reference unit's --config is this document; its directory is the
        # root the refresh reads the cohort from.
        assert (directory / "payload" / config_document).is_file()
        handed.append(candidate_cohort(directory / "payload", "crossover-spot")["members"])
        result = target_check(capsule)
        result["inputs"] = data_identity("server")
        return result

    monkeypatch.setattr(builder, "verify_capsule_over_ssh", remote)
    server = ServerSettings(
        name="test",
        host="never-contact.invalid",
        release_root=None,
        service_user="ohlryn",
        executable="ohlryn",
        managed_root=PurePosixPath("/srv/ohlryn/runtime"),
        reference_root=PurePosixPath("/srv/ohlryn/reference"),
    )

    built = build_candidate_for_bot(bot, server=server)

    assert handed == [
        UNIVERSE_MEMBERSHIP_DOCUMENT,
        {"crossover-spot": ["DEMOPERP/USDT:USDT"]},
        ["DEMOPERP/USDT:USDT"],
    ]
    assert any("/universe-metadata/" in name for name in built.local_inputs["files"])
    run = local_store.run_artifact_directory(bot.candidate_root, built.candidate_digest)
    manifest = json.loads((run / "manifest.json").read_text())
    assert "instrument_ids" not in manifest["spec"]["strategies"][0]
    assert manifest["spec"]["universe_membership"] == {"crossover-spot": ["DEMOPERP/USDT:USDT"]}
