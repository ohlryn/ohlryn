"""Two strategies, one account, and the sum that has to come out right.

A venue nets. It answers "this account is long 3" and will not say which
strategy asked for which part. The backtest has no such problem, so an engine
that runs an ensemble in research and cannot live is one whose two modes
disagree about what a position is.

What is pinned here is the invariant that makes the live half honest --
**Σ virtual == venue net** -- and the two things it exists to allow: a partial
entry and a partial exit, accounted for by the same code the backtest runs.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ohlryn.application.live.position_ledger import LivePositionLedger
from ohlryn.application.live.trade_store import SqliteTradeStore
from ohlryn.live import ExchangePosition, ExchangePositionDirection, ExchangePositionSide, OrderSide
from ohlryn.models.trade import PositionEffect, PositionSide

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
    assert ledger.disagreement(_PAIR, _venue(3.0)) == 0.0


async def test_one_strategy_long_and_one_short_net_the_way_the_venue_does(store) -> None:
    """Sizes are linear, which is the whole reason the sum is meaningful."""

    ledger = LivePositionLedger(store)
    await _fill(ledger, "momentum", quantity=3.0, client_order_id="momentum:1")
    await _fill(
        ledger, "reversion", side=OrderSide.SELL, quantity=1.0, client_order_id="reversion:1"
    )

    assert ledger.position(_PAIR, "reversion").side is PositionSide.SHORT
    assert ledger.net(_PAIR) == 2.0
    assert ledger.disagreement(_PAIR, _venue(2.0)) == 0.0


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


async def test_a_sum_that_has_parted_from_the_venue_is_reported(store, caplog) -> None:
    """Neither side is adopted. Which one is wrong is an operator's call."""

    ledger = LivePositionLedger(store)
    await _fill(ledger, "momentum", quantity=2.0, client_order_id="momentum:1")

    with caplog.at_level("WARNING", logger="ohlryn.live"):
        ledger.report_disagreements([_venue(5.0)])

    assert ledger.disagreement(_PAIR, _venue(5.0)) == pytest.approx(3.0)
    assert any("difference of 3" in record.getMessage() for record in caplog.records)


async def test_a_gap_seconds_after_a_fill_is_not_reported_as_an_account_problem(
    store, caplog
) -> None:
    """The one case where the two are expected to differ.

    A venue's position endpoint is a separate read from the fill stream and
    catches up afterwards. Telling an operator to check the account every time
    a position opens teaches them to stop reading the line, so the same gap is
    said differently while it is still explained by a fill that has just landed.
    """

    ledger = LivePositionLedger(store)
    await _fill(ledger, "momentum", quantity=2.0, client_order_id="momentum:1")

    with caplog.at_level("INFO", logger="ohlryn.live"):
        # The endpoint still shows the position as it was before the fill.
        ledger.report_disagreements([_venue(0.0)], now=_AT + timedelta(seconds=5))

    assert not [record for record in caplog.records if record.levelname == "WARNING"]
    assert any("catching up" in record.getMessage() for record in caplog.records)


async def test_a_gap_that_outlasts_the_grace_is_reported_as_one(store, caplog) -> None:
    # Same gap, later. A lag that has not resolved is no longer explained by
    # the lag, and this is the line an operator is meant to act on.
    ledger = LivePositionLedger(store)
    await _fill(ledger, "momentum", quantity=2.0, client_order_id="momentum:1")

    with caplog.at_level("INFO", logger="ohlryn.live"):
        ledger.report_disagreements([_venue(0.0)], now=_AT + timedelta(minutes=5))

    assert any(
        record.levelname == "WARNING" and "check the account" in record.getMessage()
        for record in caplog.records
    )


async def test_without_a_clock_every_gap_is_reported(store, caplog) -> None:
    # A caller that does not say when it is asking gets the louder answer. The
    # grace is a claim about elapsed time, and nothing here may assume one.
    ledger = LivePositionLedger(store)
    await _fill(ledger, "momentum", quantity=2.0, client_order_id="momentum:1")

    with caplog.at_level("WARNING", logger="ohlryn.live"):
        ledger.report_disagreements([_venue(0.0)])

    assert any("check the account" in record.getMessage() for record in caplog.records)


async def test_an_agreeing_sum_says_nothing(store, caplog) -> None:
    ledger = LivePositionLedger(store)
    await _fill(ledger, "momentum", quantity=2.0, client_order_id="momentum:1")

    with caplog.at_level("WARNING", logger="ohlryn.live"):
        ledger.report_disagreements([_venue(2.0)])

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
        {**entry, "id": "momentum", "instrument_ids": [_PAIR], "capital_weight": 0.6},
        {**entry, "id": "reversion", "instrument_ids": [_PAIR], "capital_weight": 0.4},
    ]
    config = load_live_run_config(write_bot(tmp_path, document))

    assert [shared.strategy_id for shared in config.strategies] == ["momentum", "reversion"]
    assert all(shared.instrument_ids == (_PAIR,) for shared in config.strategies)
