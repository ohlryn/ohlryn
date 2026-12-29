"""Instant-fill counterpart of the live portfolio transaction.

The same strategy target is prepared before lifecycle evaluation. Execution
still uses the canonical position manager, so fees, slippage and margin
admission retain their normal meaning.

A strategy that declares ``execution = LimitLadder(...)`` is filled the same
way, because a candle has no book: a limit priced through the price takes it
as a market order would, at the candle's price and the modelled slippage. What
the ladder adds is its ceiling. A limit never fills past it, so where the
modelled slippage is wider than the ceiling none of the cycle's orders fill:
the target stays INCOMPLETE, as a live ladder unfilled at its ceiling does,
and is tried again on the next candle while the strategy would still start it.
"""

from __future__ import annotations

import logging
from bisect import bisect_right
from datetime import UTC
from typing import TYPE_CHECKING

from ohlryn.backtest.spec import MarginPolicy
from ohlryn.calendar import get_calendar, is_order_eligible
from ohlryn.models.trade import StopLossTakeProfitContext, TakeProfitRequest
from ohlryn.strategy.portfolio import (
    PortfolioTargetError,
    _include_unrealized,
    prepare_portfolio_target,
    run_attests_portfolio_inputs,
)
from ohlryn.strategy.portfolio_execution import LimitLadder, portfolio_execution
from ohlryn.strategy.quantity import (
    PortfolioQuantityRule,
    dust_record,
    executable_sides,
    quantity_delta,
)
from ohlryn.strategy.rebalance import (
    Funding,
    Holding,
    TargetSlot,
    size_target,
)
from ohlryn.strategy.target import PortfolioStrategy, holding_inputs

if TYPE_CHECKING:
    from datetime import datetime

    from ohlryn.backtest.engine.loop import Backtester

logger = logging.getLogger(__name__)

_RULE_FIELDS = ("quantity_step", "min_quantity", "min_notional")
PORTFOLIO_ORDER_TAG = "portfolio_rebalance"
_FUNDING_ROUNDING = 1e-9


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
        capital_basis = getattr(strategy, "capital_basis", "account_equity")
        include_unrealized = _include_unrealized(capital_basis)
        owned.add(sid)
        run_attests_portfolio_inputs(strategy)
        # A cycle that could not be decided is asked again every candle until
        # the next rebalance. Here nothing it reads can change before then --
        # the window ends at the cycle's signal and the candles are fixed -- so
        # it would come out the same way each time, unless it reads holdings.
        undecided = engine.portfolio_undecided_until.get(sid)
        if undecided is not None and now < undecided:
            continue
        try:
            target = await prepare_portfolio_target(
                strategy,
                now,
                tuple(sorted(run.pairs)),
                capital_weight=run.capital_weight,
                holdings=holding_inputs(
                    t for p, owner, t in engine.executor.get_all_positions() if owner == sid
                ),
            )
        except PortfolioTargetError as exc:
            logger.warning("portfolio %s INCOMPLETE: %s", sid, exc)
            if isinstance(strategy, PortfolioStrategy) and not strategy.data.include_holdings:
                engine.portfolio_undecided_until[sid] = strategy.schedule.window(now)[1]
            continue
        kept = target is None and bool(getattr(strategy, "_portfolio_kept", False))
        if kept:
            target = strategy.portfolio_snapshot
        if target is None:
            # No window to decide yet: too little history before this signal.
            if isinstance(strategy, PortfolioStrategy):
                engine.portfolio_undecided_until[sid] = strategy.schedule.window(now)[1]
            continue
        for pair in run.pairs:
            engine.strategy_map[(pair, sid)].portfolio_snapshot = target
        key = f"portfolio.backtest.v1:{sid}"
        state = await engine.repository.get_kv(key)
        if (
            state
            and state["target_id"] == target.identity
            and state.get("capital_basis", "account_equity") != capital_basis
        ):
            raise PortfolioTargetError("capital_basis changed for a frozen portfolio target")
        if (
            state
            and state["target_id"] == target.identity
            and (state["status"] == "COMPLETE" or state.get("halted"))
        ):
            if state["status"] == "COMPLETE":
                positions = {
                    p: t for p, owner, t in engine.executor.get_all_positions() if owner == sid
                }
                matches, dust = _matches(engine, target, state, positions, prices, now)
                if not matches:
                    state.update(status="INCOMPLETE", halted=True)
                    await engine.repository.set_kv(key, state)
            continue
        if (state is None or state["target_id"] != target.identity) and (
            kept or not strategy.portfolio_rebalance_due(now)
        ):
            continue
        if (engine.margin_mode == MarginPolicy.CROSS and liquidated) or any(
            (w.instrument_id, sid) in liquidated for w in target.weights
        ):
            logger.warning("portfolio %s INCOMPLETE: liquidation blocks the full target", sid)
            continue
        executor = engine.executor
        positions = {p: t for p, owner, t in executor.get_all_positions() if owner == sid}
        weights = {w.instrument_id: w for w in target.weights}
        if not set(weights) <= prices.keys() or not positions.keys() <= prices.keys():
            logger.warning("portfolio %s INCOMPLETE: target/held prices missing", sid)
            continue
        # A cached mark values the account on funding-only events; it is not
        # an executable candle. Carried targets keep every slot while each
        # instrument waits for its own market event and strategy session.
        at = now if now.tzinfo is not None else now.replace(tzinfo=UTC)
        active = engine._active_market_pairs
        active_timeframes = engine._active_market_timeframes
        eligible_calendars: dict[str, bool] = {}

        def can_order(
            pair,
            *,
            active=active,
            active_timeframes=active_timeframes,
            sid=sid,
            eligible_calendars=eligible_calendars,
            at=at,
        ):
            if pair not in lows or pair not in highs or (active is not None and pair not in active):
                return False
            timeframe = engine.strategy_map[(pair, sid)].timeframe
            if active_timeframes is not None and (pair, timeframe) not in active_timeframes:
                return False
            for calendar in (
                engine.pair_session_map[pair],
                engine.strategy_session_map[(pair, sid)],
            ):
                if calendar not in eligible_calendars:
                    eligible_calendars[calendar] = is_order_eligible(get_calendar(calendar), at)
                if not eligible_calendars[calendar]:
                    return False
            return True

        involved = set(weights) | set(positions)
        if involved and not any(can_order(pair) for pair in involved):
            continue
        execution = portfolio_execution(strategy)
        if (
            isinstance(execution, LimitLadder)
            and executor.slippage_rate * 10_000 > execution.ceiling_bps
        ):
            # Every order of the cycle is priced from the candle's price, and
            # the slippage is one rate: one past the ceiling is all of them.
            logger.warning(
                "portfolio %s INCOMPLETE: modelled slippage %g bps is past the %g bps ceiling "
                "of its LimitLadder, so its limits do not fill",
                sid,
                executor.slippage_rate * 10_000,
                execution.ceiling_bps,
            )
            continue
        if state is None or state["target_id"] != target.identity:
            budget = executor.get_capital(sid, include_unrealized=include_unrealized)
            try:
                # Locked exits stay in used margin and in the marked book.
                sized = size_target(
                    budget,
                    [
                        TargetSlot(
                            pair,
                            w.side,
                            w.weight,
                            engine.strategy_map[(pair, sid)].custom_leverage,
                            prices[pair]
                            * executor.instrument(pair).contract_size
                            * (1 + executor.slippage_rate),
                            prices[pair] * executor.instrument(pair).contract_size,
                            _quantity_rule(engine, pair, now),
                        )
                        for pair, w in weights.items()
                    ],
                    [
                        Holding(
                            pair,
                            position.side,
                            position.current_amount,
                            prices[pair],
                            position.multiplier,
                            position.leverage,
                            position.current_stake_amount,
                            position.calculate_unrealized_pnl(prices[pair]),
                            _closing_rule(engine, pair, now),
                        )
                        for pair, position in positions.items()
                    ],
                    Funding(
                        executor.current_capital - executor.get_used_margin(),
                        executor.commission_rate,
                        executor.slippage_rate,
                    ),
                )
            except PortfolioTargetError as exc:
                logger.warning("portfolio %s INCOMPLETE: %s", sid, exc)
                continue
            if sized is None:
                continue
            spendable, amounts, skipped = sized.spendable, sized.amounts, sized.skipped
            state = {
                "target_id": target.identity,
                "capital_basis": capital_basis,
                "budget": budget,
                "equity": executor.get_equity(),
                "dust": {},
                "scale": spendable / budget,
                "amounts": amounts,
                "skipped_minimum": skipped,
                "status": "INCOMPLETE",
            }
            await engine.repository.set_kv(key, state)
        amounts = state["amounts"]
        skipped = state.get("skipped_minimum", {})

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
            if not can_order(pair):
                continue
            if skipped.get(pair) is None and (
                pair not in weights or position.side != weights[pair].side
            ):
                await engine.close_position(
                    pair=pair,
                    price=prices[pair],
                    current_time=now,
                    strategy_id=sid,
                    tag="portfolio_rebalance",
                )
        for adding in (False, True):
            if adding:
                required = _remaining_cost(engine, sid, state, weights, prices, now)
                free = executor.current_capital - executor.get_used_margin()
                if required > free * (1 + _FUNDING_ROUNDING):
                    logger.warning(
                        "portfolio %s INCOMPLETE: available balance cannot fund the remaining "
                        "orders: %.2f needed, %.2f available",
                        sid,
                        required,
                        free,
                    )
                    break
                for pair, w in weights.items():
                    if pair in skipped or not can_order(pair):
                        continue
                    if executor.get_position(pair, strategy_id=sid) is None:
                        leaf = engine.strategy_map[(pair, sid)]
                        opening = _quantity_rule(engine, pair, now).normalize(
                            amounts[pair],
                            prices[pair] * executor.instrument(pair).contract_size,
                            allow_dust=True,
                        )
                        if not opening:
                            continue
                        stake = (
                            opening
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
                            quantity=opening,
                        )
                        if not await protect(pair):
                            break
            if engine.margin_mode == MarginPolicy.CROSS and liquidated:
                break
            for pair, w in weights.items():
                if pair in skipped or not can_order(pair):
                    continue
                position = executor.get_position(pair, strategy_id=sid)
                if position is None or position.side != w.side:
                    continue
                delta = quantity_delta(amounts[pair], position.current_amount)
                if (delta > 0) != adding or abs(delta) <= 1e-10:
                    continue
                rule = _quantity_rule(engine, pair, now)
                tradable = rule.normalize(
                    abs(delta), prices[pair] * position.multiplier, allow_dust=True
                )
                if not tradable:
                    continue
                delta = tradable if adding else -tradable
                stake = delta * prices[pair] * position.multiplier / position.leverage
                order = await executor.adjust_position(
                    pair=pair,
                    stake_amount=stake,
                    price=prices[pair],
                    timestamp=now,
                    strategy_id=sid,
                    tag="portfolio_rebalance",
                    quantity=abs(delta),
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
        complete, dust = _matches(engine, target, state, positions, prices, now)
        state["dust"] = dust
        state["status"] = "COMPLETE" if complete else "INCOMPLETE"
        await engine.repository.set_kv(key, state)
    return owned


def _remaining_cost(engine, sid, state, weights, prices, now):
    """Free funds that admit every opening, then every increase, still missing."""
    executor = engine.executor
    openings, increases = [], []
    for pair, slot in weights.items():
        if pair in state.get("skipped_minimum", {}):
            continue
        position = executor.get_position(pair, strategy_id=sid)
        if position is None:
            leverage = engine.strategy_map[(pair, sid)].custom_leverage
            openings.append((pair, slot.side, 0.0, leverage))
        elif position.side == slot.side:
            increases.append((pair, slot.side, position.current_amount, position.leverage))
    required = spent = 0.0
    for pair, side, held, leverage in (*openings, *increases):
        quantity = _quantity_rule(engine, pair, now).normalize(
            max(0.0, quantity_delta(state["amounts"][pair], held)),
            prices[pair] * executor.instrument(pair).contract_size,
            allow_dust=True,
        )
        if not quantity:
            continue
        margin, fees = executor.quantity_cost(
            pair, side, quantity, prices[pair], now, leverage, sid
        )
        required = max(required, spent + margin)
        spent += margin + fees
    return required


def _matches(engine, target, state, positions, prices, now):
    if set(positions) != set(state["amounts"]):
        return False, {}
    dust = {}
    for pair, side in executable_sides(target, state.get("skipped_minimum", {})).items():
        p = positions[pair]
        if p.side != side:
            return False, {}
        delta = quantity_delta(state["amounts"][p.pair], p.current_amount)
        # Only floating arithmetic residue, never an investment deadband.
        if abs(delta) <= 1e-10:
            continue
        price = prices[p.pair] * p.multiplier
        rule = _quantity_rule(engine, p.pair, now)
        if rule.normalize(abs(delta), price, allow_dust=True):
            return False, {}
        dust[p.pair] = dust_record(delta, price, state["equity"])
    return True, dust


def _quantity_rule(engine, pair, now):
    return rule_at(engine.executor.instrument(pair), now)[0]


def _closing_rule(engine, pair, now):
    # Only a settled (futures) pair has reduce-only orders; a spot sale is
    # held to the minimum notional like any other.
    rule = _quantity_rule(engine, pair, now)
    return rule.reduce_only() if ":" in pair else rule


def order_quantity_rule(instrument, tag, at):
    """The ``quantity_rule`` a run artifact's order record carries, or ``None``.

    Only a portfolio order on an instrument with a ``rule_history`` carries one,
    so a run without a history publishes the same records as before. Both
    backtests choose the rule the same way, so the record is read back from the
    specification at the order's time rather than carried out of each engine.
    """

    if tag != PORTFOLIO_ORDER_TAG or not instrument.rule_history:
        return None
    return rule_at(instrument, at)[1]


def rule_at(instrument, at):
    """The lot rule an order at ``at`` uses, and the record of where it came from.

    With a ``rule_history`` the entry in force at ``at`` applies. Before its
    first entry the rule of the time is unknown (``missing``): the fixed rule
    stands in, or continuous units when there is none. Without a history the
    fixed rule applies as before.
    """

    at = at if at.tzinfo is not None else at.replace(tzinfo=UTC)
    history = instrument.rule_history
    index = bisect_right([entry.effective_from for entry in history], at)
    entry = history[index - 1] if index else None
    source = instrument if entry is None else entry
    values = {name: getattr(source, name) for name in _RULE_FIELDS}
    if entry is not None:
        kind = "history"
    elif any(value is not None for value in values.values()):
        kind = "fixed"
    else:
        kind = "continuous"
    record = {
        "source": kind,
        "missing": bool(history) and entry is None,
        "effective_from": None if entry is None else entry.effective_from.isoformat(),
        "observed_at": None if entry is None else entry.observed_at.isoformat(),
        **values,
    }
    return PortfolioQuantityRule(*values.values()), record
