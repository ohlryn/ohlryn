"""Two strategies, one account, and the sum that has to come out right.

A venue nets. It answers "this account is long 3" and will not say which
strategy asked for which part. The backtest has no such problem, so an engine
that runs an ensemble in research and cannot live is one whose two modes
disagree about what a position is.

What is pinned here is the invariant that makes the live half honest --
``Q_exchange = ΣQ_strategy + Q_external`` -- and the two things it exists to
allow: a partial entry and a partial exit, accounted for by the same code the
backtest runs. The external residual is advisory rather than a strategy.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ohlryn.application.live.config import MANUAL_OWNER
from ohlryn.application.live.position_ledger import LedgerFedSink, LivePositionLedger
from ohlryn.application.live.trade_store import SqliteTradeStore
from ohlryn.live import (
    ExchangePosition,
    ExchangePositionDirection,
    ExchangePositionSide,
    ExecutionEvent,
    ExecutionEventKind,
    ExecutionEventSeverity,
    ExecutionOrderRole,
    ExecutionStatus,
    OrderSide,
)
from ohlryn.models.trade import OrderType, PositionEffect, PositionSide

_PAIR = "BTC/USDT:USDT"
_AT = datetime(2026, 3, 1, 12, tzinfo=UTC)


@pytest.fixture
def store(tmp_path: Path) -> SqliteTradeStore:
    opened = SqliteTradeStore(tmp_path / "trades.db")
    yield opened
    opened.close()


def _venue(amount: float, direction=ExchangePositionDirection.LONG) -> ExchangePosition:
    return ExchangePosition(
        symbol=_PAIR,
        leverage=1.0,
        mark_price=100.0,
        avg_price=100.0,
        position_side=ExchangePositionSide.BOTH,
        direction=direction,
        position_amount=abs(amount),
        initial_margin=abs(amount) * 100.0,
        maintenance_margin=0.0,
        unrealized_pnl=0.0,
    )


async def _fill(ledger: LivePositionLedger, strategy_id: str, **changes):
    arguments: dict = {
        "pair": _PAIR,
        "strategy_id": strategy_id,
        "side": OrderSide.BUY,
        "quantity": 1.0,
        "price": 100.0,
        "at": _AT,
        "order_id": "1",
        "client_order_id": f"{strategy_id}:1",
    }
    arguments.update(changes)
    return await ledger.apply_fill(**arguments)


async def test_two_strategies_hold_their_own_position_on_one_instrument(store) -> None:
    """The thing an account cannot tell you, kept where it is known."""

    ledger = LivePositionLedger(store)
    await _fill(ledger, "momentum", quantity=2.0, client_order_id="momentum:1")
    await _fill(ledger, "reversion", quantity=1.0, client_order_id="reversion:1")

    momentum = ledger.position(_PAIR, "momentum")
    reversion = ledger.position(_PAIR, "reversion")

    assert momentum is not None and momentum.current_amount == 2.0
    assert reversion is not None and reversion.current_amount == 1.0
    # And together they are what the venue reports.
    assert ledger.net(_PAIR) == 3.0
    assert ledger.external_residual(_PAIR, _venue(3.0)) == 0.0


async def test_one_strategy_long_and_one_short_net_the_way_the_venue_does(store) -> None:
    """Sizes are linear, which is the whole reason the sum is meaningful."""

    ledger = LivePositionLedger(store)
    await _fill(ledger, "momentum", quantity=3.0, client_order_id="momentum:1")
    await _fill(
        ledger, "reversion", side=OrderSide.SELL, quantity=1.0, client_order_id="reversion:1"
    )

    assert ledger.position(_PAIR, "reversion").side is PositionSide.SHORT
    assert ledger.net(_PAIR) == 2.0
    assert ledger.external_residual(_PAIR, _venue(2.0)) == 0.0


async def test_the_ledger_describes_the_net_position_the_venue_should_report(store) -> None:
    ledger = LivePositionLedger(store)
    await _fill(ledger, "momentum", quantity=3.0, client_order_id="momentum:1")
    await _fill(
        ledger, "reversion", side=OrderSide.SELL, quantity=1.0, client_order_id="reversion:1"
    )

    expected = ledger.expectation(_PAIR)

    assert expected is not None
    assert expected.direction is ExchangePositionDirection.LONG
    assert expected.quantity == 2.0


async def test_scaling_in_is_the_same_arithmetic_the_backtest_runs(store) -> None:
    """분할 진입: one trade, more than one fill, one average."""

    ledger = LivePositionLedger(store)
    await _fill(ledger, "momentum", quantity=10.0, price=100.0, client_order_id="momentum:1")
    trade = await _fill(
        ledger, "momentum", quantity=10.0, price=110.0, client_order_id="momentum:2"
    )

    assert [order.position_effect for order in trade.orders] == [
        PositionEffect.OPEN,
        PositionEffect.ADD,
    ]
    assert trade.current_amount == 20.0
    assert trade.current_average_price == 105.0
    assert trade.nr_of_successful_entries == 2


async def test_scaling_out_realizes_what_it_took_and_keeps_the_rest(store) -> None:
    """분할 청산: the position survives the reduction, and so does its PnL."""

    ledger = LivePositionLedger(store)
    await _fill(ledger, "momentum", quantity=10.0, price=100.0, client_order_id="momentum:1")
    trade = await _fill(
        ledger,
        "momentum",
        side=OrderSide.SELL,
        quantity=4.0,
        price=120.0,
        client_order_id="momentum:2",
    )

    assert trade.orders[-1].position_effect is PositionEffect.REDUCE
    assert trade.current_amount == pytest.approx(6.0)
    assert trade.pnl == pytest.approx(80.0)
    assert trade.is_open
    assert ledger.net(_PAIR) == pytest.approx(6.0)


async def test_closing_a_partially_reduced_strategy_preserves_the_external_residual(store) -> None:
    """Its signed close moves venue and ownership equally, leaving manual state alone."""

    ledger = LivePositionLedger(store)
    await _fill(ledger, "momentum", quantity=2.0, client_order_id="momentum:entry")
    await _fill(
        ledger,
        "momentum",
        side=OrderSide.SELL,
        quantity=0.5,
        client_order_id="momentum:partial-tp",
    )
    await _fill(
        ledger,
        "reversion",
        side=OrderSide.SELL,
        quantity=1.0,
        client_order_id="reversion:entry",
    )

    residual_before = ledger.external_residual(_PAIR, _venue(3.5))
    await _fill(
        ledger,
        "momentum",
        side=OrderSide.SELL,
        quantity=1.5,
        client_order_id="momentum:close",
    )
    residual_after = ledger.external_residual(_PAIR, _venue(2.0))

    assert ledger.position(_PAIR, "momentum") is None
    assert ledger.position(_PAIR, "reversion").current_amount == pytest.approx(1.0)
    assert residual_before == residual_after == pytest.approx(3.0)


async def test_a_fill_that_takes_the_rest_closes_the_position(store) -> None:
    ledger = LivePositionLedger(store)
    await _fill(ledger, "momentum", quantity=10.0, price=100.0, client_order_id="momentum:1")
    trade = await _fill(
        ledger,
        "momentum",
        side=OrderSide.SELL,
        quantity=10.0,
        price=120.0,
        client_order_id="momentum:2",
    )

    assert trade.orders[-1].position_effect is PositionEffect.CLOSE
    assert not trade.is_open
    assert ledger.position(_PAIR, "momentum") is None
    assert ledger.net(_PAIR) == 0.0


async def test_a_single_fill_never_flips_a_virtual_position(store, caplog) -> None:
    """A reversal is two decisions, and one fill is not both of them.

    A fill larger than what the strategy holds is reported rather than
    absorbed: the excess belongs to something this ledger does not own, and
    folding it in would invent the accounting for it.
    """

    ledger = LivePositionLedger(store)
    await _fill(ledger, "momentum", quantity=10.0, client_order_id="momentum:1")

    with caplog.at_level("WARNING", logger="ohlryn.live"):
        trade = await _fill(
            ledger,
            "momentum",
            side=OrderSide.SELL,
            quantity=14.0,
            price=120.0,
            client_order_id="momentum:2",
        )

    assert trade.side is PositionSide.LONG
    assert not trade.is_open
    assert ledger.net(_PAIR) == 0.0
    assert any("excess 4" in record.getMessage() for record in caplog.records)


async def test_the_ledger_comes_back_from_its_store(store, tmp_path: Path) -> None:
    """A run that rebuilt positions from the venue could not tell whose they were."""

    ledger = LivePositionLedger(store)
    await _fill(ledger, "momentum", quantity=2.0, client_order_id="momentum:1")
    await _fill(ledger, "reversion", quantity=1.0, client_order_id="reversion:1")
    await _fill(
        ledger,
        "reversion",
        side=OrderSide.SELL,
        quantity=1.0,
        price=110.0,
        client_order_id="reversion:2",
    )

    store.close()
    reopened = SqliteTradeStore(tmp_path / "trades.db")
    restored = LivePositionLedger(reopened)
    await restored.restore()

    assert restored.position(_PAIR, "momentum").current_amount == 2.0
    # The closed one does not come back as held, and its history is still there.
    assert restored.position(_PAIR, "reversion") is None
    assert restored.net(_PAIR) == 2.0
    assert len(await reopened.get_trades()) == 2
    reopened.close()


async def test_a_pending_fill_redelivered_after_restart_is_projected_once(
    tmp_path: Path,
) -> None:
    """The coordinator outbox is at-least-once; strategy ownership is not."""

    class Events:
        async def emit(self, event: ExecutionEvent) -> None:
            pass

    event = ExecutionEvent(
        event_id="managed-order:2",
        kind=ExecutionEventKind.FILL_APPLIED,
        severity=ExecutionEventSeverity.INFO,
        client_order_id="managed-order",
        order_id="venue-order",
        symbol=_PAIR,
        occurred_at=_AT,
        status=ExecutionStatus.PARTIALLY_FILLED,
        strategy_id="momentum",
        side=OrderSide.BUY,
        order_type=OrderType.LIMIT,
        role=ExecutionOrderRole.PRIMARY,
        fill_quantity=1.0,
        fill_quote=100.0,
        fill_price=100.0,
        cumulative_filled_quantity=1.0,
        cumulative_filled_quote=100.0,
    )
    path = tmp_path / "trades.db"
    first_store = SqliteTradeStore(path)
    first = LivePositionLedger(first_store)
    await LedgerFedSink(first, Events(), {"momentum": 1}).emit(event)
    first_store.close()

    reopened_store = SqliteTradeStore(path)
    restored = LivePositionLedger(reopened_store)
    await restored.restore()
    await LedgerFedSink(restored, Events(), {"momentum": 1}).emit(event)

    position = restored.position(_PAIR, "momentum")
    assert position is not None
    assert position.current_amount == pytest.approx(1.0)
    assert len(position.orders) == 1
    reopened_store.close()


async def test_late_partial_and_duplicate_fill_events_do_not_regress_the_watermark(
    tmp_path: Path,
) -> None:
    class Events:
        async def emit(self, event: ExecutionEvent) -> None:
            pass

    def event(event_id: str, delta: float, cumulative: float) -> ExecutionEvent:
        return ExecutionEvent(
            event_id=event_id,
            kind=ExecutionEventKind.FILL_APPLIED,
            severity=ExecutionEventSeverity.INFO,
            client_order_id="managed-order",
            order_id="venue-order",
            symbol=_PAIR,
            occurred_at=_AT,
            status=ExecutionStatus.PARTIALLY_FILLED,
            strategy_id="momentum",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            role=ExecutionOrderRole.PRIMARY,
            tag="1:L:90",
            fill_quantity=delta,
            fill_quote=delta * 100.0,
            fill_price=100.0,
            cumulative_filled_quantity=cumulative,
            cumulative_filled_quote=cumulative * 100.0,
        )

    store = SqliteTradeStore(tmp_path / "trades.db")
    ledger = LivePositionLedger(store)
    sink = LedgerFedSink(ledger, Events(), {"momentum": 1})

    await sink.emit(event("managed-order:2", 1.0, 1.0))
    await sink.emit(event("managed-order:3", 2.0, 3.0))
    await sink.emit(event("managed-order:late", 1.0, 1.0))
    await sink.emit(event("managed-order:3", 2.0, 3.0))

    position = ledger.position(_PAIR, "momentum")
    assert position is not None
    assert position.current_amount == pytest.approx(3.0)
    assert [order.amount for order in position.orders] == [1.0, 2.0]
    assert [order.tag for order in position.orders] == ["1:L:90", "1:L:90"]
    store.close()


async def test_a_redelivered_close_fill_does_not_open_the_opposite_position(
    tmp_path: Path,
) -> None:
    class Events:
        async def emit(self, event: ExecutionEvent) -> None:
            pass

    path = tmp_path / "trades.db"
    first_store = SqliteTradeStore(path)
    first = LivePositionLedger(first_store)
    await first.apply_fill(
        pair=_PAIR,
        strategy_id="momentum",
        side=OrderSide.BUY,
        quantity=1.0,
        price=100.0,
        at=_AT,
        order_id="open",
        client_order_id="open",
        event_id="open:2",
        cumulative_filled_quantity=1.0,
    )
    close = ExecutionEvent(
        event_id="close:2",
        kind=ExecutionEventKind.FILL_APPLIED,
        severity=ExecutionEventSeverity.INFO,
        client_order_id="close",
        order_id="venue-close",
        symbol=_PAIR,
        occurred_at=_AT + timedelta(minutes=1),
        status=ExecutionStatus.FILLED,
        strategy_id="momentum",
        side=OrderSide.SELL,
        order_type=OrderType.MARKET,
        role=ExecutionOrderRole.PRIMARY,
        fill_quantity=1.0,
        fill_quote=110.0,
        fill_price=110.0,
        cumulative_filled_quantity=1.0,
        cumulative_filled_quote=110.0,
    )
    await LedgerFedSink(first, Events(), {"momentum": 1}).emit(close)
    first_store.close()

    reopened_store = SqliteTradeStore(path)
    restored = LivePositionLedger(reopened_store)
    await restored.restore()
    await LedgerFedSink(restored, Events(), {"momentum": 1}).emit(close)

    assert restored.position(_PAIR, "momentum") is None
    assert len(await reopened_store.get_trades()) == 1
    reopened_store.close()


async def test_unattributed_fill_is_reported_but_never_adopted(store, caplog) -> None:
    class Events:
        def __init__(self) -> None:
            self.events: list[ExecutionEvent] = []

        async def emit(self, event: ExecutionEvent) -> None:
            self.events.append(event)

    event = ExecutionEvent(
        event_id="external:1",
        kind=ExecutionEventKind.FILL_APPLIED,
        severity=ExecutionEventSeverity.WARNING,
        client_order_id=None,
        order_id="manual-order",
        symbol=_PAIR,
        occurred_at=_AT,
        status=ExecutionStatus.FILLED,
        strategy_id=None,
        side=OrderSide.BUY,
        order_type=OrderType.MARKET,
        role=ExecutionOrderRole.PRIMARY,
        fill_quantity=2.0,
        fill_quote=200.0,
        fill_price=100.0,
        cumulative_filled_quantity=2.0,
        cumulative_filled_quote=200.0,
    )
    events = Events()

    with caplog.at_level("WARNING", logger="ohlryn.live"):
        await LedgerFedSink(LivePositionLedger(store), events, {}).emit(event)

    assert events.events == [event]
    assert await store.get_trades() == []
    assert "cannot be attributed" in caplog.text


async def test_projection_failure_is_delivered_and_left_pending_for_retry(store) -> None:
    class FailingLedger(LivePositionLedger):
        async def apply_fill(self, **_changes):
            raise OSError("disk unavailable")

    class Events:
        def __init__(self) -> None:
            self.events: list[ExecutionEvent] = []

        async def emit(self, event: ExecutionEvent) -> None:
            self.events.append(event)

    event = ExecutionEvent(
        event_id="managed:2",
        kind=ExecutionEventKind.FILL_APPLIED,
        severity=ExecutionEventSeverity.INFO,
        client_order_id="managed",
        order_id="venue",
        symbol=_PAIR,
        occurred_at=_AT,
        status=ExecutionStatus.FILLED,
        strategy_id="momentum",
        side=OrderSide.BUY,
        order_type=OrderType.MARKET,
        role=ExecutionOrderRole.PRIMARY,
        fill_quantity=1.0,
        fill_quote=100.0,
        fill_price=100.0,
        cumulative_filled_quantity=1.0,
        cumulative_filled_quote=100.0,
    )
    events = Events()

    with pytest.raises(OSError, match="disk unavailable"):
        await LedgerFedSink(FailingLedger(store), events, {"momentum": 1}).emit(event)

    assert events.events == [event]


async def test_projection_failure_rolls_back_memory_before_the_same_process_retries(
    tmp_path: Path,
) -> None:
    class FailsOnceStore(SqliteTradeStore):
        def __init__(self, path: Path) -> None:
            super().__init__(path)
            self.fail = True

        async def save_projected_fill(self, trade, **projection):
            if self.fail:
                self.fail = False
                raise OSError("fsync failed")
            return await super().save_projected_fill(trade, **projection)

    class Events:
        async def emit(self, event: ExecutionEvent) -> None:
            pass

    event = ExecutionEvent(
        event_id="managed:2",
        kind=ExecutionEventKind.FILL_APPLIED,
        severity=ExecutionEventSeverity.INFO,
        client_order_id="managed",
        order_id="venue",
        symbol=_PAIR,
        occurred_at=_AT,
        status=ExecutionStatus.FILLED,
        strategy_id="momentum",
        side=OrderSide.BUY,
        order_type=OrderType.MARKET,
        role=ExecutionOrderRole.PRIMARY,
        fill_quantity=1.0,
        fill_quote=100.0,
        fill_price=100.0,
        cumulative_filled_quantity=1.0,
        cumulative_filled_quote=100.0,
    )
    store = FailsOnceStore(tmp_path / "trades.db")
    ledger = LivePositionLedger(store)
    sink = LedgerFedSink(ledger, Events(), {"momentum": 1})

    with pytest.raises(OSError, match="fsync failed"):
        await sink.emit(event)
    await sink.emit(event)

    position = ledger.position(_PAIR, "momentum")
    assert position is not None
    assert position.current_amount == pytest.approx(1.0)
    assert len(position.orders) == 1
    store.close()


async def test_a_sum_that_has_parted_from_the_venue_is_reported(store, caplog) -> None:
    """Neither authority overwrites the other; their difference stays visible."""

    ledger = LivePositionLedger(store)
    await _fill(ledger, "momentum", quantity=2.0, client_order_id="momentum:1")

    with caplog.at_level("WARNING", logger="ohlryn.live"):
        ledger.report_disagreement(_PAIR, _venue(5.0))

    assert ledger.external_residual(_PAIR, _venue(5.0)) == pytest.approx(3.0)
    assert ledger.external_residual(_PAIR, _venue(5.0)) == pytest.approx(3.0)
    assert any("difference of 3" in record.getMessage() for record in caplog.records)


async def test_a_gap_seconds_after_a_fill_names_endpoint_lag_as_one_possible_cause(
    store, caplog
) -> None:
    """The one case where the two are expected to differ.

    A venue's position endpoint is a separate read from the fill stream and
    catches up afterwards. External activity is also possible, so the message
    names lag without turning that explanation into an ownership assumption.
    """

    ledger = LivePositionLedger(store)
    await _fill(ledger, "momentum", quantity=2.0, client_order_id="momentum:1")

    with caplog.at_level("INFO", logger="ohlryn.live"):
        # The endpoint still shows the position as it was before the fill.
        ledger.report_disagreement(_PAIR, _venue(0.0), now=_AT + timedelta(seconds=5))

    assert not [record for record in caplog.records if record.levelname == "WARNING"]
    assert any(
        "endpoint lag is one possible cause" in record.getMessage() for record in caplog.records
    )


async def test_a_gap_that_outlasts_the_grace_is_reported_as_one(store, caplog) -> None:
    # Same gap, later. A lag that has not resolved is no longer explained by
    # the lag, and this is the line an operator is meant to act on.
    ledger = LivePositionLedger(store)
    await _fill(ledger, "momentum", quantity=2.0, client_order_id="momentum:1")

    with caplog.at_level("INFO", logger="ohlryn.live"):
        ledger.report_disagreement(_PAIR, _venue(0.0), now=_AT + timedelta(minutes=5))

    assert any(
        record.levelname == "WARNING" and "does not stop orders" in record.getMessage()
        for record in caplog.records
    )


async def test_without_a_clock_every_gap_is_reported(store, caplog) -> None:
    # A caller that does not say when it is asking gets the louder answer. The
    # grace is a claim about elapsed time, and nothing here may assume one.
    ledger = LivePositionLedger(store)
    await _fill(ledger, "momentum", quantity=2.0, client_order_id="momentum:1")

    with caplog.at_level("WARNING", logger="ohlryn.live"):
        ledger.report_disagreement(_PAIR, _venue(0.0))

    assert any("does not stop orders" in record.getMessage() for record in caplog.records)


async def test_an_agreeing_sum_says_nothing(store, caplog) -> None:
    ledger = LivePositionLedger(store)
    await _fill(ledger, "momentum", quantity=2.0, client_order_id="momentum:1")

    with caplog.at_level("WARNING", logger="ohlryn.live"):
        ledger.report_disagreement(_PAIR, _venue(2.0))

    assert not caplog.records


async def test_two_strategies_may_share_an_instrument_in_one_run(tmp_path: Path) -> None:
    """The configuration a backtest runs as an ensemble now assembles live.

    It was refused while nothing kept per-strategy positions, because each
    strategy would have read the other's from the venue. The ledger is what
    made the refusal unnecessary, so this is the check that the two moved
    together.
    """

    from _bot_configs import bot, write_bot

    from ohlryn.application.live import load_live_run_config

    document = bot()
    entry = document["strategies"][0]
    # Two strategies, one instrument, one document. The pair each of them holds
    # is the ledger's to know; the venue reports one net position and will not
    # say whose.
    document["strategies"] = [
        {**entry, "id": "momentum", "instruments": [_PAIR], "capital_weight": 0.6},
        {**entry, "id": "reversion", "instruments": [_PAIR], "capital_weight": 0.4},
    ]
    config = load_live_run_config(write_bot(tmp_path, document))

    assert [shared.strategy_id for shared in config.strategies] == ["momentum", "reversion"]
    assert all(shared.instrument_ids == (_PAIR,) for shared in config.strategies)


async def test_profitable_partial_exit_keeps_the_remaining_entry_cost(store) -> None:
    ledger = LivePositionLedger(store)
    await _fill(ledger, "momentum", quantity=1.0, price=100.0)
    reduced = await _fill(
        ledger,
        "momentum",
        side=OrderSide.SELL,
        quantity=0.6,
        price=300.0,
        client_order_id="reduce",
        order_id="reduce",
    )
    assert reduced.current_amount == pytest.approx(0.4)
    assert reduced.current_stake_amount == pytest.approx(40.0)
    assert reduced.pnl == pytest.approx(120.0)
    restored = LivePositionLedger(store)
    await restored.restore()
    assert restored.position(_PAIR, "momentum").current_stake_amount == pytest.approx(40.0)


async def test_a_disagreement_says_whether_it_was_reported_as_one(store) -> None:
    """The caller alerts only on what the ledger itself called a disagreement."""

    ledger = LivePositionLedger(store)
    await _fill(ledger, "momentum", quantity=2.0, client_order_id="momentum:1")

    assert ledger.report_disagreement(_PAIR, _venue(2.0)) is False
    assert ledger.report_disagreement(_PAIR, _venue(0.0), now=_AT + timedelta(seconds=5)) is False
    assert ledger.report_disagreement(_PAIR, _venue(0.0), now=_AT + timedelta(minutes=5)) is True


async def test_an_opening_fill_records_the_account_it_was_sized_against(store) -> None:
    from ohlryn.live import EntryCapital

    ledger = LivePositionLedger(store)
    capital = EntryCapital(account_capital=2_000.0, account_unrealized_pnl=-30.0, weight=0.5)
    await _fill(ledger, "momentum", entry_capital=capital)
    # A later addition does not rewrite what the entry was sized against.
    await _fill(
        ledger,
        "momentum",
        order_id="2",
        client_order_id="momentum:2",
        entry_capital=EntryCapital(account_capital=1.0, account_unrealized_pnl=None, weight=1.0),
    )

    (trade,) = await store.get_trades()
    assert (
        trade.entry_account_capital,
        trade.entry_account_unrealized_pnl,
        trade.entry_capital_weight,
    ) == (2_000.0, -30.0, 0.5)


# --- the operator's own holdings ---------------------------------------------
#
# 2026-10-13, demo-bot-east: a strategy short PAXG 1.028, and the operator bought
# back 0.002 of the account's short from the venue's app. The venue said -1.026,
# the ledger -1.028, and every PAXG entry was held as a disagreement. Registered
# as the operator's, the same account is understood.

_PAXG = "PAXG/USDT:USDT"


def _paxg(amount: float, direction=ExchangePositionDirection.SHORT) -> ExchangePosition:
    return ExchangePosition(
        symbol=_PAXG,
        leverage=1.0,
        mark_price=2600.0,
        avg_price=2600.0,
        position_side=ExchangePositionSide.BOTH,
        direction=direction,
        position_amount=abs(amount),
        initial_margin=abs(amount) * 2600.0,
        maintenance_margin=0.0,
        unrealized_pnl=0.0,
    )


async def _paxg_strategy_short(ledger: LivePositionLedger) -> None:
    await _fill(
        ledger,
        "gold-trend",
        pair=_PAXG,
        side=OrderSide.SELL,
        quantity=1.028,
        price=2600.0,
        at=_AT - timedelta(hours=1),
        client_order_id="gold-trend:1",
    )


async def test_a_registered_residual_is_held_manually_and_the_account_agrees(store) -> None:
    ledger = LivePositionLedger(store)
    await _paxg_strategy_short(ledger)
    venue = _paxg(1.026)
    residual = ledger.external_residual(_PAXG, venue)
    assert residual == pytest.approx(0.002)

    held = await ledger.adopt(_PAXG, residual, price=2610.0, at=_AT, client_order_id="adopt-1")

    assert held.strategy_id == MANUAL_OWNER
    assert held.side is PositionSide.LONG
    assert held.current_amount == pytest.approx(0.002)
    assert held.get_custom_data("enter_tag") == "manual_adopt"
    assert ledger.manual_positions() == (held,)
    # The strategy's own position is untouched; the account sum now includes it.
    assert ledger.position(_PAXG, "gold-trend").current_amount == pytest.approx(1.028)
    assert ledger.strategy_net(_PAXG) == pytest.approx(-1.028)
    assert abs(ledger.external_residual(_PAXG, venue)) <= 1e-9
    expected = ledger.expectation(_PAXG)
    assert expected is not None
    assert expected.direction is ExchangePositionDirection.SHORT
    assert expected.quantity == pytest.approx(1.026)
    assert ledger.report_disagreement(_PAXG, venue) is False


async def test_a_difference_after_registration_is_a_disagreement_again(store) -> None:
    ledger = LivePositionLedger(store)
    await _paxg_strategy_short(ledger)
    await ledger.adopt(_PAXG, 0.002, price=2610.0, at=_AT, client_order_id="adopt-1")

    # Another 0.001 bought back by hand, not registered. A registration is not
    # a fill, so a gap seen right after it is not excused as endpoint lag.
    assert ledger.external_residual(_PAXG, _paxg(1.025)) == pytest.approx(0.001)
    assert ledger.report_disagreement(_PAXG, _paxg(1.025), now=_AT) is True


async def test_manual_holdings_come_back_from_the_store(store) -> None:
    ledger = LivePositionLedger(store)
    await _paxg_strategy_short(ledger)
    await ledger.adopt(_PAXG, 0.002, price=2610.0, at=_AT, client_order_id="adopt-1")

    restored = LivePositionLedger(store)
    await restored.restore()

    (manual,) = restored.manual_positions()
    assert manual.side is PositionSide.LONG
    assert manual.current_amount == pytest.approx(0.002)
    assert abs(restored.external_residual(_PAXG, _paxg(1.026))) <= 1e-9


async def test_registering_more_of_the_same_side_adds_to_the_holding(store) -> None:
    ledger = LivePositionLedger(store)
    await ledger.adopt(_PAXG, 0.002, price=2600.0, at=_AT, client_order_id="adopt-1")
    held = await ledger.adopt(
        _PAXG, 0.003, price=2700.0, at=_AT + timedelta(minutes=1), client_order_id="adopt-2"
    )

    assert held.current_amount == pytest.approx(0.005)
    assert held.current_average_price == pytest.approx(2660.0)


async def test_registering_past_the_holding_turns_it_to_the_other_side(store) -> None:
    ledger = LivePositionLedger(store)
    await ledger.adopt(_PAXG, 0.002, price=2600.0, at=_AT, client_order_id="adopt-1")

    held = await ledger.adopt(
        _PAXG, -0.005, price=2650.0, at=_AT + timedelta(minutes=1), client_order_id="adopt-2"
    )

    assert held.side is PositionSide.SHORT
    assert held.current_amount == pytest.approx(0.003)
    assert ledger.net(_PAXG) == pytest.approx(-0.003)
    closed = [trade for trade in await store.get_trades(pair=_PAXG) if not trade.is_open]
    assert [trade.strategy_id for trade in closed] == [MANUAL_OWNER]


async def test_releasing_drops_the_holding_and_the_difference_is_unexplained_again(store) -> None:
    ledger = LivePositionLedger(store)
    await _paxg_strategy_short(ledger)
    await ledger.adopt(_PAXG, 0.002, price=2610.0, at=_AT, client_order_id="adopt-1")

    released = await ledger.release(
        _PAXG, price=2620.0, at=_AT + timedelta(hours=1), client_order_id="release-1"
    )

    assert released is not None and not released.is_open
    assert released.get_custom_data("exit_tag") == "manual_release"
    assert ledger.manual_positions() == ()
    assert ledger.external_residual(_PAXG, _paxg(1.026)) == pytest.approx(0.002)
    assert await ledger.release(_PAXG, price=2620.0, at=_AT, client_order_id="release-2") is None


async def test_a_manual_order_fill_is_booked_to_the_manual_holding(store) -> None:
    """Placed under the manual owner, so its fill lands where the operator put it."""

    ledger = LivePositionLedger(store)
    sink_events: list[ExecutionEvent] = []

    class _Recorder:
        async def emit(self, event: ExecutionEvent) -> None:
            sink_events.append(event)

    sink = LedgerFedSink(ledger, _Recorder(), {})
    await sink.emit(
        ExecutionEvent(
            event_id="op-manual-1:1",
            kind=ExecutionEventKind.FILL_APPLIED,
            severity=ExecutionEventSeverity.INFO,
            client_order_id="op-manual-1",
            order_id="9",
            symbol=_PAXG,
            occurred_at=_AT,
            status=ExecutionStatus.FILLED,
            strategy_id=MANUAL_OWNER,
            side=OrderSide.BUY,
            order_type=OrderType.MARKET,
            role=ExecutionOrderRole.PRIMARY,
            fill_quantity=0.01,
            fill_quote=26.0,
            fill_price=2600.0,
            cumulative_filled_quantity=0.01,
            cumulative_filled_quote=26.0,
            tag="operator_manual_entry",
        )
    )

    (held,) = ledger.manual_positions()
    assert held.current_amount == pytest.approx(0.01)
    assert ledger.positions_of("gold-trend") == ()
