"""Read research and live results side by side, preserving unknown live costs.

The bot supplies the research link. The operator must confirm that the runtime
belongs to that deployment; this example cannot prove account or build identity.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from typing import Any

from research import plain

from ohlryn.application.live.config import load_live_run_config
from ohlryn.application.live.performance import LivePerformanceReader
from ohlryn.application.live.verified import require_verified
from ohlryn.backtest import ArtifactReader, DatasetState


async def compare(bot: Path, runtime: Path) -> dict[str, Any]:
    config = load_live_run_config(bot)
    if len(config.strategies) != 1:
        raise ValueError("this example compares one strategy; use a dedicated runtime")
    shared = config.strategies[0]
    require_verified(config.strategies, config.workspace, config.execution_policy)
    assert shared.verified_run is not None
    model = ArtifactReader().read(shared.verified_run)
    if any(trade.strategy_id != shared.strategy_id for trade in model.trades):
        raise ValueError("the research artifact includes other strategies")
    if model.trades_availability.state is not DatasetState.PRESENT:
        raise ValueError("research trade records are unavailable; cannot compare performance")
    trades = model.trades
    gross = [trade.gross_pnl for trade in trades]
    net = [trade.net_pnl for trade in trades]
    gross_total = (
        sum(float(value) for value in gross if value is not None)
        if all(value is not None for value in gross)
        else None
    )
    net_total = (
        sum(float(value) for value in net if value is not None)
        if all(value is not None for value in net)
        else None
    )
    live = await LivePerformanceReader(runtime).read()
    scope = "unavailable"
    if live.value is not None:
        ids = {entry.strategy_id for entry in live.value.per_strategy}
        scope = (
            "matching-strategy-id"
            if ids == {shared.strategy_id}
            else "different-or-empty-strategy-ids"
        )
    return {
        "strategy_id": shared.strategy_id,
        "research": {
            "run": str(shared.verified_run),
            "artifact_content_fingerprint": model.source.artifact_content_fingerprint,
            "currency": model.source.reporting_currency,
            "first_trade_at": min(
                (trade.opened_at for trade in trades if trade.opened_at), default=None
            ),
            "last_trade_at": max(
                (trade.closed_at for trade in trades if trade.closed_at), default=None
            ),
            "closed_trade_count": len(trades),
            "gross_realized_pnl": gross_total,
            "net_realized_pnl": net_total,
            "commission_and_funding": None
            if gross_total is None or net_total is None
            else gross_total - net_total,
            "cost_basis": "modeled commission/funding; slippage is already in fill prices",
        },
        "live": {"runtime": str(runtime.resolve()), "performance": plain(live)},
        "scope": scope,
        "review": [
            "Confirm the runtime belongs to this bot and uses the same settlement currency.",
            "Compare periods, position sizes and open exposure before interpreting totals.",
            "Unknown commission/funding or net PnL stays unknown; do not substitute zero.",
            "Inspect orders and market data for signal, fill and cost differences; "
            "this is not a replay parity test.",
            "Record the explanation and next research hypothesis; "
            "no automatic investment verdict is produced.",
        ],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bot", required=True, type=Path)
    parser.add_argument("--runtime", required=True, type=Path)
    args = parser.parse_args()
    print(
        json.dumps(plain(asyncio.run(compare(args.bot, args.runtime))), indent=2, allow_nan=False)
    )


if __name__ == "__main__":
    main()
