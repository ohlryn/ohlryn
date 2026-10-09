"""The path Q1 unblocked, walked through the real commands an operator runs.

Before the run-level ``instruments`` registry existed, a bot document whose
only strategy declares ``instrument_universe`` had no way to backtest itself:
the registry ``_resolve_historical_universe`` resolves the selector against
was built only from strategies' own ``instruments``, and a strategy stating
none has nothing to contribute. `ohlryn doctor` refused it with "instruments
must contain at least one instrument", and with no completed backtest there
was no run to verify an orders-enabled document against.

This is the exact shape that was blocked -- one strategy, dynamic, no
sibling to seed a registry -- carried through ``ohlryn backtest`` to a
published run and then through ``ohlryn live doctor`` on an orders-enabled
document naming that run.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pandas as pd
import pytest

from ohlryn.cli import main

_PAIR = "EXAMPLE/USDT:USDT"
_DEMO_VENUE = (
    Path(__file__).parents[1] / "examples" / "live-walkthrough" / "workspace" / "demo_venue.py"
)
#: The committed teaching fixture does not declare a catalog -- it exists to
#: show the plugin seam, not to be a dynamic-universe venue. This test needs
#: one that does, so it subclasses the fixture rather than reimplementing an
#: offline venue from nothing.
_CONNECTOR_SOURCE = """
from demo_venue import DemoVenue


class CatalogVenue(DemoVenue):
    INSTRUMENT_CATALOG_SUPPORTED = True


def make_connector(api_key, secret_key):
    return CatalogVenue(api_key, secret_key)
"""
_STRATEGY_SOURCE = '''
from ohlryn.strategy import IStrategy


class FlatStrategy(IStrategy):
    """Enters nothing. The claim under test is that the run completes and is
    verifiable, not what any particular strategy decides."""

    can_short = False
    custom_leverage = 1

    async def calculate_indicators(self, pair, dataframe):
        return dataframe.copy()

    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["enter_long"] = 0
        return rows

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = 0
        return rows

    async def custom_stake_amount(self, current_time, pair, current_rate, side):
        return 10.0
'''


@pytest.fixture(autouse=True)
def _credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OHLRYN_DEMO_API_KEY", "e2e-key")
    monkeypatch.setenv("OHLRYN_DEMO_SECRET_KEY", "e2e-secret")


def _workspace(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    (workspace / "strategies").mkdir(parents=True)
    (workspace / "strategies" / "flat.py").write_text(_STRATEGY_SOURCE, encoding="utf-8")
    # The offline connector the committed live-walkthrough example already
    # ships, reused rather than reimplemented so this test needs no network
    # and no second copy of a fixture venue to keep in sync.
    shutil.copy(_DEMO_VENUE, workspace / "demo_venue.py")
    (workspace / "connector.py").write_text(_CONNECTOR_SOURCE, encoding="utf-8")


def _candles(tmp_path: Path) -> None:
    futures = tmp_path / "data" / "example-venue" / "futures"
    futures.mkdir(parents=True)
    frame = pd.DataFrame(
        {
            "date": pd.date_range("2026-01-01", periods=24, freq="1h", tz="UTC"),
            "open": [100.0] * 24,
            "high": [101.0] * 24,
            "low": [99.0] * 24,
            "close": [100.0] * 24,
            "volume": [10.0] * 24,
        }
    )
    frame.to_feather(futures / "EXAMPLE_USDT_USDT-1h-futures.feather")
    from ohlryn.instrument_classification import store_binance_universe_metadata

    store_binance_universe_metadata(
        {
            "symbols": [
                {
                    "symbol": "EXAMPLEUSDT",
                    "baseAsset": "EXAMPLE",
                    "quoteAsset": "USDT",
                    "marginAsset": "USDT",
                    "contractType": "PERPETUAL",
                    "underlyingType": "COIN",
                }
            ]
        },
        data_dir=tmp_path / "data",
        venue="example-venue",
    )


def _document(tmp_path: Path, *, orders: str) -> dict:
    return {
        "schema_version": 1,
        "account": {
            "settlement_currency": "USDT",
            "initial_cash": 5000,
            "margin": {"policy": "cross", "max_leverage": 1, "short_enabled": False},
        },
        "venue": {
            "exchange": "demo",
            "market": "futures",
            "position_mode": "one-way",
            "connector": "connector:make_connector",
            "credentials": {
                "api_key_env": "OHLRYN_DEMO_API_KEY",
                "secret_key_env": "OHLRYN_DEMO_SECRET_KEY",
            },
        },
        "cost_model": {
            "commission": {"enabled": True, "model": "proportional", "rate": 0.0007},
            "slippage": {"enabled": True, "model": "proportional", "rate": 0.0003},
            "funding": {"enabled": False},
        },
        "execution_policy": {"event_order": "candle_event_order_v1"},
        "mark_policy": {"policy": "position_worst"},
        "liquidation_policy": {"maintenance_margin_rate": 0.004},
        "data": {"exchange": "example-venue"},
        "workspace": {"source": "external", "path": str(tmp_path / "workspace")},
        "runtime": {"directory": str(tmp_path / "runtime"), "orders": orders},
        # The registry a document with no fixed strategy would otherwise have
        # no way to state. This is what Q1 added.
        "instruments": [
            {
                "id": _PAIR,
                "currency": "EXAMPLE",
                "settlement_currency": "USDT",
                "type": "perpetual",
            }
        ],
        "strategies": [
            {
                "id": "dynamic",
                "class_name": "FlatStrategy",
                "instruments": [_PAIR],
                "live": {
                    "instrument_universe": {
                        "source": "exchange",
                        "quote": "USDT",
                        "contract": "perpetual",
                        "status": "trading",
                        "refresh_interval_seconds": 300,
                    }
                },
                "timeframe": "1h",
                "calendar": "always_open",
            }
        ],
    }


def test_a_lone_dynamic_universe_bot_backtests_and_opens_orders(tmp_path: Path, capsys) -> None:
    _candles(tmp_path)
    _workspace(tmp_path)

    disabled_path = tmp_path / "bot-disabled.json"
    disabled_path.write_text(json.dumps(_document(tmp_path, orders="disabled")), encoding="utf-8")

    runs_root = tmp_path / "runs"
    status = main(
        [
            "backtest",
            "--config",
            str(disabled_path),
            "--output",
            str(runs_root),
            "--data",
            str(tmp_path / "data"),
            "--run-id",
            "verified",
            "--no-report",
        ]
    )
    backtest_output = capsys.readouterr().out
    assert status == 0, backtest_output
    assert "run_id: verified" in backtest_output
    run_dir = runs_root / "verified"
    assert (run_dir / "manifest.json").exists()

    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["spec"]["strategies"][0]["instrument_ids"] == [_PAIR]
    assert "live" not in manifest["spec"]["strategies"][0]

    enabled_document = _document(tmp_path, orders="enabled")
    enabled_document["strategies"][0]["live"]["verified_run"] = str(run_dir)
    enabled_path = tmp_path / "bot-enabled.json"
    enabled_path.write_text(json.dumps(enabled_document), encoding="utf-8")

    status = main(["live", "doctor", "--config", str(enabled_path)])
    doctor_output = capsys.readouterr().out

    assert status == 0, doctor_output
    assert "status: ok" in doctor_output
    assert "orders: enabled" in doctor_output


def test_a_lone_dynamic_universe_bot_needs_no_run_level_registry(tmp_path: Path, capsys) -> None:
    """The historical snapshot belongs to the strategy, not a run registry."""

    _candles(tmp_path)
    _workspace(tmp_path)

    document = _document(tmp_path, orders="disabled")
    del document["instruments"]
    config_path = tmp_path / "bot.json"
    config_path.write_text(json.dumps(document), encoding="utf-8")

    status = main(
        [
            "backtest",
            "--config",
            str(config_path),
            "--output",
            str(tmp_path / "runs"),
            "--data",
            str(tmp_path / "data"),
            "--no-report",
        ]
    )

    assert status == 0, capsys.readouterr().err


@pytest.mark.parametrize("field", ["stop_loss", "take_profit"])
def test_a_verified_run_that_states_a_protection_placement_admits_the_live_run(
    tmp_path: Path, capsys, field: str
) -> None:
    """The run artifact records where a stop rests; the verified-run reader must read it.

    A strategy saying ``live.stop_loss: local`` backtests with that placement
    written into its resolved spec entry. The reader that compares a live
    document against the run it names refused the field as unknown, so
    redacted_7a6a475244eadee5 and redacted_ca6833242f8292e4 -- both running the PAXG trend strategies --
    could not be redeployed at all.
    """

    _candles(tmp_path)
    _workspace(tmp_path)
    document = _document(tmp_path, orders="disabled")
    document["strategies"][0]["live"][field] = "local"
    disabled_path = tmp_path / "bot-disabled.json"
    disabled_path.write_text(json.dumps(document), encoding="utf-8")
    status = main(
        [
            "backtest",
            "--config",
            str(disabled_path),
            "--output",
            str(tmp_path / "runs"),
            "--data",
            str(tmp_path / "data"),
            "--run-id",
            "verified",
            "--no-report",
        ]
    )
    assert status == 0, capsys.readouterr().out
    manifest = json.loads((tmp_path / "runs" / "verified" / "manifest.json").read_text())
    assert manifest["spec"]["strategies"][0][field] == "local"

    enabled = _document(tmp_path, orders="enabled")
    enabled["strategies"][0]["live"][field] = "local"
    enabled["strategies"][0]["live"]["verified_run"] = str(tmp_path / "runs" / "verified")
    enabled_path = tmp_path / "bot-enabled.json"
    enabled_path.write_text(json.dumps(enabled), encoding="utf-8")

    status = main(["live", "doctor", "--config", str(enabled_path)])
    output = capsys.readouterr().out

    assert status == 0, output
    assert "orders: enabled" in output


def _selector_only(document: dict) -> dict:
    """The same bot with no fixed list: the selector is the whole declaration."""

    document.pop("instruments", None)
    del document["strategies"][0]["instruments"]
    return document


def _backtest(tmp_path: Path, document: dict, run_id: str) -> Path:
    path = tmp_path / f"{run_id}.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    status = main(
        [
            "backtest",
            "--config",
            str(path),
            "--output",
            str(tmp_path / "runs"),
            "--data",
            str(tmp_path / "data"),
            "--run-id",
            run_id,
            "--no-report",
        ]
    )
    assert status == 0
    return tmp_path / "runs" / run_id


def test_a_selector_only_bot_backtests_and_opens_orders(tmp_path: Path, capsys) -> None:
    """No fixed list anywhere: the selector is backtested and verified as such."""

    _candles(tmp_path)
    _workspace(tmp_path)
    run = _backtest(tmp_path, _selector_only(_document(tmp_path, orders="disabled")), "verified")
    manifest = json.loads((run / "manifest.json").read_text(encoding="utf-8"))
    assert "instrument_ids" not in manifest["spec"]["strategies"][0]
    assert manifest["spec"]["universe_membership"] == {"dynamic": [_PAIR]}
    capsys.readouterr()

    enabled = _selector_only(_document(tmp_path, orders="enabled"))
    enabled["strategies"][0]["live"]["verified_run"] = str(run)
    path = tmp_path / "bot-enabled.json"
    path.write_text(json.dumps(enabled), encoding="utf-8")

    status = main(["live", "doctor", "--config", str(path)])
    output = capsys.readouterr().out

    assert status == 0, output
    assert "orders: enabled" in output


def _verify(tmp_path: Path, document: dict, run: Path, capsys) -> tuple[int, str]:
    document["strategies"][0]["live"]["verified_run"] = str(run)
    path = tmp_path / "bot-enabled.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    capsys.readouterr()
    status = main(["live", "doctor", "--config", str(path)])
    captured = capsys.readouterr()
    return status, captured.out + captured.err


@pytest.mark.parametrize(
    ("run_shape", "live_shape"),
    [("fixed", "selector-only"), ("selector-only", "fixed")],
)
def test_a_fixed_run_and_a_selector_only_bot_do_not_verify_each_other(
    tmp_path: Path, capsys, run_shape: str, live_shape: str
) -> None:
    _candles(tmp_path)
    _workspace(tmp_path)

    def shaped(shape: str, orders: str) -> dict:
        document = _document(tmp_path, orders=orders)
        return _selector_only(document) if shape == "selector-only" else document

    run = _backtest(tmp_path, shaped(run_shape, "disabled"), "verified")

    status, output = _verify(tmp_path, shaped(live_shape, "enabled"), run, capsys)

    assert status != 0
    assert "differ from the run that verified it" in output


@pytest.mark.parametrize(
    ("field", "value", "verifies"),
    [
        # How often live re-reads the catalog decides no historical member.
        ("refresh_interval_seconds", 60, True),
        # Opting another asset class in changes which members the run had.
        ("asset_classes", ["crypto", "equity"], False),
    ],
)
def test_only_the_membership_policy_of_a_selector_is_verified(
    tmp_path: Path, capsys, field: str, value: object, verifies: bool
) -> None:
    _candles(tmp_path)
    _workspace(tmp_path)
    run = _backtest(tmp_path, _selector_only(_document(tmp_path, orders="disabled")), "verified")
    enabled = _selector_only(_document(tmp_path, orders="enabled"))
    enabled["strategies"][0]["live"]["instrument_universe"][field] = value

    status, output = _verify(tmp_path, enabled, run, capsys)

    assert (status == 0) is verifies, output
    if not verifies:
        assert "instrument selector differ" in output


def test_a_fixed_document_keeps_the_strategy_config_fingerprint_it_had(tmp_path: Path) -> None:
    """Accepting selector-only documents leaves fixed ones meaning what they did.

    The digest is the one the engine computed for this document before
    selector-only strategies were accepted (ohlryn ``db12893``).
    """

    from ohlryn.application.live import load_live_run_config
    from ohlryn.application.live.fingerprints import resolve_fingerprints

    _workspace(tmp_path)
    path = tmp_path / "bot.json"
    path.write_text(json.dumps(_document(tmp_path, orders="disabled")), encoding="utf-8")
    strategy = load_live_run_config(path).strategies[0]

    fingerprints = resolve_fingerprints(strategy, tmp_path / "workspace")

    assert fingerprints.strategy_config == (
        "1de87deea915434b35a1946b892deb83912fa82c342b7c796a641522e51f9609"
    )
