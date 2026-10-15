"""Canonical application instrument ids and their venue wire spellings."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType


@dataclass(frozen=True, slots=True)
class InstrumentIdGrammar:
    """The shape a configured instrument id must have on one kind of venue."""

    pattern: re.Pattern[str]
    description: str


#: BASE is unconstrained beyond the separators themselves -- a real exchange
#: lists tickers outside A-Z0-9, such as Binance's CJK-named perpetuals (e.g.
#: 币安人生/USDT:USDT). QUOTE stays uppercase alphanumeric because it is a
#: currency code, not a ticker.
LINEAR_PERPETUAL_ID = InstrumentIdGrammar(
    re.compile(r"[^/:\s]+/(?P<quote>[A-Z0-9]+):(?P=quote)"),
    "BASE/QUOTE:QUOTE for a linear perpetual, with QUOTE an uppercase alphanumeric currency code",
)

#: A share is named by its ticker alone. A class share keeps the separator its
#: listing uses (``BRK/B`` on KIS); a settlement leg has no place.
STOCK_TICKER_ID = InstrumentIdGrammar(
    re.compile(r"[A-Z0-9]+(?:[./-][A-Z0-9]+)*"),
    "TICKER for a share, an uppercase stock ticker such as AAPL or BRK/B",
)


@dataclass(slots=True)
class InstrumentSymbols:
    """One bidirectional map for a configured live run.

    Connectors keep parsing the venue's raw ``symbol`` field.  Account and
    order observations cross this registry at the application boundary, where
    a configured venue spelling becomes the config's canonical instrument id.
    Anything not configured passes through unchanged as unmanaged activity.
    """

    _canonical_by_alias: Mapping[str, str]
    _venue_by_canonical: Mapping[str, str]
    _grammar: InstrumentIdGrammar = LINEAR_PERPETUAL_ID

    @classmethod
    def bind(
        cls,
        canonical_ids: Sequence[str],
        venue_symbol: Callable[[str], str],
        grammar: InstrumentIdGrammar = LINEAR_PERPETUAL_ID,
    ) -> InstrumentSymbols:
        """Map each configured id to its venue spelling, in the venue's grammar.

        ``grammar`` is the one the venue declares (``INSTRUMENT_ID_GRAMMAR``):
        the same id that names a perpetual on one venue is malformed on another.
        """

        aliases: dict[str, str] = {}
        venues: dict[str, str] = {}
        for canonical in canonical_ids:
            if grammar.pattern.fullmatch(canonical) is None:
                raise ValueError(
                    "configured instrument id must use Ohlryn canonical naming "
                    f"{grammar.description}: {canonical!r}"
                )
            wire = venue_symbol(canonical)
            for alias in (canonical, wire):
                held = aliases.get(alias)
                if held is not None and held != canonical:
                    raise ValueError(
                        "configured instrument ids collapse to the same venue symbol: "
                        f"{held!r} and {canonical!r} -> {alias!r}"
                    )
                aliases[alias] = canonical
            venues[canonical] = wire
        return cls(MappingProxyType(aliases), MappingProxyType(venues), grammar)

    @classmethod
    def passthrough(cls) -> InstrumentSymbols:
        """An empty registry for direct coordinator consumers without config."""

        return cls(MappingProxyType({}), MappingProxyType({}))

    def add(self, canonical_ids: Sequence[str], venue_symbol: Callable[[str], str]) -> None:
        """Extend the registry after an exchange-authoritative catalog refresh."""

        extension = self.bind(canonical_ids, venue_symbol, self._grammar)
        aliases = dict(self._canonical_by_alias)
        venues = dict(self._venue_by_canonical)
        for alias, canonical in extension._canonical_by_alias.items():
            held = aliases.get(alias)
            if held is not None and held != canonical:
                raise ValueError(
                    "configured instrument ids collapse to the same venue symbol: "
                    f"{held!r} and {canonical!r} -> {alias!r}"
                )
            aliases[alias] = canonical
        venues.update(extension._venue_by_canonical)
        self._canonical_by_alias = MappingProxyType(aliases)
        self._venue_by_canonical = MappingProxyType(venues)

    def canonical(self, symbol: str) -> str:
        """Return the configured id for a known alias, otherwise ``symbol``."""

        return self._canonical_by_alias.get(symbol, symbol)

    def venue(self, symbol: str) -> str:
        """Return the configured venue spelling, otherwise ``symbol``."""

        canonical = self.canonical(symbol)
        return self._venue_by_canonical.get(canonical, symbol)

    def correlation_key(self, symbol: str) -> str:
        """Collapse configured and legacy aliases onto the historical pair key.

        A known alias is canonicalized first, then every spelling follows the
        old slash/settlement removal and upper-casing rule. This key never
        changes the observation value returned by :meth:`canonical`.
        """

        canonical = self.canonical(symbol)
        base_symbol = canonical.split(":", maxsplit=1)[0]
        return base_symbol.replace("/", "").upper()


__all__ = [
    "LINEAR_PERPETUAL_ID",
    "STOCK_TICKER_ID",
    "InstrumentIdGrammar",
    "InstrumentSymbols",
]
