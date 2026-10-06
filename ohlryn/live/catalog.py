"""Exchange-authoritative instrument catalogs with deterministic identity."""

from __future__ import annotations

import hashlib
import json
import logging
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime

from ohlryn.backtest.spec import InstrumentSpec, InstrumentType, SpecValidationError
from ohlryn.live.models import TimeInForce
from ohlryn.models.trade import OrderType

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class InstrumentCatalogEntry:
    """One venue instrument in canonical and wire spelling."""

    instrument_id: str
    venue_symbol: str
    quote: str
    contract: str
    status: str
    order_types: frozenset[OrderType] = frozenset()
    time_in_force: frozenset[TimeInForce] = frozenset()
    currency: str | None = None
    settlement_currency: str | None = None
    instrument_type: InstrumentType | str | None = None
    multiplier: int | float | None = None
    # Legacy catalog perpetuals were crypto; providers can explicitly attest a different class.
    asset_class: str | None = "crypto"

    def instrument_spec(self) -> InstrumentSpec | None:
        """Canonical live spec, or ``None`` when the venue row was incomplete."""

        if (
            self.currency is None
            or self.settlement_currency is None
            or self.instrument_type is None
            or self.multiplier is None
        ):
            return None
        try:
            return InstrumentSpec(
                id=self.instrument_id,
                currency=self.currency,
                settlement_currency=self.settlement_currency,
                instrument_type=InstrumentType(self.instrument_type),
                multiplier=self.multiplier,
            )
        except (ValueError, SpecValidationError):
            return None


@dataclass(frozen=True, slots=True)
class InstrumentCatalogSnapshot:
    """One immutable catalog observation; identity covers content, not time."""

    entries: tuple[InstrumentCatalogEntry, ...]
    observed_at: datetime

    def __post_init__(self) -> None:
        if self.observed_at.tzinfo is None or self.observed_at.utcoffset() != UTC.utcoffset(None):
            raise ValueError("instrument catalog observed_at must be UTC")
        object.__setattr__(
            self,
            "entries",
            tuple(sorted(self.entries, key=lambda entry: entry.instrument_id)),
        )
        seen = Counter(entry.instrument_id for entry in self.entries)
        repeated = sorted(name for name, count in seen.items() if count > 1)
        if repeated:
            raise ValueError(f"instrument catalog repeats an instrument_id: {', '.join(repeated)}")

    @classmethod
    def from_entries(
        cls,
        entries: tuple[InstrumentCatalogEntry, ...] | list[InstrumentCatalogEntry],
        *,
        observed_at: datetime | None = None,
    ) -> InstrumentCatalogSnapshot:
        return cls(
            entries=tuple(sorted(entries, key=lambda entry: entry.instrument_id)),
            observed_at=observed_at or datetime.now(UTC),
        )

    @property
    def identity(self) -> str:
        payload = [
            {
                "instrument_id": entry.instrument_id,
                "venue_symbol": entry.venue_symbol,
                "quote": entry.quote,
                "contract": entry.contract,
                "status": entry.status,
                "asset_class": entry.asset_class,
                "order_types": sorted(value.value for value in entry.order_types),
                "time_in_force": sorted(value.value for value in entry.time_in_force),
                "currency": entry.currency,
                "settlement_currency": entry.settlement_currency,
                "instrument_type": (
                    entry.instrument_type.value
                    if isinstance(entry.instrument_type, InstrumentType)
                    else entry.instrument_type
                ),
                "multiplier": entry.multiplier,
            }
            for entry in self.entries
        ]
        encoded = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


def instrument_id(base: str, quote: str, expiry: str | None = None) -> str:
    """Spell one venue instrument's canonical identity.

    A perpetual is ``BASE/QUOTE:QUOTE``. A dated contract on the same pair is a
    different instrument that would otherwise claim the same spelling, so its
    expiry is part of its identity; a venue listing quarterlies beside its
    perpetual would publish two instruments under one id and
    ``InstrumentCatalogSnapshot`` would refuse the whole catalog.
    """

    pair = f"{base}/{quote}:{quote}"
    return pair if not expiry else f"{pair}-{expiry}"


__all__ = ["InstrumentCatalogEntry", "InstrumentCatalogSnapshot", "instrument_id"]
