"""The native provider adapter and the build that installs it, without compiling.

`tests/test_rust_provider_example.py` builds and runs the shipped example for
real; these pin the pieces a compiled module only feeds: what a declared
parameter accepts, how the provider names itself, and what the build writes.
"""

from __future__ import annotations

import json
import tomllib
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from ohlryn.backtest.backends import BackendError
from ohlryn.backtest.native_provider import NativeBackend, _validate_parameter
from ohlryn.provider_build import (
    PYO3_REQUIREMENT,
    ProviderBuildError,
    StrategyCrate,
    dependency_from_source,
    generate,
    read_settings,
)

ROOT = Path(__file__).parents[1]


@pytest.mark.parametrize(
    "kind, choices, accepted, refused",
    [
        ("positive_int", (), [1, 2**63 - 1], [0, -1, 2**63, 1.0, True, "1"]),
        ("non_negative_int", (), [0, 5], [-1, 0.0, False]),
        ("int32", (), [-(2**31), 2**31 - 1], [2**31, -(2**31) - 1, 1.5]),
        ("number", (), [0, 1.5, -3], [float("nan"), float("inf"), True, "1"]),
        ("optional_number", (), [None, 1.5], [True, "1", float("nan")]),
        ("number_list", (), [[], [1, 2.5]], [[True], [float("inf")], "1"]),
        (
            "execution_map",
            (),
            [{}, {"A": None, "B": {"instrument": "X", "exposure": -2}}],
            [
                {"A": {}},
                {"A": {"instrument": "", "exposure": 1}},
                {"A": {"instrument": "X", "exposure": True}},
            ],
        ),
        ("bool", (), [True, False], [0, 1, "true"]),
        ("text", (), ["", "x"], [1, None]),
        ("choice", ("fixed", "rank"), ["fixed"], ["Fixed", "other", 1]),
        ("choice_ignoring_case", ("monday",), ["monday", "Monday"], ["mon"]),
        ("int_list", (), ["10,20", "5"], ["0,10", "a", "10,", 10]),
        ("text_list", (), [[], ["BTC/USDT"]], [[1], "BTC/USDT"]),
        ("indexed_numbers", (), [{"0": 1.0, 23: 2}], [{"x": 1}, {"-1": 1}, {"0": "1"}]),
        ("named_numbers", (), [{"BTC/USDT": 0.5}], [{1: 0.5}, {"x": None}]),
        ("unknown_kind", (), [], [1]),
    ],
)
def test_a_declared_parameter_accepts_only_its_shape(kind, choices, accepted, refused):
    for value in accepted:
        _validate_parameter("key", value, kind, choices)
    for value in refused:
        with pytest.raises(BackendError) as failure:
            _validate_parameter("key", value, kind, choices)
        assert failure.value.code == "unsupported_spec"
        assert f"key cannot be represented by the native {kind} parameter" in str(failure.value)


@pytest.mark.parametrize("value", ["4h", "15m", "1w"])
def test_a_timeframe_parameter_takes_fixed_intervals(value):
    _validate_parameter("confirmation_timeframe", value, "timeframe", ())


@pytest.mark.parametrize("value", ["1M", "0h", "4H", "h"])
def test_a_timeframe_parameter_refuses_calendar_or_malformed_intervals(value):
    with pytest.raises(BackendError, match="unsupported native timeframe"):
        _validate_parameter("confirmation_timeframe", value, "timeframe", ())


RUNNING = "git:" + "f" * 40


@pytest.fixture(autouse=True)
def _running_ohlryn(monkeypatch):
    """This suite's Ohlryn, whichever way the test environment installed it."""

    from ohlryn import provider_build

    monkeypatch.setattr(provider_build, "running_ohlryn_build", lambda: RUNNING)


def _native(tmp_path: Path, **overrides) -> ModuleType:
    binary = tmp_path / "_native.so"
    binary.write_bytes(b"compiled")
    module = ModuleType("fake._native")
    module.__file__ = str(binary)
    module.OHLRYN_BUILD = RUNNING  # type: ignore[attr-defined]
    module.SOURCE_SHA256 = "a" * 64  # type: ignore[attr-defined]
    module.native_catalog = lambda: ["Gold"]  # type: ignore[attr-defined]
    module.native_parameters = lambda name: [("period", "positive_int", [])]  # type: ignore[attr-defined]
    module.native_timeframes = lambda name: ["15m"]  # type: ignore[attr-defined]
    for name, value in overrides.items():
        setattr(module, name, value)
    return module


def test_the_provider_is_named_after_its_project_and_build(tmp_path):
    backend = NativeBackend(_native(tmp_path), name="my-strategies", version="0.3.0")
    assert backend.identity.name == "my-strategies.rust"
    release, _, digest = backend.identity.version.partition("+")
    assert release == "0.3.0" and len(digest) == 64
    rebuilt = NativeBackend(
        _native(tmp_path, SOURCE_SHA256="b" * 64), name="my-strategies", version="0.3.0"
    )
    assert rebuilt.identity.version != backend.identity.version


def test_a_parameter_the_port_did_not_declare_is_refused(tmp_path):
    backend = NativeBackend(_native(tmp_path), name="x", version="1")
    backend._require_declared("Gold", {"period": 3})
    with pytest.raises(BackendError, match=r"unsupported native parameters: \['window'\]"):
        backend._require_declared("Gold", {"period": 3, "window": 2})


def test_a_port_runs_only_on_the_timeframes_it_declares(tmp_path):
    backend = NativeBackend(_native(tmp_path), name="x", version="1")
    backend._require_native_instance("Gold", SimpleNamespace(timeframe="15m"))
    with pytest.raises(BackendError, match=r"runs natively only on \['15m'\] candles"):
        backend._require_native_instance("Gold", SimpleNamespace(timeframe="1h"))
    unlimited = NativeBackend(
        _native(tmp_path, native_timeframes=lambda name: None), name="x", version="1"
    )
    unlimited._require_native_instance("Gold", SimpleNamespace(timeframe="1h"))


def test_the_build_pins_the_pyo3_ohlryn_provider_compiles_against():
    manifest = tomllib.loads((ROOT / "crates/ohlryn-provider/Cargo.toml").read_text())
    assert manifest["dependencies"]["pyo3"]["version"] == PYO3_REQUIREMENT


def _project(tmp_path: Path, provider: str, *, cargo: bool = True) -> Path:
    crate = tmp_path / "strategies"
    crate.mkdir(parents=True)
    if cargo:
        (crate / "Cargo.toml").write_text('[package]\nname = "s"\n')
    (crate / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "1.2.0rc1"\ndependencies = ["ohlryn"]\n'
        '[project.urls]\nHome = "https://example.invalid"\n'
        f"{provider}"
    )
    return crate


def test_the_provider_package_is_its_crate_folder_and_defaults_to_the_project_name(tmp_path):
    settings = read_settings(_project(tmp_path, "[tool.ohlryn.provider]\n"))
    assert settings.name == "demo"
    assert settings.crate == (tmp_path / "strategies").resolve()


@pytest.mark.parametrize(
    "table, message",
    [
        ("", r"no \[tool\.ohlryn\.provider\]"),
        ('[tool.ohlryn.provider]\nname = "a b"\n', "must be a package name"),
        # The crate is the folder holding the settings; nothing else may name it.
        ('[tool.ohlryn.provider]\ncrate = "."\n', "unknown keys"),
        ("[tool.ohlryn.provider]\nfeatures = []\n", "unknown keys"),
    ],
)
def test_settings_that_cannot_build_say_why(tmp_path, table, message):
    with pytest.raises(ProviderBuildError, match=message):
        read_settings(_project(tmp_path, table))


def test_a_provider_folder_without_a_crate_cannot_build(tmp_path):
    with pytest.raises(ProviderBuildError, match="has no Cargo.toml"):
        read_settings(_project(tmp_path, "[tool.ohlryn.provider]\n", cargo=False))


GIT_URL = "ssh://git@github.com/ohlryn/ohlryn.git"


@pytest.mark.parametrize(
    "package, dependency",
    [
        (
            {"source": None, "manifest_path": "/src/ohlryn/crates/ohlryn-provider/Cargo.toml"},
            {"path": "/src/ohlryn/crates/ohlryn-provider"},
        ),
        (
            {"source": f"git+{GIT_URL}?rev=c0ffee1#" + "c" * 40},
            {"git": GIT_URL, "rev": "c0ffee1"},
        ),
        ({"source": f"git+{GIT_URL}?tag=v0.1.0#" + "c" * 40}, {"git": GIT_URL, "tag": "v0.1.0"}),
        ({"source": f"git+{GIT_URL}?branch=main#" + "c" * 40}, {"git": GIT_URL, "branch": "main"}),
        ({"source": f"git+{GIT_URL}#" + "c" * 40}, {"git": GIT_URL}),
        (
            {"source": "registry+https://github.com/rust-lang/crates.io-index", "version": "0.2.0"},
            {"version": "=0.2.0"},
        ),
    ],
    ids=["path", "short_rev", "tag", "branch", "default_branch", "registry"],
)
def test_the_extension_names_ohlryn_provider_as_the_strategy_crate_does(package, dependency):
    # Cargo tells Git dependencies apart by how they are written: a full commit
    # where the crate wrote a short one, a tag or a branch would be a second
    # ohlryn-provider, and the strategy types would not match.
    assert dependency_from_source(package) == dependency


def _metadata(tmp_path: Path, provider: dict, engine: dict) -> dict:
    crate = tmp_path / "ws" / "crates" / "strategies"
    crate.mkdir(parents=True, exist_ok=True)
    (crate / "Cargo.toml").write_text('[package]\nname = "strategies"\n')
    return {
        "workspace_root": str(tmp_path / "ws"),
        "target_directory": str(tmp_path / "ws" / "target"),
        "packages": [
            {
                "name": "strategies",
                "version": "0.1.0",
                "source": None,
                "manifest_path": str(crate / "Cargo.toml"),
                "targets": [{"kind": ["lib"]}],
                "dependencies": [{"name": "ohlryn-provider"}],
            },
            {"name": "ohlryn-provider", "version": "0.1.0", **provider},
            {"name": "ohlryn-engine", "version": "0.1.0", **engine},
        ],
    }


def test_the_build_is_named_by_the_commit_both_ohlryn_crates_resolved_to(tmp_path, monkeypatch):
    from ohlryn import provider_build

    git = {"source": f"git+{GIT_URL}?rev=c0ffee1#" + "c" * 40, "manifest_path": "/x"}
    metadata = _metadata(tmp_path, git, git)
    monkeypatch.setattr(provider_build, "_cargo_metadata", lambda cargo, manifest: metadata)
    crate = provider_build.inspect_crate(tmp_path / "ws" / "crates" / "strategies")
    assert crate.ohlryn_build == "git:" + "c" * 40
    assert crate.provider_dependency == {"git": GIT_URL, "rev": "c0ffee1"}
    assert crate.local_packages == ((tmp_path / "ws" / "crates" / "strategies"),)


def test_an_engine_patched_under_a_pinned_provider_is_refused_at_build(tmp_path, monkeypatch):
    from ohlryn import provider_build

    checkout = _checkout(tmp_path)
    git = {"source": f"git+{GIT_URL}?rev=c0ffee1#" + "c" * 40, "manifest_path": "/x"}
    patched = {
        "source": None,
        "manifest_path": str(checkout / "crates" / "ohlryn-engine" / "Cargo.toml"),
    }
    metadata = _metadata(tmp_path, git, patched)
    monkeypatch.setattr(provider_build, "_cargo_metadata", lambda cargo, manifest: metadata)
    with pytest.raises(ProviderBuildError, match="build both from one Ohlryn"):
        provider_build.inspect_crate(tmp_path / "ws" / "crates" / "strategies")


def test_the_generated_extension_wires_the_crate_catalog_into_the_provider(tmp_path):
    workspace = tmp_path / "repo"
    (workspace / "vendor" / "ohlryn-engine").mkdir(parents=True)
    (workspace / "crates" / "strategies" / "src").mkdir(parents=True)
    (workspace / "crates" / "strategies" / "src" / "lib.rs").write_text("pub const STRATEGIES = 1;")
    manifest = workspace / "crates" / "strategies" / "Cargo.toml"
    manifest.write_text('[package]\nname = "my-strategies"\n')
    (workspace / "Cargo.toml").write_text(
        '[workspace]\n[patch."ssh://git@github.com/ohlryn/ohlryn.git"]\n'
        'ohlryn-engine = { path = "vendor/ohlryn-engine" }\n'
    )
    (workspace / "Cargo.lock").write_text("# lock\n")
    settings = read_settings(
        _project(
            tmp_path / "project",
            '[tool.ohlryn.provider]\nname = "my-strategies"\n',
        )
    )
    crate = StrategyCrate(
        package="my-strategies",
        version="0.2.0-alpha.1",
        manifest=manifest,
        workspace_root=workspace,
        target_directory=workspace / "target",
        provider_dependency={"git": "ssh://git@github.com/ohlryn/ohlryn.git", "rev": "c" * 40},
    )
    out = tmp_path / "build"
    module = generate(settings, crate, out)
    assert module == "my_strategies_rust_provider"

    cargo = tomllib.loads((out / "Cargo.toml").read_text())
    assert cargo["lib"] == {"name": "_native", "crate-type": ["cdylib"]}
    assert cargo["dependencies"]["strategies"] == {
        "package": "my-strategies",
        "path": str(manifest.parent),
    }
    assert cargo["dependencies"]["ohlryn-provider"]["rev"] == "c" * 40
    assert cargo["dependencies"]["ohlryn-provider"]["features"] == ["python"]
    assert cargo["dependencies"]["pyo3"]["version"] == PYO3_REQUIREMENT
    assert cargo["workspace"] == {}
    patched = cargo["patch"]["ssh://git@github.com/ohlryn/ohlryn.git"]["ohlryn-engine"]
    assert patched == {"path": str((workspace / "vendor" / "ohlryn-engine").resolve())}
    assert (out / "Cargo.lock").read_text() == "# lock\n"
    assert (
        "ohlryn_provider::export(m, strategies::STRATEGIES" in (out / "src" / "lib.rs").read_text()
    )

    project = tomllib.loads((out / "pyproject.toml").read_text())
    # The project itself is the provider package: its name, version and dependencies.
    assert project["project"]["name"] == "demo"
    assert project["project"]["version"] == "1.2.0rc1"
    assert project["project"]["dependencies"] == ["ohlryn"]
    assert project["project"]["urls"] == {"Home": "https://example.invalid"}
    entry = project["project"]["entry-points"]["ohlryn.backtest.backends.v1"]
    assert entry == {"rust": f"{module}.backend:Backend"}
    assert project["tool"]["maturin"]["module-name"] == f"{module}._native"
    backend = (out / "python" / module / "backend.py").read_text()
    assert "name='my-strategies', version='1.2.0rc1', sources=SOURCES" in backend
    assert str(workspace) in backend
    json.dumps(project)  # the generated document is plain data


def test_a_project_cannot_claim_the_generated_rust_entry_point(tmp_path):
    project = _project(tmp_path, "[tool.ohlryn.provider]\n")
    text = (project / "pyproject.toml").read_text()
    (project / "pyproject.toml").write_text(
        text + '[project.entry-points."ohlryn.backtest.backends.v1"]\nrust = "x:y"\n'
    )
    crate = StrategyCrate(
        package="s",
        version="0.1.0",
        manifest=project / "Cargo.toml",
        workspace_root=project,
        target_directory=project / "target",
        provider_dependency={"git": "ssh://git@github.com/ohlryn/ohlryn.git", "rev": "a" * 40},
    )
    with pytest.raises(ProviderBuildError, match="rust is the generated provider's"):
        generate(read_settings(project), crate, tmp_path / "out")


def _crate(tmp_path: Path) -> tuple[list[Path], Path]:
    workspace = tmp_path / "ws"
    packages = []
    for name in ("s", "helpers"):
        crate = workspace / "crates" / name
        (crate / "src").mkdir(parents=True)
        (crate / "Cargo.toml").write_text(f'[package]\nname = "{name}"\n')
        (crate / "src" / "lib.rs").write_text("// v1\n")
        packages.append(crate)
    (workspace / "Cargo.toml").write_text('[workspace]\nmembers = ["crates/*"]\n')
    (workspace / "Cargo.lock").write_text("# lock\n")
    return packages, workspace


def test_a_provider_whose_strategy_workspace_changed_since_its_build_refuses_to_load(
    tmp_path,
):
    from ohlryn.provider_build import source_digest

    packages, workspace = _crate(tmp_path)
    sources = {"workspace": str(workspace), "packages": [str(path) for path in packages]}
    built = source_digest(packages, workspace)
    native = _native(tmp_path, SOURCE_SHA256=built)
    NativeBackend(native, name="x", version="1", sources=sources)

    strategy, helpers = packages
    # Everything Cargo compiles the strategies from: another local crate, the
    # workspace's manifest and lock, a build script, data a source includes.
    for changed in (
        strategy / "src" / "lib.rs",
        helpers / "src" / "lib.rs",
        workspace / "Cargo.toml",
        workspace / "Cargo.lock",
    ):
        original = changed.read_text()
        changed.write_text(original + "# edited\n")
        with pytest.raises(RuntimeError, match="changed after this provider was built"):
            NativeBackend(native, name="x", version="1", sources=sources)
        changed.write_text(original)
    for added in (
        strategy / "build.rs",
        strategy / "src" / "table.csv",
        workspace / ".cargo" / "config.toml",
    ):
        added.parent.mkdir(parents=True, exist_ok=True)
        added.write_text("added\n")
        with pytest.raises(RuntimeError, match="rebuild it"):
            NativeBackend(native, name="x", version="1", sources=sources)
        added.unlink()


def test_a_provider_away_from_its_workspace_runs_the_sources_it_was_built_from(tmp_path):
    missing = {"workspace": str(tmp_path / "gone"), "packages": [str(tmp_path / "gone" / "s")]}
    NativeBackend(_native(tmp_path), name="x", version="1", sources=missing)


def test_without_rust_the_project_installs_a_provider_that_says_what_is_missing(
    tmp_path, monkeypatch
):
    import zipfile

    from ohlryn import provider_backend

    project = _project(tmp_path, "[tool.ohlryn.provider]\n")
    monkeypatch.chdir(project)
    monkeypatch.setattr(provider_backend, "_has_rust", lambda: False)
    metadata = tmp_path / "metadata"
    metadata.mkdir()
    dist_info = provider_backend.prepare_metadata_for_build_editable(str(metadata))
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    name = provider_backend.build_editable(str(wheels), None, str(metadata))

    assert name == "demo-1.2.0rc1-py3-none-any.whl"
    with zipfile.ZipFile(wheels / name) as wheel:
        files = {item: wheel.read(item).decode() for item in wheel.namelist()}
    # The metadata a frontend resolved is the metadata it installs.
    assert files[f"{dist_info}/METADATA"] == (metadata / dist_info / "METADATA").read_text()
    assert "Requires-Dist: ohlryn" in files[f"{dist_info}/METADATA"]
    entry_points = files[f"{dist_info}/entry_points.txt"]
    assert "rust = demo_rust_provider.backend:Backend" in entry_points
    assert f"{dist_info}/RECORD" in files

    site = tmp_path / "site"
    with zipfile.ZipFile(wheels / name) as wheel:
        wheel.extractall(site)
    monkeypatch.syspath_prepend(str(site))
    from demo_rust_provider.backend import Backend  # type: ignore[import-not-found]

    with pytest.raises(RuntimeError, match="installed without a Rust toolchain"):
        Backend()


@pytest.mark.parametrize(
    "built",
    ["git:" + "e" * 40, "source:" + "f" * 64, None],
    ids=["other_commit", "a_checkout", "unrecorded"],
)
def test_a_provider_compiled_against_another_ohlryn_refuses_to_load(tmp_path, built):
    native = _native(tmp_path, OHLRYN_BUILD=built)
    with pytest.raises(RuntimeError, match="rebuild it") as failure:
        NativeBackend(native, name="x", version="1")
    assert "is running" in str(failure.value)


def test_a_provider_cannot_be_checked_against_an_ohlryn_that_cannot_say_which_it_is(
    tmp_path, monkeypatch
):
    from ohlryn import provider_build

    monkeypatch.setattr(provider_build, "running_ohlryn_build", lambda: None)
    with pytest.raises(RuntimeError, match="cannot tell which Ohlryn is running"):
        NativeBackend(_native(tmp_path), name="x", version="1")


def _checkout(tmp_path: Path) -> Path:
    checkout = tmp_path / "ohlryn"
    for crate in ("ohlryn-engine", "ohlryn-provider"):
        (checkout / "crates" / crate / "src").mkdir(parents=True)
        (checkout / "crates" / crate / "Cargo.toml").write_text(f'[package]\nname = "{crate}"\n')
        (checkout / "crates" / crate / "src" / "lib.rs").write_text("// v1\n")
    return checkout


def test_a_checkout_is_named_by_its_crate_sources(tmp_path):
    from ohlryn.provider_build import checkout_build, package_build

    checkout = _checkout(tmp_path)
    built = checkout_build(checkout)
    local = {"source": None, "manifest_path": str(checkout / "crates/ohlryn-engine/Cargo.toml")}
    assert package_build(local) == built
    (checkout / "crates" / "ohlryn-engine" / "src" / "loop.rs").write_text("// new rule\n")
    assert checkout_build(checkout) != built
    assert package_build({"source": f"git+{GIT_URL}?tag=v1#" + "a" * 40}) == "git:" + "a" * 40


def test_the_running_ohlryn_is_its_capsule_then_its_git_commit_then_its_checkout(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace

    from ohlryn import project_init, provider_build
    from ohlryn.backtest import artifacts

    monkeypatch.undo()  # the autouse stand-in replaces the function under test
    checkout = _checkout(tmp_path)
    attested = SimpleNamespace(git_ref="c" * 40)
    monkeypatch.setattr(artifacts, "current_build_attestation", lambda: attested)
    monkeypatch.setattr(project_init, "installed_engine", lambda: "git+ssh://x@" + "d" * 40)
    monkeypatch.setattr(project_init, "installed_editable_checkout", lambda: checkout)
    assert provider_build.running_ohlryn_build() == "git:" + "c" * 40
    monkeypatch.setattr(artifacts, "current_build_attestation", lambda: None)
    assert provider_build.running_ohlryn_build() == "git:" + "d" * 40
    monkeypatch.setattr(project_init, "installed_engine", lambda: None)
    assert provider_build.running_ohlryn_build() == provider_build.checkout_build(checkout)
    monkeypatch.setattr(project_init, "installed_editable_checkout", lambda: None)
    assert provider_build.running_ohlryn_build() is None
    monkeypatch.setattr(project_init, "__file__", str(tmp_path / "project_init.py"))
    marker = tmp_path / project_init.SOURCE_COMMIT_FILE
    marker.write_text("0.1.0a2\n")
    assert provider_build.running_ohlryn_build() is None
    marker.write_text("e" * 40 + "\n")
    assert provider_build.running_ohlryn_build() == "git:" + "e" * 40


def test_the_provider_extra_carries_the_maturin_the_build_generates_for():
    from ohlryn.provider_build import MATURIN_REQUIREMENT

    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    assert project["optional-dependencies"]["provider"] == [MATURIN_REQUIREMENT]


def _pinned_project(tmp_path: Path, python: str, rust: str, workspace: str = "") -> Path:
    project = tmp_path / "project"
    crate = project / "crates" / "strategies"
    crate.mkdir(parents=True)
    (crate / "Cargo.toml").write_text(f'[package]\nname = "s"\n[dependencies]\n{rust}\n')
    (project / "Cargo.toml").write_text(
        f'[workspace]\nmembers = ["crates/strategies"]\n{workspace}'
    )
    # The provider crate is a uv workspace member with its own package; the
    # project's sources hold the Ohlryn pin.
    (crate / "pyproject.toml").write_text(
        '[project]\nname = "p-strategies"\nversion = "0.1.0"\n[tool.ohlryn.provider]\nname = "p"\n'
    )
    (project / "pyproject.toml").write_text(
        '[project]\nname = "p"\nversion = "0.1.0"\ndependencies = ["p-strategies"]\n'
        '[tool.uv.workspace]\nmembers = ["crates/strategies"]\n'
        f"[tool.uv.sources]\nohlryn = {python}\n"
        "p-strategies = { workspace = true }\n"
    )
    return project


GIT = '{ git = "ssh://git@github.com/ohlryn/ohlryn.git", rev = "%s" }'


@pytest.mark.parametrize(
    "python, rust, workspace, problems",
    [
        (GIT % ("a" * 40), "ohlryn-provider = " + GIT % ("a" * 40), "", 0),
        (GIT % ("a" * 40), "ohlryn-provider = " + GIT % ("b" * 40), "", 1),
        (
            GIT % ("a" * 40),
            "ohlryn-provider = { workspace = true }\nbt-engine = { workspace = true }",
            "[workspace.dependencies]\n"
            "ohlryn-provider = " + GIT % ("a" * 40) + "\n"
            'bt-engine = { package = "ohlryn-engine", '
            'git = "ssh://git@github.com/ohlryn/ohlryn.git", rev = "' + "c" * 40 + '" }\n',
            1,
        ),
        (
            '{ path = "/src/ohlryn", editable = true }',
            'ohlryn-provider = { path = "/src/ohlryn/crates/ohlryn-provider" }',
            "",
            0,
        ),
        (
            '{ path = "/src/ohlryn", editable = true }',
            'ohlryn-provider = { path = "/elsewhere/crates/ohlryn-provider" }',
            "",
            1,
        ),
        (GIT % ("a" * 40), 'ohlryn-provider = { git = "ssh://x/ohlryn.git", tag = "v1" }', "", 1),
    ],
    ids=[
        "same_commit",
        "other_commit",
        "workspace_engine_differs",
        "same_checkout",
        "other_checkout",
        "moving_tag",
    ],
)
def test_doctor_names_a_rust_pin_that_differs_from_the_python_one(
    tmp_path, python, rust, workspace, problems
):
    from ohlryn.provider_build import provider_pin_problems

    project = _pinned_project(tmp_path, python, rust, workspace)
    found = provider_pin_problems(project, project / "crates" / "strategies")
    assert len(found) == problems, found
    for problem in found:
        assert "but [tool.uv.sources] ohlryn pins" in problem


def test_doctor_reports_the_pins_of_the_project_it_runs_in(tmp_path, monkeypatch, capsys):
    from ohlryn.cli import main

    project = _pinned_project(tmp_path, GIT % ("a" * 40), "ohlryn-provider = " + GIT % ("b" * 40))
    monkeypatch.chdir(project / "crates" / "strategies")
    assert main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert f"provider crate: {(project / 'crates' / 'strategies').resolve()}" in out
    assert "warning: crate dependency ohlryn-provider pins Ohlryn commit bbbbbbbbbbbb" in out
    assert "status: ok" in out


def test_the_shipped_example_pins_one_ohlryn_in_both_languages():
    from ohlryn.provider_build import provider_pin_problems

    example = ROOT / "examples" / "rust-provider"
    assert provider_pin_problems(example, example / "strategies") == []


@pytest.mark.parametrize("rust, expected", [("f" * 40, 0), ("b" * 40, 1)])
def test_doctor_compares_a_packaged_commit_with_the_rust_pin(
    tmp_path, monkeypatch, capsys, rust, expected
):
    from ohlryn import project_init
    from ohlryn.cli import main

    commit = RUNNING.removeprefix("git:")
    project = _pinned_project(tmp_path, GIT % commit, "ohlryn-provider = " + GIT % rust)
    pyproject = project / "pyproject.toml"
    pyproject.write_text(pyproject.read_text().replace(f"ohlryn = {GIT % commit}\n", ""))
    monkeypatch.setattr(project_init, "installed_wheel_commit", lambda: commit)
    monkeypatch.chdir(project)

    assert main(["doctor"]) == expected
    output = capsys.readouterr().out
    assert f"source commit: {commit}" in output
    if expected:
        assert f"pins Ohlryn commit {rust[:12]}" in output
        assert f"installed wheel pins commit {commit[:12]}" in output


def test_the_provider_crate_is_found_from_the_project_or_inside_the_crate(tmp_path):
    from ohlryn.provider_build import find_provider_workspace

    project = _pinned_project(tmp_path, GIT % ("a" * 40), "ohlryn-provider = " + GIT % ("a" * 40))
    crate = (project / "crates" / "strategies").resolve()
    assert find_provider_workspace(project) == (project.resolve(), [crate])
    assert find_provider_workspace(crate / "src") == (project.resolve(), [crate])
    assert find_provider_workspace(tmp_path) is None


def test_doctor_warns_when_the_cli_runs_another_ohlryn_than_the_project_pins(
    tmp_path, monkeypatch, capsys
):
    from ohlryn.cli import main

    pin = GIT % ("a" * 40)
    project = _pinned_project(tmp_path, pin, "ohlryn-provider = " + pin)
    monkeypatch.chdir(project)
    assert main(["doctor"]) == 0  # RUNNING is commit ffff...
    assert (
        "warning: this CLI runs Ohlryn commit ffffffffffff, but the project pins commit aaaa"
        in (capsys.readouterr().out)
    )

    from ohlryn import provider_build

    monkeypatch.setattr(provider_build, "running_ohlryn_build", lambda: "git:" + "a" * 40)
    assert main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "this CLI runs" not in out
    assert "pins: the project and its Rust strategies use the same Ohlryn" in out


def test_a_checkout_pin_is_compared_by_its_crate_sources(tmp_path, monkeypatch):
    from ohlryn import provider_build

    checkout = _checkout(tmp_path)
    project = _pinned_project(
        tmp_path,
        f'{{ path = "{checkout}", editable = true }}',
        f'ohlryn-provider = {{ path = "{checkout}/crates/ohlryn-provider" }}',
    )
    monkeypatch.setattr(
        provider_build, "running_ohlryn_build", lambda: provider_build.checkout_build(checkout)
    )
    assert provider_build.running_pin_problem(project) is None
    (checkout / "crates" / "ohlryn-engine" / "src" / "lib.rs").write_text("// v2\n")
    monkeypatch.setattr(provider_build, "running_ohlryn_build", lambda: "source:" + "0" * 64)
    assert "this CLI runs Ohlryn checkout crates" in provider_build.running_pin_problem(project)


@pytest.mark.parametrize(
    "python, rust",
    [("abcdef1", "abcdef1" + "0" * 33), ("abcdef1" + "0" * 33, "abcdef1")],
    ids=["short_python", "short_rust"],
)
def test_doctor_reads_an_abbreviated_commit_as_the_commit_it_names(tmp_path, python, rust):
    from ohlryn.provider_build import provider_pin_problems

    project = _pinned_project(tmp_path, GIT % python, "ohlryn-provider = " + GIT % rust)
    assert provider_pin_problems(project, project / "crates" / "strategies") == []


def test_a_direct_url_dependency_is_not_a_pin_the_provider_build_gets(tmp_path):
    from ohlryn.provider_build import provider_pin_problems

    project = _pinned_project(tmp_path, GIT % ("a" * 40), "ohlryn-provider = " + GIT % ("a" * 40))
    pyproject = project / "pyproject.toml"
    text = pyproject.read_text().replace(f"ohlryn = {GIT % ('a' * 40)}\n", "")
    pyproject.write_text(
        text.replace(
            'dependencies = ["p-strategies"]',
            f'dependencies = ["p-strategies", "ohlryn @ git+{GIT_URL}@' + "a" * 40 + '"]',
        )
    )
    (problem,) = provider_pin_problems(project, project / "crates" / "strategies")
    assert "pins no Ohlryn commit in [tool.uv.sources] ohlryn" in problem


def test_a_revision_shorter_than_seven_characters_still_equals_itself():
    from ohlryn.provider_build import _same_commit

    assert _same_commit("abc", "abc")
    assert not _same_commit("abc", "abcdef0")


def test_a_path_dependency_beyond_the_workspace_is_hashed_by_its_absolute_path(tmp_path):
    from ohlryn.provider_build import source_digest

    packages, workspace = _crate(tmp_path)
    shared = tmp_path / "shared"
    (shared / "src").mkdir(parents=True)
    (shared / "Cargo.toml").write_text('[package]\nname = "shared"\n')
    (shared / "src" / "lib.rs").write_text("// v1\n")
    built = source_digest([*packages, shared], workspace)
    (shared / "src" / "lib.rs").write_text("// v2\n")
    assert source_digest([*packages, shared], workspace) != built


def test_ohlryn_toml_names_the_provider_crate_and_doctor_checks_the_rest_agree(tmp_path):
    from ohlryn.provider_build import find_provider_workspace, provider_layout_problems

    pin = GIT % ("a" * 40)
    project = _pinned_project(tmp_path, pin, "ohlryn-provider = " + pin)
    crate = (project / "crates" / "strategies").resolve()
    (project / "ohlryn.toml").write_text('[paths]\nrust = "crates/strategies"\n')
    assert find_provider_workspace(crate / "src") == (project.resolve(), [crate])
    assert provider_layout_problems(project, crate) == []

    # Neither uv nor Cargo installs it any more: both are named.
    pyproject = project / "pyproject.toml"
    pyproject.write_text(pyproject.read_text().replace('"crates/strategies"', '"crates/other"'))
    cargo = project / "Cargo.toml"
    cargo.write_text(cargo.read_text().replace('"crates/strategies"', '"crates/other"'))
    uv, rust = provider_layout_problems(project, crate)
    assert '[tool.uv.workspace] members does not include "crates/strategies"' in uv
    assert 'Cargo.toml [workspace] members does not include "crates/strategies"' in rust


def test_a_crate_ohlryn_toml_does_not_name_is_found_and_named_for_it(tmp_path):
    from ohlryn.provider_build import find_provider_workspace, provider_layout_problems

    pin = GIT % ("a" * 40)
    project = _pinned_project(tmp_path, pin, "ohlryn-provider = " + pin)
    crate = (project / "crates" / "strategies").resolve()
    (project / "crates" / "strategies").rename(project / "crates" / "pybridge")
    for name in ("pyproject.toml", "Cargo.toml"):
        path = project / name
        path.write_text(path.read_text().replace("crates/strategies", "crates/pybridge"))
    (project / "ohlryn.toml").write_text("[paths]\n")
    bridge = crate.parent / "pybridge"

    assert find_provider_workspace(project) == (project.resolve(), [bridge])
    assert provider_layout_problems(project, bridge) == [
        'ohlryn.toml does not name this crate; set rust = "crates/pybridge" under [paths]'
    ]


def test_doctor_says_a_declared_rust_folder_is_not_a_provider_yet(tmp_path, monkeypatch, capsys):
    from ohlryn.cli import main

    pin = GIT % ("a" * 40)
    project = _pinned_project(tmp_path, pin, "ohlryn-provider = " + pin)
    (project / "ohlryn.toml").write_text('[paths]\nrust = "crates/other"\n')
    (project / "crates" / "other").mkdir()
    monkeypatch.chdir(project)

    assert main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "crates/other has no provider settings" in out
    assert "ohlryn provider init --crate crates/other" in out
    assert "cannot read the provider pins" not in out


def test_provider_build_reports_unusable_project_settings_without_a_traceback(
    tmp_path, monkeypatch, capsys
):
    from ohlryn.cli import main

    (tmp_path / "ohlryn.toml").write_text('[paths]\nrust = "/abs/crate"\n')
    monkeypatch.chdir(tmp_path)

    assert main(["provider", "build", "--no-install"]) == 2
    assert "provider build error: ohlryn.toml rust must be relative" in capsys.readouterr().err
