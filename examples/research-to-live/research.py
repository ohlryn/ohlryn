"""Run a complete, offline research example and prepare an orders-disabled bot.

Run from an installed checkout: python examples/research-to-live/research.py --output /tmp/research
The generated candles teach the workflow; they provide no evidence about a real market.
"""

from __future__ import annotations

import argparse
import json
import shutil
from collections.abc import Mapping
from dataclasses import fields, is_dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from ohlryn.application.live.config import load_live_run_config
from ohlryn.application.live.verified import require_verified
from ohlryn.backtest import ArtifactReader
from ohlryn.backtest.engine import publish_engine_run
from ohlryn.backtest.engine.assembly import build_engine, declared_history_bars
from ohlryn.config import load_backtest_spec, parse_jsonc
from ohlryn.validation import run_monte_carlo
from ohlryn.wfa.search import WalkForwardSearchSpec, search
from ohlryn.wfa.space import ParameterSpaceSpec
from ohlryn.wfa.windows import WalkForwardWindowSpec

START = datetime(2026, 1, 1, tzinfo=UTC)
END = START + timedelta(days=73)
EXAMPLE = Path(__file__).resolve().parents[1] / "live-walkthrough"


def plain(value: Any) -> Any:
    """Serialize the public result objects without dropping unscorable reasons."""
    if is_dataclass(value) and not isinstance(value, type):
        return {field.name: plain(getattr(value, field.name)) for field in fields(value)}
    if isinstance(value, Mapping):
        return {str(key): plain(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [plain(item) for item in value]
    if isinstance(value, (datetime, Path)):
        return str(value)
    return value


def write_json(path: Path, value: Any) -> None:
    with path.open("x", encoding="utf-8") as stream:
        json.dump(plain(value), stream, indent=2, allow_nan=False)
        stream.write("\n")


def research(output: Path, config_path: Path | None = None) -> Path:
    output = output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    source = EXAMPLE / "bot.jsonc" if config_path is None else config_path.resolve()
    document = parse_jsonc(source.read_text(encoding="utf-8"))
    if not isinstance(document, dict):
        raise ValueError("the research bot must be a JSON object")
    document["workspace"]["path"] = str((source.parent / document["workspace"]["path"]).resolve())
    document["runtime"]["directory"] = str(output / "runtime")
    document["runtime"]["orders"] = "disabled"

    start, end = START, END
    if config_path is None:
        # Deterministic, synthetic prices. No exchange is contacted and no keys are read.
        dates = pd.date_range(start, end, freq="h", inclusive="left")
        t = np.arange(len(dates))
        close = 100 + 6 * np.sin(t / 11) + 2 * np.sin(t / 37) + t * 0.002
        opened = np.r_[close[0], close[:-1]]
        candles = pd.DataFrame(
            {
                "date": dates,
                "open": opened,
                "high": np.maximum(opened, close) + 0.5,
                "low": np.minimum(opened, close) - 0.5,
                "close": close,
                "volume": 1000.0,
            }
        )
        data = output / "data" / "demo" / "futures"
        data.mkdir(parents=True)
        candles.to_feather(data / "BTC_USDT_USDT-1h-futures.feather")
    else:
        shutil.copytree(source.parent / "data", output / "data")
        # In this example the declared research end is exclusive, like the WFA plan.
        start = datetime.fromisoformat(document["data"]["start"])
        end = datetime.fromisoformat(document["data"]["end"])
    if len(document["strategies"]) != 1:
        raise ValueError("this example researches one MomentumStrategy at a time")
    strategy = document["strategies"][0]
    if strategy["class_name"] != "MomentumStrategy":
        raise ValueError("adapt the grid before using another strategy class")
    # The warm-up a window reserves is the history the strategy's own setting
    # asks for; the search refuses a plan that states any other number.
    warmup_bars = declared_history_bars(strategy)[strategy["timeframe"]]

    plan = WalkForwardSearchSpec(
        windows=WalkForwardWindowSpec(
            data_start=start,
            data_end=end,
            timeframe="1h",
            warmup_bars=warmup_bars,
            train_days=30,
            test_days=14,
        ),
        space=ParameterSpaceSpec(grid={"lookback": [5, 10, 20]}),
        strategy_id=strategy["id"],
        fitness="cagr",
    )
    write_json(
        output / "research-plan.json",
        {
            "data": "synthetic teaching fixture"
            if config_path is None
            else "caller-supplied local data",
            "search": plan,
            "selection_rule": (
                "last complete window's training winner; never select on its test score"
            ),
            "live_approval": "requires operator review using real market data",
        },
    )
    result = search(plan, config_text=json.dumps(document), config_root=output)
    write_json(output / "candidates.json", result)
    complete = [outcome for outcome in result.outcomes if outcome.window.oos_complete]
    selected = complete[-1]
    if selected.winner is None:
        raise ValueError("the last complete window is unscorable; no bot was prepared")

    strategy["strategy_params"].update(selected.winner.values)
    document["data"].update(
        {
            "start": selected.window.test_start.isoformat().replace("+00:00", "Z"),
            "end": (selected.window.test_end - timedelta(microseconds=1))
            .isoformat()
            .replace("+00:00", "Z"),
        }
    )
    write_json(output / "selected-research.json", document)
    spec = load_backtest_spec(json.dumps(document))
    engine = build_engine(spec, config_root=output)
    engine.run()
    publication = publish_engine_run(engine, spec=spec, output_root=output / "runs")
    model = ArtifactReader().read(publication.artifact_path)
    pnl = [trade.net_pnl for trade in model.trades]
    validation: dict[str, Any] = {"status": "unavailable", "reason": "need two trades with net PnL"}
    if len(pnl) >= 2 and all(value is not None for value in pnl):
        simulation = run_monte_carlo(
            [float(value) for value in pnl if value is not None],
            float(document["account"]["initial_cash"]),
            n_iterations=200,
            confidence=95,
            ruin_threshold=0.5,
            cone_percentiles=[5, 50, 95],
            seed=42,
        )
        validation = {
            "status": "measured",
            "method": "resample closed-trade net PnL",
            "iterations": 200,
            "seed": 42,
            "confidence_percent": 95,
            "ruin_capital_fraction": 0.5,
            "return_interval_percent": simulation.profit_ci,
            "drawdown_interval_percent": simulation.mdd_ci,
            "ruin_probability": simulation.ruin_probability,
            "interpretation": (
                "sampling sensitivity on the selected historical trades; not a live approval"
            ),
        }
    strategy.setdefault("live", {})["verified_run"] = str(publication.artifact_path)
    bot_path = output / "bot.json"
    write_json(bot_path, document)
    resolved = load_live_run_config(bot_path)
    require_verified(resolved.strategies, resolved.workspace, resolved.execution_policy)
    write_json(
        output / "decision.json",
        {
            "status": "research-only",
            "strategy_id": strategy["id"],
            "parameters": strategy["strategy_params"],
            "window": selected.window,
            "training_score": next(
                score.score for score in selected.scores if score.combination == selected.winner
            ),
            "test_score": selected.out_of_sample,
            "validation": validation,
            "verified_run": publication.artifact_path,
            "artifact_content_fingerprint": model.source.artifact_content_fingerprint,
            "orders": "disabled",
            "next": (
                "review candidates and holdout results; "
                "synthetic data must be replaced by real data before testnet"
            ),
        },
    )
    return bot_path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        required=True,
        type=Path,
        help="New directory; existing output is never overwritten",
    )
    parser.add_argument(
        "--config",
        type=Path,
        help=(
            "Optional 1h MomentumStrategy bot with local data and explicit UTC start/end "
            "(end exclusive)"
        ),
    )
    args = parser.parse_args()
    bot = research(args.output, args.config)
    print(f"Research complete: {bot.parent}")
    print(f"Review: {bot.parent / 'decision.json'}")
    print(f"Prepared bot: {bot} (orders disabled; review research-plan.json for data provenance)")


if __name__ == "__main__":
    main()
