"""The instrument master KIS publishes for its overseas markets.

KIS does not answer "what are this symbol's constraints" on an endpoint. It
publishes one zipped, tab-separated, cp949-encoded file per market on a
download host, and that file is the only place the venue states a symbol's
exchange, its price decimals and its order-size unit. A connector that skips it
has to invent those three numbers, and inventing them is how ``2`` ends up
being every US stock's price precision.

The file carries no header row and the vendor warns that its column count has
changed before, so rows are read positionally against the published layout and
a row too short to reach a field leaves that field unknown rather than shifting
the ones after it.
"""

from __future__ import annotations

import csv
import io
import logging
import zipfile
from dataclasses import dataclass
from typing import Any, Final

from ohlryn.live.errors import LiveError

logger = logging.getLogger(__name__)

_MASTER_URL = "https://new.real.download.dws.co.kr/common/master/{code}mst.cod.zip"

#: Short market codes the quotation endpoints take, and the long codes the
#: trading endpoints take for the same market.
EXCHANGE_LONG_CODES: Final[dict[str, str]] = {
    "NAS": "NASD",
    "NYS": "NYSE",
    "AMS": "AMEX",
}

US_MARKETS: Final[tuple[str, ...]] = ("NAS", "NYS", "AMS")

#: Column order of ``{market}mst.cod``, as published in the vendor's own
#: ``stocks_info/overseas_stock_code.py`` (checked 2026-09-17). Only the names
#: this module reads are meaningful; the rest hold the positions.
_COLUMNS: Final[tuple[str, ...]] = (
    "national_code",
    "exchange_id",
    "exchange_code",
    "exchange_name",
    "symbol",
    "realtime_symbol",
    "korean_name",
    "english_name",
    "security_type",
    "currency",
    "float_position",
    "data_type",
    "base_price",
    "bid_order_size",
    "ask_order_size",
    "market_start_time",
    "market_end_time",
    "dr_yn",
    "dr_nation_code",
    "industry_classification_code",
    "index_constituent_existence",
    "tick_size_type",
    "classification_code",
    "tick_size_type_detail",
)


class KisMasterUnavailable(LiveError):
    """A market's instrument master could not be downloaded or read.

    Loud because the quiet alternative is worse: a connector that carried on
    with two of three markets loaded would answer "this symbol does not exist"
    for every instrument on the third.
    """


@dataclass(frozen=True, slots=True)
class KisInstrument:
    """One overseas instrument as the master file states it."""

    symbol: str
    market: str
    """Short market code — ``NAS``, ``NYS`` or ``AMS``."""
    realtime_symbol: str
    """How the venue names this instrument on its websocket, e.g. ``NASAAPL``.

    Taken from the master rather than assembled from market and ticker. They
    happen to agree today — including for a class share, which the master spells
    ``BRK/B`` and streams as ``NYSBRK/B`` — but the venue publishes the stream
    name, so the venue's value is the one to send.
    """
    price_decimals: int | None
    """Decimal places the venue quotes this instrument's price in."""
    order_quantity_unit: float | None
    """Smallest quantity accepted on whichever side is stricter."""

    @property
    def long_market(self) -> str:
        return EXCHANGE_LONG_CODES[self.market]


def _optional_int(value: str | None) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _positive_float(value: str | None) -> float | None:
    """A master field's number, or ``None`` when it is absent or not positive.

    Named apart from ``_rest._optional_float``, which keeps a literal zero: a
    zero order-size unit is an unstated constraint here, not a constraint of
    zero.
    """

    try:
        parsed = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


class KisSymbolMaster:
    """The US overseas instrument masters, loaded once per connector."""

    def __init__(self, markets: tuple[str, ...] = US_MARKETS) -> None:
        self._markets = markets
        self._instruments: dict[str, KisInstrument] = {}
        self._loaded = False

    def __len__(self) -> int:
        return len(self._instruments)

    async def load(self, session: Any) -> None:
        """Download and parse every configured market, or raise."""

        if self._loaded:
            return
        instruments: dict[str, KisInstrument] = {}
        for market in self._markets:
            instruments.update(self._parse(await self._download(session, market), market))
        if not instruments:
            raise KisMasterUnavailable("kis instrument master is empty")
        self._instruments = instruments
        self._loaded = True
        logger.info(
            "kis instrument master loaded: %d instruments across %s",
            len(instruments),
            ", ".join(self._markets),
        )

    def get(self, symbol: str) -> KisInstrument | None:
        """The instrument, or ``None`` when this master does not list it."""

        return self._instruments.get(symbol.upper())

    def listed(self) -> tuple[KisInstrument, ...]:
        """Every instrument the loaded master lists, or a refusal before it loads."""

        if not self._loaded:
            raise KisMasterUnavailable("kis instrument master has not been loaded")
        return tuple(self._instruments.values())

    def first(self) -> KisInstrument:
        """The lowest-sorting listed instrument, for a caller that needs any one."""

        if not self._instruments:
            raise KisMasterUnavailable("kis instrument master has not been loaded")
        return self._instruments[min(self._instruments)]

    def require(self, symbol: str) -> KisInstrument:
        if not self._loaded:
            raise KisMasterUnavailable("kis connector is not initialized; call initialize() first")
        instrument = self.get(symbol)
        if instrument is None:
            raise KisMasterUnavailable(
                f"kis instrument master does not list {symbol}; "
                "it is not a US instrument this connector can trade"
            )
        return instrument

    async def _download(self, session: Any, market: str) -> bytes:
        url = _MASTER_URL.format(code=market.lower())
        try:
            async with session.get(url) as response:
                if response.status != 200:
                    raise KisMasterUnavailable(
                        f"kis instrument master for {market} refused with status {response.status}"
                    )
                return bytes(await response.read())
        except KisMasterUnavailable:
            raise
        except Exception as exc:
            raise KisMasterUnavailable(
                f"kis instrument master for {market} could not be downloaded"
            ) from exc

    @staticmethod
    def _parse(payload: bytes, market: str) -> dict[str, KisInstrument]:
        # Measured against the real archive: the member is upper-cased whole,
        # not just the market prefix.
        member = f"{market}mst.cod".upper()
        try:
            with zipfile.ZipFile(io.BytesIO(payload)) as archive, archive.open(member) as handle:
                text = io.TextIOWrapper(handle, encoding="cp949", errors="replace")
                rows = list(csv.DictReader(text, fieldnames=_COLUMNS, delimiter="\t"))
        except (KeyError, OSError, zipfile.BadZipFile) as exc:
            raise KisMasterUnavailable(
                f"kis instrument master for {market} is not a readable archive"
            ) from exc

        instruments: dict[str, KisInstrument] = {}
        for row in rows:
            symbol = (row.get("symbol") or "").strip().upper()
            if not symbol:
                continue
            bid_unit = _positive_float(row.get("bid_order_size"))
            ask_unit = _positive_float(row.get("ask_order_size"))
            units = [unit for unit in (bid_unit, ask_unit) if unit is not None]
            instruments[symbol] = KisInstrument(
                symbol=symbol,
                market=market,
                realtime_symbol=(row.get("realtime_symbol") or "").strip().upper(),
                price_decimals=_optional_int(row.get("float_position")),
                # One number has to cover both directions, so the stricter
                # side wins: a quantity below either unit is refused on that
                # side, and reporting the looser one would let it through.
                order_quantity_unit=max(units) if units else None,
            )
        if not instruments:
            raise KisMasterUnavailable(f"kis instrument master for {market} listed no symbols")
        return instruments


__all__ = [
    "EXCHANGE_LONG_CODES",
    "US_MARKETS",
    "KisInstrument",
    "KisMasterUnavailable",
    "KisSymbolMaster",
]
