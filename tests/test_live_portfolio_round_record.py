"""What a rebalance round stores about its start, read back from the stored result."""

from dataclasses import replace

import test_live_portfolio
from _live_driver_fixtures import candles
from test_live_portfolio import LimitOnlyVenue, PortfolioStrategy, PortfolioVenue, Run, limit_run

from ohlryn.live import OrderStatus
from ohlryn.models.trade import PositionSide
from ohlryn.strategy.portfolio import PortfolioRequest, PortfolioWeight

LONGS = tuple(f"L{i}/USDT:USDT" for i in range(5))
SHORTS = tuple(f"S{i}/USDT:USDT" for i in range(8))
#: Under the venue minimum at the start: their share stays in cash.
TOO_SMALL = (LONGS[4], SHORTS[7])


class FiveEightPortfolio(PortfolioStrategy):
    def portfolio_request(self, current_time, instrument_ids):
        return PortfolioRequest(
            signal_at=candles().index[-2].to_pydatetime(),
            revision="revision-5-8",
            data_fingerprint="data-1",
            data_through=candles().index[-1].to_pydatetime(),
            long_count=5,
            short_count=8,
            deadband=0.05,
        )

    async def portfolio_weights(self, request, instrument_ids):
        return tuple(PortfolioWeight(p, PositionSide.LONG, 0.1) for p in LONGS) + tuple(
            PortfolioWeight(p, PositionSide.SHORT, 0.0625) for p in SHORTS
        )


class MinimumVenue(PortfolioVenue):
    def get_min_notional_value(self, symbol):
        return 1000.0 if symbol in TOO_SMALL else None


async def stored_result(run):
    state = run.driver._portfolio.state
    return await run.store.get_kv(f"portfolio.result:portfolio:{state['target_id']}")


async def answer(run, intent, status, filled):
    order = run.venue.orders[intent.client_order_id]
    if filled > order.exec_qty:
        run.venue._apply_fill(intent.symbol, intent.side, filled - order.exec_qty, 100)
    await run.coordinator.on_exchange_update(
        replace(order, status=status, exec_qty=filled, avg_price=100, exec_quote=100 * filled)
    )
    run.venue.orders[intent.client_order_id] = replace(order, status=status, exec_qty=filled)


async def test_the_start_of_a_five_long_eight_short_round_survives_fills_and_restart(monkeypatch):
    monkeypatch.setattr(test_live_portfolio, "PAIRS", LONGS + SHORTS)
    run = Run(MinimumVenue(defer_fills=True), strategy_type=FiveEightPortfolio)
    await run.seed(LONGS[0], 1.0)
    await run.start()
    for _ in range(3):
        if run.commands:
            break
        await run.tick()
    opens = {intent.symbol: intent for intent in run.commands}
    assert set(opens) == set(LONGS[1:4] + SHORTS[:7])

    stored = await stored_result(run)
    slots = stored["slots"]
    assert sorted(slots) == sorted(LONGS + SHORTS)
    assert slots[LONGS[0]]["held"] == 1.0
    assert all(slots[p]["held"] == 0.0 for p in LONGS[1:] + SHORTS)
    assert all((s["price"], s["leverage"]) == (100.0, 1.0) for s in slots.values())
    # The first sized quantity is what was sent; the two under the minimum get none.
    assert {p: s["sized"] for p, s in slots.items() if p in opens} == {
        p: i.amount for p, i in opens.items()
    }
    assert [slots[p]["sized"] for p in TOO_SMALL] == [0.0, 0.0]
    assert stored["adjustments"] == dict.fromkeys(TOO_SMALL, "below_minimum")

    partial, rejected = opens[LONGS[1]], opens[SHORTS[0]]
    await answer(run, partial, OrderStatus.PARTIALLY_FILLED, 0.5)
    await answer(run, partial, OrderStatus.CANCELED, 1.0)
    await answer(run, rejected, OrderStatus.REJECTED, 0.0)
    for intent in opens.values():
        if intent not in (partial, rejected):
            await answer(run, intent, OrderStatus.FILLED, intent.amount)
    await run.tick()
    await run.start()
    await run.tick()
    after = await stored_result(run)
    assert after["target_id"] == stored["target_id"]
    assert (after["slots"], after["adjustments"]) == (slots, stored["adjustments"])


async def test_a_round_stored_before_the_start_was_recorded_still_restores_and_completes():
    run = Run(PortfolioVenue(defer_fills=True))
    await run.start()
    await run.tick()
    await run.tick()
    rebalancer = run.driver._portfolio
    stored = await run.store.get_kv(rebalancer._key)
    legacy = {k: v for k, v in stored.items() if k not in ("slots", "adjustments")}
    await run.store.set_kv(rebalancer._key, legacy)
    await run.start()
    for intent in list(run.commands):
        await answer(run, intent, OrderStatus.FILLED, intent.amount)
    for _ in range(5):
        await run.tick()
    state = run.driver._portfolio.state
    assert state["status"] == "COMPLETE"
    assert "slots" not in state and "adjustments" not in state
    assert len(run.commands) == 10


async def test_a_funding_cut_keeps_the_first_sized_quantities_and_names_its_reason():
    run = limit_run(LimitOnlyVenue())
    run.venue.equity = run.venue.margin_ceiling = 2001 / 0.95
    await run.seed(test_live_portfolio.PAIRS[0], 5)
    await run.start()
    await run.tick()
    run.venue.margin_ceiling = 1203
    for _ in range(8):
        await run.tick()
    stored = await stored_result(run)
    first, second = test_live_portfolio.PAIRS[:2]
    assert stored["amounts"] == {first: 7, second: 4}
    assert (stored["slots"][first]["sized"], stored["slots"][second]["sized"]) == (9, 9)
    assert stored["slots"][first]["held"] == 5
    assert stored["adjustments"] == dict.fromkeys((first, second), "funding_shortfall")


async def test_a_slot_falling_under_its_minimum_before_it_opens_keeps_its_first_size():
    pairs = test_live_portfolio.PAIRS

    class Moving(PortfolioVenue):
        moved: dict = {}

        def get_min_notional_value(self, symbol):
            return 100.0 if symbol == pairs[0] else None

        async def get_current_price(self, symbol):
            return self.moved.get(symbol, await super().get_current_price(symbol))

    run = Run(Moving())
    await run.start()
    await run.tick()
    state = run.driver._portfolio.state
    # Sized at 100 (1.9 units, 190 of notional) and not yet sent.
    assert (state["phase"], run.commands) == ("SYNC", [])
    # Only after sizing does the price put 1.9 units under the 100 minimum.
    run.venue.moved = {pairs[0]: 50.0}
    for _ in range(5):
        await run.tick()
    stored = await stored_result(run)
    assert (stored["slots"][pairs[0]]["sized"], stored["slots"][pairs[0]]["price"]) == (1.9, 100.0)
    assert stored["skipped_minimum"] == {pairs[0]: None}
    assert stored["adjustments"] == {pairs[0]: "below_minimum_at_open"}
    # The rest of the target still goes out, and completes without it.
    assert sorted(c.symbol for c in run.commands) == sorted(pairs[1:])
    assert stored["status"] == "COMPLETE"
