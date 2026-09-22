"""Run under the newly installed wheel, never the operator checkout."""

import hashlib
import importlib.metadata
import importlib.util
import json
import sys
import zipfile
from pathlib import Path

from packaging.utils import canonicalize_name

import ohlryn
from ohlryn.deployment import read_artifact, runtime_target, seal, verify_payload
from ohlryn.strategy import IStrategy, StrategyLoader, WorkspaceStrategySource

manifest, payload, launcher = map(Path, sys.argv[1:])
capsule = read_artifact(manifest)
verify_payload(capsule, payload)
if runtime_target() != capsule["dependencies"]["target"]:
    raise ValueError("installed interpreter target drift")
site = Path(ohlryn.__file__).parent.parent
if not site.is_relative_to(Path(sys.prefix)):
    raise ValueError("engine imported outside the new environment")
wheel = payload / capsule["engine"]["wheel"]["path"]
with zipfile.ZipFile(wheel) as archive:
    # Prove imported engine bytes, not just its reused 0.0.1a0 package version.
    for name in archive.namelist():
        if name.startswith("ohlryn/") and not name.endswith("/"):
            if (site / name).read_bytes() != archive.read(name):
                raise ValueError(f"installed wheel bytes differ: {name}")
installed = {
    canonicalize_name(dist.metadata["Name"]): dist for dist in importlib.metadata.distributions()
}
expected = {package["name"]: package for package in capsule["dependencies"]["packages"]}
if set(installed) != set(expected) | {"ohlryn"}:
    raise ValueError("installed distributions differ from the capsule graph")
for name, package in expected.items():
    if "==" + installed[name].version != package["version"]:
        raise ValueError(f"installed version mismatch: {name}")
    if installed[name].read_text("direct_url.json") is not None:
        raise ValueError("Q0 supports index dependencies only")
if importlib.util.find_spec("vector_backtester") is not None:
    raise ValueError("Vector is importable")
catalog = StrategyLoader(IStrategy).load(WorkspaceStrategySource(payload / "workspace"))
strategy = catalog.select("StandaloneSample")
source = catalog.source_path("StandaloneSample").resolve()
if source != (payload / "workspace/strategies/sample.py").resolve():
    raise ValueError("strategy imported from outside the capsule")
receipt = seal(
    {
        "kind": "materialization-receipt",
        "schema_version": 1,
        "capsule_digest": capsule["digest"],
        "dependency_digest": capsule["dependencies"]["dependency_digest"],
        "engine": capsule["engine"],
        "target": runtime_target(),
        "installed": [expected[name] for name in sorted(expected)],
        "launcher_sha256": hashlib.sha256(launcher.read_bytes()).hexdigest(),
    }
)
print(
    json.dumps(
        {
            "receipt": receipt,
            "engine_origin": str(ohlryn.__file__),
            "strategy_origin": str(source),
            "strategy": strategy.__name__,
            "vector_importable": False,
        },
        sort_keys=True,
    )
)
