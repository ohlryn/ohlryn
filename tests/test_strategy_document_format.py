"""The repository strategy document shared by research and deployment."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pandas as pd
import pytest
from _bot_configs import bot, write_bot

from ohlryn.application.live.config import VERIFIED_RUN_ENV, load_live_run_config
from ohlryn.application.live.errors import LiveConfigError
from ohlryn.application.root import OHLRYN_ROOT_ENV
from ohlryn.backtest.engine.assembly import build_engine
from ohlryn.backtest.spec import BacktestSpec, StrategyConfig
from ohlryn.config import SpecValidationError, load_backtest_spec, parse_jsonc

_EXAMPLE = Path(__file__).parents[1] / "examples" / "engine-backtest"


def _converted_example() -> dict[str, object]:
    document = parse_jsonc((_EXAMPLE / "config.jsonc").read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    data = document["data"]
    assert isinstance(data, dict)
    data.pop("dir", None)
    data.pop("market_type", None)
    strategy = document["strategies"][0]
    strategy["live"] = {
        "stop_loss": "local",
        "take_profit": "local",
        "entry_lead_seconds": 7,
    }
    return document


def _new_bot_document() -> dict[str, object]:
    document = bot()
    document["data"] = {"exchange": "demo"}
    strategy = document["strategies"][0]
    strategy["required_history_bars"] = {"1h": 200, "4h": 50}
    strategy["informative_timeframes"] = ["4h"]
    strategy["live"] = {
        "stop_loss": "venue",
        "take_profit": "venue",
        "entry_lead_seconds": 7,
    }
    return document


def test_new_strategy_document_preserves_the_verified_backtest() -> None:
    """Moving operational fields must not invalidate or change the verified run."""

    manifest = json.loads((_EXAMPLE / "expected" / "manifest.json").read_text(encoding="utf-8"))
    previous = BacktestSpec(**manifest["spec"])
    document = _converted_example()
    converted = load_backtest_spec(json.dumps(document))

    # Where a protection is enforced is no longer only operational: a stop the
    # strategy watches acts inside its calendar, one resting at the venue does
    # not. So it is the one moved field the spec carries, and nothing else is.
    placements = {
        field: document["strategies"][0]["live"][field] for field in ("stop_loss", "take_profit")
    }
    stated = replace(
        previous,
        strategies=tuple(
            StrategyConfig({**strategy.payload, **placements}) for strategy in previous.strategies
        ),
    )
    assert converted.fingerprint() == stated.fingerprint()

    previous_trades, previous_equity = build_engine(previous, config_root=_EXAMPLE).run()
    converted_trades, converted_equity = build_engine(converted, config_root=_EXAMPLE).run()
    assert converted_trades == previous_trades
    pd.testing.assert_frame_equal(converted_equity, previous_equity)


def test_live_run_reads_the_nested_live_block_and_root_data_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ohlryn_root = tmp_path / "ohlryn"
    monkeypatch.setenv(OHLRYN_ROOT_ENV, str(ohlryn_root))
    config = load_live_run_config(write_bot(tmp_path, _new_bot_document()))

    strategy = config.strategies[0]
    assert strategy.requirements.primary_timeframe == "1h"
    assert strategy.requirements.informative_timeframes == ("4h",)
    assert strategy.requirements.required_history_bars == {"1h": 200, "4h": 50}
    assert strategy.stop_loss_placement == "venue"
    assert strategy.take_profit_placement == "venue"
    assert strategy.entry_lead_seconds == 7
    assert config.candle_store is not None
    assert config.candle_store.directory == ohlryn_root / "data"
    assert config.candle_store.market_type.value == "crypto"


def test_verified_run_environment_applies_to_strategies_that_name_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A deployed bot's document is sealed before its verification run exists,
    so the unit names that run through the environment instead."""

    run = tmp_path / "verified-run"
    monkeypatch.setenv(VERIFIED_RUN_ENV, str(run))

    config = load_live_run_config(write_bot(tmp_path, _new_bot_document()))

    assert [strategy.verified_run for strategy in config.strategies] == [run.resolve()]


def test_verified_run_environment_is_refused_beside_a_documented_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    document = _new_bot_document()
    document["strategies"][0]["live"]["verified_run"] = "documented-run"
    monkeypatch.setenv(VERIFIED_RUN_ENV, str(tmp_path / "environment-run"))

    with pytest.raises(LiveConfigError, match="names its own verified_run"):
        load_live_run_config(write_bot(tmp_path, document))


def test_live_run_refuses_a_live_sidecar(tmp_path: Path) -> None:
    strategy = write_bot(tmp_path, _new_bot_document())
    sidecar = tmp_path / "strategy.live.json"
    sidecar.write_text("{}", encoding="utf-8")

    with pytest.raises(LiveConfigError, match="live sidecar is no longer supported"):
        load_live_run_config(strategy, live=sidecar)


@pytest.mark.parametrize("field", ["dir", "market_type"])
def test_strategy_document_refuses_data_values_owned_by_ohlryn(field: str) -> None:
    document = _converted_example()
    document["data"][field] = "somewhere"

    with pytest.raises(SpecValidationError, match=rf"unknown data field: {field}"):
        load_backtest_spec(json.dumps(document))


def test_strategy_document_refuses_unknown_live_fields() -> None:
    document = _converted_example()
    document["strategies"][0]["live"]["entry_lead_second"] = 7

    with pytest.raises(
        SpecValidationError,
        match="unknown strategies item live field: entry_lead_second",
    ):
        load_backtest_spec(json.dumps(document))


@pytest.mark.parametrize(
    "field",
    [
        "data_requirements",
        "instrument_universe",
        "safety_limits",
        "verified_run",
        "stop_loss",
        "take_profit",
        "entry_target",
        "entry_lead_seconds",
        "execution_policy",
    ],
)
def test_strategy_document_refuses_old_flat_live_fields(field: str) -> None:
    document = _converted_example()
    document["strategies"][0][field] = {}

    with pytest.raises(SpecValidationError, match=field):
        load_backtest_spec(json.dumps(document))


@pytest.mark.parametrize("placement", ["venue", "local"])
def test_a_backtest_reads_past_the_entry_target_placement(placement: str) -> None:
    """A live-only placement loads for the simulation, which places nothing on a venue.

    Found by a paper run: the document a bot is authored in is the one its
    verifying backtest reads, so a field the backtest refuses is a bot that
    cannot be verified at all.
    """

    document = _converted_example()
    document["strategies"][0]["live"]["entry_target"] = placement

    spec = load_backtest_spec(json.dumps(document))

    assert spec.strategies[0].payload["id"] == document["strategies"][0]["id"]


@pytest.mark.parametrize("placement", ["both", "garbage"])
def test_a_backtest_refuses_an_entry_target_placement_the_live_run_would(placement: str) -> None:
    document = _converted_example()
    document["strategies"][0]["live"]["entry_target"] = placement

    with pytest.raises(SpecValidationError, match="entry_target must be 'venue' or 'local'"):
        load_backtest_spec(json.dumps(document))


def test_history_stated_in_the_live_block_is_refused_with_where_it_moved() -> None:
    document = _converted_example()
    document["strategies"][0]["live"]["required_history_bars"] = 200

    with pytest.raises(SpecValidationError, match="now a strategy setting"):
        load_backtest_spec(json.dumps(document))


def test_data_market_type_is_derived_from_exchange() -> None:
    document = _converted_example()
    document["data"]["exchange"] = " us "

    spec = load_backtest_spec(json.dumps(document))

    assert spec.data["dir"] == "data"
    assert spec.data["exchange"] == "us"
    assert spec.data["market_type"] == "stock"
