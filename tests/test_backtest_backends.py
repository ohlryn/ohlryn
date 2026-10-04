"""The CLI and installed providers share one resolved run and artifact boundary."""

import json
from importlib.metadata import EntryPoint
from pathlib import Path

import pytest

from ohlryn.backtest import ArtifactReader
from ohlryn.cli import main

EXAMPLE = Path(__file__).parents[1] / "examples" / "engine-backtest"


def test_explicit_python_preserves_the_committed_artifact(tmp_path, capsys):
    assert (
        main(
            [
                "backtest",
                "--engine",
                "python",
                "--config",
                str(EXAMPLE / "config.jsonc"),
                "--output",
                str(tmp_path),
                "--data",
                str(EXAMPLE / "data"),
                "--run-id",
                "example-run",
                "--created-at",
                "2026-01-02T00:00:00Z",
                "--no-report",
            ]
        )
        == 0
    )
    for expected in (EXAMPLE / "expected").rglob("*"):
        if expected.is_file():
            assert (
                tmp_path / "example-run" / expected.relative_to(EXAMPLE / "expected")
            ).read_bytes() == expected.read_bytes()
    assert "trades:" in capsys.readouterr().out


def test_python_cli_reports_backtest_progress_in_terminal(tmp_path, capsys, monkeypatch):
    import sys

    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    assert (
        main(
            [
                "backtest",
                "--config",
                str(EXAMPLE / "config.jsonc"),
                "--output",
                str(tmp_path),
                "--data",
                str(EXAMPLE / "data"),
                "--run-id",
                "progress-example",
                "--no-report",
            ]
        )
        == 0
    )

    captured = capsys.readouterr()
    assert "Backtest complete" in captured.err
    assert "100%" in captured.err
    assert "artifact:" in captured.out
    assert "Backtest complete" not in captured.out


def test_python_cli_keeps_redirected_output_free_of_progress(tmp_path, capsys):
    assert (
        main(
            [
                "backtest",
                "--config",
                str(EXAMPLE / "config.jsonc"),
                "--output",
                str(tmp_path),
                "--data",
                str(EXAMPLE / "data"),
                "--run-id",
                "no-progress-example",
                "--no-report",
            ]
        )
        == 0
    )
    captured = capsys.readouterr()
    assert captured.err == ""
    assert "artifact:" in captured.out


def test_candidate_plain_progress_and_summary_period(tmp_path, capsys, monkeypatch):
    from ohlryn.backtest.report_summary import summarize_run

    monkeypatch.setenv("OHLRYN_PROGRESS", "plain")
    assert (
        main(
            [
                "backtest",
                "--config",
                str(EXAMPLE / "config.jsonc"),
                "--output",
                str(tmp_path),
                "--data",
                str(EXAMPLE / "data"),
                "--run-id",
                "candidate-progress-example",
                "--no-report",
            ]
        )
        == 0
    )
    summary = summarize_run(tmp_path / "candidate-progress-example")
    assert summary["period"]["start"] <= summary["period"]["end"]
    captured = capsys.readouterr()
    assert "backtest: Running backtest simulation" in captured.err
    assert "backtest: Backtest complete" in captured.err


def test_progress_callback_does_not_change_python_artifact(tmp_path):
    from datetime import UTC, datetime

    from ohlryn.backtest.backends import run_backtest
    from ohlryn.config import load_backtest_spec

    spec = load_backtest_spec((EXAMPLE / "config.jsonc").read_text())
    events: list[tuple[int, int, str]] = []
    options = {
        "config_root": EXAMPLE,
        "data_dir": EXAMPLE / "data",
        "run_id": "same-run",
        "created_at": datetime(2026, 1, 2, tzinfo=UTC),
    }
    plain = run_backtest(spec, output_root=tmp_path / "plain", **options)
    observed = run_backtest(
        spec,
        output_root=tmp_path / "progress",
        progress_callback=lambda current, total, phase: events.append((current, total, phase)),
        **options,
    )

    assert any("Running backtest simulation" in phase for _, _, phase in events)
    for expected in plain.artifact_path.rglob("*"):
        if expected.is_file():
            actual = observed.artifact_path / expected.relative_to(plain.artifact_path)
            assert actual.read_bytes() == expected.read_bytes()


def test_cli_runs_only_requested_strategy_ids_in_document_order(tmp_path, capsys):
    from ohlryn.config import parse_jsonc

    document = parse_jsonc((EXAMPLE / "config.jsonc").read_text())
    first = document["strategies"][0]
    document["strategies"] = [
        first,
        {**first, "id": "second", "capital_weight": 0.4},
        {
            **first,
            "id": "unused",
            "instruments": ["MISSING/USDT"],
            "parameter_schedule": {"file": "missing.json"},
        },
    ]
    config = tmp_path / "ensemble.json"
    config.write_text(json.dumps(document))

    assert (
        main(
            [
                "backtest",
                "--config",
                str(config),
                "--strategy",
                "second",
                "example",
                "--data",
                str(EXAMPLE / "data"),
                "--workspace",
                str(EXAMPLE / "workspace"),
                "--output",
                str(tmp_path / "runs"),
                "--run-id",
                "selected",
                "--no-report",
            ]
        )
        == 0
    )

    manifest = json.loads((tmp_path / "runs/selected/manifest.json").read_text())
    strategies = manifest["spec"]["strategies"]
    assert [strategy["id"] for strategy in strategies] == ["example", "second"]
    assert [instrument["id"] for instrument in manifest["spec"]["instruments"]] == ["EXAMPLE/USDT"]
    assert strategies[1]["capital_weight"] == 0.4
    assert "unused" not in manifest["strategy_fingerprints"]
    assert "trades:" in capsys.readouterr().out


def test_cli_rejects_unknown_strategy_id_without_publishing(tmp_path, capsys):
    assert (
        main(
            [
                "backtest",
                "--config",
                str(EXAMPLE / "config.jsonc"),
                "--strategy",
                "missing",
                "--output",
                str(tmp_path / "runs"),
            ]
        )
        == 2
    )
    assert "unknown strategy id: missing" in capsys.readouterr().err
    assert not (tmp_path / "runs").exists()


def test_cli_rejects_duplicate_requested_strategy_id(tmp_path, capsys):
    assert (
        main(
            [
                "backtest",
                "--config",
                str(EXAMPLE / "config.jsonc"),
                "--strategy",
                "example",
                "--strategy",
                "example",
                "--output",
                str(tmp_path / "runs"),
            ]
        )
        == 2
    )
    assert "strategy selection contains a duplicate id" in capsys.readouterr().err
    assert not (tmp_path / "runs").exists()


def test_installed_provider_receives_resolved_input_and_publishes_canonical_artifact(
    tmp_path,
    monkeypatch,
    capsys,
):
    from ohlryn.backtest import backends

    # Exercise the installed-package boundary without installing a native toolchain.
    plugin = tmp_path / "fake_native.py"
    plugin.write_text("""
from ohlryn.backtest.backends import ENGINE_CONTRACT, BackendIdentity
import numpy as np

from ohlryn.backtest.artifacts import (
    ArtifactDataset,
    ArtifactEquityColumns,
    RunArtifact,
    RunManifest,
)

class Backend:
    identity = BackendIdentity("test.native", "1.2.3")
    engine_contract = ENGINE_CONTRACT

    def run(self, request):
        assert request.data_dir.is_absolute()
        assert request.workspace_path.is_absolute()
        assert request.spec.strategies[0].payload["id"] == "example"
        return RunArtifact(
            RunManifest(
                run_id=request.run_id, created_at=request.created_at, spec=request.spec,
                strategy_fingerprints={"example": "a" * 64},
                data_fingerprints={"EXAMPLE/USDT": "b" * 64},
                backend=self.identity,
            ),
            trades=ArtifactDataset.present([]),
            equity=ArtifactEquityColumns(
                timestamps=np.array(["2026-01-01"], dtype="datetime64[us]"),
                equity=np.array([1000.0]),
            ),
        )
""")
    monkeypatch.syspath_prepend(str(tmp_path))
    dist = tmp_path / "fake_native-1.2.3.dist-info"
    dist.mkdir()
    (dist / "METADATA").write_text("Name: fake-native\nVersion: 1.2.3\n")
    (dist / "entry_points.txt").write_text(
        f"[{backends.ENTRY_POINT_GROUP}]\nrust = fake_native:Backend\n"
    )
    output = tmp_path / "runs"
    assert (
        main(
            [
                "backtest",
                "--engine",
                "rust",
                "--config",
                str(EXAMPLE / "config.jsonc"),
                "--output",
                str(output),
                "--run-id",
                "native-run",
                "--created-at",
                "2026-01-02T00:00:00Z",
            ]
        )
        == 0
    )
    manifest = json.loads((output / "native-run" / "manifest.json").read_text())
    assert manifest["backend"] == {"name": "test.native", "version": "1.2.3"}
    assert manifest["strategy_fingerprints"] == {"example": "a" * 64}
    assert ArtifactReader().read(output / "native-run").source.run_id == "native-run"
    captured = capsys.readouterr()
    assert "trades: 0" in captured.out
    assert "report error" not in captured.err


def test_provider_discovery_failure_is_structured_and_publishes_nothing(tmp_path, monkeypatch):
    from ohlryn.backtest import backends
    from ohlryn.config import load_backtest_spec

    def broken_metadata(**kwargs):
        raise OSError("unreadable package metadata")

    monkeypatch.setattr(backends.metadata, "entry_points", broken_metadata)
    with pytest.raises(backends.BackendError) as failure:
        backends.run_backtest(
            load_backtest_spec((EXAMPLE / "config.jsonc").read_text()),
            config_root=EXAMPLE,
            output_root=tmp_path / "runs",
            engine="rust",
        )
    assert failure.value.code == "load_failed"
    assert not (tmp_path / "runs").exists()


def _spec():
    from ohlryn.config import load_backtest_spec

    return load_backtest_spec((EXAMPLE / "config.jsonc").read_text())


def test_external_provider_refuses_fx_before_dispatch(tmp_path, monkeypatch):
    from dataclasses import replace

    from ohlryn.backtest import backends
    from ohlryn.backtest.spec import FixedFxRateSpec, FxConversionSpec

    spec = _spec()
    conversion = FxConversionSpec("fixed_rate", (FixedFxRateSpec("USD", "USDT", 1.0),))
    spec = replace(spec, account=replace(spec.account, fx_conversion=conversion))

    def must_not_load(_name):
        raise AssertionError("provider dispatch must not happen")

    monkeypatch.setattr(backends, "load_backend", must_not_load)
    with pytest.raises(backends.BackendError, match="FX conversion") as failure:
        backends.run_backtest(
            spec, config_root=EXAMPLE, output_root=tmp_path / "runs", engine="rust"
        )
    assert failure.value.code == "unsupported_spec"
    assert not (tmp_path / "runs").exists()


def _artifact(request, identity):
    import numpy as np

    from ohlryn.backtest.artifacts import (
        ArtifactDataset,
        ArtifactEquityColumns,
        RunArtifact,
        RunManifest,
    )

    return RunArtifact(
        RunManifest(
            run_id=request.run_id,
            created_at=request.created_at,
            spec=request.spec,
            strategy_fingerprints={"example": "a" * 64},
            data_fingerprints={"EXAMPLE/USDT": "b" * 64},
            backend=identity,
        ),
        trades=ArtifactDataset.present([]),
        equity=ArtifactEquityColumns(
            timestamps=np.array(["2026-01-01"], dtype="datetime64[us]"),
            equity=np.array([1000.0]),
        ),
    )


def _register(monkeypatch, backend):
    from types import SimpleNamespace

    from ohlryn.backtest import backends

    monkeypatch.setattr(
        backends.metadata,
        "entry_points",
        lambda **kw: (SimpleNamespace(load=lambda: lambda: backend),),
    )


@pytest.mark.parametrize("count,code", [(0, "unavailable"), (2, "ambiguous")])
def test_unknown_or_ambiguous_engine_never_falls_back_to_python(
    tmp_path,
    monkeypatch,
    capsys,
    count,
    code,
):
    from ohlryn.backtest import backends

    # A bogus import proves duplicate selection is refused before loading.
    entry = EntryPoint(
        name="rust", value="missing_backend:Backend", group=backends.ENTRY_POINT_GROUP
    )
    monkeypatch.setattr(backends.metadata, "entry_points", lambda **kw: (entry,) * count)
    assert (
        main(
            [
                "backtest",
                "--engine",
                "rust",
                "--config",
                str(EXAMPLE / "config.jsonc"),
                "--output",
                str(tmp_path / "runs"),
            ]
        )
        == 2
    )
    assert f"backtest error: {code}:" in capsys.readouterr().err
    assert not (tmp_path / "runs").exists()


@pytest.mark.parametrize(
    "fault", ["run_id", "created_at", "spec", "backend", "missing_backend", "type"]
)
def test_provider_cannot_publish_another_run_or_hide_its_identity(tmp_path, monkeypatch, fault):
    from dataclasses import replace
    from datetime import timedelta

    from ohlryn.backtest import backends

    class Provider:
        identity = backends.BackendIdentity("test.native", "1")
        engine_contract = backends.ENGINE_CONTRACT

        def run(self, request):
            artifact = _artifact(request, self.identity)
            if fault == "type":
                return None
            changes = {
                "run_id": "another-run",
                "created_at": request.created_at + timedelta(seconds=1),
                "spec": replace(request.spec, data={**request.spec.data, "end": "2030-01-01"}),
                "backend": backends.BackendIdentity("other.native", "1"),
                "missing_backend": None,
            }
            key = "backend" if fault == "missing_backend" else fault
            return replace(artifact, manifest=replace(artifact.manifest, **{key: changes[fault]}))

    _register(monkeypatch, Provider())
    with pytest.raises(backends.BackendError) as failure:
        backends.run_backtest(
            _spec(), config_root=EXAMPLE, output_root=tmp_path / "runs", engine="rust"
        )
    assert failure.value.code == "invalid_result"
    assert not (tmp_path / "runs").exists()


@pytest.mark.parametrize("kind", ["refusal", "crash", "cancel"])
def test_provider_failure_does_not_publish_or_retry(tmp_path, monkeypatch, kind):
    from ohlryn.backtest import backends

    calls = []
    error = {
        "refusal": backends.BackendError("unsupported_spec", "unknown native strategy"),
        "crash": RuntimeError("native call failed"),
        "cancel": KeyboardInterrupt(),
    }[kind]

    class Provider:
        identity = backends.BackendIdentity("test.native", "1")
        engine_contract = backends.ENGINE_CONTRACT

        def run(self, request):
            calls.append(request)
            raise error

    _register(monkeypatch, Provider())
    expected = KeyboardInterrupt if kind == "cancel" else backends.BackendError
    with pytest.raises(expected) as failure:
        backends.run_backtest(
            _spec(), config_root=EXAMPLE, output_root=tmp_path / "runs", engine="rust"
        )
    if kind == "refusal":
        assert failure.value is error
    if kind == "crash":
        assert failure.value.code == "execution_failed"
        assert failure.value.__cause__ is error
    assert len(calls) == 1
    assert not (tmp_path / "runs").exists()


def test_location_overrides_do_not_rewrite_spec_and_report_retains_backend(tmp_path, monkeypatch):
    from datetime import UTC, datetime

    from ohlryn.backtest import backends

    spec = _spec()
    observed = []

    class Provider:
        identity = backends.BackendIdentity("test.native", "1")
        engine_contract = backends.ENGINE_CONTRACT

        def run(self, request):
            observed.append(request)
            return _artifact(request, self.identity)

    _register(monkeypatch, Provider())
    monkeypatch.chdir(tmp_path)
    published = backends.run_backtest(
        spec,
        config_root=EXAMPLE,
        output_root=tmp_path / "runs",
        engine="rust",
        data_dir=Path("candles"),
        workspace_path=Path("strategies"),
        run_id="native",
        created_at=datetime(2026, 1, 2, tzinfo=UTC),
    )
    assert observed[0].data_dir == tmp_path / "candles"
    assert observed[0].workspace_path == tmp_path / "strategies"
    assert observed[0].spec is not spec
    assert observed[0].spec.fingerprint() == spec.fingerprint()
    assert ArtifactReader().read(published.artifact_path).source.backend == Provider.identity


@pytest.mark.parametrize(
    "factory_kind", ["missing", "not_callable", "wrong_shape", "python_identity"]
)
def test_broken_provider_factory_is_refused_before_publication(tmp_path, monkeypatch, factory_kind):
    from types import SimpleNamespace

    from ohlryn.backtest import backends

    def factory():
        if factory_kind == "wrong_shape":
            return object()
        return SimpleNamespace(identity=backends.PYTHON_IDENTITY, run=lambda request: None)

    entry = EntryPoint(
        name="rust", value="uninstalled_native_extension:Backend", group=backends.ENTRY_POINT_GROUP
    )
    if factory_kind != "missing":
        entry = SimpleNamespace(load=lambda: None if factory_kind == "not_callable" else factory)
    monkeypatch.setattr(backends.metadata, "entry_points", lambda **kw: (entry,))
    with pytest.raises(backends.BackendError) as failure:
        backends.run_backtest(
            _spec(), config_root=EXAMPLE, output_root=tmp_path / "runs", engine="rust"
        )
    assert failure.value.code == "load_failed"
    assert not (tmp_path / "runs").exists()


_NO_DECLARATION = object()


@pytest.mark.parametrize(
    "declared",
    [_NO_DECLARATION, None, 0, 2, "1", True],
    ids=["undeclared", "none", "older", "newer", "text", "bool"],
)
def test_provider_built_under_another_engine_contract_is_refused_without_fallback(
    tmp_path, monkeypatch, capsys, declared
):
    from ohlryn.backtest import backends

    class Provider:
        identity = backends.BackendIdentity("test.native", "1")

        def run(self, request):
            pytest.fail("a provider under another engine contract must never run")

    if declared is not _NO_DECLARATION:
        Provider.engine_contract = declared  # type: ignore[attr-defined]
    _register(monkeypatch, Provider())
    with pytest.raises(backends.BackendError) as failure:
        backends.load_backend("rust")
    assert failure.value.code == "load_failed"
    assert f"contract {backends.ENGINE_CONTRACT}" in str(failure.value)
    assert (
        main(
            [
                "backtest",
                "--engine",
                "rust",
                "--config",
                str(EXAMPLE / "config.jsonc"),
                "--output",
                str(tmp_path / "runs"),
            ]
        )
        == 2
    )
    error = capsys.readouterr().err
    assert error.startswith("backtest error: load_failed: cannot load engine 'rust': provider ")
    assert not (tmp_path / "runs").exists()


def test_provider_built_under_this_engine_contract_is_loaded(monkeypatch):
    from ohlryn.backtest import backends

    class Provider:
        identity = backends.BackendIdentity("test.native", "1")
        engine_contract = backends.ENGINE_CONTRACT

        def run(self, request):
            return _artifact(request, self.identity)

    provider = Provider()
    _register(monkeypatch, provider)
    assert backends.load_backend("rust") is provider


def test_python_does_not_scan_installed_plugins(tmp_path, monkeypatch):
    from ohlryn.backtest import backends

    def forbidden(**kwargs):
        pytest.fail("default Python must not depend on installed plugin metadata")

    monkeypatch.setattr(backends.metadata, "entry_points", forbidden)
    published = backends.run_backtest(_spec(), config_root=EXAMPLE, output_root=tmp_path)
    assert published.artifact.manifest.backend is None


def test_external_publication_refuses_overwrite_and_preserves_previous_run(tmp_path, monkeypatch):
    from ohlryn.backtest import backends

    class Provider:
        identity = backends.BackendIdentity("test.native", "1")
        engine_contract = backends.ENGINE_CONTRACT

        def run(self, request):
            return _artifact(request, self.identity)

    _register(monkeypatch, Provider())
    first = backends.run_backtest(
        _spec(), config_root=EXAMPLE, output_root=tmp_path, engine="rust", run_id="same"
    )
    before = (first.artifact_path / "manifest.json").read_bytes()
    with pytest.raises(backends.BackendError) as failure:
        backends.run_backtest(
            _spec(), config_root=EXAMPLE, output_root=tmp_path, engine="rust", run_id="same"
        )
    assert failure.value.code == "publication_failed"
    assert (first.artifact_path / "manifest.json").read_bytes() == before


@pytest.mark.parametrize("backend", [{"name": "test.native"}, {"name": "", "version": "1"}, None])
def test_reader_refuses_malformed_backend_even_with_recomputed_content_hash(tmp_path, backend):
    from datetime import UTC, datetime

    from ohlryn.backtest import backends
    from ohlryn.backtest.artifacts import (
        LocalRunArtifactStore,
        _compute_artifact_content_fingerprint,
    )
    from ohlryn.config import SpecValidationError

    request = backends.BacktestRequest(
        _spec(), EXAMPLE / "data", EXAMPLE / "workspace", "bad", datetime(2026, 1, 2, tzinfo=UTC)
    )
    artifact = _artifact(request, backends.BackendIdentity("test.native", "1"))
    path = LocalRunArtifactStore(tmp_path).write(artifact)
    manifest = json.loads((path / "manifest.json").read_text())
    manifest["backend"] = backend
    manifest["artifact_content_fingerprint"] = _compute_artifact_content_fingerprint(manifest)
    (path / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(SpecValidationError, match="backend"):
        ArtifactReader().read(path)


def test_backend_identity_is_covered_by_artifact_content_fingerprint(tmp_path):
    from datetime import UTC, datetime

    from ohlryn.backtest import backends
    from ohlryn.backtest.artifacts import LocalRunArtifactStore
    from ohlryn.config import SpecValidationError

    request = backends.BacktestRequest(
        _spec(),
        EXAMPLE / "data",
        EXAMPLE / "workspace",
        "tampered",
        datetime(2026, 1, 2, tzinfo=UTC),
    )
    path = LocalRunArtifactStore(tmp_path).write(
        _artifact(request, backends.BackendIdentity("test.native", "1"))
    )
    manifest = json.loads((path / "manifest.json").read_text())
    manifest["backend"]["version"] = "2"
    (path / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(SpecValidationError, match="content fingerprint"):
        ArtifactReader().read(path)


def test_external_engine_refuses_allocation_without_running_python(tmp_path, capsys):
    config = tmp_path / "allocation.json"
    config.write_text(json.dumps({"allocation": {"strategy": "EqualWeight"}}))
    assert (
        main(
            [
                "backtest",
                "--engine",
                "rust",
                "--config",
                str(config),
                "--output",
                str(tmp_path / "runs"),
            ]
        )
        == 2
    )
    assert "unsupported_spec: allocation requires python" in capsys.readouterr().err
    assert not (tmp_path / "runs").exists()


def test_strategy_selection_refuses_allocation_document(tmp_path, capsys):
    config = tmp_path / "allocation.json"
    config.write_text(json.dumps({"allocation": {"strategy": "EqualWeight"}}))

    assert main(["backtest", "--config", str(config), "--strategy", "one"]) == 2
    assert "--strategy requires a candle strategy config" in capsys.readouterr().err
    assert not (tmp_path / "runs").exists()


_HOST_BUILD = {
    "OHLRYN_RUNTIME_CAPSULE_DIGEST": "c" * 64,
    "OHLRYN_RUNTIME_GIT_REF": "d" * 40,
    "OHLRYN_RUNTIME_WHEEL_SHA256": "e" * 64,
}


def _install_attesting_provider(tmp_path, monkeypatch, module_name: str, attestation: str) -> None:
    """A provider that states ``attestation`` (a BuildAttestation expression) or none."""
    from ohlryn.backtest import backends

    module = tmp_path / f"{module_name}.py"
    module.write_text(f"""
import numpy as np

from ohlryn.backtest.artifacts import (
    ArtifactDataset, ArtifactEquityColumns, BuildAttestation, RunArtifact, RunManifest,
)
from ohlryn.backtest.backends import ENGINE_CONTRACT, BackendIdentity

class Backend:
    identity = BackendIdentity("test.native", "1.2.3")
    engine_contract = ENGINE_CONTRACT

    def run(self, request):
        return RunArtifact(
            RunManifest(
                run_id=request.run_id, created_at=request.created_at, spec=request.spec,
                strategy_fingerprints={{"example": "a" * 64}},
                data_fingerprints={{"EXAMPLE/USDT": "b" * 64}},
                backend=self.identity,
                build_attestation={attestation},
            ),
            trades=ArtifactDataset.present([]),
            equity=ArtifactEquityColumns(
                timestamps=np.array(["2026-01-01"], dtype="datetime64[us]"),
                equity=np.array([1000.0]),
            ),
        )
""")
    monkeypatch.syspath_prepend(str(tmp_path))
    entry = EntryPoint(
        name="rust", value=f"{module_name}:Backend", group=backends.ENTRY_POINT_GROUP
    )
    monkeypatch.setattr(backends.metadata, "entry_points", lambda **kw: (entry,))
    for name, value in _HOST_BUILD.items():
        monkeypatch.setenv(name, value)


def _run_native(tmp_path) -> int:
    return main(
        [
            "backtest",
            "--engine",
            "rust",
            "--config",
            str(EXAMPLE / "config.jsonc"),
            "--output",
            str(tmp_path / "runs"),
            "--run-id",
            "native-run",
            "--no-report",
        ]
    )


def test_host_attests_the_capsule_an_external_provider_ran_in(tmp_path, monkeypatch):
    _install_attesting_provider(tmp_path, monkeypatch, "unattested_native", "None")

    assert _run_native(tmp_path) == 0

    manifest = json.loads((tmp_path / "runs" / "native-run" / "manifest.json").read_text())
    assert manifest["backend"] == {"name": "test.native", "version": "1.2.3"}
    assert manifest["build_attestation"] == {
        "capsule_digest": "c" * 64,
        "git_ref": "d" * 40,
        "wheel_sha256": "e" * 64,
    }


def test_provider_cannot_attest_a_build_the_host_is_not(tmp_path, monkeypatch, capsys):
    other = "BuildAttestation(capsule_digest='f' * 64, git_ref='d' * 40, wheel_sha256='e' * 64)"
    _install_attesting_provider(tmp_path, monkeypatch, "misattested_native", other)

    assert _run_native(tmp_path) == 2

    assert "provider attested a build this process is not" in capsys.readouterr().err
    assert not (tmp_path / "runs" / "native-run").exists()
