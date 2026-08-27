"""Shared validation primitives for allocation public boundaries."""


def is_valid_symbol(symbol: object) -> bool:
    """Return whether a symbol has a stable, non-whitespace serialized form."""
    if not isinstance(symbol, str) or not symbol or len(symbol) > 64:
        return False
    return symbol[0].isalnum() and all(
        character.isalnum() or character in "._:/-" for character in symbol
    )
