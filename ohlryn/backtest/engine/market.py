"""Asset-class classification the loop switches on.

The margin vocabulary is already canonical (:class:`ohlryn.backtest.spec.MarginPolicy`);
this module only adds the asset class, which decides how a pair's candles are
located on disk and whether funding accrues.
"""

from enum import StrEnum


class MarketType(StrEnum):
    """Asset class of the instruments in a run."""

    STOCK = "stock"
    CRYPTO = "crypto"

    @classmethod
    def _missing_(cls, value: object) -> "MarketType | None":
        aliases = {"stocks": cls.STOCK}
        if isinstance(value, str):
            return aliases.get(value.lower())
        return None


__all__ = ["MarketType"]
