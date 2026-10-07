"""Opt-in legacy indicator reconstruction with original source and input receipts.

New runs use materialized chart snapshots. A legacy native run needs the original
binary's attestation, identical strategy sources, and unchanged SDK calculations;
this adapter builds only an analysis bridge and never invokes simulation.
"""

from __future__ import annotations

import ast
import copy
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import zipfile
from pathlib import Path
from typing import Any

from ohlryn.backtest.report_chart_data import (
    chart_names,
    producer_chart_declarations,
    unpack_native_charts,
)


def _module(path: Path):
    spec = importlib.util.spec_from_file_location("_report_native", path)
    if spec is None or spec.loader is None:
        raise ValueError("Cannot load analysis bridge")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _sdk_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _git_bytes(ref: str, path: str) -> bytes:
    return subprocess.check_output(
        ["git", "-C", str(_sdk_root()), "show", ref + ":" + path], stderr=subprocess.DEVNULL
    )


def _function(source: str, name: str) -> str:
    start = source.index("fn " + name + "(")
    brace = source.index("{", start)
    depth = 1
    end = brace + 1
    while depth:
        if source[end] == "{":
            depth += 1
        elif source[end] == "}":
            depth -= 1
        end += 1
    return source[start:end]


def _verify_sdk(ref: str) -> None:
    root = _sdk_root()
    for source in (root / "crates/ohlryn-engine/src").rglob("*.rs"):
        path = source.relative_to(root).as_posix()
        before = _git_bytes(ref, path).decode()
        after = source.read_text()
        if path.endswith("/backtester.rs") and "/// The same analyzed-frame key" in after:
            start = after.index("/// The same analyzed-frame key")
            end = after.index("/// The candidate keys in the schedule", start)
            after = after[:start] + after[end:]
        if before != after:
            raise ValueError(
                "Original SDK calculation source changed; indicators need a newly recorded run."
            )
    for path in (
        "Cargo.toml",
        "crates/ohlryn-engine/Cargo.toml",
        "crates/ohlryn-provider/Cargo.toml",
    ):
        if _git_bytes(ref, path) != (root / path).read_bytes():
            raise ValueError("Original SDK dependency manifests changed; exact restore unavailable")
    before = _git_bytes(ref, "crates/ohlryn-provider/src/run.rs").decode()
    after = (root / "crates/ohlryn-provider/src/run.rs").read_text()
    for name in ("merged_frame", "frame_digest"):
        if _function(before, name) != _function(after, name):
            raise ValueError(
                "Original native input/merge calculations changed; "
                "indicators cannot be restored exactly."
            )


def _original_native(manifest: dict[str, Any]):
    name = (
        manifest["backend"]["name"].removesuffix(".rust").replace("-", "_").replace(".", "_")
        + "_rust_provider"
    )
    if not name.replace("_", "").isalnum():
        raise ValueError("Unknown native provider package identity")
    cache = Path(
        os.environ.get(
            "UV_CACHE_DIR", Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "uv"
        )
    )
    paths = list((cache / "archive-v0").glob(f"*/{name}/_native*.so"))
    expected = manifest["backend"]["version"].partition("+")[2]
    inspect_script = (
        "import importlib.util,sys,json; "
        "s=importlib.util.spec_from_file_location('_native',sys.argv[1]);"
        "m=importlib.util.module_from_spec(s);s.loader.exec_module(m);"
        "print(json.dumps([m.SOURCE_SHA256,m.OHLRYN_BUILD]))"
    )
    for path in paths:
        try:
            sha, built = json.loads(
                subprocess.check_output(
                    [sys.executable, "-c", inspect_script, str(path)],
                    text=True,
                    stderr=subprocess.DEVNULL,
                    timeout=20,
                )
            )
            if not built.startswith("git:"):
                continue
            ref = built.partition(":")[2]
            adapter = hashlib.sha256(
                _git_bytes(ref, "ohlryn/backtest/native_provider.py")
            ).hexdigest()
            digest = hashlib.sha256(
                f"{sha}\0{hashlib.sha256(path.read_bytes()).hexdigest()}\0{adapter}".encode()
            ).hexdigest()
            if digest == expected:
                backend = path.parent / "backend.py"
                tree = ast.parse(backend.read_text())
                sources = next(
                    ast.literal_eval(stmt.value)
                    for stmt in tree.body
                    if isinstance(stmt, ast.Assign)
                    and any(isinstance(t, ast.Name) and t.id == "SOURCES" for t in stmt.targets)
                )
                return sha, ref, sources
        except (OSError, ValueError, subprocess.SubprocessError, StopIteration):
            continue
    raise ValueError(
        "Original native implementation archive is unavailable; "
        "current provider cannot replace it. Re-run into a new artifact to record indicators."
    )


def _restore_sources(
    sha: str, ref: str, sources: dict[str, Any], workspace: Path, target: Path
) -> tuple[Path, list[Path]]:
    from ohlryn.provider_build import _package_files, source_digest

    root = Path(sources["workspace"]).resolve()
    if not workspace.resolve().is_relative_to(root):
        raise ValueError("Native source receipt is outside the explicitly selected workspace")
    packages = [Path(p).resolve() for p in sources["packages"]]
    if any(not p.is_relative_to(root) for p in packages):
        raise ValueError("Native path dependency is outside the approved workspace")
    files = [p for package in packages for p in _package_files(package)]
    files += [
        p
        for p in (root / "Cargo.toml", root / "Cargo.lock", root / ".cargo/config.toml")
        if p.is_file() and p not in files
    ]
    current_ref = None
    try:
        native_pin = __import__("tomllib").loads((root / "Cargo.toml").read_text())
        deps = native_pin.get("workspace", {}).get("dependencies", {})
        dep = deps.get("ohlryn-provider", deps.get("ohlryn-engine", {}))
        current_ref = dep.get("rev")
    except (OSError, ValueError):
        pass
    for mode in ("working", "head", "working-original-pin"):
        copy_root = target / mode
        for source in files:
            rel = source.relative_to(root)
            dest = copy_root / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            if mode == "head":
                try:
                    data = subprocess.check_output(
                        ["git", "-C", str(root), "show", "HEAD:" + rel.as_posix()],
                        stderr=subprocess.DEVNULL,
                    )
                except subprocess.CalledProcessError:
                    break
            else:
                data = source.read_bytes()
                if mode == "working-original-pin" and current_ref:
                    data = data.replace(current_ref.encode(), ref.encode())
            dest.write_bytes(data)
        copied = [copy_root / p.relative_to(root) for p in packages]
        try:
            if source_digest(copied, copy_root) == sha:
                return copy_root, copied
        except OSError:
            pass
    raise ValueError(
        "Original native strategy source cannot be restored to its recorded digest; "
        "current source is not used."
    )


def _verify_dependency_lock(original: Path, resolved: Path) -> None:
    before = tomllib.loads(original.read_text())["package"]
    after = tomllib.loads(resolved.read_text())["package"]
    sdk_packages = {"ohlryn-engine", "ohlryn-provider"}

    def identity(package):
        return (
            package["name"],
            package["version"],
            None if package["name"] in sdk_packages else package.get("source"),
            package.get("checksum"),
        )

    def edges(package, graph):
        result = set()
        for dependency in package.get("dependencies", []):
            parts = dependency.split(" ", 2)
            matches = [
                p
                for p in graph
                if p["name"] == parts[0]
                and (len(parts) < 2 or p["version"] == parts[1])
                and (len(parts) < 3 or p.get("source") == parts[2].strip("()"))
            ]
            if len(matches) != 1:
                raise ValueError("Original strategy dependency lock has ambiguous edges")
            result.add(identity(matches[0]))
        return result

    for package in before:
        matches = [p for p in after if identity(p) == identity(package)]
        if package["name"] in sdk_packages:
            matches = [p for p in matches if not p.get("source")]
        if len(matches) != 1:
            raise ValueError("Original strategy dependency lock changed; exact restore unavailable")
        original_edges = edges(package, before)
        resolved_edges = edges(matches[0], after)
        # The analysis bridge enables the SDK's optional Python binding only.
        if package["name"] == "ohlryn-provider" and not any(
            edge[0] == "pyo3" for edge in original_edges
        ):
            resolved_edges = {e for e in resolved_edges if e[0] != "pyo3"}
        if original_edges != resolved_edges:
            raise ValueError("Original strategy dependency lock changed; exact restore unavailable")


def _build_bridge(source_root: Path, packages: list[Path], sha: str, build_root: Path):
    from ohlryn.provider_build import PYO3_REQUIREMENT, _maturin, running_ohlryn_build

    sdk = _sdk_root()
    if len(packages) != 1:
        raise ValueError("Report analysis bridge currently requires one strategy catalog package")
    package = __import__("tomllib").loads((packages[0] / "Cargo.toml").read_text())["package"][
        "name"
    ]
    provider_path = json.dumps(str(sdk / "crates/ohlryn-provider"))
    build = json.dumps(running_ohlryn_build())
    src = build_root / "src"
    src.mkdir(parents=True)
    manifest = f"""[package]
name = "ohlryn-report-analysis"
version = "0.0.0"
edition = "2024"
[lib]
name = "_report_native"
crate-type = ["cdylib"]
[dependencies]
strategies = {{ package = {json.dumps(package)}, path = {json.dumps(str(packages[0]))} }}
ohlryn-provider = {{ path = {provider_path}, features = ["python"] }}
pyo3 = {{ version = {json.dumps(PYO3_REQUIREMENT)}, features = ["extension-module"] }}
[workspace]
[patch."ssh://git@github.com/ohlryn/ohlryn.git"]
ohlryn-provider = {{ path = {provider_path} }}
ohlryn-engine = {{ path = {json.dumps(str(sdk / "crates/ohlryn-engine"))} }}
"""
    (build_root / "Cargo.toml").write_text(manifest)
    (src / "lib.rs").write_text(f"""use pyo3::prelude::*;
#[pymodule]
fn _report_native(m: &Bound<'_,PyModule>) -> PyResult<()> {{
    ohlryn_provider::export(m, strategies::STRATEGIES, {json.dumps(sha)}, {build})
}}
""")
    lock = source_root / "Cargo.lock"
    if not lock.is_file():
        raise ValueError("Original strategy dependency lock is unavailable")
    shutil.copyfile(lock, build_root / "Cargo.lock")
    env = {**os.environ, "CARGO_TARGET_DIR": str(build_root / "target")}
    result = subprocess.run(
        [
            *_maturin(),
            "build",
            "--release",
            "--manifest-path",
            str(build_root / "Cargo.toml"),
            "--out",
            str(build_root / "dist"),
            "--interpreter",
            sys.executable,
        ],
        env=env,
        text=True,
        capture_output=True,
    )
    if result.returncode:
        raise ValueError(
            "Cannot build the verified analysis bridge: "
            + (result.stderr or result.stdout or f"exit {result.returncode}")[-1500:]
        )
    _verify_dependency_lock(lock, build_root / "Cargo.lock")
    wheel = next((build_root / "dist").glob("*.whl"))
    site = build_root / "site"
    with zipfile.ZipFile(wheel) as archive:
        archive.extractall(site)
    path = next(site.rglob("_report_native*.so"))
    return _module(path)


class LegacyChartRestore:
    def __init__(
        self, manifest: dict[str, Any], workspace: Path, data_dir: Path, start: str, end: str
    ):
        self.manifest = manifest
        self.workspace = workspace
        self.data_dir = data_dir
        self.start = start
        self.end = end
        self.charts: dict[tuple[str, str], Any] | None = None
        self.scratch = tempfile.TemporaryDirectory(prefix="ohlryn-report-analysis-")

    def close(self):
        self.scratch.cleanup()

    def read(self, pair: str, sid: str):
        if self.charts is None:
            self.charts = self._prepare()
        return self.charts.get((pair, sid))

    def _prepare(self):
        from datetime import datetime

        from ohlryn.backtest.backends import BacktestRequest
        from ohlryn.backtest.engine.artifact import strategy_source_fingerprint
        from ohlryn.backtest.engine.assembly import load_workspace_catalog
        from ohlryn.backtest.native_provider import NativeBackend
        from ohlryn.backtest.spec import BacktestSpec

        spec_doc = copy.deepcopy(self.manifest["spec"])
        layout = spec_doc["workspace"].get("layout", "nested")
        catalog = load_workspace_catalog(self.workspace, layout=layout)
        backend = self.manifest.get("backend", {})
        if not backend.get("name", "").endswith(".rust"):
            raise ValueError(
                "Legacy Python helper/library versions were not recorded; "
                "a newly recorded run is needed for exact indicators."
            )
        impl = backend["version"].partition("+")[2]
        for strategy in spec_doc["strategies"]:
            cls = catalog.catalog.strategies[strategy["class_name"]]
            declaration = strategy_source_fingerprint(cls)
            expected = hashlib.sha256(
                f"ohlryn.native.strategy.v1\0{impl}\0{strategy['class_name']}\0{declaration}".encode()
            ).hexdigest()
            if expected != self.manifest["strategy_fingerprints"][strategy["id"]]:
                raise ValueError(
                    "Strategy source differs from the original run; "
                    "current source is not recomputed."
                )
        sha, ref, sources = _original_native(self.manifest)
        _verify_sdk(ref)
        temp = Path(self.scratch.name)
        source_root, packages = _restore_sources(
            sha, ref, sources, self.workspace, temp / "sources"
        )
        native = _build_bridge(source_root, packages, sha, temp / "bridge")
        resolver = NativeBackend(
            native,
            name="report-analysis",
            version="0",
            sources={"workspace": str(source_root), "packages": list(map(str, packages))},
        )
        spec_doc["data"]["start"] = (spec_doc["data"].get("start") or self.start).replace(
            "+00:00", "Z"
        )
        spec_doc["data"]["end"] = (spec_doc["data"].get("end") or self.end).replace("+00:00", "Z")
        spec = BacktestSpec(**spec_doc)
        request = BacktestRequest(
            spec,
            self.data_dir,
            self.workspace,
            self.manifest["run_id"],
            datetime.fromisoformat(self.manifest["created_at"].replace("Z", "+00:00")),
        )
        inputs, assembly, _ = resolver._resolve(request, catalog)
        self.reference_assembly = assembly
        self.native = native
        self.inputs = inputs
        declarations = producer_chart_declarations(assembly)
        wanted = {}
        for (_, sid), charts in declarations.items():
            wanted[sid] = list(dict.fromkeys([*wanted.get(sid, []), *chart_names(charts)]))
        metadata, packed = native.analyze_resolved(
            json.dumps(inputs.run, allow_nan=False),
            inputs.candles,
            inputs.series,
            json.dumps(wanted),
        )
        charts = unpack_native_charts(
            metadata, packed, declarations, self.manifest["data_fingerprints"]
        )
        return {(chart.pair, chart.strategy_id): chart for chart in charts}
