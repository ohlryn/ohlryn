"""Explicit economic asset classes share one policy in live and offline selection."""

import copy
import json
from pathlib import Path

import pytest
from test_historical_universe import SELECTOR, dynamic_document

from ohlryn.application.live.shared_config import InstrumentUniverse
from ohlryn.config import load_backtest_spec
from ohlryn.instrument_classification import store_binance_universe_metadata
from ohlryn.live.exchange.binance import BinanceFuturesClient

FIXTURE = Path(__file__).parent / "fixtures/binance-universe-exchange-info.json"
CRYPTO = {"BTC/USDT:USDT", "ETH/USDT:USDT", "BTCDOM/USDT:USDT", "PAXG/USDT:USDT"}
EQUITY = {
    "AAPL/USDT:USDT",
    "TSLA/USDT:USDT",
    "SPY/USDT:USDT",
    "OPENAI/USDT:USDT",
    "SAMSUNG/USDT:USDT",
}
COMMODITY = {"XAU/USDT:USDT", "XAG/USDT:USDT"}


def prepare(payload, root):
    folder = root / "demo-venue/futures"
    folder.mkdir(parents=True)
    for row in payload["symbols"]:
        if row["symbol"] == row["baseAsset"] + row["quoteAsset"]:
            (folder / f"{row['baseAsset']}_USDT_USDT-1d-futures.feather").touch()
    store_binance_universe_metadata(payload, data_dir=root, venue="demo-venue")


def test_equity_opt_in_returns_executable_specs_in_both_modes(tmp_path):
    payload = json.loads(FIXTURE.read_text())
    prepare(payload, tmp_path)
    selector = {**SELECTOR, "asset_classes": ["equity"]}
    client = BinanceFuturesClient.__new__(BinanceFuturesClient)
    client.exchange_info = payload
    live = InstrumentUniverse(**selector).resolve(client.get_instrument_catalog())
    document = dynamic_document()
    document["strategies"][0].setdefault("live", {})["instrument_universe"] = selector
    spec = load_backtest_spec(json.dumps(document), data_dir=tmp_path)
    assert set(live.instrument_ids) == {i.id for i in spec.instruments} == EQUITY
    assert all(i.instrument_type.value == "perpetual" for i in live.instrument_specs)
    assert {i.id for i in live.instrument_specs} == EQUITY


def test_published_schemas_accept_equity_configuration(tmp_path):
    from jsonschema import Draft202012Validator
    from test_backtest_json_schema import FIXTURE_ROOT, _load_schema, _offline_registry
    from test_live_config_contract import _example_document, _validator

    from ohlryn.application.live.config import load_live_run_config

    selector = {**SELECTOR, "asset_classes": ["equity"]}
    document = _example_document()
    document["strategies"][0].setdefault("live", {})["instrument_universe"] = selector
    _validator("live", "v1", "bot-config.schema.json").validate(document)
    path = tmp_path / "live.json"
    path.write_text(json.dumps(document))
    assert load_live_run_config(path).strategies[0].instrument_universe.asset_classes == ("equity",)
    fixed = json.loads((FIXTURE_ROOT / "valid/dynamic-universe-registry-complete.json").read_text())
    fixed["strategies"][0]["live"]["instrument_universe"] = selector
    Draft202012Validator(
        _load_schema("complete-config.schema.json"), registry=_offline_registry()
    ).validate(fixed)
    assert load_backtest_spec(json.dumps(fixed))


def test_asset_class_policy_changes_live_fingerprint_but_default_does_not(tmp_path):
    from test_release_fingerprints import _resolve

    omitted = _resolve(tmp_path, instrument_universe=SELECTOR)
    explicit = _resolve(tmp_path, instrument_universe={**SELECTOR, "asset_classes": ["crypto"]})
    equity = _resolve(tmp_path, instrument_universe={**SELECTOR, "asset_classes": ["equity"]})
    both = _resolve(
        tmp_path, instrument_universe={**SELECTOR, "asset_classes": ["crypto", "equity"]}
    )
    reverse = _resolve(
        tmp_path, instrument_universe={**SELECTOR, "asset_classes": ["equity", "crypto"]}
    )
    assert omitted.strategy_config == explicit.strategy_config
    assert omitted.strategy_config != equity.strategy_config != both.strategy_config
    assert both.strategy_config == reverse.strategy_config


@pytest.mark.parametrize(
    "classes,expected",
    [
        (None, CRYPTO),
        (["crypto"], CRYPTO),
        (["equity"], EQUITY),
        (["commodity"], COMMODITY),
        (["crypto", "equity"], CRYPTO | EQUITY),
        (["crypto", "commodity"], CRYPTO | COMMODITY),
        (["equity", "commodity"], EQUITY | COMMODITY),
        (["commodity", "equity", "crypto"], CRYPTO | EQUITY | COMMODITY),
    ],
)
def test_all_asset_class_combinations_agree_in_live_and_offline(tmp_path, classes, expected):
    payload = json.loads(FIXTURE.read_text())
    prepare(payload, tmp_path)
    selector = copy.deepcopy(SELECTOR)
    if classes is not None:
        selector["asset_classes"] = classes
    client = BinanceFuturesClient.__new__(BinanceFuturesClient)
    client.exchange_info = payload
    live = InstrumentUniverse(**selector).resolve(client.get_instrument_catalog())
    document = dynamic_document()
    document["strategies"][0]["live"]["instrument_universe"] = selector
    spec = load_backtest_spec(json.dumps(document), data_dir=tmp_path)
    assert set(live.instrument_ids) == {i.id for i in spec.instruments} == expected
    assert list(live.instrument_ids) == sorted(expected)
    assert all(i.instrument_type.value == "perpetual" for i in live.instrument_specs)
    assert spec.copy().snapshot() == spec.snapshot()


@pytest.mark.parametrize(
    "value",
    [
        [],
        "crypto",
        True,
        None,
        {},
        [True],
        [1],
        ["stocks"],
        ["Crypto"],
        ["crypto", "crypto"],
        ["equity", "equity"],
        [["crypto"]],
    ],
)
def test_invalid_asset_class_arrays_fail_in_parsers_and_schemas(tmp_path, value):
    from jsonschema import Draft202012Validator
    from test_backtest_json_schema import FIXTURE_ROOT, _load_schema, _offline_registry
    from test_live_config_contract import _example_document, _validator

    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.errors import LiveConfigError
    from ohlryn.config import SpecValidationError

    selector = {**SELECTOR, "asset_classes": value}
    document = _example_document()
    document["strategies"][0].setdefault("live", {})["instrument_universe"] = selector
    assert not _validator("live", "v1", "bot-config.schema.json").is_valid(document)
    path = tmp_path / "live.json"
    path.write_text(json.dumps(document))
    with pytest.raises(LiveConfigError, match="asset_classes"):
        load_live_run_config(path)
    fixed = json.loads((FIXTURE_ROOT / "valid/dynamic-universe-registry-complete.json").read_text())
    fixed["strategies"][0]["live"]["instrument_universe"] = selector
    assert not Draft202012Validator(
        _load_schema("complete-config.schema.json"), registry=_offline_registry()
    ).is_valid(fixed)
    # Use discovery to check the normal public offline error surface as well.
    dynamic = dynamic_document()
    dynamic["strategies"][0]["live"]["instrument_universe"] = selector
    with pytest.raises(SpecValidationError, match="asset_classes"):
        load_backtest_spec(json.dumps(dynamic), data_dir=tmp_path)


def test_regional_equities_fx_and_dated_contracts_keep_distinct_classes(tmp_path):
    extra = json.loads((FIXTURE.parent / "binance-additional-asset-classes.json").read_text())
    payload = json.loads(FIXTURE.read_text())
    payload["symbols"].extend(extra["symbols"])
    prepare(payload, tmp_path)
    selector = {**SELECTOR, "asset_classes": ["crypto", "equity", "commodity"]}
    client = BinanceFuturesClient.__new__(BinanceFuturesClient)
    client.exchange_info = payload
    live = InstrumentUniverse(**selector).resolve(client.get_instrument_catalog())
    document = dynamic_document()
    document["strategies"][0]["live"]["instrument_universe"] = selector
    spec = load_backtest_spec(json.dumps(document), data_dir=tmp_path)
    expected = CRYPTO | EQUITY | COMMODITY | {"MINIMAX/USDT:USDT", "CXMT/USDT:USDT"}
    assert set(live.instrument_ids) == {i.id for i in spec.instruments} == expected
    entries = {e.venue_symbol: e for e in client.get_instrument_catalog().entries}
    assert entries["USDBRLUSDT"].asset_class == "other"
    assert entries["BTCUSDT_261225"].contract != "perpetual"


@pytest.mark.parametrize("basis", ["local-candle-files-v1", "local-classified-candle-files-v2"])
def test_legacy_frozen_receipts_read_without_reinterpreting_other(tmp_path, basis):
    from ohlryn.backtest.spec import BacktestSpec

    prepare(json.loads(FIXTURE.read_text()), tmp_path)
    spec = load_backtest_spec(json.dumps(dynamic_document()), data_dir=tmp_path)
    snapshot = json.loads(spec.canonical_json_bytes())
    receipt = snapshot["universe_sources"]["crossover-perp"]
    receipt["basis"] = basis
    del receipt["asset_classes"]
    if basis == "local-candle-files-v1":
        del receipt["classification"]
        del receipt["excluded"]
    else:
        receipt["classification"]["basis"] = "binance-product-class-v1"
        for entry in receipt["classification"]["instruments"].values():
            if entry["class"] != "crypto":
                entry["class"] = "other"
    frozen = BacktestSpec(**snapshot)
    assert {i.id for i in frozen.instruments} == CRYPTO
    assert frozen.universe_sources["crossover-perp"]["basis"] == basis
    if basis == "local-classified-candle-files-v2":
        assert (
            frozen.universe_sources["crossover-perp"]["classification"]["instruments"][
                "AAPL/USDT:USDT"
            ]["class"]
            == "other"
        )
    assert json.loads(frozen.canonical_json_bytes()) == snapshot


def test_v3_receipt_cannot_attest_a_different_asset_class_policy(tmp_path):
    from ohlryn.backtest.spec import BacktestSpec
    from ohlryn.config import SpecValidationError

    prepare(json.loads(FIXTURE.read_text()), tmp_path)
    spec = load_backtest_spec(json.dumps(dynamic_document()), data_dir=tmp_path)
    snapshot = json.loads(spec.canonical_json_bytes())
    snapshot["universe_sources"]["crossover-perp"]["asset_classes"] = ["equity"]
    with pytest.raises(SpecValidationError, match="asset_classes conflicts"):
        BacktestSpec(**snapshot)


def test_opt_in_retains_delisted_equity_and_ignores_current_status_only_offline(tmp_path):
    payload = json.loads(FIXTURE.read_text())
    for row in payload["symbols"]:
        if row["symbol"] == "AAPLUSDT":
            row["status"] = "SETTLING"
    prepare(payload, tmp_path)
    # Later snapshot loses AAPL entirely. Earlier product evidence remains.
    later = {"symbols": [r for r in payload["symbols"] if r["symbol"] != "AAPLUSDT"]}
    store_binance_universe_metadata(later, data_dir=tmp_path, venue="demo-venue")
    selector = {**SELECTOR, "asset_classes": ["equity"]}
    client = BinanceFuturesClient.__new__(BinanceFuturesClient)
    client.exchange_info = payload
    live = InstrumentUniverse(**selector).resolve(client.get_instrument_catalog())
    document = dynamic_document()
    document["strategies"][0]["live"]["instrument_universe"] = selector
    historical = load_backtest_spec(json.dumps(document), data_dir=tmp_path)
    assert set(live.instrument_ids) == EQUITY - {"AAPL/USDT:USDT"}
    assert {i.id for i in historical.instruments} == EQUITY


def test_catalog_identity_attests_asset_class():
    from dataclasses import replace

    from ohlryn.live import InstrumentCatalogSnapshot

    client = BinanceFuturesClient.__new__(BinanceFuturesClient)
    client.exchange_info = json.loads(FIXTURE.read_text())
    original = client.get_instrument_catalog()
    changed = InstrumentCatalogSnapshot.from_entries(
        [replace(e, asset_class="commodity") for e in original.entries]
    )
    assert original.identity != changed.identity


@pytest.mark.parametrize("basis", ["local-candle-files-v1", "local-classified-candle-files-v2"])
def test_legacy_receipt_refuses_new_asset_policy_instead_of_silently_using_crypto(tmp_path, basis):
    from ohlryn.backtest.spec import BacktestSpec
    from ohlryn.config import SpecValidationError

    prepare(json.loads(FIXTURE.read_text()), tmp_path)
    spec = load_backtest_spec(json.dumps(dynamic_document()), data_dir=tmp_path)
    snapshot = json.loads(spec.canonical_json_bytes())
    receipt = snapshot["universe_sources"]["crossover-perp"]
    receipt["basis"] = basis
    del receipt["asset_classes"]
    if basis == "local-candle-files-v1":
        del receipt["classification"]
        del receipt["excluded"]
    else:
        receipt["classification"]["basis"] = "binance-product-class-v1"
        for entry in receipt["classification"]["instruments"].values():
            if entry["class"] != "crypto":
                entry["class"] = "other"
    snapshot["strategies"][0]["instrument_universe"]["asset_classes"] = ["equity"]
    with pytest.raises(SpecValidationError, match="legacy.*asset_classes.*re-resolve"):
        BacktestSpec(**snapshot)
