"""Reading one versioned document, and the rule JSON cannot express.

JSON Schema closes a document's shape, but Draft 2020-12 numeric equality
treats ``1`` and ``1.0`` as the same value. A document that drifted to a float
would validate against the published schema while naming a version this
runtime never agreed to, so a versioned contract document is held to an
*exact integer* version after parsing.

The rule lives here rather than inline, because an inline copy is what a later
reader "simplifies" to ``isinstance`` -- which accepts ``True`` as an integer
and floats as ints, and so silently removes the check. The deploy manifest is
the one document that still carries a version; the bot document does not.
"""

from __future__ import annotations


def require_exact_schema_version(
    value: object, *, expected: int, label: str, error: type[Exception]
) -> None:
    """Refuse anything but the exact integer ``expected``."""

    if type(value) is not int or value != expected:
        raise error(f"{label} requires schema_version {expected}")


__all__ = ["require_exact_schema_version"]
