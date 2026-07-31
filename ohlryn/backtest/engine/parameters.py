"""Normalize configured strategy parameters against their declared defaults.

A configured value arrives from a document format whose object keys are always
text. A strategy that declares a mapping keyed by integer -- weekday or hour
weights, for instance -- would then never match its own lookups, and the miss
is silent: the mapping answers its default and the run reports no error while
sizing every position as if the weights were absent.

The declared default states the intended key type, so it decides the
normalization. Only the strategy class carries that intent, which is why this
happens where the strategy is instantiated rather than where the document is
read.
"""

from typing import Any


def auto_convert_strategy_params(strategy_instance: Any, params: dict) -> dict:
    """Convert configured values to the shape the strategy declares.

    A mapping default keyed by integers makes digit-like text keys arrive as
    integers. An empty mapping default counts as integer-keyed, because its
    intent is stated by the strategy rather than by its contents, and an empty
    default is the ordinary case for an optional weighting. The inner check
    leaves any non-digit key alone, so a mapping keyed by instrument id is
    untouched.

    Args:
        strategy_instance: the strategy the parameters are destined for.
        params: the configured values.

    Returns:
        The values to assign.
    """
    converted_params = {}

    for key, value in params.items():
        if hasattr(strategy_instance, key):
            existing_value = getattr(strategy_instance, key)

            if (
                isinstance(existing_value, dict)
                and isinstance(value, dict)
                and (not existing_value or all(isinstance(k, int) for k in existing_value.keys()))
            ):
                converted_params[key] = {
                    int(k) if isinstance(k, str) and k.isdigit() else k: v
                    for k, v in value.items()
                }
            else:
                converted_params[key] = value
        else:
            converted_params[key] = value
    return converted_params


__all__ = ["auto_convert_strategy_params"]
