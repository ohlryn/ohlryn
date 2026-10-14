"""Periods with no new entries: held back by scope, skipped not queued, kept and recorded."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest
from _control_fixtures import NOW, PAIR, execute_accepted, setup_control, venue_order

from ohlryn.application.live.config import MANUAL_OWNER
from ohlryn.application.live.control import parse_command
from ohlryn.application.live.entry_blocks import EntryBlocks
from ohlryn.application.live.handler import SubmitOrder
from ohlryn.live import OrderIntent, OrderSide, OrderStatus, StrategyRisk
from ohlryn.models.trade import OrderType


class _Clock:
    def __init__(self) -> None:
        self.at = NOW

    def now(self):
        return self.at


async def _blocks_setup(tmp_path):
    store, ledger, venue, coordinator, admission, context, inbox, control = await setup_control(
        tmp_path
    )
    app = control.route.__self__
    clock = _Clock()
    app._clock = clock
    app._operator_control = control
    app._live_context = context
    app._state_notifier = SimpleNamespace(notify=AsyncMock())
    app._entry_blocks = EntryBlocks(tmp_path / "runtime" / "trades.db", clock.now)
    await app._entry_blocks.load()
    control.handlers.update(
        {"block_entries": app._block_entries, "lift_entry_block": app._lift_entry_block}
    )
    control.entry_block = app._operator_entry_block
    await coordinator.on_exchange_update(venue_order(status=OrderStatus.CANCELED, executed=0))
    return store, ledger, venue, coordinator, context, inbox, control, app, clock


def _block(request_id: str, **fields) -> dict:
    return parse_command({"request_id": request_id, "action": "block_entries", **fields})


def _strategy_order(client_order_id: str, risk: StrategyRisk, *, symbol: str = PAIR) -> SubmitOrder:
    side = OrderSide.BUY if risk is StrategyRisk.INCREASE else OrderSide.SELL
    return SubmitOrder(
        OrderIntent(
            client_order_id,
            symbol,
            side,
            OrderType.MARKET,
            0.1,
            strategy_id="strategy-a",
            logical_risk=risk,
        )
    )


async def _apply(app, coordinator, control, context, *commands):
    routed = AsyncMock(return_value=True)
    app._route, original = routed, app._route
    try:
        await app._apply_commands(
            coordinator,
            control.safety,
            control.strategies[0],
            commands,
            NOW,
            context,
            allow_increase=True,
        )
    finally:
        app._route = original
    return [call.args[2].intent.client_order_id for call in routed.await_args_list]


@pytest.mark.parametrize(
    ("fields", "blocked"),
    [
        ({"scope": "bot"}, True),
        ({"scope": "instrument", "target": PAIR}, True),
        ({"scope": "instrument", "target": "ETH/USDT:USDT"}, False),
        ({"scope": "strategy", "target": "strategy-a"}, True),
    ],
)
async def test_a_block_holds_back_entries_it_covers_and_never_what_takes_risk_off(
    tmp_path, fields, blocked
):
    store, _, _, coordinator, context, inbox, control, app, _ = await _blocks_setup(tmp_path)
    try:
        inbox.accept(_block("b", **fields))
        await execute_accepted(control, context)
        assert inbox.get("b")["status"] == "completed", inbox.get("b")

        noted = control.strategies[0].note_held = Mock()
        sent = await _apply(
            app,
            coordinator,
            control,
            context,
            _strategy_order("entry", StrategyRisk.INCREASE),
            _strategy_order("exit", StrategyRisk.DECREASE),
        )

        assert sent == (["exit"] if blocked else ["entry", "exit"])
        # The skipped signal says why on the strategy's signal state.
        assert noted.call_args_list == ([call("entry", "entry_block")] if blocked else [])
    finally:
        store.close()


async def test_a_scheduled_block_starts_and_ends_on_its_own_clock(tmp_path):
    store, _, _, coordinator, context, inbox, control, app, clock = await _blocks_setup(tmp_path)
    try:
        inbox.accept(
            _block(
                "later",
                scope="bot",
                starts_at=(NOW + timedelta(hours=1)).isoformat(),
                duration_seconds=3600,
            )
        )
        await execute_accepted(control, context)
        entry = _strategy_order("entry", StrategyRisk.INCREASE)

        assert await _apply(app, coordinator, control, context, entry) == ["entry"]
        clock.at = NOW + timedelta(hours=1, minutes=1)
        assert await _apply(app, coordinator, control, context, entry) == []
        assert app._entry_blocks.history()[0]["status"] == "active"
        clock.at = NOW + timedelta(hours=2, minutes=1)
        assert await _apply(app, coordinator, control, context, entry) == ["entry"]
        assert app._entry_blocks.history()[0]["status"] == "ended"
    finally:
        store.close()


async def test_a_block_survives_a_restart_and_lifting_it_is_kept_in_the_history(tmp_path):
    store, _, _, coordinator, context, inbox, control, app, clock = await _blocks_setup(tmp_path)
    try:
        inbox.accept(_block("b", scope="bot", reason="FOMC"))
        await execute_accepted(control, context)
        (block,) = app._entry_blocks.history()

        restarted = EntryBlocks(tmp_path / "runtime" / "trades.db", clock.now)
        await restarted.load()
        assert restarted.blocking("strategy-a", PAIR, operator=False) is not None

        inbox.accept(
            parse_command(
                {
                    "request_id": "lift",
                    "action": "lift_entry_block",
                    "block_id": block["block_id"],
                    "reason": "over",
                }
            )
        )
        await execute_accepted(control, context)
        reread = EntryBlocks(tmp_path / "runtime" / "trades.db", clock.now)
        await reread.load()
        (lifted,) = reread.history()
        assert (lifted["status"], lifted["reason"], lifted["lift_reason"]) == (
            "lifted",
            "FOMC",
            "over",
        )
        assert reread.blocking("strategy-a", PAIR, operator=False) is None
    finally:
        store.close()


async def test_a_block_that_begins_cancels_the_resting_entries_it_covers_once(tmp_path):
    store, _, venue, coordinator, context, inbox, control, app, _ = await _blocks_setup(tmp_path)
    try:
        await coordinator.submit(
            OrderIntent(
                "resting-entry",
                PAIR,
                OrderSide.BUY,
                OrderType.LIMIT,
                0.1,
                price=90,
                rests=True,
                strategy_id="strategy-a",
                logical_risk=StrategyRisk.INCREASE,
            )
        )
        inbox.accept(_block("keep", scope="bot", cancel_pending=False))
        await execute_accepted(control, context)
        assert venue.cancelled == []

        inbox.accept(_block("cancel", scope="instrument", target=PAIR))
        await execute_accepted(control, context)
        assert len(venue.cancelled) == 1
        await app._converge_entry_blocks(coordinator, control.safety)
        assert len(venue.cancelled) == 1
    finally:
        store.close()


async def test_a_block_set_to_begin_later_cancels_what_rests_the_moment_it_begins(tmp_path):
    """No tick comes by to notice a start: the run sets a timer for it."""

    from ohlryn.application.live.runner import MANUAL_CONVERGE_INTERVAL

    store, _, venue, coordinator, context, inbox, control, app, clock = await _blocks_setup(
        tmp_path
    )
    app._coordinator, app._safety = coordinator, control.safety
    try:
        await coordinator.submit(
            OrderIntent(
                "resting-entry",
                PAIR,
                OrderSide.BUY,
                OrderType.LIMIT,
                0.1,
                price=90,
                rests=True,
                strategy_id="strategy-a",
                logical_risk=StrategyRisk.INCREASE,
            )
        )
        begins = NOW + timedelta(minutes=10)
        next_one = begins + timedelta(seconds=2)
        inbox.accept(_block("later", scope="instrument", target=PAIR, starts_at=begins.isoformat()))
        inbox.accept(_block("later-still", scope="bot", starts_at=next_one.isoformat()))
        await execute_accepted(control, context)
        assert venue.cancelled == []
        assert app._scheduler.timer_at(("manual",)) == begins

        clock.at = begins
        await app._run_manual(begins, ())

        assert len(venue.cancelled) == 1
        # Sooner than the interval: the next block begins first.
        assert app._scheduler.timer_at(("manual",)) == next_one

        clock.at = next_one
        await app._run_manual(next_one, ())

        assert app._scheduler.timer_at(("manual",)) == next_one + MANUAL_CONVERGE_INTERVAL
    finally:
        store.close()


async def test_operator_entries_are_held_back_only_by_a_block_that_says_so(tmp_path):
    store, ledger, venue, coordinator, context, inbox, control, app, _ = await _blocks_setup(
        tmp_path
    )
    try:
        await ledger.adopt(PAIR, 0.5, price=100.0, at=NOW, client_order_id="adopt")
        inbox.accept(_block("signals", scope="bot"))
        await execute_accepted(control, context)

        def add(request_id: str) -> dict:
            return parse_command(
                {
                    "request_id": request_id,
                    "action": "manual_add",
                    "strategy_id": MANUAL_OWNER,
                    "instrument_id": PAIR,
                    "amount": 0.1,
                }
            )

        inbox.accept(add("allowed"))
        await execute_accepted(control, context)
        assert inbox.get("allowed")["status"] == "completed", inbox.get("allowed")

        inbox.accept(_block("everyone", scope="bot", include_operator=True))
        inbox.accept(add("held"))
        await execute_accepted(control, context)
        held = inbox.get("held")
        assert held["status"] == "rejected"
        assert held["result"]["outcomes"][0]["error"]["code"] == "entry_blocked"
    finally:
        store.close()


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"scope": "bot", "target": PAIR}, "names no target"),
        ({"scope": "strategy"}, "names no target"),
        ({"scope": "bot", "ends_at": NOW.isoformat(), "duration_seconds": 60}, "not both"),
        ({"scope": "bot", "starts_at": "2026-10-14T09:00:00"}, "timezone"),
    ],
)
def test_a_block_command_states_a_scope_and_a_period_it_can_mean(fields, message):
    with pytest.raises(ValueError, match=message):
        _block("b", **fields)


async def test_a_block_naming_an_unknown_strategy_or_ending_before_it_starts_is_refused(tmp_path):
    store, _, _, _, context, inbox, control, _, _ = await _blocks_setup(tmp_path)
    try:
        inbox.accept(_block("unknown", scope="strategy", target="nobody"))
        inbox.accept(_block("over", scope="bot", ends_at=(NOW - timedelta(minutes=1)).isoformat()))
        await execute_accepted(control, context)

        assert inbox.get("unknown")["error"]["code"] == "strategy_missing_or_ambiguous"
        assert inbox.get("over")["error"]["code"] == "block_already_over"
    finally:
        store.close()
