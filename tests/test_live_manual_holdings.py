"""What the operator holds on the account as their own, beside the strategies.

Two kinds of manual order exist and stay apart. A strategy's manual order
(``manual_entry`` naming a strategy) becomes that strategy's position and its
signals manage it from then on. An order in the reserved ``manual`` owner's
name belongs to no strategy: no signal touches it, and the operator manages it
from the dashboard. A difference the operator made in the venue's own app can
be registered as theirs, compare-and-set against the account read again, and
released again; nothing does either unasked.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from _control_fixtures import NOW, PAIR, execute_accepted, setup_control, venue_order

from ohlryn.application.live.config import MANUAL_OWNER
from ohlryn.application.live.control import parse_command
from ohlryn.live import (
    ExchangePosition,
    ExchangePositionDirection,
    ExchangePositionSide,
    InstrumentSymbols,
    OrderSide,
    OrderStatus,
)
from ohlryn.live.instruments import LINEAR_PERPETUAL_ID, STOCK_TICKER_ID
from ohlryn.models.trade import OrderType, PositionSide


def _venue_long(quantity: float) -> ExchangePosition:
    return ExchangePosition(
        symbol=PAIR,
        leverage=1.0,
        mark_price=100.0,
        avg_price=100.0,
        position_side=ExchangePositionSide.BOTH,
        direction=ExchangePositionDirection.LONG,
        position_amount=quantity,
        initial_margin=quantity * 100.0,
        maintenance_margin=0.0,
        unrealized_pnl=0.0,
    )


class _Notifier:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    async def notify(self, level: str, message: str) -> None:
        self.sent.append((level, message))


async def _manual_setup(tmp_path, account: list[ExchangePosition]):
    """The fixture's strategy long 1 BTC, with the account reading ``account``."""

    store, ledger, venue, coordinator, admission, context, inbox, control = await setup_control(
        tmp_path
    )
    app = control.route.__self__
    app._composition.venue = SimpleNamespace(
        get_positions=AsyncMock(side_effect=lambda **_: account)
    )
    app._instrument_symbols = InstrumentSymbols.passthrough()
    app._operator_control = control
    app._state_notifier = _Notifier()
    app._composition.config.account = SimpleNamespace(margin_policy="cross")
    app._ledger = ledger
    control.handlers.update(
        {
            "adopt_residual": app._adopt_residual,
            "release_manual": app._release_manual,
            "manual_watch": app._manual_watch,
        }
    )
    # Clear the fixture's resting protector so a strategy decrease is not deferred.
    await coordinator.on_exchange_update(venue_order(status=OrderStatus.CANCELED, executed=0))
    return store, ledger, venue, coordinator, context, inbox, control, app


def _adopt(request_id: str, side: str, amount: float) -> dict:
    return parse_command(
        {
            "request_id": request_id,
            "action": "adopt_residual",
            "instrument_id": PAIR,
            "side": side,
            "amount": amount,
        }
    )


async def test_a_registered_difference_is_the_operators_and_entries_are_no_longer_held(
    tmp_path,
):
    account = [_venue_long(1.5)]
    store, ledger, _, coordinator, context, inbox, control, app = await _manual_setup(
        tmp_path, account
    )
    try:
        await app._reconcile_positions(coordinator, ledger, account)
        assert PAIR in app._position_mismatch_symbols
        assert app._state_notifier.sent[-1][1].startswith("⚠️ BTC/USDT:USDT")

        inbox.accept(_adopt("adopt-1", "long", 0.5))
        await execute_accepted(control, context)

        assert inbox.get("adopt-1")["status"] == "completed"
        held = ledger.position(PAIR, MANUAL_OWNER)
        assert held is not None and held.side is PositionSide.LONG
        assert held.current_amount == pytest.approx(0.5)
        assert ledger.position(PAIR, "strategy-a").current_amount == pytest.approx(1.0)
        # Classified on the spot: the hold and the warning both clear.
        assert PAIR not in app._position_mismatch_symbols
        messages = [message for _level, message in app._state_notifier.sent]
        assert any(message.startswith("✅ BTC/USDT:USDT") for message in messages)
        assert ("info", messages[-1]) in app._state_notifier.sent
        assert messages[-1].startswith("📝 BTC/USDT:USDT: registered 0.5")
    finally:
        store.close()


async def test_registration_is_refused_when_the_difference_is_not_what_the_screen_showed(
    tmp_path,
):
    account = [_venue_long(1.5)]
    store, ledger, _, _, context, inbox, control, _ = await _manual_setup(tmp_path, account)
    try:
        inbox.accept(_adopt("stale", "long", 0.4))
        inbox.accept(_adopt("wrong-side", "short", 0.5))
        await execute_accepted(control, context)

        assert inbox.get("stale")["error"]["code"] == "residual_changed"
        assert inbox.get("wrong-side")["error"]["code"] == "residual_changed"
        assert ledger.manual_positions() == ()
    finally:
        store.close()


async def test_a_difference_that_appears_after_registration_is_a_disagreement_again(tmp_path):
    account = [_venue_long(1.5)]
    store, ledger, _, coordinator, context, inbox, control, app = await _manual_setup(
        tmp_path, account
    )
    try:
        inbox.accept(_adopt("adopt-1", "long", 0.5))
        await execute_accepted(control, context)
        assert PAIR not in app._position_mismatch_symbols

        account[:] = [_venue_long(1.6)]
        await app._reconcile_positions(coordinator, ledger, account)

        assert PAIR in app._position_mismatch_symbols
        assert ledger.external_residual(PAIR, account[0]) == pytest.approx(0.1)
        assert "the operator holds 0.5 manually" in app._state_notifier.sent[-1][1]
    finally:
        store.close()


async def test_nothing_is_registered_when_the_account_agrees_or_a_fill_is_landing(tmp_path):
    account = [_venue_long(1.0)]
    store, ledger, _, _, context, inbox, control, _ = await _manual_setup(tmp_path, account)
    try:
        inbox.accept(_adopt("agrees", "long", 0.5))
        await execute_accepted(control, context)
        assert inbox.get("agrees")["error"]["code"] == "no_unexplained_difference"

        # A strategy fill seconds ago: the venue's position read may not show it.
        await ledger.apply_fill(
            pair=PAIR,
            strategy_id="strategy-a",
            side=OrderSide.BUY,
            quantity=0.5,
            price=100,
            at=NOW - timedelta(seconds=5),
            order_id="late",
            client_order_id="late",
        )
        inbox.accept(_adopt("landing", "short", 0.5))
        await execute_accepted(control, context)
        assert inbox.get("landing")["error"]["code"] == "fill_just_landed"
        assert ledger.manual_positions() == ()
    finally:
        store.close()


async def test_releasing_sends_nothing_and_the_difference_is_held_again(tmp_path):
    account = [_venue_long(1.5)]
    store, ledger, venue, coordinator, context, inbox, control, app = await _manual_setup(
        tmp_path, account
    )
    try:
        inbox.accept(_adopt("adopt-1", "long", 0.5))
        await execute_accepted(control, context)
        created = len(venue.created)

        inbox.accept(
            parse_command(
                {"request_id": "release-1", "action": "release_manual", "instrument_id": PAIR}
            )
        )
        await execute_accepted(control, context)

        assert inbox.get("release-1")["status"] == "completed"
        assert ledger.manual_positions() == ()
        assert len(venue.created) == created
        assert PAIR in app._position_mismatch_symbols
        assert app._state_notifier.sent[-1][1].startswith("📝 BTC/USDT:USDT: released")

        inbox.accept(
            parse_command(
                {"request_id": "release-2", "action": "release_manual", "instrument_id": PAIR}
            )
        )
        await execute_accepted(control, context)
        assert inbox.get("release-2")["error"]["code"] == "manual_not_held"
    finally:
        store.close()


async def test_a_manual_order_is_booked_to_the_operator_and_never_to_a_strategy(tmp_path):
    account = [_venue_long(1.0)]
    store, ledger, venue, coordinator, context, inbox, control, app = await _manual_setup(
        tmp_path, account
    )
    try:
        inbox.accept(
            parse_command(
                {
                    "request_id": "manual-buy",
                    "action": "manual_entry",
                    "strategy_id": MANUAL_OWNER,
                    "instrument_id": PAIR,
                    "side": "long",
                    "amount": 0.2,
                }
            )
        )
        await execute_accepted(control, context)

        assert inbox.get("manual-buy")["status"] == "completed"
        sent = venue.created[-1]
        assert sent["amount"] == pytest.approx(0.2)
        (order,) = coordinator.pending_orders(PAIR, strategy_id=MANUAL_OWNER)
        await coordinator.on_exchange_update(
            venue_order(
                client_order_id=order.client_order_id,
                order_id=f"venue-{len(venue.created)}",
                order_type=OrderType.MARKET,
                side=OrderSide.BUY,
                status=OrderStatus.FILLED,
                executed=0.2,
                original=0.2,
            )
        )

        held = ledger.position(PAIR, MANUAL_OWNER)
        assert held is not None and held.current_amount == pytest.approx(0.2)
        assert held.get_custom_data("enter_tag") == "operator_manual_entry"
        assert ledger.position(PAIR, "strategy-a").current_amount == pytest.approx(1.0)
        # The account now holds both, and that is what the ledger expects.
        await app._reconcile_positions(coordinator, ledger, [_venue_long(1.2)])
        assert PAIR not in app._position_mismatch_symbols
    finally:
        store.close()


async def test_manual_reduce_and_close_take_only_the_operators_quantity(tmp_path):
    account = [_venue_long(1.5)]
    store, ledger, venue, coordinator, context, inbox, control, _ = await _manual_setup(
        tmp_path, account
    )
    try:
        inbox.accept(_adopt("adopt-1", "long", 0.5))
        await execute_accepted(control, context)

        plan = await control._plan(
            parse_command(
                {
                    "request_id": "manual-reduce",
                    "action": "manual_reduce",
                    "strategy_id": MANUAL_OWNER,
                    "instrument_id": PAIR,
                    "amount": 0.2,
                }
            ),
            context,
        )
        assert plan[0][0].strategy_id == MANUAL_OWNER
        assert plan[0][1].intent.amount == pytest.approx(0.2)
        assert plan[0][1].intent.side is OrderSide.SELL

        close = await control._plan(
            parse_command(
                {
                    "request_id": "manual-close",
                    "action": "close_position",
                    "strategy_id": MANUAL_OWNER,
                    "instrument_id": PAIR,
                }
            ),
            context,
        )
        assert close[0][1].intent.amount == pytest.approx(0.5)
        assert close[0][1].intent.strategy_id == MANUAL_OWNER
    finally:
        store.close()


async def test_closing_everything_closes_every_strategy_and_leaves_the_operators_own(tmp_path):
    account = [_venue_long(1.5)]
    store, ledger, _, _, context, inbox, control, _ = await _manual_setup(tmp_path, account)
    try:
        inbox.accept(_adopt("adopt-1", "long", 0.5))
        await execute_accepted(control, context)

        everything = await control._plan(
            parse_command({"request_id": "close-all", "action": "close_all_positions"}), context
        )
        assert [owner.strategy_id for owner, _command in everything] == ["strategy-a"]

        named = await control._plan(
            parse_command(
                {
                    "request_id": "close-manual",
                    "action": "close_all_positions",
                    "strategy_id": MANUAL_OWNER,
                }
            ),
            context,
        )
        assert [owner.strategy_id for owner, _command in named] == [MANUAL_OWNER]
    finally:
        store.close()


async def test_manual_orders_pass_the_same_gates_and_trade_only_this_runs_instruments(tmp_path):
    account = [_venue_long(1.0)]
    store, _, venue, _, context, inbox, control, _ = await _manual_setup(tmp_path, account)
    try:
        created = len(venue.created)
        commands = {
            "elsewhere": {"instrument_id": "ETH/USDT:USDT", "side": "long", "amount": 1.0},
            "no-size": {"instrument_id": PAIR, "side": "long"},
            "leverage": {"instrument_id": PAIR, "side": "long", "amount": 1.0, "leverage": 5},
        }
        for request_id, fields in commands.items():
            inbox.accept(
                parse_command(
                    {
                        "request_id": request_id,
                        "action": "manual_entry",
                        "strategy_id": MANUAL_OWNER,
                        **fields,
                    }
                )
            )
        # A strategy's manual order is still sized the way the strategy sizes.
        inbox.accept(
            parse_command(
                {
                    "request_id": "strategy-amount",
                    "action": "manual_add",
                    "strategy_id": "strategy-a",
                    "instrument_id": PAIR,
                    "amount": 0.1,
                }
            )
        )
        await execute_accepted(control, context)
        assert inbox.get("elsewhere")["error"]["code"] == "instrument_not_traded_by_this_run"
        assert inbox.get("no-size")["error"]["code"] == "amount_required"
        assert inbox.get("leverage")["error"]["code"] == "leverage_fixed_by_strategy"
        assert inbox.get("strategy-amount")["error"]["code"] == "amount_requires_manual_owner"

        control.refuse_increase = lambda: "paused"
        inbox.accept(
            parse_command(
                {
                    "request_id": "while-paused",
                    "action": "manual_entry",
                    "strategy_id": MANUAL_OWNER,
                    "instrument_id": PAIR,
                    "side": "long",
                    "amount": 0.1,
                }
            )
        )
        await execute_accepted(control, context)
        assert inbox.get("while-paused")["error"]["code"] == "paused"
        assert len(venue.created) == created
    finally:
        store.close()


async def test_a_strategy_manual_entry_still_becomes_that_strategys_position(tmp_path):
    """The existing kind of manual order: the strategy's signals manage it afterwards."""

    account = [_venue_long(1.0)]
    store, ledger, venue, coordinator, context, inbox, control, _ = await _manual_setup(
        tmp_path, account
    )
    try:
        inbox.accept(
            parse_command(
                {
                    "request_id": "strategy-add",
                    "action": "manual_add",
                    "strategy_id": "strategy-a",
                    "instrument_id": PAIR,
                    "stake_amount": 25,
                }
            )
        )
        await execute_accepted(control, context)
        (order,) = coordinator.pending_orders(PAIR, strategy_id="strategy-a")
        await coordinator.on_exchange_update(
            venue_order(
                client_order_id=order.client_order_id,
                order_id=f"venue-{len(venue.created)}",
                order_type=OrderType.MARKET,
                side=OrderSide.BUY,
                status=OrderStatus.FILLED,
                executed=0.25,
                original=0.25,
            )
        )

        assert ledger.position(PAIR, "strategy-a").current_amount == pytest.approx(1.25)
        assert ledger.manual_positions() == ()
    finally:
        store.close()


async def test_the_manual_owner_is_not_reported_as_an_undeclared_strategy(tmp_path, caplog):
    import logging

    account = [_venue_long(1.5)]
    store, ledger, _, coordinator, context, inbox, control, app = await _manual_setup(
        tmp_path, account
    )
    try:
        inbox.accept(_adopt("adopt-1", "long", 0.5))
        await execute_accepted(control, context)
        with caplog.at_level(logging.INFO, logger="ohlryn.live"):
            app._report_undeclared_owners(coordinator, ledger, startup=True)
        assert not [record for record in caplog.records if record.levelno >= logging.ERROR]
    finally:
        store.close()


def _venue_short(quantity: float) -> ExchangePosition:
    return replace(_venue_long(quantity), direction=ExchangePositionDirection.SHORT)


async def _close_strategy(control, context, inbox, venue, coordinator, request_id: str):
    """The strategy's own full close, carried out and filled at the venue."""

    inbox.accept(
        parse_command(
            {
                "request_id": request_id,
                "action": "close_position",
                "strategy_id": "strategy-a",
                "instrument_id": PAIR,
            }
        )
    )
    await execute_accepted(control, context)
    sent = venue.created[-1]
    (order,) = coordinator.pending_orders(PAIR, strategy_id="strategy-a")
    await coordinator.on_exchange_update(
        venue_order(
            client_order_id=order.client_order_id,
            order_id=f"venue-{len(venue.created)}",
            order_type=OrderType.MARKET,
            side=OrderSide.SELL,
            status=OrderStatus.FILLED,
            executed=sent["amount"],
            original=sent["amount"],
        )
    )
    return sent


@pytest.mark.parametrize(
    ("account", "registered", "after"),
    [
        # The 2026-10-13 shape: the operator's 0.002 leans against the strategy.
        (_venue_long(0.998), ("short", 0.002), _venue_short(0.002)),
        # Beside it: the operator's 0.5 on the strategy's own side.
        (_venue_long(1.5), ("long", 0.5), _venue_long(0.5)),
    ],
)
async def test_a_strategy_close_takes_its_own_quantity_and_leaves_the_operators(
    tmp_path, account, registered, after
):
    store, ledger, venue, coordinator, context, inbox, control, app = await _manual_setup(
        tmp_path, [account]
    )
    try:
        inbox.accept(_adopt("adopt-1", *registered))
        await execute_accepted(control, context)
        await app._reconcile_positions(coordinator, ledger, [account])
        assert PAIR not in app._position_mismatch_symbols

        sent = await _close_strategy(control, context, inbox, venue, coordinator, "close-1")

        # Sized from the strategy's ledger and not reduce-only, so on a one-way
        # account it crosses zero where the operator's holding leans the other way.
        assert sent["amount"] == pytest.approx(1.0)
        assert sent.get("reduce_only", False) is False
        assert ledger.position(PAIR, "strategy-a") is None
        manual = ledger.position(PAIR, MANUAL_OWNER)
        assert manual is not None and manual.current_amount == pytest.approx(registered[1])
        await app._reconcile_positions(coordinator, ledger, [after])
        assert PAIR not in app._position_mismatch_symbols
    finally:
        store.close()


async def test_a_fill_newer_than_the_account_reading_is_not_shown_as_a_difference(tmp_path):
    """2026-10-14 paper run: a manual fill showed as "unexplained" until the next account read."""

    account = [_venue_long(1.0)]
    store, ledger, _, coordinator, context, inbox, control, app = await _manual_setup(
        tmp_path, account
    )
    try:
        await app._reconcile_positions(coordinator, ledger, account)
        assert app._manual_observation(context)["residuals"] == []
        # The operator's 0.5 fills after the account was read.
        await ledger.apply_fill(
            pair=PAIR,
            strategy_id=MANUAL_OWNER,
            side=OrderSide.BUY,
            quantity=0.5,
            price=100.0,
            at=app._positions_observed_at + timedelta(seconds=5),
            order_id="m-1",
            client_order_id="oh1_m1",
        )
        assert app._manual_observation(context)["residuals"] == []

        # A reading that still lacks it, taken after the fill, is a difference.
        app._positions_observed_at += timedelta(seconds=10)
        (difference,) = app._manual_observation(context)["residuals"]
        assert difference["residual"] == pytest.approx(-0.5)
    finally:
        store.close()


async def test_the_operator_screen_sees_the_holding_and_what_nobody_explains(tmp_path):
    account = [_venue_long(1.5)]
    store, ledger, _, coordinator, context, inbox, control, app = await _manual_setup(
        tmp_path, account
    )
    try:
        assert app._manual_observation(context)["residuals"] == []
        await app._reconcile_positions(coordinator, ledger, account)
        (difference,) = app._manual_observation(context)["residuals"]
        assert difference == {
            "instrument_id": PAIR,
            "residual": pytest.approx(0.5),
            "strategies": pytest.approx(1.0),
            "manual": pytest.approx(0.0),
            "venue": pytest.approx(1.5),
            "entries_held": True,
        }

        inbox.accept(_adopt("adopt-1", "long", 0.5))
        await execute_accepted(control, context)
        account[:] = [replace(_venue_long(1.5), mark_price=110.0)]
        await app._reconcile_positions(coordinator, ledger, account)
        section = app._manual_observation(context)

        assert section["owner"] == MANUAL_OWNER
        assert section["instruments"] == [PAIR]
        assert section["residuals"] == []
        (holding,) = section["holdings"]
        assert holding["instrument_id"] == PAIR
        assert holding["side"] == "long"
        assert holding["amount"] == pytest.approx(0.5)
        assert holding["average_price"] == pytest.approx(100.0)
        assert holding["mark_price"] == 110.0
        assert holding["unrealized_pnl"] == pytest.approx(5.0)
        assert holding["source"] == "registered"
    finally:
        store.close()


async def test_a_resting_order_that_filled_unannounced_is_read_before_anything_is_booked(
    tmp_path,
):
    """A stream gap: the strategy's limit buy filled at the venue, its fill not here yet.

    The account shows it as a difference nobody explains. Booked as the
    operator's, the ledger would agree with the venue while the strategy still
    believed it held less -- so the order is asked about first, and its fill
    reaches the strategy instead.
    """

    from ohlryn.live import OrderIntent

    account = [_venue_long(1.5)]
    store, ledger, venue, coordinator, context, inbox, control, app = await _manual_setup(
        tmp_path, account
    )
    try:
        app._composition.venue.get_order = venue.get_order
        await coordinator.submit(
            OrderIntent(
                "resting-buy",
                PAIR,
                OrderSide.BUY,
                OrderType.LIMIT,
                0.5,
                price=95,
                rests=True,
                strategy_id="strategy-a",
            )
        )
        venue.recovered = venue_order(
            client_order_id="resting-buy",
            order_id=f"venue-{len(venue.created)}",
            order_type=OrderType.LIMIT,
            side=OrderSide.BUY,
            status=OrderStatus.FILLED,
            executed=0.5,
            original=0.5,
        )

        inbox.accept(_adopt("adopt-1", "long", 0.5))
        await execute_accepted(control, context)

        assert inbox.get("adopt-1")["error"]["code"] == "fill_just_landed"
        assert ledger.manual_positions() == ()
        assert ledger.position(PAIR, "strategy-a").current_amount == pytest.approx(1.5)
    finally:
        store.close()


async def test_cancelling_everything_leaves_the_operators_own_orders(tmp_path):
    account = [_venue_long(1.0)]
    store, _, venue, coordinator, context, inbox, control, _ = await _manual_setup(
        tmp_path, account
    )
    try:
        inbox.accept(
            parse_command(
                {
                    "request_id": "manual-limit",
                    "action": "manual_entry",
                    "strategy_id": MANUAL_OWNER,
                    "instrument_id": PAIR,
                    "side": "long",
                    "amount": 0.2,
                }
            )
        )
        await execute_accepted(control, context)
        (manual_order,) = coordinator.pending_orders(PAIR, strategy_id=MANUAL_OWNER)

        everything = control._cancellations({"action": "cancel_all_orders"}, context)
        named = control._cancellations(
            {"action": "cancel_all_orders", "strategy_id": MANUAL_OWNER}, context
        )

        assert manual_order.client_order_id not in [c.client_order_id for _, c in everything]
        assert [c.client_order_id for _, c in named] == [manual_order.client_order_id]
    finally:
        store.close()


# --- any instrument the venue lists, at a leverage nobody else fixes ---------

_ETH = "ETH/USDT:USDT"


class _LeverageVenue:
    """The account side leverage admission reads: flat, settable, capped at 20x."""

    def __init__(self) -> None:
        self.changes: list[tuple[str, int]] = []

    async def get_positions(self, *, retry_rate_limit=True):
        return []

    async def get_open_orders_strict(self, symbol=None):
        return []

    async def get_max_leverage(self, symbol):
        return 20

    async def set_leverage_strict(self, symbol, leverage):
        self.changes.append((symbol, leverage))


def _catalog(*rows):
    from ohlryn.live.catalog import InstrumentCatalogEntry, InstrumentCatalogSnapshot

    return InstrumentCatalogSnapshot.from_entries(
        [
            InstrumentCatalogEntry(
                instrument_id=row[0],
                venue_symbol=row[1],
                quote=row[3] if len(row) > 3 else "USDT",
                contract="perpetual",
                status=row[2],
            )
            for row in rows
        ]
    )


async def _anywhere_setup(tmp_path):
    """`_manual_setup`, with the bot's own knowledge of instruments and leverage wired in."""

    from ohlryn.application.live.control_runner import ManualInstruments
    from ohlryn.application.live.leverage import LeverageAdmission

    store, ledger, venue, coordinator, context, inbox, control, app = await _manual_setup(
        tmp_path, [_venue_long(1.0)]
    )
    leverage_venue = _LeverageVenue()
    symbols = coordinator._instrument_symbols
    app._instrument_symbols = symbols
    app._trade_store = store
    app._leverage_admission = LeverageAdmission(leverage_venue, None, control.strategies, symbols)
    margin = AsyncMock()
    app._composition.venue.balance_currency = "USDT"
    app._composition.venue.get_instrument_catalog = lambda: _catalog(
        (PAIR, "BTCUSDT", "trading"),
        (_ETH, "ETHUSDT", "trading"),
        ("LUNA/USDT:USDT", "LUNAUSDT", "settling"),
        ("ETH/USDC:USDC", "ETHUSDC", "trading", "USDC"),
    )
    app._composition.venue.clean_symbol = lambda symbol: symbol.split("/")[0] + "USDT"
    app._composition.venue.ensure_margin_mode = margin
    app._composition.declarations = SimpleNamespace(
        margin_supported=True, instrument_id_grammar=LINEAR_PERPETUAL_ID
    )
    app._composition.config.venue = SimpleNamespace(exchange="binance")
    app._composition.config.account = SimpleNamespace(margin_policy="cross")
    control.manual_instruments = ManualInstruments(
        refusal=app._manual_instrument_refusal,
        prepare=app._prepare_manual_instrument,
        leverage=app._manual_leverage,
    )
    context.market.get_current_price = AsyncMock(return_value=2000.0)
    app._live_context = context
    return store, ledger, venue, coordinator, context, inbox, control, app, leverage_venue, margin


def _manual(request_id: str, **fields) -> dict:
    return parse_command(
        {"request_id": request_id, "action": "manual_entry", "strategy_id": MANUAL_OWNER, **fields}
    )


async def test_a_limit_order_on_an_instrument_no_strategy_trades_binds_it_and_rests(tmp_path):
    from ohlryn.live import MarginMode

    (
        store,
        ledger,
        venue,
        coordinator,
        context,
        inbox,
        control,
        app,
        leverage_venue,
        margin,
    ) = await _anywhere_setup(tmp_path)
    try:
        inbox.accept(
            _manual(
                "eth-limit",
                instrument_id=_ETH,
                side="long",
                amount=0.5,
                order_type="limit",
                price=1900.0,
                leverage=5,
            )
        )
        await execute_accepted(control, context)

        assert inbox.get("eth-limit")["status"] == "completed", inbox.get("eth-limit")
        sent = venue.created[-1]
        assert OrderType(sent["order_type"]) is OrderType.LIMIT and sent["price"] == 1900.0
        assert sent["amount"] == pytest.approx(0.5)
        (resting,) = coordinator.pending_orders(_ETH, strategy_id=MANUAL_OWNER)
        assert resting.rests
        # Bound for good: alias, margin mode, the leverage asked for, and a
        # record that brings the alias back after a restart.
        assert app._instrument_symbols.venue(_ETH) == "ETHUSDT"
        margin.assert_awaited_once_with((_ETH,), MarginMode.CROSS)
        assert leverage_venue.changes == [(_ETH, 5)]
        assert await store.get_kv("manual_instrument:" + _ETH) is True

        # Another order there may not pick a different leverage while this rests.
        inbox.accept(_manual("eth-other", instrument_id=_ETH, side="long", amount=0.1, leverage=3))
        await execute_accepted(control, context)
        assert inbox.get("eth-other")["error"]["code"] == "leverage_fixed_by_manual_holding"

        inbox.accept(
            parse_command(
                {
                    "request_id": "eth-cancel",
                    "action": "cancel_order",
                    "strategy_id": MANUAL_OWNER,
                    "client_order_id": resting.client_order_id,
                }
            )
        )
        await execute_accepted(control, context)
        assert inbox.get("eth-cancel")["status"] == "completed"
    finally:
        store.close()


async def test_manual_search_uses_the_usdc_wallet_even_before_strategy_selection(tmp_path):
    store, _, _, _, _, _, _, app, _, _ = await _anywhere_setup(tmp_path)
    try:
        app._composition.strategies = ()
        app._composition.venue.balance_currency = "USDC"
        rows = await app.manual_market().search("", 10)
        assert [row["instrument_id"] for row in rows] == ["ETH/USDC:USDC"]
    finally:
        store.close()


async def test_manual_orders_refuse_what_the_venue_does_not_trade_and_unstated_leverage(tmp_path):
    (store, _, venue, _, context, inbox, control, _, _, _) = await _anywhere_setup(tmp_path)
    try:
        created = len(venue.created)
        inbox.accept(_manual("unknown", instrument_id="NOPE/USDT:USDT", side="long", amount=1.0))
        inbox.accept(_manual("settling", instrument_id="LUNA/USDT:USDT", side="long", amount=1.0))
        # 2026-10-14 paper run: the search offered USDC-margined perpetuals to a USDT account.
        inbox.accept(_manual("usdc", instrument_id="ETH/USDC:USDC", side="long", amount=0.1))
        inbox.accept(_manual("unstated", instrument_id=_ETH, side="long", amount=0.1))
        inbox.accept(
            _manual("strategy-symbol", instrument_id=PAIR, side="long", amount=0.1, leverage=4)
        )
        await execute_accepted(control, context)

        assert inbox.get("unknown")["error"]["code"] == "instrument_unknown_to_venue"
        assert inbox.get("settling")["error"]["code"] == "instrument_not_tradable"
        assert inbox.get("usdc")["error"]["code"] == "instrument_settles_in_another_currency"
        assert inbox.get("unstated")["error"]["code"] == "leverage_required"
        assert inbox.get("strategy-symbol")["error"]["code"] == "leverage_fixed_by_strategy"
        assert len(venue.created) == created
    finally:
        store.close()


async def test_an_entry_on_the_side_of_a_manual_holding_adds_and_the_other_side_is_refused(
    tmp_path,
):
    (store, ledger, _, _, context, inbox, control, _, _, _) = await _anywhere_setup(tmp_path)
    try:
        await ledger.adopt(PAIR, 0.5, price=100.0, at=NOW, client_order_id="adopt")

        add = await control._plan(
            _manual("again", instrument_id=PAIR, side="long", amount=0.1), context
        )
        assert add[0][1].intent.tag == "operator_manual_add"
        inbox.accept(_manual("flip", instrument_id=PAIR, side="short", amount=0.1))
        await execute_accepted(control, context)
        assert inbox.get("flip")["error"]["code"] == "opposite_to_manual_holding"
    finally:
        store.close()


async def test_a_manual_holding_at_another_leverage_than_a_strategy_refuses_the_start(tmp_path):
    """The same conflict as two strategies disagreeing; mid-run it is said, not fatal."""

    (store, ledger, _, _, _, _, control, app, _, _) = await _anywhere_setup(tmp_path)
    try:
        await ledger.apply_fill(
            pair=PAIR,
            strategy_id=MANUAL_OWNER,
            side=OrderSide.BUY,
            quantity=0.5,
            price=100.0,
            at=NOW,
            order_id="m",
            client_order_id="m",
            leverage=4,
        )
        app._ledger = ledger
        venue = SimpleNamespace(ensure_margin_mode=AsyncMock(), set_leverage=AsyncMock())
        app._composition.gate = SimpleNamespace(orders_enabled=True)

        with pytest.raises(ValueError, match="manual holding"):
            await app._bind_margin(venue)
        venue.set_leverage.assert_not_awaited()
        await app._bind_margin(venue, startup=False)
        venue.set_leverage.assert_awaited_once_with(PAIR, 4)
    finally:
        store.close()


async def test_a_restarted_run_binds_the_instruments_only_the_operator_trades(tmp_path):
    from ohlryn.application.live.position_ledger import LivePositionLedger

    (store, _, _, _, _, _, _, app, _, _) = await _anywhere_setup(tmp_path)
    try:
        await store.set_kv("manual_instrument:" + _ETH, True)
        restored = LivePositionLedger(store)
        await restored.apply_fill(
            pair="SOL/USDT:USDT",
            strategy_id=MANUAL_OWNER,
            side=OrderSide.BUY,
            quantity=1.0,
            price=150.0,
            at=NOW,
            order_id="s",
            client_order_id="s",
        )
        fresh = InstrumentSymbols.bind((PAIR,), lambda _symbol: "BTCUSDT")

        await app._bind_saved_manual_symbols(store, restored, fresh, app._composition.venue)

        assert fresh.canonical("ETHUSDT") == _ETH
        assert fresh.canonical("SOLUSDT") == "SOL/USDT:USDT"
    finally:
        store.close()


def test_a_limit_order_states_its_price_and_a_market_order_does_not():
    base = {"request_id": "r", "action": "manual_entry", "instrument_id": PAIR, "side": "long"}
    with pytest.raises(ValueError, match="price exactly when"):
        parse_command({**base, "order_type": "limit"})
    with pytest.raises(ValueError, match="price exactly when"):
        parse_command({**base, "price": 100.0})
    with pytest.raises(ValueError, match="market or limit"):
        parse_command({**base, "order_type": "stop", "price": 100.0})


async def test_a_strategys_manual_order_stays_a_market_order(tmp_path):
    (store, _, _, _, context, inbox, control, _, _, _) = await _anywhere_setup(tmp_path)
    try:
        inbox.accept(
            parse_command(
                {
                    "request_id": "strategy-limit",
                    "action": "manual_add",
                    "strategy_id": "strategy-a",
                    "instrument_id": PAIR,
                    "stake_amount": 10,
                    "order_type": "limit",
                    "price": 90.0,
                }
            )
        )
        await execute_accepted(control, context)
        assert inbox.get("strategy-limit")["error"]["code"] == "limit_requires_manual_owner"
    finally:
        store.close()


# --- fills placed outside Ohlryn find their owner from the venue's history ---

_PAXG = "PAXG/USDT:USDT"
_BOUGHT_BACK = NOW - timedelta(hours=4)  # the operator's app order, 11:33:50 UTC on the day


def _paxg_short(quantity: float) -> ExchangePosition:
    return replace(
        _venue_long(quantity),
        symbol=_PAXG,
        direction=ExchangePositionDirection.SHORT,
        mark_price=2600.0,
        avg_price=2600.0,
    )


def _venue_history_order(
    order_id: str,
    client_order_id: str,
    side: OrderSide,
    quantity: float,
    *,
    created_by: str = "",
    at=_BOUGHT_BACK,
    parent_client_order_id: str = "",
    authorship_known: bool = True,
):
    from ohlryn.live import ExchangeOrder, TimeInForce

    return ExchangeOrder(
        order_id=order_id,
        client_order_id=client_order_id,
        symbol="PAXGUSDT",
        status=OrderStatus.FILLED,
        type=OrderType.MARKET,
        side=side,
        position_side=ExchangePositionSide.BOTH,
        price=0.0,
        avg_price=2605.0,
        orig_qty=quantity,
        exec_qty=quantity,
        exec_quote=quantity * 2605.0,
        time_in_force=TimeInForce.GTC,
        updated_at=at,
        created_by=created_by,
        parent_client_order_id=parent_client_order_id,
        authorship_known=authorship_known,
    )


async def _paxg_setup(tmp_path, history):
    """2026-10-13: a strategy short 1.028 PAXG, the venue short 1.026 since the app order."""

    store, ledger, venue, coordinator, context, inbox, control, app = await _manual_setup(
        tmp_path, [_venue_long(1.0), _paxg_short(1.026)]
    )
    app._trade_store = store
    app._composition.venue.get_orders = AsyncMock(return_value=history)
    await ledger.apply_fill(
        pair=_PAXG,
        strategy_id="strategy-a",
        side=OrderSide.SELL,
        quantity=1.028,
        price=2600.0,
        at=NOW - timedelta(days=1),
        order_id="gold",
        client_order_id="oh1_gold",
    )
    # What the run before this one recorded: agreeing until the app order, apart after.
    await store.record_position_residual(
        symbol=_PAXG, observed_at=_BOUGHT_BACK - timedelta(minutes=1), residual=0.0
    )
    await store.record_position_residual(
        symbol=_PAXG, observed_at=_BOUGHT_BACK + timedelta(minutes=1), residual=0.002
    )
    return store, ledger, coordinator, app


async def test_an_app_order_made_before_this_version_is_found_and_booked_on_the_first_audit(
    tmp_path,
):
    """The 0.002 bought back in the venue's app: proven by the history, booked, not held."""

    history = [
        _venue_history_order("app-1", "web_8f2c1d", OrderSide.BUY, 0.002),
        # The strategy's own entry, a day earlier: Ohlryn's, never the operator's.
        _venue_history_order("gold", "oh1_gold", OrderSide.SELL, 1.028),
        # Another Ohlryn run on the same account: not in this ledger, and still
        # not the operator's. Counted, it would leave the difference unexplained.
        _venue_history_order("other-run", "oh1_5e0c9a", OrderSide.BUY, 0.001),
    ]
    store, ledger, coordinator, app = await _paxg_setup(tmp_path, history)
    try:
        await app._reconcile_positions(coordinator, ledger, [_venue_long(1.0), _paxg_short(1.026)])

        held = ledger.position(_PAXG, MANUAL_OWNER)
        assert held is not None and held.side is PositionSide.LONG
        assert held.current_amount == pytest.approx(0.002)
        assert held.get_custom_data("enter_tag") == "manual_external"
        assert held.orders[0].order_id == "app-1"
        assert held.current_average_price == pytest.approx(2605.0)
        assert _PAXG not in app._position_mismatch_symbols
        messages = [message for _level, message in app._state_notifier.sent]
        assert not any(message.startswith("⚠️") for message in messages)
        assert messages[-1].startswith("📝 PAXG/USDT:USDT: 1 fill(s) placed outside Ohlryn")
        # Searched from the last agreeing reading, less the slack.
        searched_from = app._composition.venue.get_orders.await_args.args[1]
        assert searched_from == _BOUGHT_BACK - timedelta(minutes=6)
    finally:
        store.close()


@pytest.mark.parametrize(
    ("client_order_id", "created_by"),
    [
        ("autoclose-1697", ""),  # Binance liquidation
        ("adl_autoclose", ""),  # Binance auto-deleveraging
        ("", "LIQUIDATION"),  # Binance liquidation, read from its type
        ("", "CreateByLiq"),  # Bybit laddered liquidation
        ("", "CreateByAdl_PassThrough"),  # Bybit auto-deleveraging
    ],
)
async def test_a_difference_the_venue_made_itself_is_not_booked_as_the_operators(
    tmp_path, client_order_id, created_by
):
    history = [
        _venue_history_order(
            "venue-close", client_order_id, OrderSide.BUY, 0.002, created_by=created_by
        )
    ]
    store, ledger, coordinator, app = await _paxg_setup(tmp_path, history)
    try:
        await app._reconcile_positions(coordinator, ledger, [_venue_long(1.0), _paxg_short(1.026)])

        assert ledger.manual_positions() == ()
        assert _PAXG in app._position_mismatch_symbols
        assert app._state_notifier.sent[-1][1].startswith("⚠️ PAXG/USDT:USDT")
    finally:
        store.close()


@pytest.mark.parametrize(
    "fired",
    [
        # An Ohlryn stop that fired: Binance places it as a separate order
        # under its own client id, its parent the stop's.
        {"parent_client_order_id": "oh1_" + "s" * 32},
        # Rebuilt from fills, or with its fired parent unread: anyone's.
        {"authorship_known": False},
    ],
    ids=["a fired Ohlryn stop", "authorship unknown"],
)
async def test_a_fill_nobody_can_show_was_placed_by_hand_is_not_booked(tmp_path, fired):
    history = [_venue_history_order("9001", "venue-child", OrderSide.BUY, 0.002, **fired)]
    store, ledger, coordinator, app = await _paxg_setup(tmp_path, history)
    try:
        await app._reconcile_positions(coordinator, ledger, [_venue_long(1.0), _paxg_short(1.026)])

        assert ledger.manual_positions() == ()
        assert _PAXG in app._position_mismatch_symbols
    finally:
        store.close()


async def test_a_difference_waits_while_the_ledger_is_behind_and_is_booked_once_it_is_not(
    tmp_path, monkeypatch
):
    """A fill still in the outbox (a fired stop among them) explains a difference too."""

    import ohlryn.application.live.runner as runner_module

    history = [_venue_history_order("app-1", "web_8f2c1d", OrderSide.BUY, 0.002)]
    store, ledger, coordinator, app = await _paxg_setup(tmp_path, history)
    unsettled = iter(["orders_in_flight", None])
    monkeypatch.setattr(runner_module, "_fills_unsettled", lambda *_args: next(unsettled))
    try:
        positions = [_venue_long(1.0), _paxg_short(1.026)]
        await app._reconcile_positions(coordinator, ledger, positions)
        assert ledger.manual_positions() == ()
        app._composition.venue.get_orders.assert_not_awaited()

        # Not remembered as decided: the next audit, with the ledger caught up, books it.
        await app._reconcile_positions(coordinator, ledger, positions)
        assert ledger.position(_PAXG, MANUAL_OWNER) is not None
    finally:
        store.close()


async def test_a_difference_a_fired_stop_of_this_run_may_explain_is_not_booked(tmp_path):
    """A stop placed days ago fires: its fill can reach the history before the ledger."""

    history = [_venue_history_order("9001", "venue-child", OrderSide.BUY, 0.002)]
    store, ledger, coordinator, app = await _paxg_setup(tmp_path, history)
    app._own_conditional_may_have_fired = AsyncMock(return_value=True)
    try:
        await app._reconcile_positions(coordinator, ledger, [_venue_long(1.0), _paxg_short(1.026)])

        assert ledger.manual_positions() == ()
        app._own_conditional_may_have_fired.assert_awaited_once_with(coordinator, _PAXG)
    finally:
        store.close()


@pytest.mark.parametrize(
    ("seen", "fired"),
    [
        ({"status": OrderStatus.PENDING}, False),
        ({"status": OrderStatus.PENDING, "conditional_triggered": True}, True),
        ({"status": OrderStatus.FILLED, "exec_qty": 0.002}, True),
        ({"status": OrderStatus.CANCELED}, True),
        (None, True),
    ],
    ids=["still waiting", "triggered", "filled", "gone", "unknown to the venue"],
)
async def test_a_resting_stop_counts_as_fired_unless_the_venue_says_it_still_waits(
    tmp_path, seen, fired
):
    store, ledger, coordinator, app = await _paxg_setup(tmp_path, [])
    stop = SimpleNamespace(
        client_order_id="oh1_stop",
        order_type=OrderType.STOP_MARKET,
        status=SimpleNamespace(is_terminal=False),
    )
    done = SimpleNamespace(
        client_order_id="oh1_done",
        order_type=OrderType.STOP_MARKET,
        status=SimpleNamespace(is_terminal=True),
    )
    entry = SimpleNamespace(
        client_order_id="oh1_entry",
        order_type=OrderType.LIMIT,
        status=SimpleNamespace(is_terminal=False),
    )
    asked = SimpleNamespace(orders=lambda symbol: (entry, done, stop))
    venue_order = (
        None
        if seen is None
        else replace(_venue_history_order("77", "oh1_stop", OrderSide.BUY, 0.0), **seen)
    )
    app._composition.venue.get_order = AsyncMock(return_value=venue_order)
    try:
        assert await app._own_conditional_may_have_fired(asked, _PAXG) is fired
        app._composition.venue.get_order.assert_awaited_once_with(_PAXG, client_order_id="oh1_stop")
    finally:
        store.close()


async def test_a_conditional_order_placed_in_the_app_is_the_operators_when_it_fires(tmp_path):
    history = [
        _venue_history_order(
            "9001", "venue-child", OrderSide.BUY, 0.002, parent_client_order_id="web_tp_3a"
        )
    ]
    store, ledger, coordinator, app = await _paxg_setup(tmp_path, history)
    try:
        await app._reconcile_positions(coordinator, ledger, [_venue_long(1.0), _paxg_short(1.026)])

        held = ledger.position(_PAXG, MANUAL_OWNER)
        assert held is not None and held.current_amount == pytest.approx(0.002)
    finally:
        store.close()


async def test_fills_that_explain_only_part_of_the_difference_book_nothing(tmp_path):
    history = [_venue_history_order("app-1", "ios_77a", OrderSide.BUY, 0.001)]
    store, ledger, coordinator, app = await _paxg_setup(tmp_path, history)
    try:
        await app._reconcile_positions(coordinator, ledger, [_venue_long(1.0), _paxg_short(1.026)])

        assert ledger.manual_positions() == ()
        assert _PAXG in app._position_mismatch_symbols
    finally:
        store.close()


async def test_one_standing_difference_is_searched_for_once(tmp_path):
    store, ledger, coordinator, app = await _paxg_setup(tmp_path, [])
    try:
        for _ in range(3):
            await app._reconcile_positions(
                coordinator, ledger, [_venue_long(1.0), _paxg_short(1.026)]
            )

        assert app._composition.venue.get_orders.await_count == 1
        # A different difference is a new question.
        await app._reconcile_positions(coordinator, ledger, [_venue_long(1.0), _paxg_short(1.025)])
        assert app._composition.venue.get_orders.await_count == 2
    finally:
        store.close()


async def test_nothing_is_searched_while_a_strategy_fill_may_still_be_on_its_way(tmp_path):
    store, ledger, coordinator, app = await _paxg_setup(
        tmp_path, [_venue_history_order("app-1", "web_1", OrderSide.BUY, 0.002)]
    )
    try:
        await ledger.apply_fill(
            pair=_PAXG,
            strategy_id="strategy-a",
            side=OrderSide.SELL,
            quantity=0.001,
            price=2600.0,
            at=NOW - timedelta(seconds=3),
            order_id="add",
            client_order_id="oh1_add",
        )
        await app._reconcile_positions(coordinator, ledger, [_venue_long(1.0), _paxg_short(1.026)])

        app._composition.venue.get_orders.assert_not_awaited()
    finally:
        store.close()


async def test_a_fill_booked_once_is_never_booked_again_and_only_its_growth_counts(tmp_path):
    store, ledger, *_ = await _paxg_setup(tmp_path, [])
    try:
        booked = []
        for cumulative in (0.002, 0.002, 0.003):
            booked.append(
                await ledger.attribute_external(
                    _PAXG,
                    order_id="app-1",
                    side=OrderSide.BUY,
                    cumulative_quantity=cumulative,
                    cumulative_quote=cumulative * 2605.0,
                    at=_BOUGHT_BACK,
                )
            )

        assert booked == [pytest.approx(0.002), 0.0, pytest.approx(0.001)]
        assert ledger.position(_PAXG, MANUAL_OWNER).current_amount == pytest.approx(0.003)
    finally:
        store.close()


def test_venue_liquidation_orders_are_read_and_marked_rather_than_dropped():
    from ohlryn.live.exchange.binance._stream import _parse_order_stream_payload

    order = _parse_order_stream_payload(
        {
            "i": 8886774,
            "c": "autoclose-1697",
            "s": "PAXGUSDT",
            "X": "FILLED",
            "o": "LIQUIDATION",
            "S": "BUY",
            "p": "0",
            "ap": "2650",
            "q": "1.026",
            "z": "1.026",
            "T": 1760355230000,
            "l": "1.026",
            "L": "2650",
        }
    )

    assert order.type is OrderType.MARKET
    assert order.created_by == "LIQUIDATION"


async def test_a_strategys_manual_entry_states_the_symbols_leverage_or_none(tmp_path):
    """Leverage is fixed per symbol; an operator's order for a strategy may not move it."""

    (
        store,
        ledger,
        venue,
        _,
        context,
        inbox,
        control,
        _,
        leverage_venue,
        _,
    ) = await _anywhere_setup(tmp_path)
    try:
        await ledger.apply_fill(
            pair=PAIR,
            strategy_id="strategy-a",
            side=OrderSide.SELL,
            quantity=1.0,
            price=100.0,
            at=NOW,
            order_id="flat",
            client_order_id="flat",
        )
        control.strategies[0].manual_entry_stake = AsyncMock(return_value=10)
        for request_id, leverage in (("moved", 5), ("confirmed", 1)):
            inbox.accept(
                parse_command(
                    {
                        "request_id": request_id,
                        "action": "manual_entry",
                        "strategy_id": "strategy-a",
                        "instrument_id": PAIR,
                        "side": "long",
                        "leverage": leverage,
                    }
                )
            )
        await execute_accepted(control, context)

        assert inbox.get("moved")["error"]["code"] == "leverage_fixed_by_strategy"
        assert inbox.get("confirmed")["status"] == "completed", inbox.get("confirmed")
        assert leverage_venue.changes == []
    finally:
        store.close()


async def test_the_operator_screen_finds_quotes_and_charts_any_instrument_and_keeps_a_watchlist(
    tmp_path,
):
    import pandas as pd

    (store, ledger, _, _, context, inbox, control, app, _, _) = await _anywhere_setup(tmp_path)
    try:
        venue = app._composition.venue
        venue.get_current_price = AsyncMock(return_value=2000.0)
        venue.get_price_precision = lambda _symbol: 2
        venue.get_min_order_quantity = lambda _symbol: 0.001
        venue.fetch_ohlcv = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "date": pd.to_datetime(["2026-10-14T00:00:00Z", "2026-10-14T01:00:00Z"]),
                    "open": [1.0, 2.0],
                    "high": [2.0, 3.0],
                    "low": [0.5, 1.5],
                    "close": [2.0, 2.5],
                    "volume": [10.0, 20.0],
                }
            )
        )
        market = app.manual_market()

        found = await market.search("eth", 10)
        assert [row["instrument_id"] for row in found] == [_ETH]
        assert found[0]["strategy_id"] is None
        (btc,) = await market.search("BTC", 10)
        assert btc["strategy_id"] == "strategy-a" and btc["strategy_leverage"] == 1
        # A settling contract is listed by the venue and not offered.
        assert await market.search("LUNA", 10) == []

        quote = await market.quote(_ETH)
        assert (quote["price"], quote["tradable"], quote["leverage_fixed_by"]) == (
            2000.0,
            True,
            None,
        )
        strategy_quote = await market.quote(PAIR)
        assert strategy_quote["leverage_fixed_by"] == "strategy"
        # The pair detail reads the same binding without the venue's quote.
        assert market.leverage(PAIR) == {
            "leverage": strategy_quote["leverage"],
            "fixed_by": "strategy",
        }
        assert market.leverage(_ETH) == {"leverage": quote["leverage"], "fixed_by": None}
        assert strategy_quote["strategy_positions"] == [
            {"strategy_id": "strategy-a", "side": "long", "amount": 1.0}
        ]

        candles = await market.candles(_ETH, "1h", 2)
        assert [c["close"] for c in candles] == [2.0, 2.5]
        assert candles[1]["time"] - candles[0]["time"] == 3600

        inbox.accept(
            parse_command(
                {"request_id": "w1", "action": "manual_watch", "instrument_id": _ETH, "watch": True}
            )
        )
        inbox.accept(
            parse_command(
                {
                    "request_id": "w2",
                    "action": "manual_watch",
                    "instrument_id": "LUNA/USDT:USDT",
                    "watch": True,
                }
            )
        )
        await execute_accepted(control, context)
        assert inbox.get("w1")["result"]["watchlist"] == [_ETH]
        assert inbox.get("w2")["error"]["code"] == "instrument_not_tradable"
        assert await store.get_kv("manual_watchlist") == [_ETH]
        assert app._manual_observation(context)["watchlist"] == [_ETH]
    finally:
        store.close()


async def test_a_share_venue_offers_the_operator_every_share_it_lists(tmp_path):
    from ohlryn.live.catalog import InstrumentCatalogEntry, InstrumentCatalogSnapshot

    (store, _, _, _, _, _, _, app, _, _) = await _anywhere_setup(tmp_path)
    try:
        # A share venue: ids are tickers, and its catalog lists shares, not perpetuals.
        app._composition.declarations = SimpleNamespace(
            margin_supported=False, instrument_id_grammar=STOCK_TICKER_ID
        )
        app._composition.strategies = ()
        app._composition.venue.get_instrument_catalog = lambda: (
            InstrumentCatalogSnapshot.from_entries(
                [
                    InstrumentCatalogEntry(
                        instrument_id=ticker,
                        venue_symbol=ticker,
                        quote="USD",
                        contract="spot",
                        status="trading",
                        settlement_currency="USD",
                        asset_class="equity",
                    )
                    for ticker in ("AAPL", "AAPU", "BRK/B", "TQQQ")
                ]
            )
        )
        market = app.manual_market()

        # 2026-10-15 live rehearsal: only the strategy's own two ETFs came back.
        assert [row["instrument_id"] for row in await market.search("aap", 10)] == [
            "AAPL",
            "AAPU",
        ]
        assert [row["instrument_id"] for row in await market.search("brkb", 10)] == ["BRK/B"]
        assert len(await market.search("", 2)) == 2
        assert app._manual_instrument_refusal("TQQQ") is None
        assert app._manual_instrument_refusal("NOPE") == "instrument_unknown_to_venue"
    finally:
        store.close()


async def test_the_manual_timer_holds_every_operator_level_against_the_venue(tmp_path):
    """No tick comes by any more: a level whose order was refused is retried on this timer."""

    store, ledger, _, coordinator, _, _, _, control = await setup_control(tmp_path)
    app = control.route.__self__
    exits = SimpleNamespace(
        instruments=lambda: [PAIR], cached=lambda _symbol: [], converge=AsyncMock()
    )
    app._manual_exits, app._ledger = exits, ledger
    app._coordinator, app._safety = coordinator, control.safety
    try:
        await app._run_manual(NOW, ())

        exits.converge.assert_awaited_once_with(PAIR)
        assert app._scheduler.timer_at(("manual",)) is not None
    finally:
        store.close()


async def test_a_difference_registered_to_a_strategy_is_what_that_strategy_holds(tmp_path):
    """Entered by hand for a strategy and booked to it: it plans from it, not buying it again."""

    account = [_venue_long(1.5)]
    store, ledger, _, coordinator, context, inbox, control, app = await _manual_setup(
        tmp_path, account
    )
    try:
        await app._reconcile_positions(coordinator, ledger, account)
        command = _adopt("adopt-strategy", "long", 0.5)
        inbox.accept({**command, "strategy_id": "strategy-a"})
        await execute_accepted(control, context)

        assert inbox.get("adopt-strategy")["status"] == "completed"
        assert ledger.position(PAIR, "strategy-a").current_amount == pytest.approx(1.5)
        assert ledger.manual_positions() == ()
        assert PAIR not in app._position_mismatch_symbols
        assert app._state_notifier.sent[-1][1] == (
            "📝 BTC/USDT:USDT: registered 0.5 as strategy strategy-a's holding (now 1.5). "
            "No order was sent; the strategy plans from it"
        )
    finally:
        store.close()


@pytest.mark.parametrize(
    ("strategy_id", "instruments", "code"),
    [
        ("nobody", (PAIR,), "strategy_missing_or_ambiguous"),
        ("strategy-a", ("ETH/USDT:USDT",), "instrument_not_traded_by_strategy"),
    ],
)
async def test_a_difference_is_registered_only_to_a_strategy_that_trades_it(
    tmp_path, strategy_id, instruments, code
):
    account = [_venue_long(1.5)]
    store, ledger, _, _, context, inbox, control, app = await _manual_setup(tmp_path, account)
    try:
        app._composition.strategies[0].instrument_ids = instruments
        inbox.accept({**_adopt("adopt", "long", 0.5), "strategy_id": strategy_id})
        await execute_accepted(control, context)

        assert inbox.get("adopt")["error"]["code"] == code
        assert ledger.position(PAIR, "strategy-a").current_amount == pytest.approx(1.0)
        assert ledger.manual_positions() == ()
    finally:
        store.close()


async def test_manual_market_registers_chart_reads_without_changing_legacy_candles(tmp_path):
    store, _, _, _, _, _, _, app, _, _ = await _anywhere_setup(tmp_path)
    try:
        venue = app._composition.venue
        venue.fetch_chart_candles = AsyncMock(
            return_value={"candles": [], "has_more": False, "boundary_reason": "fixture_start"}
        )
        market = app.manual_market()
        capabilities = await market.chart.capabilities(PAIR)
        assert len(capabilities["indicators"]) == 102
        assert next(tf for tf in capabilities["timeframes"] if tf["id"] == "1M")["supported"]
        await market.chart.candles(PAIR, "1M", before=1800000000)
        venue.fetch_chart_candles.assert_awaited_once_with(PAIR, "1M", limit=300, before=1800000000)
        assert app.manual_market().chart is market.chart
    finally:
        store.close()
