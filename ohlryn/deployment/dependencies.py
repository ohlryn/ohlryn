"""Normalize an unhashed uv export against an explicitly probed target."""

import re
from collections.abc import Mapping, Sequence

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name

from .contract import digest
from .target import runtime_target


def dependency_identity(
    requirements: str, *, target: Mapping[str, str], extras: Sequence[str] = ()
) -> dict:
    """Match Vector #419's graph identity without its project exclusion.

    Export with --no-emit-project --no-emit-package ohlryn --no-hashes.
    Only the exact Ohlryn wheel is excluded here; no strategy package name is special.
    """
    if set(target) != set(runtime_target()) or any(
        not isinstance(value, str) or not value for value in target.values()
    ):
        raise ValueError("complete target interpreter/ABI/platform identity is required")
    normalized_extras = sorted({canonicalize_name(extra, validate=True) for extra in extras})
    packages: dict[str, dict[str, str]] = {}
    for line in requirements.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        try:
            requirement = Requirement(line)
        except InvalidRequirement as exc:
            raise ValueError("expected an unhashed locked uv export") from exc
        name = canonicalize_name(requirement.name)
        if name == "ohlryn":
            continue
        if requirement.marker and not requirement.marker.evaluate(dict(target) | {"extra": ""}):
            continue
        if requirement.url:
            if not re.fullmatch(r"git\+(?:https|ssh)://[^\s]+@[0-9a-f]{40}", requirement.url):
                raise ValueError(f"unsupported or non-immutable source for {name}")
        else:
            pins = list(requirement.specifier)
            if len(pins) != 1 or pins[0].operator != "==" or "*" in pins[0].version:
                raise ValueError(f"exact locked version required for {name}")
        package = {
            "name": name,
            "version": str(requirement.specifier),
            "source": requirement.url or "https://pypi.org/simple",
        }
        if name in packages and packages[name] != package:
            raise ValueError(f"conflicting locked versions for {name}")
        packages[name] = package
    payload = {
        "schema_version": 1,
        "target": dict(target),
        "extras": normalized_extras,
        "packages": [packages[name] for name in sorted(packages)],
    }
    return payload | {"dependency_digest": digest(payload)}
