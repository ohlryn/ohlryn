"""Fresh-environment semantic inspection, run only after dependency installation."""

import importlib
import importlib.metadata as metadata
import json
import sys
from pathlib import Path

# The caller has checked all layer bytes before starting this isolated interpreter.
request = json.loads(sys.argv[1])
sys.prefix = sys.exec_prefix = request["dependency_environment"]
sys.path.append(request["dependency_site"])
engine_site = Path(request["engine_site"])
sys.path.append(str(engine_site))
if request.get("strategy_site"):
    sys.path.append(request["strategy_site"])

from packaging.requirements import Requirement  # noqa: E402
from packaging.specifiers import SpecifierSet  # noqa: E402
from packaging.utils import canonicalize_name  # noqa: E402

expected = {package["name"]: package for package in request["packages"]}
actual = {}
for dist in metadata.distributions():
    name = canonicalize_name(dist.metadata["Name"])
    if name in actual:
        raise ValueError(f"duplicate installed distribution: {name}")
    actual[name] = dist
names = set(expected) | {"ohlryn"}
if request.get("strategy_name"):
    names.add(request["strategy_name"])
if set(actual) != names:
    raise ValueError("installed distribution inventory differs from capsule")
for name, package in expected.items():
    dist = actual[name]
    if package["version"] != "==" + dist.version or dist.read_text("direct_url.json") is not None:
        raise ValueError(f"installed version/source differs: {name}")
for name, dist in actual.items():
    requires_python = dist.metadata.get("Requires-Python", "")
    if request["target"]["python_full_version"] not in SpecifierSet(requires_python):
        raise ValueError(f"incompatible Python requirement: {name} requires {requires_python}")
    for value in dist.requires or []:
        requirement = Requirement(value)
        if requirement.marker and not requirement.marker.evaluate(
            request["target"] | {"extra": ""}
        ):
            continue
        dependency = actual.get(canonicalize_name(requirement.name))
        if requirement.url or dependency is None or dependency.version not in requirement.specifier:
            raise ValueError(f"unsatisfied installed dependency: {name} requires {value}")
engine = importlib.import_module("ohlryn")
if not engine.__file__ or not Path(engine.__file__).resolve().is_relative_to(engine_site):
    raise ValueError("Ohlryn imported outside the exact wheel layer")
commit = engine_site / "ohlryn" / "_source_commit.txt"
if commit.is_file() and commit.read_text(encoding="ascii").strip() != request["engine_git_ref"]:
    raise ValueError("installed Ohlryn source commit differs from the capsule")
print(json.dumps([expected[name] for name in sorted(expected)]))
