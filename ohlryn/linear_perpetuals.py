"""Linear contract conventions shared by data acquisition and live execution."""

from typing import Final

SETTLEMENT_CURRENCIES: Final = frozenset({"USDT", "USDC"})


def linear_balance_currency(currency: str) -> str:
    if currency not in SETTLEMENT_CURRENCIES:
        raise ValueError("account.settlement_currency must be USDT or USDC for linear futures")
    return currency


def bybit_symbol(pair: str) -> str:
    """USDC perpetuals trade as BTCPERP, distinct from the BTCUSDC spot symbol."""
    if pair.endswith("/USDC:USDC"):
        return pair.removesuffix("/USDC:USDC") + "PERP"
    return pair.partition(":")[0].replace("/", "")
