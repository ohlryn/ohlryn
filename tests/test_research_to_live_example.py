"""The documented offline journey publishes a usable run and preserves unknowns."""

from __future__ import annotations

import importlib
import json
import shutil
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ohlryn.application.live.config import load_live_run_config
from ohlryn.application.live.trade_store import SqliteTradeStore
from ohlryn.application.live.verified import require_verified
from ohlryn.backtest import ArtifactReader
from ohlryn.models.trade import PositionSide, Trade

EXAMPLE = Path(__file__).parents[1] / "examples" / "research-to-live"


@pytest.fixture(scope="module")
def research_output(tmp_path_factory: pytest.TempPathFactory) -> Path:
    output = tmp_path_factory.mktemp("research") / "output"
    subprocess.run(
        [sys.executable, str(EXAMPLE / "research.py"), "--output", str(output)],
        check=True,
        capture_output=True,
        text=True,
    )
    return output


def test_research_publishes_the_training_winner_and_keeps_orders_disabled(
    research_output: Path,
) -> None:
    decision = json.loads((research_output / "decision.json").read_text())
    candidates = json.loads((research_output / "candidates.json").read_text())
    assert (
        decision["parameters"]["lookback"]
        == candidates["outcomes"][-1]["winner"]["values"]["lookback"]
    )
    assert decision["validation"]["status"] == "measured"
    model = ArtifactReader().read(decision["verified_run"])
    assert len(model.trades) >= 2
    config = load_live_run_config(research_output / "bot.json")
    assert not config.orders_requested
    require_verified(config.strategies, config.workspace, config.execution_policy)


def test_published_run_refuses_changed_history_depth(research_output: Path, tmp_path: Path) -> None:
    document = json.loads((research_output / "bot.json").read_text())
    document["strategies"][0]["required_history_bars"] = 400
    path = tmp_path / "changed.json"
    path.write_text(json.dumps(document))
    config = load_live_run_config(path)
    from ohlryn.application.live.errors import LiveVerificationError

    with pytest.raises(LiveVerificationError, match="data requirements"):
        require_verified(config.strategies, config.workspace, config.execution_policy)


def test_research_can_use_supplied_local_data(research_output: Path, tmp_path: Path) -> None:
    document = json.loads((research_output / "bot.json").read_text())
    document["data"].update(start="2026-01-01T00:00:00Z", end="2026-03-15T00:00:00Z")
    source = tmp_path / "source.json"
    source.write_text(json.dumps(document))
    shutil.copytree(research_output / "data", tmp_path / "data")
    output = tmp_path / "local-data-research"
    subprocess.run(
        [
            sys.executable,
            str(EXAMPLE / "research.py"),
            "--config",
            str(source),
            "--output",
            str(output),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    prepared = json.loads((output / "bot.json").read_text())
    assert "dir" not in prepared["data"]
    assert (output / "data").is_dir()
    assert prepared["runtime"]["orders"] == "disabled"
    assert json.loads((output / "decision.json").read_text())["status"] == "research-only"


async def test_comparison_keeps_missing_runtime_unknown(
    research_output: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.syspath_prepend(str(EXAMPLE))
    compare = importlib.import_module("compare").compare
    result = await compare(research_output / "bot.json", tmp_path / "missing")
    assert result["live"]["performance"]["value"] is None
    assert result["live"]["performance"]["reason"] == "artifact-not-recorded"
    assert not (tmp_path / "missing").exists()


@pytest.mark.parametrize("strategy_id", ["demo-momentum", "another-strategy"])
async def test_comparison_reports_scope_and_preserves_unknown_live_costs(
    research_output: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    strategy_id: str,
) -> None:
    monkeypatch.syspath_prepend(str(EXAMPLE))
    compare = importlib.import_module("compare").compare
    at = datetime(2026, 8, 1, tzinfo=UTC)
    store = SqliteTradeStore(tmp_path / "trades.db")
    try:
        await store.save_trade(
            Trade(
                pair="BTC/USDT:USDT",
                strategy_id=strategy_id,
                entry_date=at,
                entry_price=100,
                side=PositionSide.LONG,
                stake_amount=100,
                amount=1,
                leverage=1,
                exit_date=at + timedelta(hours=1),
                exit_price=110,
                is_open=False,
                pnl=10,
            )
        )
    finally:
        store.close()
    result = await compare(research_output / "bot.json", tmp_path)
    live = result["live"]["performance"]["value"]
    assert live["gross_realized_pnl"] == 10
    assert live["net_realized_pnl"]["value"] is None
    assert result["scope"] == (
        "matching-strategy-id"
        if strategy_id == "demo-momentum"
        else "different-or-empty-strategy-ids"
    )
