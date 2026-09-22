"""Instant-fill counterpart of the live portfolio transaction.

The same strategy target is prepared before lifecycle evaluation. Execution
still uses the canonical position manager, so fees, slippage and margin
admission retain their normal meaning.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from ohlryn.backtest.spec import MarginPolicy
from ohlryn.models.trade import StopLossTakeProfitContext, TakeProfitRequest
from ohlryn.strategy.portfolio import PortfolioTargetError, prepare_portfolio_target

if TYPE_CHECKING:
    from datetime import datetime

    from ohlryn.backtest.engine.loop import Backtester

logger = logging.getLogger(__name__)


def _affordable_spend(engine, sid, budget, weights, positions, prices, deadband):
    """Project cash released by closes/reductions, never spend retained paper gains."""
    executor = engine.executor

    def remaining(spend):
        free = executor.current_capital - executor.get_used_margin()
        capital_weight = executor.strategy_weights[sid]
        strategy_free = executor.current_capital * capital_weight - sum(
            p.current_stake_amount for p in positions.values()
        )
        needed = 0.0
        for pair, position in positions.items():
            w = weights.get(pair)
            desired = (
                spend * w.weight * position.leverage / (prices[pair] * position.multiplier)
                if w is not None and w.side == position.side
                else 0.0
            )
            if position.current_amount > desired * (1 + deadband):
                fraction = 1 - desired / position.current_amount
                released = fraction * position.current_stake_amount
                profit = fraction * position.calculate_unrealized_pnl(prices[pair])
                costs = (
                    fraction
                    * position.current_amount
                    * prices[pair]
                    * position.multiplier
                    * (executor.commission_rate + executor.slippage_rate)
                )
                free += released + profit - costs
                strategy_free += released + (profit - costs) * capital_weight
        for pair, w in weights.items():
            leaf = engine.strategy_map[(pair, sid)]
            desired = spend * w.weight
            held = positions.get(pair)
            current = (
                held.current_amount * prices[pair] * held.multiplier / leaf.custom_leverage
                if held is not None and held.side == w.side
                else 0.0
            )
            if current < desired * (1 - deadband):
                needed += (desired - current) * (
                    1 + leaf.custom_leverage * (executor.commission_rate + executor.slippage_rate)
                )
        return min(free, strategy_free) - needed

    if remaining(budget) >= 0:
        return budget
    low, high = 0.0, budget
    for _ in range(60):
        mid = (low + high) / 2
        if remaining(mid) >= 1e-8:
            low = mid
        else:
            high = mid
    return low


async def rebalance_portfolios(
    engine: Backtester,
    now: datetime,
    prices: dict[str, float],
    lows: dict[str, float],
    highs: dict[str, float],
    liquidated: set,
) -> set[str]:
    owned = set()
    for index, run in enumerate(engine.strategy_runs):
        sid = run.strategy_id or f"strategy_{index}"
        strategy = engine.strategy_map[(run.pairs[0], sid)]
        if not strategy.portfolio_rebalance_enable:
            continue
        owned.add(sid)
        try:
            target = await prepare_portfolio_target(
                strategy, now, tuple(sorted(run.pairs)), capital_weight=run.capital_weight
            )
        except PortfolioTargetError as exc:
            logger.warning("portfolio %s INCOMPLETE: %s", sid, exc)
            continue
        if target is None:
            continue
        for pair in run.pairs:
            engine.strategy_map[(pair, sid)].portfolio_snapshot = target
        key = f"portfolio.backtest.v1:{sid}"
        state = await engine.repository.get_kv(key)
        if (
            state
            and state["target_id"] == target.identity
            and (state["status"] == "COMPLETE" or state.get("halted"))
        ):
            if state["status"] == "COMPLETE":
                positions = {
                    p: t for p, owner, t in engine.executor.get_all_positions() if owner == sid
                }
                if set(positions) != set(state["amounts"]) or any(
                    positions[w.instrument_id].side != w.side
                    or abs(
                        positions[w.instrument_id].current_amount
                        - state["amounts"][w.instrument_id]
                    )
                    > state["amounts"][w.instrument_id] * target.request.deadband + 1e-10
                    for w in target.weights
                ):
                    state.update(status="INCOMPLETE", halted=True)
                    await engine.repository.set_kv(key, state)
            continue
        if (
            state is None or state["target_id"] != target.identity
        ) and not strategy.portfolio_rebalance_due(now):
            continue
        risk_scale = engine.risk_manager.get_entry_scale(sid, now) if engine.risk_manager else 1.0
        if (
            risk_scale <= 0
            or (engine.margin_mode == MarginPolicy.CROSS and liquidated)
            or any((w.instrument_id, sid) in liquidated for w in target.weights)
        ):
            logger.warning("portfolio %s INCOMPLETE: risk gate blocks the full target", sid)
            continue
        executor = engine.executor
        positions = {p: t for p, owner, t in executor.get_all_positions() if owner == sid}
        weights = {w.instrument_id: w for w in target.weights}
        if not set(weights) <= prices.keys() or not positions.keys() <= prices.keys():
            logger.warning("portfolio %s INCOMPLETE: target/held prices missing", sid)
            continue
        if state is None or state["target_id"] != target.identity:
            budget = executor.get_equity() * run.capital_weight
            spendable = _affordable_spend(
                engine,
                sid,
                budget * risk_scale,
                weights,
                positions,
                prices,
                target.request.deadband,
            )
            if spendable <= 0:
                continue
            amounts = {
                pair: spendable
                * w.weight
                * engine.strategy_map[(pair, sid)].custom_leverage
                / (prices[pair] * executor.instrument(pair).contract_size)
                for pair, w in weights.items()
            }
            state = {
                "target_id": target.identity,
                "budget": budget,
                "scale": spendable / budget,
                "amounts": amounts,
                "status": "INCOMPLETE",
            }
            await engine.repository.set_kv(key, state)
        amounts = state["amounts"]

        async def protect(pair, *, state=state, executor=executor, sid=sid):
            had_position = executor.get_position(pair, strategy_id=sid) is not None
            liquidated.update(await engine.check_liquidation(now, prices, lows, highs))
            if engine.margin_mode == MarginPolicy.CROSS and liquidated:
                state["halted"] = True
                return False
            position = executor.get_position(pair, strategy_id=sid)
            if position is not None:
                await engine._handle_stop_loss(
                    current_time=now,
                    current_position=position,
                    low_price=lows[pair],
                    high_price=highs[pair],
                    target_price=prices[pair],
                    strategy_id=sid,
                    refresh=False,
                )
            if had_position and executor.get_position(pair, strategy_id=sid) is None:
                state["halted"] = True
            return True

        for pair, position in positions.items():
            if pair not in weights or position.side != weights[pair].side:
                await engine.close_position(
                    pair=pair,
                    price=prices[pair],
                    current_time=now,
                    strategy_id=sid,
                    tag="portfolio_rebalance",
                )
        # Amounts are snapshotted before the first close. Every phase consumes
        # that one budget, including opens after realized capital has changed.
        for adding in (False, True):
            if adding:
                for pair, w in weights.items():
                    if executor.get_position(pair, strategy_id=sid) is None:
                        leaf = engine.strategy_map[(pair, sid)]
                        stake = (
                            amounts[pair]
                            * prices[pair]
                            * executor.instrument(pair).contract_size
                            / leaf.custom_leverage
                        )
                        await engine.open_position(
                            now,
                            pair,
                            w.side,
                            prices[pair],
                            sid,
                            tag="portfolio_rebalance",
                            stake_amount=stake,
                        )
                        if not await protect(pair):
                            break
            if engine.margin_mode == MarginPolicy.CROSS and liquidated:
                break
            for pair, w in weights.items():
                position = executor.get_position(pair, strategy_id=sid)
                if position is None or position.side != w.side:
                    continue
                delta = amounts[pair] - position.current_amount
                if (delta > 0) != adding or abs(delta) <= amounts[pair] * target.request.deadband:
                    continue
                stake = delta * prices[pair] * position.multiplier / position.leverage
                order = await executor.adjust_position(
                    pair=pair,
                    stake_amount=stake,
                    price=prices[pair],
                    timestamp=now,
                    strategy_id=sid,
                    tag="portfolio_rebalance",
                )
                if order is not None and position.is_open:
                    leaf = engine.strategy_map[(pair, sid)]
                    stop = await leaf.custom_stop_loss(
                        current_time=now,
                        trade=position,
                        current_rate=prices[pair],
                        side=position.side,
                        context=StopLossTakeProfitContext.POSITION_ADJUSTMENT,
                    )
                    if stop:
                        position.stop_loss = stop
                    profit = await leaf.custom_take_profit(
                        current_time=now,
                        trade=position,
                        current_rate=prices[pair],
                        side=position.side,
                        context=StopLossTakeProfitContext.POSITION_ADJUSTMENT,
                    )
                    if profit:
                        position.take_profit_request = TakeProfitRequest.from_result(profit)
                if adding and not await protect(pair):
                    break
        positions = {p: t for p, owner, t in executor.get_all_positions() if owner == sid}
        complete = set(positions) == set(weights) and all(
            positions[p].side == w.side
            and abs(positions[p].current_amount - amounts[p])
            <= amounts[p] * target.request.deadband + 1e-10
            for p, w in weights.items()
        )
        state["status"] = "COMPLETE" if complete else "INCOMPLETE"
        await engine.repository.set_kv(key, state)
    return owned
