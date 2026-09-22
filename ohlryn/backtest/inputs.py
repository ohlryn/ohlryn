"""Location semantics shared by direct Python assembly and backend dispatch."""

from pathlib import Path

from ohlryn.backtest._validation import SpecValidationError


def resolve_location(
    config_root: Path,
    declared: object,
    override: Path | None,
    label: str,
) -> Path:
    if override is not None:
        return Path(override).resolve()
    if type(declared) is not str or not declared.strip():
        raise SpecValidationError(f"{label} must be a non-blank string")
    path = Path(declared)
    return (path if path.is_absolute() else config_root / path).resolve()
