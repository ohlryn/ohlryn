"""A live run reads its signal inputs from the store, holds while they are behind, and says so."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from _bot_configs import with_strategy, write_bot

from ohlryn.application.live.candidate_data import _signal_files
from ohlryn.application.live.composition import _signal_reader
from ohlryn.application.live.config import load_live_run_config
from ohlryn.application.live.doctor import _signal_inputs
from ohlryn.application.live.driver import LiveStrategyDriver
from ohlryn.application.live.errors import LiveConfigError, LiveVerificationError
from ohlryn.application.live.shared_config import StrategyDataRequirements
from ohlryn.application.live.verified import _require_resolved_config_match
from ohlryn.data.equity_store import source_file
from ohlryn.data.signal_inputs import StoredSignalCandles
from ohlryn.signal_inputs import SignalCandles
from tests.test_live_portfolio import PAIRS, PortfolioStrategy, Run
from tests.test_signal_inputs import _bars, _declaration, _write

SPY = SignalCandles("us", "eodhd", "1d", "nyse_rth", ("SPY",))


class SignalRun(Run):
    """The portfolio run of the live suite, deciding while it reads one fund's closes."""

    def __init__(self, data_dir: Path, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.reader = StoredSignalCandles(data_dir)

    async def start(self) -> None:
        self.driver = LiveStrategyDriver(
            strategy_id="portfolio",
            strategy_type=PortfolioStrategy,
            params={},
            instrument_ids=PAIRS,
            capital_weight=0.95,
            requirements=StrategyDataRequirements(
                primary_timeframe="1h", required_history_bars=18, signal_inputs=(SPY,)
            ),
            signal_reader=self.reader,
        )
        await self.driver.start(self.context())


async def test_a_live_decision_is_held_and_reported_until_the_expected_session_is_stored(
    tmp_path: Path,
) -> None:
    # The suite's run decides on Sunday 1 March 2026; Friday's close is expected.
    path = source_file(tmp_path, "eodhd", "us", "1d", "SPY")
    _write(_bars(["2026-02-25", "2026-02-26"], [100.0, 101.0]), path)
    run = SignalRun(tmp_path)
    await run.start()

    await run.tick()

    assert run.commands == []
    held = run.driver.operator_observation(run.context())["selection"]["last_rebalance"]
    assert held["status"] == "INCOMPLETE"
    assert held["reason"] == (
        "signal inputs are not current: SPY has no 1d bar for the nyse_rth session 2026-02-27 "
        "from us/eodhd (latest stored session: 2026-02-26)"
    )

    # The refresh lands; the next decision reads it and trades.
    _write(_bars(["2026-02-25", "2026-02-26", "2026-02-27"], [100.0, 101.0, 102.0]), path)
    for _ in range(3):
        await run.tick()

    assert len(run.commands) == len(PAIRS)


def _bot(tmp_path: Path, **changes: Any) -> Path:
    document = with_strategy(signal_inputs=[_declaration()], **changes)
    return write_bot(tmp_path, document)


def test_the_bot_document_reads_signal_inputs_with_the_one_parser(tmp_path: Path) -> None:
    config = load_live_run_config(_bot(tmp_path))

    assert config.strategies[0].requirements.signal_inputs == (SPY,)


@pytest.mark.parametrize(
    ("declared", "refusal"),
    [
        (_declaration(delivery="live"), "live delivery, which is not supported yet"),
        (_declaration(kind="series"), "series signal input, which is not supported yet"),
        (_declaration(window=3), "unknown field 'window'"),
    ],
)
def test_live_doctor_and_runtime_refuse_what_a_backtest_refuses(
    tmp_path: Path, declared: dict[str, Any], refusal: str
) -> None:
    """``live doctor`` and the runtime both load the document through this one reader."""

    path = write_bot(tmp_path, with_strategy(signal_inputs=[declared]))

    with pytest.raises(LiveConfigError, match=refusal):
        load_live_run_config(path)


def test_a_run_whose_signal_inputs_were_never_stored_does_not_start(tmp_path: Path) -> None:
    config = load_live_run_config(_bot(tmp_path))
    data = tmp_path / "data"
    object.__setattr__(config, "data_directory", data)

    with pytest.raises(LiveConfigError, match=r"holds bars for: SPY \(us/eodhd 1d\)"):
        _signal_reader(config)

    _write(_bars(["2026-02-27"], [100.0]), source_file(data, "eodhd", "us", "1d", "SPY"))
    assert _signal_reader(config) is not None


def test_doctor_names_each_input_and_the_newest_session_it_holds(tmp_path: Path) -> None:
    config = load_live_run_config(_bot(tmp_path))
    _write(
        _bars(["2026-02-26", "2026-02-27"], [100.0, 101.0]),
        source_file(tmp_path, "eodhd", "us", "1d", "SPY"),
    )

    lines = list(_signal_inputs(config.strategies[0], tmp_path))

    assert lines == [
        "  signal candles us/eodhd 1d on nyse_rth sessions, closed: SPY (read, never traded)",
        "    newest session 2026-02-27: SPY",
    ]


def test_a_changed_declaration_is_not_verified_by_the_run_before_it(tmp_path: Path) -> None:
    config = load_live_run_config(_bot(tmp_path))
    shared = config.strategies[0]
    document = json.loads(shared.path.read_text(encoding="utf-8"))
    (entry,) = document["strategies"]
    entry["instrument_ids"] = entry.pop("instruments")
    manifest = {"spec": {**document, "strategies": [entry]}}

    _require_resolved_config_match(manifest, shared)

    entry["signal_inputs"] = [_declaration(source="kis")]
    with pytest.raises(LiveVerificationError, match="data requirements or calendar differ"):
        _require_resolved_config_match(manifest, shared)


def test_a_candidate_freezes_every_layer_its_signal_inputs_are_read_from(
    tmp_path: Path,
) -> None:
    document = {"strategies": [{"timeframe": "1d", "signal_inputs": [_declaration()]}]}

    with pytest.raises(ValueError, match="candidate signal input data missing: SPY"):
        _signal_files(document, tmp_path)

    bars = source_file(tmp_path, "eodhd", "us", "1d", "SPY")
    broker = source_file(tmp_path, "kis", "us", "1d", "SPY")
    _write(_bars(["2026-02-26"], [100.0]), bars)
    _write(_bars(["2026-02-27"], [101.0]), broker)

    assert _signal_files(document, tmp_path) == {bars, broker}
    assert _signal_files({"strategies": [{"timeframe": "1d"}]}, tmp_path) == set()


def test_the_run_reads_signal_inputs_from_the_machine_data_directory(tmp_path: Path) -> None:
    config = load_live_run_config(_bot(tmp_path))

    assert config.data_directory is not None
    assert config.data_directory.is_absolute()
