"""A split restated on the operator's word: shares times the ratio, prices divided by it.

A split is not a fill. The account shows the new count and the ledger the old
one, every strategy holding the instrument stops on the disagreement, and the
only booking the operator had -- registering the difference as a fill at
today's price -- would have halved nobody's price and invented a loss.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from fractions import Fraction
from types import SimpleNamespace

import pytest
from _control_fixtures import PAIR, execute_accepted
from test_live_manual_holdings import _adopt, _venue_long
from test_live_manual_holdings import _manual_setup as _holdings_setup
from test_live_portfolio import PAIRS, Run

from ohlryn.application.live.config import MANUAL_OWNER
from ohlryn.application.live.control import parse_command
from ohlryn.application.live.splits import (
    account_restatement,
    parse_ratio,
    restated_portfolio_state,
    restated_trade,
)
from ohlryn.application.live.trade_store import SqliteTradeStore


async def _manual_setup(tmp_path, account, *, step: str = "0.001"):
    setup = await _holdings_setup(tmp_path, account)
    control, app = setup[6], setup[7]
    control.handlers["restate_split"] = app._restate_split

    def round_amount(_symbol: str, amount: float) -> str:
        from decimal import Decimal

        from ohlryn.live.exchange.base import STEP_TOLERANCE, floor_to_step

        return f"{floor_to_step(amount, Decimal(step), tolerance=STEP_TOLERANCE):f}"

    app._composition.venue.round_amount = round_amount
    return setup


class _Portfolio:
    """The seams a portfolio strategy gives the command, recording what it was told."""

    def __init__(self, *, refusal: str | None = None, writes: dict | None = None) -> None:
        self.refusal = refusal
        self.writes = writes
        self.told: list[str] = []

    def install(self, strategy) -> None:
        strategy.portfolio_split_refusal = lambda symbol: self.refusal
        strategy.portfolio_split_writes = lambda symbol, ratio: self.writes
        strategy.begin_portfolio_split = lambda symbol: self.told.append("begin")
        strategy.end_portfolio_split = lambda symbol: self.told.append("end")
        strategy.adopt_portfolio_split = lambda symbol, ratio: self.told.append(f"adopt {ratio}")

        async def save(context) -> None:
            self.told.append("save")

        strategy.save_portfolio = save


def _restate(request_id: str, ratio: object, expected: float) -> dict:
    return parse_command(
        {
            "request_id": request_id,
            "action": "restate_split",
            "instrument_id": PAIR,
            "ratio": ratio,
            "expected_venue_amount": expected,
        }
    )


@pytest.mark.parametrize(
    ("given", "ratio"),
    [(2, Fraction(2)), (0.1, Fraction(1, 10)), ("1/10", Fraction(1, 10)), ("3", Fraction(3))],
)
def test_a_ratio_is_the_exact_fraction_it_names(given: object, ratio: Fraction) -> None:
    assert parse_ratio(given) == ratio


@pytest.mark.parametrize("given", [0, -2, 1, "1/0", "two", True, None])
def test_a_ratio_that_is_no_split_is_refused(given: object) -> None:
    with pytest.raises(ValueError, match="ratio"):
        parse_ratio(given)


def test_a_command_without_what_the_operator_saw_is_refused() -> None:
    with pytest.raises(ValueError, match="expected_venue_amount"):
        parse_command(
            {"request_id": "r", "action": "restate_split", "instrument_id": PAIR, "ratio": 2}
        )
    assert _restate("r", 0.1, 3.0)["ratio"] == "1/10"


def test_a_portfolio_target_is_restated_in_the_same_shares() -> None:
    state = {
        "amounts": {"A": 3.0, "B": 1.0},
        "dust": {"A": {"quantity": 0.5, "notional": 50.0}},
        "result_snapshot": {"held": [{"symbol": "A", "amount": 3.0}]},
        "slots": {"A": {"held": 1.0, "price": 100.0, "leverage": 1.0, "sized": 3.0}},
    }

    restated = restated_portfolio_state(state, "A", Fraction(2))

    assert restated is not None
    assert restated["amounts"] == {"A": 6.0, "B": 1.0}
    # The round's start in the new shares, marked so its old-unit orders are not added to it.
    assert restated["slots"]["A"] == {
        "held": 2.0,
        "price": 50.0,
        "leverage": 1.0,
        "sized": 6.0,
        "restated": True,
    }
    assert restated["dust"]["A"] == {"quantity": 1.0, "notional": 50.0}
    assert restated["result_snapshot"]["held"][0]["amount"] == 6.0
    # The checkpoint the strategy still holds is not edited behind it.
    assert state["amounts"]["A"] == 3.0
    assert restated_portfolio_state(state, "C", Fraction(2)) is None


async def test_a_split_restates_every_holder_and_keeps_what_was_paid(tmp_path) -> None:
    account = [_venue_long(1.5)]
    store, ledger, venue, coordinator, context, inbox, control, app = await _manual_setup(
        tmp_path, account
    )
    try:
        inbox.accept(_adopt("adopt-1", "long", 0.5))
        await execute_accepted(control, context)
        strategy = ledger.position(PAIR, "strategy-a")
        manual = ledger.position(PAIR, MANUAL_OWNER)
        strategy.stop_loss = 90.0
        await store.save_trade(strategy)
        paid = {
            trade.strategy_id: (trade.stake_amount, trade.current_stake_amount, trade.pnl)
            for trade in (strategy, manual)
        }
        prices = {trade.strategy_id: trade.current_average_price for trade in (strategy, manual)}
        fills = [(order.amount, order.price) for order in strategy.orders]

        # The account splits two for one overnight.
        account[:] = [replace(_venue_long(3.0), mark_price=50.0, avg_price=50.0)]
        await app._reconcile_positions(coordinator, ledger, account)
        assert PAIR in app._position_mismatch_symbols
        created = len(venue.created)

        inbox.accept(_restate("split-1", 2, 3.0))
        await execute_accepted(control, context)

        assert inbox.get("split-1")["status"] == "completed"
        assert len(venue.created) == created
        assert strategy.current_amount == pytest.approx(2.0)
        assert manual.current_amount == pytest.approx(1.0)
        assert strategy.stop_loss == pytest.approx(45.0)
        for trade in (strategy, manual):
            assert trade.current_average_price == pytest.approx(prices[trade.strategy_id] / 2)
            assert (
                trade.stake_amount,
                trade.current_stake_amount,
                trade.pnl,
            ) == paid[trade.strategy_id]
        assert [(order.amount, order.price) for order in strategy.orders] == [
            (amount * 2, price / 2) for amount, price in fills
        ]
        assert PAIR not in app._position_mismatch_symbols
        assert app._state_notifier.sent[-1][1].startswith(
            "📝 BTC/USDT:USDT: restated across a 2-for-1 split"
        )

        # Stored as one: a restarted run holds the restated holdings.
        await ledger.restore()
        restored = ledger.position(PAIR, "strategy-a")
        assert restored.current_amount == pytest.approx(2.0)
        assert restored.stop_loss == pytest.approx(45.0)
        assert [(order.amount, order.price) for order in restored.orders] == [
            (amount * 2, price / 2) for amount, price in fills
        ]
        assert ledger.position(PAIR, MANUAL_OWNER).current_amount == pytest.approx(1.0)
    finally:
        store.close()


async def test_a_split_is_refused_unless_the_account_holds_exactly_it(tmp_path) -> None:
    account = [_venue_long(2.0)]
    store, ledger, _, _, context, inbox, control, _ = await _manual_setup(tmp_path, account)
    try:
        held = ledger.position(PAIR, "strategy-a").current_amount
        inbox.accept(_restate("three", 3, 2.0))
        inbox.accept(_restate("stale", 2, 2.5))
        await execute_accepted(control, context)

        assert inbox.get("three")["error"]["code"] == "account_is_not_this_split"
        assert inbox.get("stale")["error"]["code"] == "venue_amount_changed"
        assert ledger.position(PAIR, "strategy-a").current_amount == held

        inbox.accept(_restate("split", 2, 2.0))
        inbox.accept(_restate("again", 2, 2.0))
        await execute_accepted(control, context)

        assert inbox.get("split")["status"] == "completed"
        # The same command a second time finds the account already agreeing.
        assert inbox.get("again")["error"]["code"] == "account_is_not_this_split"
        assert ledger.position(PAIR, "strategy-a").current_amount == pytest.approx(2.0)
    finally:
        store.close()


async def test_a_split_waits_for_resting_orders(tmp_path, monkeypatch) -> None:
    account = [_venue_long(2.0)]
    store, ledger, _, coordinator, context, inbox, control, app = await _manual_setup(
        tmp_path, account
    )
    try:
        monkeypatch.setattr(coordinator, "pending_orders", lambda *args, **kwargs: ("resting",))
        inbox.accept(_restate("resting", 2, 2.0))
        await execute_accepted(control, context)
        assert inbox.get("resting")["error"]["code"] == "orders_pending"
        assert ledger.position(PAIR, "strategy-a").current_amount == pytest.approx(1.0)
    finally:
        store.close()


async def test_nothing_is_rewritten_when_the_store_refuses_part_of_it(tmp_path) -> None:
    account = [_venue_long(1.5)]
    store, ledger, _, _, context, inbox, control, _ = await _manual_setup(tmp_path, account)
    try:
        inbox.accept(_adopt("adopt-1", "long", 0.5))
        await execute_accepted(control, context)
        account[:] = [_venue_long(3.0)]
        original = store._save_orders
        calls = []

        def failing(trade):
            calls.append(trade.strategy_id)
            if len(calls) == 2:
                raise OSError("disk full")
            original(trade)

        store._save_orders = failing  # type: ignore[method-assign]
        inbox.accept(_restate("split", 2, 3.0))
        await execute_accepted(control, context)

        assert inbox.get("split")["error"]["code"] == "restatement_not_stored"
        assert ledger.position(PAIR, "strategy-a").current_amount == pytest.approx(1.0)
        store._save_orders = original  # type: ignore[method-assign]
        await ledger.restore()
        # Neither owner's row moved: the first rewrite was rolled back with the second.
        assert ledger.position(PAIR, "strategy-a").current_amount == pytest.approx(1.0)
        assert ledger.position(PAIR, MANUAL_OWNER).current_amount == pytest.approx(0.5)
    finally:
        store.close()


async def _completed_portfolio(tmp_path) -> Run:
    run = Run(store=SqliteTradeStore(tmp_path / "trades.db"))
    await run.start()
    for _ in range(25):
        await run.tick()
    assert run.driver._portfolio.state["status"] == "COMPLETE"
    return run


def _split_on_the_account(run: Run, pair: str, ratio: int) -> None:
    held = run.venue.positions[pair]
    run.venue.positions[pair] = replace(held, position_amount=held.position_amount * ratio)


async def _restate_portfolio(run: Run, pair: str, ratio: Fraction) -> None:
    """What the command does with a portfolio, in its order: hold, plan, store, take in."""

    driver = run.driver
    driver.begin_portfolio_split(pair)
    assert driver.portfolio_split_refusal(pair) is None
    await run.ledger.restate_split(
        pair,
        ratio,
        state=driver.portfolio_split_writes(pair, ratio),
        on_stored=lambda: driver.adopt_portfolio_split(pair, ratio),
        on_failed=lambda: driver.end_portfolio_split(pair),
    )
    await driver.save_portfolio(run.context())


async def _look_again(run: Run) -> dict:
    # Past the minute a completed target waits before reading the account again.
    run.now += timedelta(seconds=61)
    await run.tick()
    return run.driver._portfolio.state


async def test_a_split_stops_a_completed_portfolio_until_it_is_restated(tmp_path) -> None:
    run = await _completed_portfolio(tmp_path)
    try:
        pair = PAIRS[0]
        target = run.driver._portfolio.state["amounts"][pair]
        _split_on_the_account(run, pair, 2)

        state = await _look_again(run)
        assert state["status"] == "INCOMPLETE"
        assert "mismatch" in state["reason"]

        await _restate_portfolio(run, pair, Fraction(2))

        state = await _look_again(run)
        assert state["status"] == "COMPLETE"
        assert not state.get("halted")
        assert state["amounts"][pair] == pytest.approx(target * 2)
        stored = await run.store.get_kv("portfolio.execution.v2:portfolio")
        assert stored["amounts"][pair] == pytest.approx(target * 2)
    finally:
        run.store.close()


async def test_a_holding_restated_without_its_target_halts_the_portfolio(tmp_path) -> None:
    # Why the target is restated with the holding: twice the shares against
    # the old target reads as a portfolio that changed behind the strategy.
    run = await _completed_portfolio(tmp_path)
    try:
        pair = PAIRS[0]
        _split_on_the_account(run, pair, 2)
        await run.ledger.restate_split(pair, Fraction(2))

        state = await _look_again(run)
        assert state.get("halted")
    finally:
        run.store.close()


def test_a_trade_keeps_its_money_and_doubles_its_shares() -> None:
    from ohlryn.models.trade import PositionSide, TakeProfitRequest, Trade

    trade = Trade(
        pair="TQQQ",
        entry_date=datetime(2025, 11, 1, tzinfo=UTC),
        entry_price=100.0,
        side=PositionSide.LONG,
        stake_amount=1000.0,
        amount=10.0,
        leverage=1,
        stop_loss=90.0,
        take_profit_request=TakeProfitRequest(price=130.0, amount=5.0),
        pnl=12.5,
        current_amount=10.0,
        current_stake_amount=1000.0,
        current_average_price=100.0,
    )

    restated = restated_trade(trade, Fraction(2))

    assert (restated.amount, restated.current_amount) == (20.0, 20.0)
    assert (restated.entry_price, restated.current_average_price) == (50.0, 50.0)
    assert restated.stop_loss == 45.0
    assert restated.take_profit_request == TakeProfitRequest(price=65.0, amount=10.0)
    assert (restated.stake_amount, restated.current_stake_amount, restated.pnl) == (
        1000.0,
        1000.0,
        12.5,
    )
    assert trade.current_amount == 10.0


async def test_a_disagreement_shaped_like_a_split_points_to_restate_split(tmp_path) -> None:
    from types import SimpleNamespace

    from ohlryn.live.instruments import LINEAR_PERPETUAL_ID, STOCK_TICKER_ID

    account = [_venue_long(2.0)]
    store, ledger, _, coordinator, _, _, _, app = await _manual_setup(tmp_path, account)
    try:
        app._composition.declarations = SimpleNamespace(instrument_id_grammar=STOCK_TICKER_ID)
        await app._reconcile_positions(coordinator, ledger, account)
        assert app._state_notifier.sent[-1][1].endswith(
            ". If it was a 2-for-1 split, restate_split with ratio 2 and "
            "expected_venue_amount 2 restates the holdings "
            "(not restated automatically: bot_not_running)"
        )

        # Contracts do not split: a doubled perpetual is somebody's order.
        app._announced_mismatches.clear()
        app._logged_position_evidence.clear()
        app._composition.declarations = SimpleNamespace(instrument_id_grammar=LINEAR_PERPETUAL_ID)
        account[:] = [_venue_long(3.0)]
        await app._reconcile_positions(coordinator, ledger, account)
        assert "restate_split" not in app._state_notifier.sent[-1][1]
    finally:
        store.close()


async def test_the_command_restates_a_strategys_portfolio_target_with_its_holding(
    tmp_path,
) -> None:
    account = [_venue_long(2.0)]
    store, ledger, _, _, context, inbox, control, app = await _manual_setup(tmp_path, account)
    try:
        portfolio = _Portfolio(
            writes={"portfolio.execution.v2:strategy-a": {"amounts": {PAIR: 2.0}}}
        )
        portfolio.install(app._composition.strategies[0])

        inbox.accept(_restate("split", 2, 2.0))
        await execute_accepted(control, context)

        assert inbox.get("split")["status"] == "completed"
        assert await store.get_kv("portfolio.execution.v2:strategy-a") == {"amounts": {PAIR: 2.0}}
        assert portfolio.told == ["begin", "adopt 2", "save"]
    finally:
        store.close()


async def test_a_split_that_leaves_an_owner_part_of_a_share_is_refused(tmp_path) -> None:
    # One for ten across 1 + 19 shares: the account holds 2, the total agrees,
    # and yet the strategy's tenth of a share and the operator's 1.9 are
    # holdings no account can hold. A cash-in-lieu remainder is the operator's
    # to sort out, not a quantity to store.
    account = [_venue_long(20.0)]
    store, ledger, _, _, context, inbox, control, _ = await _manual_setup(
        tmp_path, account, step="1"
    )
    try:
        inbox.accept(_adopt("adopt", "long", 19.0))
        await execute_accepted(control, context)
        account[:] = [_venue_long(2.0)]

        inbox.accept(_restate("reverse", "1/10", 2.0))
        await execute_accepted(control, context)

        assert inbox.get("reverse")["error"]["code"] == "owner_split_not_whole"
        assert ledger.position(PAIR, "strategy-a").current_amount == pytest.approx(1.0)
        assert ledger.position(PAIR, MANUAL_OWNER).current_amount == pytest.approx(19.0)
    finally:
        store.close()


async def test_a_split_waits_for_a_rebalance_order_that_may_be_at_the_venue(tmp_path) -> None:
    # Sent, resting or of unknown outcome, it was sized in the old units and
    # cannot be released from here: the command waits for it.
    account = [_venue_long(2.0)]
    store, ledger, _, _, context, inbox, control, app = await _manual_setup(tmp_path, account)
    try:
        portfolio = _Portfolio(refusal="portfolio_rebalance_in_progress")
        portfolio.install(app._composition.strategies[0])

        inbox.accept(_restate("split", 2, 2.0))
        await execute_accepted(control, context)

        assert inbox.get("split")["error"]["code"] == "portfolio_rebalance_in_progress"
        assert ledger.position(PAIR, "strategy-a").current_amount == pytest.approx(1.0)
        # Refused, the instrument trades again.
        assert portfolio.told == ["begin", "end"]
    finally:
        store.close()


@pytest.mark.parametrize(
    ("status", "retired", "refused"),
    [
        # Possibly at the venue, priced in the old units: wait for it.
        ("submitting", False, True),
        ("accepted", False, True),
        ("ambiguous", False, True),
        # A status this engine does not know is treated as possibly sent.
        ("unknown", False, True),
        # Never sent: released with the restatement instead (below).
        ("planned", False, False),
        ("blocked", False, False),
        ("planned", True, False),
        ("filled", False, False),
        ("canceled", False, False),
    ],
)
def test_a_portfolio_refuses_a_split_while_an_order_on_it_may_be_at_the_venue(
    status: str, retired: bool, refused: bool
) -> None:
    from ohlryn.application.live.portfolio import PortfolioRebalancer

    rebalancer = PortfolioRebalancer("p", 1.0, lambda symbol: 1)
    rebalancer.state = {
        "amounts": {"A": 2.0},
        "orders": [{"symbol": "A", "status": status, "retired": retired}],
    }

    assert (rebalancer.split_refusal("A") is not None) is refused
    assert rebalancer.split_refusal("B") is None


async def test_a_restatement_stored_while_its_command_is_cancelled_still_lands_in_memory(
    tmp_path,
) -> None:
    import asyncio

    account = [_venue_long(1.0)]
    store, ledger, *_ = await _manual_setup(tmp_path, account)
    try:
        gate = asyncio.Event()
        original = store.restate_trades

        async def slow(trades, state):
            await gate.wait()
            await original(trades, state)

        store.restate_trades = slow  # type: ignore[method-assign]
        landed = []
        task = asyncio.create_task(
            ledger.restate_split(PAIR, Fraction(2), on_stored=lambda: landed.append(True))
        )
        await asyncio.sleep(0)
        task.cancel()
        gate.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        for _ in range(50):
            if landed:
                break
            await asyncio.sleep(0.01)

        # The store committed it; what the run holds must not say otherwise.
        assert landed == [True]
        assert ledger.position(PAIR, "strategy-a").current_amount == pytest.approx(2.0)
    finally:
        store.close()


def test_a_round_recorded_only_in_its_slot_is_restated_in_the_new_shares() -> None:
    # The target no longer plans A (sold out), but this round's start of A is recorded.
    state = {
        "amounts": {"B": 1.0},
        "orders": [{"symbol": "A", "status": "filled", "reserved_margin": 5.0}],
        "slots": {"A": {"held": 4.0, "price": 100.0, "leverage": 1.0, "sized": 0.0}},
    }

    restated = restated_portfolio_state(state, "A", Fraction(2))

    assert restated is not None
    assert restated["slots"]["A"] == {
        "held": 8.0,
        "price": 50.0,
        "leverage": 1.0,
        "sized": 0.0,
        "restated": True,
    }
    # Nothing that orders is touched: the target and the orders stay as they were.
    assert restated["amounts"] == {"B": 1.0}
    assert restated["orders"] == state["orders"]


def test_never_sent_orders_are_released_with_the_restated_target() -> None:
    state = {
        "amounts": {"A": 3.0},
        "orders": [
            {"symbol": "A", "status": "blocked", "reserved_margin": 30.0},
            {"symbol": "A", "status": "planned", "reserved_margin": 10.0},
            {"symbol": "A", "status": "filled", "reserved_margin": 5.0},
            {"symbol": "B", "status": "blocked", "reserved_margin": 7.0},
        ],
    }

    restated = restated_portfolio_state(state, "A", Fraction(2))

    assert restated is not None
    assert [(e.get("retired", False), e["reserved_margin"]) for e in restated["orders"]] == [
        (True, 0.0),
        (True, 0.0),
        (False, 5.0),
        (False, 7.0),
    ]


async def test_a_rebalance_held_back_by_the_split_finishes_on_the_restated_account(
    tmp_path,
) -> None:
    # The split's disagreement leaves the increase it was sizing blocked, in
    # the old units, and resubmitted on every look. Restating releases it and
    # the phase is planned again from the restated holding: nothing in the old
    # units goes out, and the target completes.
    run = await _completed_portfolio(tmp_path)
    try:
        pair = PAIRS[0]
        portfolio = run.driver._portfolio
        held = run.ledger.position(pair, "portfolio").current_amount
        stale = dict(
            next(e for e in portfolio.state["orders"] if e["symbol"] == pair),
            client_order_id="stale-increase",
            status="blocked",
            phase="INCREASE",
            phase_id="INCREASE:9",
            amount=held,
            filled_quantity=0.0,
            retired=False,
        )
        portfolio.state["orders"].append(stale)
        portfolio.state.update(phase="INCREASE", phase_id="INCREASE:9", status="RUNNING")
        portfolio.state.pop("completed_at", None)
        _split_on_the_account(run, pair, 2)
        # Half the price too, as a split has it.
        run.venue.price_override = 50.0

        await _restate_portfolio(run, pair, Fraction(2))
        sent = len(run.commands)

        state = await _look_again(run)
        for _ in range(5):
            if state["status"] == "COMPLETE":
                break
            state = await _look_again(run)

        assert state["status"] == "COMPLETE"
        assert not state.get("halted")
        assert run.commands[sent:] == []
        assert next(e for e in state["orders"] if e["client_order_id"] == "stale-increase")[
            "retired"
        ]
    finally:
        run.store.close()


def _with_planned_decrease(run: Run, pair: str) -> None:
    """A REDUCE phase with one order of ``pair`` planned and not yet sent."""

    portfolio = run.driver._portfolio
    held = run.ledger.position(pair, "portfolio").current_amount
    entry = dict(
        next(e for e in portfolio.state["orders"] if e["symbol"] == pair),
        client_order_id="planned-decrease",
        status="planned",
        phase="REDUCE",
        phase_id="REDUCE:9",
        side="SELL",
        logical_risk="decrease",
        amount=held / 2,
        filled_quantity=0.0,
        retired=False,
    )
    portfolio.state["orders"].append(entry)
    portfolio.state.update(phase="REDUCE", phase_id="REDUCE:9", status="RUNNING")
    portfolio.state.pop("completed_at", None)


async def test_no_order_of_the_instrument_goes_out_while_its_restatement_is_stored(
    tmp_path,
) -> None:
    # Operator commands and strategy turns share the loop. A turn that runs
    # while the store writes must not send an order sized in the old units --
    # the restated target drops it, and the venue would hold one nobody owns.
    import asyncio

    run = await _completed_portfolio(tmp_path)
    try:
        pair = PAIRS[0]
        _with_planned_decrease(run, pair)
        gate = asyncio.Event()
        original = run.store.restate_trades

        async def slow(trades, state):
            await gate.wait()
            await original(trades, state)

        run.store.restate_trades = slow  # type: ignore[method-assign]
        sent = len(run.commands)
        restating = asyncio.create_task(_restate_portfolio(run, pair, Fraction(2)))
        await asyncio.sleep(0)

        await run.tick()
        assert [c for c in run.commands[sent:] if c.symbol == pair] == []

        gate.set()
        await restating
        entry = next(
            e
            for e in run.driver._portfolio.state["orders"]
            if e["client_order_id"] == "planned-decrease"
        )
        assert entry["retired"] and entry["status"] == "planned"
    finally:
        run.store.close()


async def test_a_decision_made_while_the_restatement_is_stored_is_kept(tmp_path) -> None:
    import asyncio

    run = await _completed_portfolio(tmp_path)
    try:
        pair, other = PAIRS[0], PAIRS[1]
        portfolio = run.driver._portfolio
        target = portfolio.state["amounts"][pair]
        gate = asyncio.Event()
        original = run.store.restate_trades

        async def slow(trades, state):
            await gate.wait()
            await original(trades, state)

        run.store.restate_trades = slow  # type: ignore[method-assign]
        restating = asyncio.create_task(_restate_portfolio(run, pair, Fraction(2)))
        await asyncio.sleep(0)

        # Another instrument's quantity moves while the store is writing.
        portfolio.state["amounts"][other] = 7.0
        gate.set()
        await restating

        assert portfolio.state["amounts"][other] == 7.0
        assert portfolio.state["amounts"][pair] == pytest.approx(target * 2)
        stored = await run.store.get_kv("portfolio.execution.v2:portfolio")
        assert stored["amounts"][other] == 7.0
        assert stored["amounts"][pair] == pytest.approx(target * 2)
    finally:
        run.store.close()


def test_a_portfolio_holds_back_an_instrument_being_restated_until_it_is_settled() -> None:
    from ohlryn.application.live.portfolio import PortfolioRebalancer

    rebalancer = PortfolioRebalancer("p", 1.0, lambda symbol: 1)
    rebalancer.state = {"amounts": {"A": 2.0}, "orders": []}

    rebalancer.begin_split("A")
    assert "A" in rebalancer._restating
    rebalancer.end_split("A")
    assert "A" not in rebalancer._restating
    rebalancer.begin_split("A")
    rebalancer.adopt_split("A", Fraction(2))
    assert "A" not in rebalancer._restating
    assert rebalancer.state["amounts"] == {"A": 4.0}


async def test_an_instrument_trades_again_when_its_restatement_is_not_stored(tmp_path) -> None:
    run = await _completed_portfolio(tmp_path)
    try:
        pair = PAIRS[0]

        async def refused(trades, state):
            raise OSError("disk full")

        run.store.restate_trades = refused  # type: ignore[method-assign]
        with pytest.raises(OSError):
            await _restate_portfolio(run, pair, Fraction(2))

        assert pair not in run.driver._portfolio._restating
    finally:
        run.store.close()


def test_a_failed_transform_still_lets_the_instrument_trade(monkeypatch) -> None:
    from ohlryn.application.live import splits
    from ohlryn.application.live.portfolio import PortfolioRebalancer

    rebalancer = PortfolioRebalancer("p", 1.0, lambda symbol: 1)
    rebalancer.state = {"amounts": {"A": 2.0}, "orders": []}
    rebalancer.begin_split("A")
    rebalancer.split_writes("A", Fraction(2))

    def broken(state, symbol, ratio):
        raise ValueError("unreadable checkpoint")

    monkeypatch.setattr(splits, "restated_portfolio_state", broken)
    with pytest.raises(ValueError):
        rebalancer.adopt_split("A", Fraction(2))

    assert "A" not in rebalancer._restating


def test_a_target_planned_since_the_restatement_is_left_as_it_is() -> None:
    # Planned on the restated account, its quantities are in the new shares
    # already; restating them again would double them.
    from ohlryn.application.live.portfolio import PortfolioRebalancer

    rebalancer = PortfolioRebalancer("p", 1.0, lambda symbol: 1)
    rebalancer.state = {"target_id": "before", "amounts": {"A": 2.0}, "orders": []}
    rebalancer.begin_split("A")
    rebalancer.split_writes("A", Fraction(2))
    rebalancer.state = {"target_id": "after", "amounts": {"A": 5.0}, "orders": []}

    rebalancer.adopt_split("A", Fraction(2))

    assert rebalancer.state["amounts"] == {"A": 5.0}
    assert "A" not in rebalancer._restating


async def test_one_portfolio_failing_to_take_in_the_split_does_not_hold_back_another(
    tmp_path,
) -> None:
    from types import SimpleNamespace

    account = [_venue_long(2.0)]
    store, ledger, _, _, context, inbox, control, app = await _manual_setup(tmp_path, account)
    try:
        first, second = _Portfolio(), _Portfolio()
        broken = SimpleNamespace(strategy_id="broken", instrument_ids=())
        first.install(broken)

        def fail(symbol, ratio):
            raise ValueError("unreadable checkpoint")

        broken.adopt_portfolio_split = fail
        second.install(app._composition.strategies[0])
        app._composition.strategies = (broken, app._composition.strategies[0])

        inbox.accept(_restate("split", 2, 2.0))
        await execute_accepted(control, context)

        assert inbox.get("split")["status"] == "completed"
        assert "adopt 2" in second.told
    finally:
        store.close()


@pytest.mark.parametrize(
    ("strategies", "holders", "held", "strategy_held", "account", "answer"),
    [
        # RWM's 1-for-2 reverse split: 47 became 23 and half a share in cash.
        (1, 1, 47.0, 47.0, 23.0, Fraction(23, 47)),
        (1, 1, 10.0, 10.0, 7.0, Fraction(7, 10)),
        # Several strategies on one account: whose shares changed is not known.
        (2, 1, 47.0, 47.0, 23.0, "account_shared_by_strategies"),
        # One declared, and one removed from the document still holding.
        (1, 2, 94.0, 94.0, 46.0, "account_shared_by_strategies"),
        (1, 1, 47.0, 40.0, 23.0, "operator_holds_part"),
        (1, 1, 47.0, 47.0, 0.0, "holding_appeared_or_vanished"),
        (1, 0, 0.0, 0.0, 2.0, "holding_appeared_or_vanished"),
        (1, 1, 2.0, 2.0, -1.0, "holding_appeared_or_vanished"),
        (1, 1, 47.0, 47.0, float("nan"), "quantity_not_finite"),
        (1, 1, float("inf"), 47.0, 23.0, "quantity_not_finite"),
    ],
)
def test_only_a_lone_strategys_holding_takes_the_accounts_count(
    strategies, holders, held, strategy_held, account, answer
) -> None:
    assert (
        account_restatement(
            strategies=strategies,
            holders=holders,
            held=held,
            strategy_held=strategy_held,
            account=account,
        )
        == answer
    )


async def _rwm_setup(tmp_path):
    """The fixture's one-strategy run holding 47 RWM, and an account showing 23."""

    from ohlryn.live import OrderSide
    from ohlryn.live.instruments import STOCK_TICKER_ID

    account = [_venue_long(1.0)]
    setup = await _manual_setup(tmp_path, account, step="1")
    store, ledger, _, _, context, _, _, app = setup
    await ledger.apply_fill(
        pair="RWM",
        strategy_id="strategy-a",
        side=OrderSide.BUY,
        quantity=47,
        price=14.2288,
        at=context.now - timedelta(days=26),
        order_id="rwm-buy",
        client_order_id="rwm-buy",
    )
    app._composition.declarations = SimpleNamespace(instrument_id_grammar=STOCK_TICKER_ID)
    app._live_context, app._trade_store = context, store
    account.append(replace(_venue_long(23.0), symbol="RWM", mark_price=29.6, avg_price=29.6))
    return setup, account


async def _restarted(app, store, context):
    """A run started again over the same store: a new ledger, nothing held in memory."""

    from ohlryn.application.live.position_ledger import LivePositionLedger

    fresh = LivePositionLedger(store)
    await fresh.restore()
    app._ledger = fresh
    app._live_context = replace(context, ledger=fresh)
    app._account_refusals.clear()
    return fresh


async def test_a_lone_strategy_takes_the_accounts_count_and_trades_on(tmp_path) -> None:
    from ohlryn.application.attention import COST_ESTIMATED_KEY, attention_store_key

    setup, account = await _rwm_setup(tmp_path)
    store, ledger, _, coordinator, _, _, _, app = setup
    try:
        await app._reconcile_positions(coordinator, ledger, account)
        assert await app._scheduler.run_due() == 1

        restated = ledger.position("RWM", "strategy-a")
        assert restated.current_amount == 23
        # The money paid is kept; the average is what it cost per share now.
        assert restated.current_amount * restated.current_average_price == pytest.approx(
            47 * 14.2288
        )
        assert restated.get_custom_data(COST_ESTIMATED_KEY)["account"] == 23
        assert "RWM" not in app._position_mismatch_symbols
        record = await store.get_kv(attention_store_key("RWM"))
        assert record["kind"] == "position_mismatch"
        assert record["resolution"]["quantity"] == 23
        assert record["resolution"]["looks_like"] == (
            "1-for-2 reverse split with 0.5 share paid in cash"
        )
        said = [text for _level, text in app._state_notifier.sent if text.startswith("🔁")]
        assert said == [
            "🔁 RWM: the ledger held 47 and the account 23. This run's one strategy now holds "
            f"the account's 23 at the same total cost, average {restated.current_average_price:g}"
            ", and trades on. It looks like a 1-for-2 reverse split with 0.5 share paid in "
            "cash. No order was sent"
        ]

        # Read again, and again by a restarted run: nothing is restated twice.
        await app._reconcile_positions(coordinator, ledger, account)
        fresh = await _restarted(app, store, setup[4])
        await app._reconcile_positions(coordinator, fresh, account)
        assert await app._scheduler.run_due() == 0
        assert fresh.position("RWM", "strategy-a").current_amount == 23
        assert len([text for _level, text in app._state_notifier.sent if "🔁" in text]) == 1
    finally:
        store.close()


async def test_an_account_several_strategies_share_still_stops_on_a_difference(
    tmp_path,
) -> None:
    setup, account = await _rwm_setup(tmp_path)
    store, ledger, _, coordinator, _, _, _, app = setup
    try:
        other = SimpleNamespace(strategy_id="strategy-b", instrument_ids=("RWM",))
        app._composition.strategies = (*app._composition.strategies, other)

        await app._reconcile_positions(coordinator, ledger, account)

        assert await app._scheduler.run_due() == 0
        assert ledger.position("RWM", "strategy-a").current_amount == 47
        assert "RWM" in app._position_mismatch_symbols
        assert app._state_notifier.sent[-1][1].endswith(
            ". If it was a 1-for-2 reverse split with 0.5 share paid in cash, restate_split "
            "with ratio 23/47 and expected_venue_amount 23 restates the holdings "
            "(not restated automatically: account_shared_by_strategies)"
        )
    finally:
        store.close()


async def test_a_restarted_run_does_not_take_an_account_read_before_its_last_fill(
    tmp_path,
) -> None:
    """Bought one more a moment before the restart; the account read still shows the old count."""

    from ohlryn.live import OrderSide

    setup, account = await _rwm_setup(tmp_path)
    store, ledger, _, coordinator, context, _, _, app = setup
    try:
        await ledger.apply_fill(
            pair="RWM",
            strategy_id="strategy-a",
            side=OrderSide.BUY,
            quantity=1,
            price=15.0,
            at=context.now,
            order_id="rwm-add",
            client_order_id="rwm-add",
        )
        account[-1] = replace(account[-1], position_amount=47.0)
        fresh = await _restarted(app, store, context)

        await app._reconcile_positions(coordinator, fresh, account)
        await app._scheduler.run_due()

        assert fresh.net("RWM") == 48
        assert app._account_refusals["RWM"][2] == "fill_just_landed"
    finally:
        store.close()


async def test_a_restarted_run_remembers_a_fill_that_closed_a_holding(tmp_path) -> None:
    """Another owner sold its last share a moment before the restart; the read predates it."""

    from ohlryn.live import OrderSide

    setup, account = await _rwm_setup(tmp_path)
    store, ledger, _, coordinator, context, _, _, app = setup
    try:
        for side, at, name in (
            (OrderSide.BUY, context.now - timedelta(days=1), "retired-in"),
            (OrderSide.SELL, context.now, "retired-out"),
        ):
            await ledger.apply_fill(
                pair="RWM",
                strategy_id="retired-strategy",
                side=side,
                quantity=1,
                price=15.0,
                at=at,
                order_id=name,
                client_order_id=name,
            )
        assert ledger.position("RWM", "retired-strategy") is None
        account[-1] = replace(account[-1], position_amount=48.0)
        fresh = await _restarted(app, store, context)

        await app._reconcile_positions(coordinator, fresh, account)
        await app._scheduler.run_due()

        assert fresh.net("RWM") == 47
        assert app._account_refusals["RWM"][2] == "fill_just_landed"
    finally:
        store.close()


async def test_a_strategy_removed_from_the_document_still_owns_its_holding(tmp_path) -> None:
    from ohlryn.live import OrderSide

    setup, account = await _rwm_setup(tmp_path)
    store, ledger, _, coordinator, context, _, _, app = setup
    try:
        await ledger.apply_fill(
            pair="RWM",
            strategy_id="retired-strategy",
            side=OrderSide.BUY,
            quantity=47,
            price=15.0,
            at=context.now - timedelta(days=1),
            order_id="retired",
            client_order_id="retired",
        )
        account[-1] = replace(account[-1], position_amount=46.0)

        await app._reconcile_positions(coordinator, ledger, account)

        assert await app._scheduler.run_due() == 0
        assert ledger.net("RWM") == 94
        assert app._state_notifier.sent[-1][1].endswith(
            "(not restated automatically: account_shared_by_strategies)"
        )
    finally:
        store.close()


async def test_a_difference_missed_at_startup_is_taken_on_a_healthy_streams_audit(
    tmp_path,
) -> None:
    setup, account = await _rwm_setup(tmp_path)
    store, ledger, _, coordinator, context, _, control, app = setup
    try:
        # The first reading comes before the run can carry anything out.
        app._operator_control, app._live_context = None, None
        await app._reconcile_positions(coordinator, ledger, account)
        assert await app._scheduler.run_due() == 0
        app._operator_control, app._live_context = control, context

        await app._reconcile_positions(coordinator, ledger, account, advisory=True)
        await app._scheduler.run_due()

        assert ledger.net("RWM") == 23
    finally:
        store.close()


async def test_a_refused_take_is_tried_again_after_five_minutes(tmp_path, monkeypatch) -> None:
    setup, account = await _rwm_setup(tmp_path)
    store, ledger, _, coordinator, context, _, _, app = setup
    moment = [context.now]
    app._clock = SimpleNamespace(now=lambda: moment[0])
    try:
        resting = [("an order",)]
        monkeypatch.setattr(coordinator, "pending_orders", lambda *a, **k: resting[0])
        await app._reconcile_positions(coordinator, ledger, account)
        assert await app._scheduler.run_due(moment[0]) == 1
        assert app._account_refusals["RWM"][2] == "orders_pending"

        resting[0] = ()
        moment[0] += timedelta(minutes=4)
        await app._reconcile_positions(coordinator, ledger, account)
        assert await app._scheduler.run_due(moment[0]) == 0
        moment[0] += timedelta(minutes=2)
        await app._reconcile_positions(coordinator, ledger, account)
        assert await app._scheduler.run_due(moment[0]) == 1
        assert ledger.net("RWM") == 23
    finally:
        store.close()


async def test_the_record_and_the_cost_mark_are_stored_with_the_quantity(
    tmp_path, monkeypatch
) -> None:
    """A run stopped right after the restatement still has what a reader needs."""

    import asyncio

    from ohlryn.application.attention import COST_ESTIMATED_KEY, attention_store_key

    setup, account = await _rwm_setup(tmp_path)
    store, ledger, _, coordinator, context, _, _, app = setup

    async def stopped(*_args, **_kwargs):
        raise asyncio.CancelledError

    try:
        monkeypatch.setattr(app, "_alert", stopped)
        await app._reconcile_positions(coordinator, ledger, account)
        with pytest.raises(asyncio.CancelledError):
            await app._scheduler.run_due()

        fresh = await _restarted(app, store, context)
        assert fresh.net("RWM") == 23
        assert fresh.position("RWM", "strategy-a").get_custom_data(COST_ESTIMATED_KEY)
        assert (await store.get_kv(attention_store_key("RWM")))["resolution"]["quantity"] == 23
    finally:
        store.close()
