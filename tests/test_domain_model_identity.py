from __future__ import annotations

import importlib

import pytest


def test_canonical_domain_models_live_in_models_trade_only() -> None:
    trade_module = importlib.import_module("ohlryn.models.trade")

    expected_names = [
        "PositionSide",
        "OrderType",
        "StopLossTakeProfitContext",
        "PositionEffect",
        "OrderSpec",
        "TakeProfitRequest",
        "Order",
        "Trade",
        "EntryCandidate",
        "GridEntry",
    ]

    for name in expected_names:
        assert getattr(trade_module, name).__module__ == "ohlryn.models.trade"

    ohlryn_models = importlib.import_module("ohlryn.models")
    ohlryn_strategy = importlib.import_module("ohlryn.strategy")
    ohlryn_interface = importlib.import_module("ohlryn.strategy.interface")

    for name in expected_names:
        assert not hasattr(ohlryn_models, name)
        assert not hasattr(ohlryn_strategy, name)
        assert not hasattr(ohlryn_interface, name)

    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("ohlryn.strategy.types")
