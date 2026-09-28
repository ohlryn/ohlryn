"""Explicit point-in-time conversion into one backtest account currency."""

from __future__ import annotations

import csv
import hashlib
import math
from bisect import bisect_right
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from ohlryn.backtest.spec import FixedFxRateSpec, FxConversionSpec, FxRateSpec


class FxRateError(ValueError):
    """A declared FX route cannot be applied at the requested instant."""


@dataclass(frozen=True)
class FxQuote:
    rate: float
    available_at: datetime | None
    observed_at: datetime | None


@dataclass(frozen=True)
class _Series:
    spec: FxRateSpec
    available: tuple[datetime, ...]
    quotes: tuple[FxQuote, ...]


class FxRateBook:
    """Read declared rates once; answer only observations already published."""

    def __init__(self, conversion: FxConversionSpec, *, data_dir: Path | None = None) -> None:
        self._fixed: dict[tuple[str, str], FxQuote] = {}
        self._series: dict[tuple[str, str], _Series] = {}
        self.fingerprints: dict[str, str] = {}
        for route in conversion.rates:
            key = (route.from_currency, route.to_currency)
            if isinstance(route, FixedFxRateSpec):
                self._fixed[key] = FxQuote(float(route.rate), None, None)
                continue
            if data_dir is None:
                raise FxRateError("external FX series requires the run data directory")
            path = _series_path(data_dir, route.series)
            try:
                payload = path.read_bytes()
            except OSError as exc:
                raise FxRateError(f"FX series is missing or unreadable: {path}") from exc
            self._series[key] = _read_series(route, payload, path)
            self.fingerprints[f"fx:{route.from_currency}/{route.to_currency}:{route.series}"] = (
                hashlib.sha256(payload).hexdigest()
            )

    def quote(self, from_currency: str, to_currency: str, at: datetime) -> FxQuote:
        if from_currency == to_currency:
            return FxQuote(1.0, None, None)
        key = (from_currency, to_currency)
        if key in self._fixed:
            return self._fixed[key]
        series = self._series.get(key)
        if series is None:
            raise FxRateError(f"undeclared FX route {from_currency}->{to_currency}")
        if at.tzinfo is None or at.utcoffset() is None:
            raise FxRateError("FX lookup instant must be timezone-aware")
        instant = at.astimezone(UTC)
        index = bisect_right(series.available, instant) - 1
        if index < 0:
            raise FxRateError(
                f"FX route {from_currency}->{to_currency} has no available rate at {instant}"
            )
        quote = series.quotes[index]
        assert quote.available_at is not None
        if instant - quote.available_at > timedelta(seconds=series.spec.max_age_seconds):
            raise FxRateError(
                f"FX route {from_currency}->{to_currency} is stale at {instant}: "
                f"last available {quote.available_at}"
            )
        return quote


def _series_path(data_dir: Path, series: str) -> Path:
    root = data_dir.resolve()
    relative = Path(series)
    if relative.is_absolute() or ".." in relative.parts or relative.suffix not in {"", ".csv"}:
        raise FxRateError("FX series must name a relative CSV path below data.dir")
    path = (root / relative).with_suffix(".csv").resolve()
    if not path.is_relative_to(root):
        raise FxRateError("FX series path must remain below data.dir")
    return path


def _instant(value: str, label: str, path: Path, row: int) -> datetime:
    try:
        at = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, TypeError, ValueError) as exc:
        raise FxRateError(f"FX series {path} row {row} has invalid {label}") from exc
    if at.tzinfo is None or at.utcoffset() is None:
        raise FxRateError(f"FX series {path} row {row} {label} must include UTC offset")
    return at.astimezone(UTC)


def _read_series(spec: FxRateSpec, payload: bytes, path: Path) -> _Series:
    try:
        text = payload.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise FxRateError(f"FX series {path} must be UTF-8 CSV") from exc
    reader = csv.DictReader(text.splitlines())
    if reader.fieldnames != ["observed_at", "available_at", "rate"]:
        raise FxRateError(
            f"FX series {path} requires observed_at,available_at,rate columns in that order"
        )
    available: list[datetime] = []
    quotes: list[FxQuote] = []
    for row_number, row in enumerate(reader, 2):
        if set(row) != {"observed_at", "available_at", "rate"} or any(
            value is None for value in row.values()
        ):
            raise FxRateError(f"FX series {path} row {row_number} must have exactly 3 columns")
        observed = _instant(row["observed_at"], "observed_at", path, row_number)
        published = _instant(row["available_at"], "available_at", path, row_number)
        if observed > published:
            raise FxRateError(f"FX series {path} row {row_number} is available before observation")
        if available and published <= available[-1]:
            raise FxRateError(f"FX series {path} available_at must strictly increase")
        try:
            rate = float(row["rate"])
        except (TypeError, ValueError) as exc:
            raise FxRateError(f"FX series {path} row {row_number} has invalid rate") from exc
        if not math.isfinite(rate) or rate <= 0:
            raise FxRateError(f"FX series {path} row {row_number} rate must be finite and positive")
        available.append(published)
        quotes.append(FxQuote(rate, published, observed))
    if not quotes:
        raise FxRateError(f"FX series {path} has no observations")
    return _Series(spec, tuple(available), tuple(quotes))
