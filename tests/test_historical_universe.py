"""Local historical candidates are resolved before either backend sees a run."""

import copy
import json
from pathlib import Path

from ohlryn.config import load_backtest_spec_file, parse_jsonc

EXAMPLE = Path(__file__).parents[1] / "examples/rust-provider"
DATA = EXAMPLE.parent / "guide-walkthrough/data"
SELECTOR = {
    "source": "exchange",
    "quote": "USDT",
    "contract": "perpetual",
    "status": "trading",
    "refresh_interval_seconds": 300,
}


def classify_test_candles(root):
    """Synthetic exchange observations for authored teaching candle fixtures."""
    from datetime import UTC, datetime

    from ohlryn.instrument_classification import store_binance_universe_metadata

    for folder in root.glob("*/futures"):
        pairs = {
            tuple(p.name.split("-")[0].rsplit("_", 2)) for p in folder.glob("*-futures.feather")
        }
        rows = [
            {
                "symbol": base + quote,
                "baseAsset": base,
                "quoteAsset": quote,
                "marginAsset": margin,
                "contractType": "PERPETUAL",
                "underlyingType": "COIN",
            }
            for base, quote, margin in sorted(pairs)
        ]
        if rows:
            store_binance_universe_metadata(
                {"symbols": rows},
                data_dir=root,
                venue=folder.parent.name,
                observed_at=datetime(2026, 10, 7, tzinfo=UTC),
            )


def dynamic_document():
    document = parse_jsonc((EXAMPLE / "config.jsonc").read_text())
    document["workspace"]["path"] = str(EXAMPLE.parent / "guide-walkthrough/workspace")
    document["strategies"] = [copy.deepcopy(document["strategies"][1])]
    strategy = document["strategies"][0]
    del strategy["instruments"]
    strategy["live"] = {"instrument_universe": copy.deepcopy(SELECTOR)}
    return document


def test_selector_only_file_resolves_local_candles(tmp_path):
    path = tmp_path / "dynamic.json"
    path.write_text(json.dumps(dynamic_document()))
    spec = load_backtest_spec_file(path, data_dir=DATA)
    assert [item.id for item in spec.instruments] == ["DEMOPERP/USDT:USDT"]
    assert spec.strategies[0].payload["instrument_universe"] == SELECTOR


def test_dynamic_cli_matches_explicit_cohort_and_attests_discovery(tmp_path):
    from ohlryn.backtest import ArtifactReader
    from ohlryn.cli import main

    document = dynamic_document()
    fixed = copy.deepcopy(document)
    fixed["instruments"] = ["DEMOPERP/USDT:USDT"]
    artifacts = []
    manifests = []
    for name, payload in [("dynamic", document), ("fixed", fixed)]:
        config = tmp_path / f"{name}.json"
        config.write_text(json.dumps(payload))
        output = tmp_path / name
        assert (
            main(
                [
                    "backtest",
                    "--config",
                    str(config),
                    "--data",
                    str(DATA),
                    "--output",
                    str(output),
                    "--run-id",
                    "run",
                    "--no-report",
                    "--created-at",
                    "2026-10-07T00:00:00Z",
                ]
            )
            == 0
        )
        artifacts.append(ArtifactReader().read(output / "run"))
        manifests.append(json.loads((output / "run/manifest.json").read_text()))
    assert list(artifacts[0].equity) == list(artifacts[1].equity)
    for field in ("trades", "orders", "costs"):
        assert getattr(artifacts[0], field) == getattr(artifacts[1], field)
    assert len(artifacts[0].trades) > 0
    assert manifests[0]["spec"]["instruments"] == manifests[1]["spec"]["instruments"]
    assert manifests[0]["data_fingerprints"] == manifests[1]["data_fingerprints"]
    receipt = manifests[0]["spec"]["universe_sources"]["crossover-perp"]
    assert receipt["basis"] == "local-asset-class-candle-files-v3"
    assert receipt["files"]["DEMOPERP/USDT:USDT"] == [
        str(DATA / "demo-venue/futures/DEMOPERP_USDT_USDT-1d-futures.feather")
    ]


def test_discovery_filters_source_kind_timeframe_and_keeps_historical_members(tmp_path):
    from ohlryn.config import load_backtest_spec

    folder = tmp_path / "demo-venue/futures"
    folder.mkdir(parents=True)
    for name in [
        "Z_USDT_USDT-1d-futures.feather",
        "币安人生_USDT_USDT-1d-futures.feather",
        "NEW_USDT_USDT-1d-futures.feather",
        "OLD_USDT_USDT-1d-futures.feather",
        "X_USDT_USDT-8h-funding_rate.feather",
        "X_USDT_USDT-1d-open_interest.feather",
        "BOOKFILL_USDT_USDT-1h-futures.feather",
        "X_USDC_USDC-1d-futures.feather",
    ]:
        (folder / name).touch()
    (folder.parent / "SPOT_USDT-1d.feather").touch()
    other = tmp_path / "other/futures"
    other.mkdir(parents=True)
    (other / "OTHER_USDT_USDT-1d-futures.feather").touch()
    # These live lists do not decide historical membership.
    (tmp_path / "demo-venue-pairs.json").write_text('["Z/USDT:USDT"]')
    (tmp_path / "demo-venue-delisted.json").write_text('["OLD/USDT:USDT"]')
    document = dynamic_document()
    document["data"].update(start="2020-01-01T00:00:00Z", end="2020-01-02T00:00:00Z")
    classify_test_candles(tmp_path)
    spec = load_backtest_spec(json.dumps(document), data_dir=tmp_path)
    assert [i.id for i in spec.instruments] == [
        "NEW/USDT:USDT",
        "OLD/USDT:USDT",
        "Z/USDT:USDT",
        "币安人生/USDT:USDT",
    ]
    assert spec.copy().snapshot() == spec.snapshot()


def test_strategies_discover_separate_sources_and_timeframes_in_multiple_files(tmp_path):
    # Use real guide inputs so the assembled strategy pairs, not just the
    # receipt, demonstrate that a source's candidates do not leak to another.
    import shutil

    from ohlryn.backtest.engine.assembly import build_engine
    from ohlryn.config import load_backtest_spec_files

    shutil.copytree(DATA, tmp_path / "data")
    second_folder = tmp_path / "data/other/futures"
    second_folder.mkdir(parents=True)
    shutil.copyfile(
        DATA / "demo-venue/futures/DEMOPERP_USDT_USDT-1d-futures.feather",
        second_folder / "OTHER_USDT_USDT-1d-futures.feather",
    )
    documents = [dynamic_document(), dynamic_document()]
    for document in documents:
        document["cost_model"]["funding"] = False
    documents[1]["data"]["exchange"] = "other"
    documents[1]["strategies"][0]["id"] = "other"
    documents[1]["cost_model"]["funding"] = False
    paths = []
    for i, document in enumerate(documents):
        path = tmp_path / f"{i}.json"
        path.write_text(json.dumps(document))
        paths.append(path)
    classify_test_candles(tmp_path / "data")
    spec = load_backtest_spec_files(paths, data_dir=tmp_path / "data")
    assembled = build_engine(spec, config_root=tmp_path, data_dir=tmp_path / "data")
    assert set(assembled.strategy_map) == {
        ("DEMOPERP/USDT:USDT", "crossover-perp"),
        ("OTHER/USDT:USDT", "other"),
    }


def test_empty_and_conflicting_settlement_inputs_name_the_selector_field(tmp_path):
    import pytest

    from ohlryn.config import SpecValidationError, load_backtest_spec

    document = dynamic_document()
    with pytest.raises(SpecValidationError, match=r"live.instrument_universe.*matched no local"):
        load_backtest_spec(json.dumps(document), data_dir=tmp_path)
    folder = tmp_path / "demo-venue/futures"
    folder.mkdir(parents=True)
    (folder / "BAD_USDT_USDC-1d-futures.feather").touch()
    with pytest.raises(SpecValidationError, match=r"live.instrument_universe.*settlement suffix"):
        load_backtest_spec(json.dumps(document), data_dir=tmp_path)


def test_default_root_and_override_are_used_for_cli_discovery(tmp_path, monkeypatch):
    import shutil

    from ohlryn.cli import main

    root = tmp_path / "root"
    shutil.copytree(DATA, root / "data")
    monkeypatch.setenv("OHLRYN_ROOT", str(root))
    config = tmp_path / "dynamic.json"
    config.write_text(json.dumps(dynamic_document()))
    assert (
        main(
            [
                "backtest",
                "--config",
                str(config),
                "--no-report",
                "--output",
                str(tmp_path / "default"),
                "--run-id",
                "run",
            ]
        )
        == 0
    )
    # An explicit empty root must not discover candidates in the default cache.
    assert (
        main(
            [
                "backtest",
                "--config",
                str(config),
                "--data",
                str(tmp_path / "empty"),
                "--no-report",
                "--output",
                str(tmp_path / "override"),
            ]
        )
        == 2
    )
    assert not (tmp_path / "override").exists()


def test_explicit_registry_and_fixed_instruments_never_expand_from_cache(tmp_path):
    from ohlryn.config import load_backtest_spec

    document = dynamic_document()
    document["instruments"] = ["FIXED/USDT:USDT"]
    spec = load_backtest_spec(json.dumps(document), data_dir=DATA)
    assert [i.id for i in spec.instruments] == ["FIXED/USDT:USDT"]
    assert not spec.universe_sources
    del document["instruments"]
    document["strategies"][0]["instruments"] = ["FIXED/USDT:USDT"]
    spec = load_backtest_spec(json.dumps(document), data_dir=DATA)
    assert [i.id for i in spec.instruments] == ["FIXED/USDT:USDT"]
    assert not spec.universe_sources


def test_discovered_spec_cannot_run_against_a_different_data_root(tmp_path):
    import pytest

    from ohlryn.backtest.engine.assembly import EngineAssemblyError, build_engine
    from ohlryn.config import load_backtest_spec

    spec = load_backtest_spec(json.dumps(dynamic_document()), data_dir=DATA)
    with pytest.raises(EngineAssemblyError, match="universe_sources.*data"):
        build_engine(spec, config_root=tmp_path, data_dir=tmp_path / "other")


def test_discovered_metadata_conflicts_with_a_fixed_strategy(tmp_path):
    import pytest

    from ohlryn.config import SpecValidationError, load_backtest_spec

    document = dynamic_document()
    fixed = copy.deepcopy(document["strategies"][0])
    fixed["id"] = "fixed"
    fixed["instruments"] = [
        {
            "id": "DEMOPERP/USDT:USDT",
            "currency": "DIFFERENT",
            "settlement_currency": "USDT",
            "type": "perpetual",
        }
    ]
    document["strategies"].append(fixed)
    with pytest.raises(SpecValidationError, match="instrument.*conflicts"):
        load_backtest_spec(json.dumps(document), data_dir=DATA)


def test_missing_required_timeframe_is_an_error_not_a_smaller_cohort(tmp_path):
    import pytest

    from ohlryn.config import SpecValidationError, load_backtest_spec

    document = dynamic_document()
    document["strategies"][0]["informative_timeframes"] = ["1h"]
    with pytest.raises(
        SpecValidationError, match="instrument_universe.*missing required candle timeframe"
    ):
        load_backtest_spec(json.dumps(document), data_dir=DATA)


def test_a_member_without_the_candles_its_session_candles_are_built_from_is_an_error(tmp_path):
    import pytest

    from ohlryn.config import SpecValidationError, load_backtest_spec

    document = dynamic_document()
    document["strategies"][0].update(calendar="nyse_rth", session_bars_from="30m")
    with pytest.raises(
        SpecValidationError, match="instrument_universe.*missing required candle timeframe"
    ):
        load_backtest_spec(json.dumps(document), data_dir=DATA)


def test_a_selector_attests_and_runs_on_the_candles_its_session_candles_are_built_from(tmp_path):
    import shutil
    from datetime import UTC, datetime

    import pandas as pd

    from ohlryn.backtest.backends import run_backtest
    from ohlryn.config import load_backtest_spec

    data = tmp_path / "data"
    shutil.copytree(DATA, data)
    # Each day's candle, every half hour of it: enough to build sessions from.
    futures = data / "demo-venue/futures"
    daily = pd.read_feather(futures / "DEMOPERP_USDT_USDT-1d-futures.feather")
    halves = pd.date_range(daily["date"].min(), daily["date"].max(), freq="30min")
    daily.set_index("date").reindex(halves.floor("1D")).assign(date=halves).reset_index(
        drop=True
    ).to_feather(futures / "DEMOPERP_USDT_USDT-30m-futures.feather")
    document = dynamic_document()
    document["strategies"][0].update(
        calendar="nyse_rth", session_bars_from="30m", required_history_bars=5
    )
    spec = load_backtest_spec(json.dumps(document), data_dir=data)
    (files,) = spec.universe_sources[document["strategies"][0]["id"]]["files"].values()
    assert [Path(path).name for path in files] == [
        "DEMOPERP_USDT_USDT-1d-futures.feather",
        "DEMOPERP_USDT_USDT-30m-futures.feather",
    ]
    run = run_backtest(
        spec,
        config_root=EXAMPLE,
        data_dir=data,
        output_root=tmp_path / "out",
        engine="python",
        run_id="sessions",
        created_at=datetime(2026, 10, 5, tzinfo=UTC),
    )
    assert run.artifact.equity.records


def test_same_source_timeframes_do_not_merge_strategy_membership(tmp_path):
    import shutil

    from ohlryn.backtest.engine.assembly import build_engine
    from ohlryn.config import load_backtest_spec

    folder = tmp_path / "data/demo-venue/futures"
    shutil.copytree(DATA, tmp_path / "data")
    shutil.copyfile(
        folder / "DEMOPERP_USDT_USDT-1d-futures.feather",
        folder / "OTHER_USDT_USDT-1h-futures.feather",
    )
    document = dynamic_document()
    document["cost_model"]["funding"] = False
    second = copy.deepcopy(document["strategies"][0])
    second.update(id="hourly", timeframe="1h", class_name="CrossoverStrategy")
    document["strategies"].append(second)
    classify_test_candles(tmp_path / "data")
    spec = load_backtest_spec(json.dumps(document), data_dir=tmp_path / "data")
    assembled = build_engine(spec, config_root=tmp_path, data_dir=tmp_path / "data")
    assert set(assembled.strategy_map) == {
        ("DEMOPERP/USDT:USDT", "crossover-perp"),
        ("OTHER/USDT:USDT", "hourly"),
    }


def test_multiconfig_strategy_selection_drops_unexecuted_fixed_registry(tmp_path):
    from ohlryn.cli import main

    document = parse_jsonc((EXAMPLE / "config.jsonc").read_text())
    document["workspace"]["path"] = str(EXAMPLE.parent / "guide-walkthrough/workspace")
    paths = []
    for index, strategy in enumerate(document["strategies"]):
        path = tmp_path / f"{index}.json"
        path.write_text(json.dumps({**document, "strategies": [strategy]}))
        paths.append(path)
    output = tmp_path / "selected"
    assert (
        main(
            [
                "backtest",
                "--config",
                *map(str, paths),
                "--strategy",
                "crossover-spot",
                "--data",
                str(DATA),
                "--output",
                str(output),
                "--run-id",
                "run",
                "--no-report",
            ]
        )
        == 0
    )
    manifest = json.loads((output / "run/manifest.json").read_text())
    assert [i["id"] for i in manifest["spec"]["instruments"]] == ["DEMO/USDT"]


def test_explicit_selector_registry_stays_frozen_when_composed_with_discovery(tmp_path):
    import shutil

    from ohlryn.backtest.engine.assembly import build_engine
    from ohlryn.config import load_backtest_spec_files

    shutil.copytree(DATA, tmp_path / "data")
    folder = tmp_path / "data/demo-venue/futures"
    shutil.copyfile(
        folder / "DEMOPERP_USDT_USDT-1d-futures.feather",
        folder / "OTHER_USDT_USDT-1d-futures.feather",
    )
    explicit, dynamic = dynamic_document(), dynamic_document()
    explicit["instruments"] = ["DEMOPERP/USDT:USDT"]
    dynamic["strategies"][0]["id"] = "dynamic"
    paths = []
    for index, document in enumerate((explicit, dynamic)):
        document["cost_model"]["funding"] = False
        path = tmp_path / f"{index}.json"
        path.write_text(json.dumps(document))
        paths.append(path)
    classify_test_candles(tmp_path / "data")
    spec = load_backtest_spec_files(paths, data_dir=tmp_path / "data")
    engine = build_engine(spec, config_root=tmp_path, data_dir=tmp_path / "data")
    assert set(engine.strategy_map) == {
        ("DEMOPERP/USDT:USDT", "crossover-perp"),
        ("DEMOPERP/USDT:USDT", "dynamic"),
        ("OTHER/USDT:USDT", "dynamic"),
    }


def test_future_and_retired_candidates_publish_without_window_candles(tmp_path):
    import shutil

    import pandas as pd

    from ohlryn.cli import main

    shutil.copytree(DATA, tmp_path / "data")
    folder = tmp_path / "data/demo-venue/futures"
    original = pd.read_feather(folder / "DEMOPERP_USDT_USDT-1d-futures.feather")
    for name, offset in [("NEW", 730), ("OLD", -4000)]:
        frame = original.copy()
        frame["date"] += pd.Timedelta(days=offset)
        frame.to_feather(folder / f"{name}_USDT_USDT-1d-futures.feather")
    document = dynamic_document()
    document["cost_model"]["funding"] = False
    document["strategies"][0]["class_name"] = "CrossoverStrategy"
    document["data"].update(start="2026-01-01T00:00:00Z", end="2026-07-01T00:00:00Z")
    config = tmp_path / "dynamic.json"
    config.write_text(json.dumps(document))
    classify_test_candles(tmp_path / "data")
    output = tmp_path / "runs"
    assert (
        main(
            [
                "backtest",
                "--config",
                str(config),
                "--data",
                str(tmp_path / "data"),
                "--output",
                str(output),
                "--run-id",
                "run",
                "--no-report",
            ]
        )
        == 0
    )
    manifest = json.loads((output / "run/manifest.json").read_text())
    assert set(manifest["data_fingerprints"]) == {
        "DEMOPERP/USDT:USDT",
        "NEW/USDT:USDT",
        "OLD/USDT:USDT",
    }
    assert len(manifest["spec"]["instruments"]) == 3


def test_public_binance_metadata_filters_tradfi_but_keeps_retired_crypto(tmp_path):
    from ohlryn.config import load_backtest_spec
    from ohlryn.instrument_classification import store_binance_universe_metadata

    payload = json.loads(
        (Path(__file__).parent / "fixtures/binance-universe-exchange-info.json").read_text()
    )
    payload["symbols"].append(
        {
            "symbol": "OLDUSDT",
            "baseAsset": "OLD",
            "quoteAsset": "USDT",
            "marginAsset": "USDT",
            "contractType": "PERPETUAL",
            "underlyingType": "COIN",
            "status": "SETTLING",
        }
    )
    folder = tmp_path / "demo-venue/futures"
    folder.mkdir(parents=True)
    for row in payload["symbols"]:
        (folder / f"{row['baseAsset']}_USDT_USDT-1d-futures.feather").touch()
    store_binance_universe_metadata(payload, data_dir=tmp_path, venue="demo-venue")
    # A later observation no longer lists OLD; the stored evidence survives.
    store_binance_universe_metadata(
        {"symbols": payload["symbols"][:-1]}, data_dir=tmp_path, venue="demo-venue"
    )
    spec = load_backtest_spec(json.dumps(dynamic_document()), data_dir=tmp_path)
    assert {i.id for i in spec.instruments} == {
        "BTC/USDT:USDT",
        "ETH/USDT:USDT",
        "BTCDOM/USDT:USDT",
        "PAXG/USDT:USDT",
        "OLD/USDT:USDT",
    }
    assert spec.universe_sources["crossover-perp"]["classification"]["snapshots"]


def test_missing_or_unknown_metadata_fails_without_network_or_cohort_shrink(tmp_path, monkeypatch):
    import socket

    import pytest

    from ohlryn.config import SpecValidationError, load_backtest_spec
    from ohlryn.instrument_classification import store_binance_universe_metadata

    def network_forbidden(*args, **kwargs):
        raise AssertionError("backtest attempted network access")

    monkeypatch.setattr(socket, "socket", network_forbidden)
    folder = tmp_path / "demo-venue/futures"
    folder.mkdir(parents=True)
    for base in ["BTC", "UNKNOWN"]:
        (folder / f"{base}_USDT_USDT-1d-futures.feather").touch()
    with pytest.raises(SpecValidationError, match="unclassified local instruments.*BTC.*UNKNOWN"):
        load_backtest_spec(json.dumps(dynamic_document()), data_dir=tmp_path)
    store_binance_universe_metadata(
        {
            "symbols": [
                {
                    "symbol": "BTCUSDT",
                    "baseAsset": "BTC",
                    "quoteAsset": "USDT",
                    "marginAsset": "USDT",
                    "contractType": "PERPETUAL",
                }
            ]
        },
        data_dir=tmp_path,
        venue="demo-venue",
    )
    with pytest.raises(SpecValidationError, match="unclassified local instruments.*UNKNOWN"):
        load_backtest_spec(json.dumps(dynamic_document()), data_dir=tmp_path)


def test_bootstrap_cli_import_is_offline_and_content_idempotent(tmp_path):
    from ohlryn.cli import main

    args = [
        "download-universe-metadata",
        "--data",
        str(tmp_path),
        "--venue",
        "demo-venue",
        "--input",
        str(Path(__file__).parent / "fixtures/binance-universe-exchange-info.json"),
    ]
    assert main(args) == 0
    paths = list((tmp_path / "demo-venue/futures/universe-metadata").glob("*.json"))
    assert len(paths) == 1
    before = (paths[0].read_bytes(), paths[0].stat().st_mtime_ns)
    assert main(args) == 0
    assert (paths[0].read_bytes(), paths[0].stat().st_mtime_ns) == before


def test_live_and_historical_use_same_public_crypto_products(tmp_path):
    from ohlryn.application.live.shared_config import InstrumentUniverse
    from ohlryn.config import load_backtest_spec
    from ohlryn.instrument_classification import store_binance_universe_metadata
    from ohlryn.live.exchange.binance import BinanceFuturesClient

    payload = json.loads(
        (Path(__file__).parent / "fixtures/binance-universe-exchange-info.json").read_text()
    )
    client = BinanceFuturesClient.__new__(BinanceFuturesClient)
    client.exchange_info = payload
    live = InstrumentUniverse(**SELECTOR).resolve(client.get_instrument_catalog())
    folder = tmp_path / "demo-venue/futures"
    folder.mkdir(parents=True)
    for row in payload["symbols"]:
        (folder / f"{row['baseAsset']}_USDT_USDT-1d-futures.feather").touch()
    store_binance_universe_metadata(payload, data_dir=tmp_path, venue="demo-venue")
    historical = load_backtest_spec(json.dumps(dynamic_document()), data_dir=tmp_path)
    assert (
        set(live.instrument_ids)
        == {i.id for i in historical.instruments}
        == {
            "BTC/USDT:USDT",
            "ETH/USDT:USDT",
            "BTCDOM/USDT:USDT",
            "PAXG/USDT:USDT",
        }
    )


def test_conflicting_and_corrupt_preserved_classification_is_rejected(tmp_path):
    import pytest

    from ohlryn.config import SpecValidationError, load_backtest_spec
    from ohlryn.instrument_classification import store_binance_universe_metadata

    folder = tmp_path / "demo-venue/futures"
    folder.mkdir(parents=True)
    (folder / "BTC_USDT_USDT-1d-futures.feather").touch()
    row = {
        "symbol": "BTCUSDT",
        "baseAsset": "BTC",
        "quoteAsset": "USDT",
        "marginAsset": "USDT",
        "contractType": "PERPETUAL",
        "underlyingType": "COIN",
    }
    path = store_binance_universe_metadata(
        {"symbols": [row]}, data_dir=tmp_path, venue="demo-venue"
    )
    conflict = store_binance_universe_metadata(
        {"symbols": [{**row, "contractType": "TRADIFI_PERPETUAL"}]},
        data_dir=tmp_path,
        venue="demo-venue",
    )
    with pytest.raises(SpecValidationError, match="conflicting universe classification"):
        load_backtest_spec(json.dumps(dynamic_document()), data_dir=tmp_path)
    conflict.unlink()
    record = json.loads(path.read_text())
    record["payload"]["symbols"][0]["contractType"] = "TRADIFI_PERPETUAL"
    path.write_text(json.dumps(record))
    with pytest.raises(SpecValidationError, match="fingerprint mismatch"):
        load_backtest_spec(json.dumps(dynamic_document()), data_dir=tmp_path)


def test_live_refuses_conflicting_or_unfamiliar_underlying_metadata():
    from ohlryn.application.live.shared_config import InstrumentUniverse
    from ohlryn.live.exchange.binance import BinanceFuturesClient

    client = BinanceFuturesClient.__new__(BinanceFuturesClient)
    rows = [
        {
            "symbol": b + "USDT",
            "baseAsset": b,
            "quoteAsset": "USDT",
            "marginAsset": "USDT",
            "contractType": "PERPETUAL",
            "status": "TRADING",
            "underlyingType": u,
        }
        for b, u in [("BTC", "COIN"), ("STOCK", "EQUITY"), ("UNKNOWN", "NEW_TYPE")]
    ]
    client.exchange_info = {"symbols": rows}
    assert InstrumentUniverse(**SELECTOR).resolve(
        client.get_instrument_catalog()
    ).instrument_ids == ("BTC/USDT:USDT",)


def test_legacy_crypto_index_without_subtype_is_preserved(tmp_path):
    from ohlryn.config import load_backtest_spec
    from ohlryn.instrument_classification import store_binance_universe_metadata

    folder = tmp_path / "demo-venue/futures"
    folder.mkdir(parents=True)
    (folder / "DEFI_USDT_USDT-1d-futures.feather").touch()
    store_binance_universe_metadata(
        {
            "symbols": [
                {
                    "symbol": "DEFIUSDT",
                    "baseAsset": "DEFI",
                    "quoteAsset": "USDT",
                    "marginAsset": "USDT",
                    "contractType": "PERPETUAL",
                    "underlyingType": "INDEX",
                    "underlyingSubType": ["Index"],
                    "status": "SETTLING",
                }
            ]
        },
        data_dir=tmp_path,
        venue="demo-venue",
    )
    assert [
        i.id
        for i in load_backtest_spec(json.dumps(dynamic_document()), data_dir=tmp_path).instruments
    ] == ["DEFI/USDT:USDT"]


def test_bootstrap_public_capture_and_offline_failure_are_explicit(tmp_path, monkeypatch, capsys):
    import httpx

    from ohlryn.acquisition import AcquisitionError
    from ohlryn.cli import main

    payload = json.loads(
        (Path(__file__).parent / "fixtures/binance-universe-exchange-info.json").read_text()
    )
    requested = []

    def respond(request):
        requested.append(request)
        return httpx.Response(200, json=payload)

    monkeypatch.setattr(
        "ohlryn.acquisition.transfer.open_client",
        lambda policy: httpx.Client(transport=httpx.MockTransport(respond)),
    )
    assert main(["download-universe-metadata", "--data", str(tmp_path)]) == 0
    assert len(requested) == 1
    assert str(requested[0].url) == "https://fapi.binance.com/fapi/v1/exchangeInfo"
    paths = list((tmp_path / "binance/futures/universe-metadata").glob("*.json"))
    before = paths[0].read_bytes()

    def offline(policy):
        raise AcquisitionError("offline public API")

    monkeypatch.setattr("ohlryn.acquisition.transfer.open_client", offline)
    assert main(["download-universe-metadata", "--data", str(tmp_path)]) == 2
    assert "offline public API" in capsys.readouterr().err
    assert paths[0].read_bytes() == before


def test_malformed_bootstrap_does_not_publish_snapshot(tmp_path):
    from ohlryn.cli import main

    invalid = tmp_path / "invalid.json"
    invalid.write_text(json.dumps({"symbols": [{}]}))
    assert (
        main(
            [
                "download-universe-metadata",
                "--data",
                str(tmp_path / "data"),
                "--input",
                str(invalid),
            ]
        )
        == 2
    )
    assert not (tmp_path / "data").exists()
