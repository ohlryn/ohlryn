from __future__ import annotations

import pytest

from ohlryn.live import InstrumentSymbols


def test_known_canonical_and_wire_aliases_resolve_to_the_configured_id() -> None:
    symbols = InstrumentSymbols.bind(("DOGE/USDT:USDT",), _wire_symbol)

    assert symbols.canonical("DOGE/USDT:USDT") == "DOGE/USDT:USDT"
    assert symbols.canonical("DOGEUSDT") == "DOGE/USDT:USDT"
    assert symbols.venue("DOGE/USDT:USDT") == "DOGEUSDT"


def test_unknown_external_symbol_passes_through_unchanged() -> None:
    symbols = InstrumentSymbols.bind(("DOGE/USDT:USDT",), _wire_symbol)

    assert symbols.canonical("MANUALUSDT") == "MANUALUSDT"
    assert symbols.venue("MANUALUSDT") == "MANUALUSDT"


@pytest.mark.parametrize(
    "canonical",
    [
        "BTC/USDT:USDT",
        "1000PEPE/USDT:USDT",
        # Binance lists perpetuals whose ticker is not uppercase alphanumeric,
        # e.g. a CJK-named meme perpetual. Only QUOTE is a currency code.
        "币安人生/USDT:USDT",
    ],
)
def test_configured_ids_accept_ohlryn_canonical_pair_naming(canonical: str) -> None:
    symbols = InstrumentSymbols.bind((canonical,), _wire_symbol)

    assert symbols.canonical(canonical) == canonical


@pytest.mark.parametrize(
    "canonical",
    [
        "DOGEUSDT",
        "DOGE-USDT",
        "doge/usdt:usdt",
        "DOGE/USDT",
        "DOGE/USDT:DOGE",
        "/USDT",
        "DOGE/USDT:",
        "DOGE/USDT:USDT-260927",
        "DOGE USDT/USDT:USDT",
    ],
)
def test_configured_ids_require_ohlryn_canonical_pair_naming(canonical: str) -> None:
    with pytest.raises(ValueError, match="Ohlryn canonical naming"):
        InstrumentSymbols.bind((canonical,), _wire_symbol)


def test_legacy_aliases_keep_the_existing_pair_correlation_key() -> None:
    symbols = InstrumentSymbols.bind(("DOGE/USDT:USDT",), _wire_symbol)

    assert {
        symbols.correlation_key("DOGE/USDT:USDT"),
        symbols.correlation_key("DOGEUSDT"),
        symbols.correlation_key("DOGE/USDT"),
        symbols.correlation_key("doge/usdt:usdt"),
    } == {"DOGEUSDT"}


def _wire_symbol(symbol: str) -> str:
    return symbol.split(":", maxsplit=1)[0].replace("/", "")
