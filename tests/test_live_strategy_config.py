"""What a strategy config has to say, and what the driver will not run.

Two refusal surfaces meet here. One is the document: a Shared Strategy config
is closed, exactly versioned, and has to state a live mode before a live run
can be assembled from it. The other is the strategy: a callback this release
cannot drive live is named before the run starts rather than dropped during it.

Both are refusals rather than warnings for the same reason. A live run that
reported success while a field went unread, or while a stop loss never
executed, would be reporting it about something other than what was asked for.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from _bot_configs import with_strategy, write_bot
from _live_driver_fixtures import PAIR, TIMEFRAME, CrossoverStrategy

from ohlryn.application.live import (
    LiveStrategyDriver,
    StrategyDataRequirements,
    undriven_callbacks,
)
from ohlryn.application.live.config import load_live_run_config
from ohlryn.application.live.errors import LiveConfigError
from ohlryn.strategy.capabilities import UnavailableCapabilityError


def _requirements() -> StrategyDataRequirements:
    return StrategyDataRequirements(
        primary_timeframe=TIMEFRAME,
        required_history_bars=64,
    )


def _driver(strategy_type: type) -> LiveStrategyDriver:
    return LiveStrategyDriver(
        strategy_id="crossover",
        strategy_type=strategy_type,
        params={},
        instrument_ids=(PAIR,),
        requirements=_requirements(),
        capital_weight=1000.0,
    )


_CROSSOVER_SOURCE = """
from ohlryn.strategy import IStrategy


class Crossover(IStrategy):
    async def calculate_indicators(self, pair, dataframe):
        return dataframe.copy()

    async def calculate_entry_trend(self, pair, dataframe):
        return dataframe.copy()

    async def calculate_exit_trend(self, pair, dataframe):
        return dataframe.copy()
"""


def _resolved(tmp_path: Path, **changes: Any):
    """One strategy, resolved out of a bot document that states these fields.

    Written to its own workspace because a class is found by name in one, which
    is how a backtest has always found it and now how a live run does too.
    """

    workspace = tmp_path / "workspace"
    (workspace / "strategies").mkdir(parents=True, exist_ok=True)
    (workspace / "strategies" / "crossover.py").write_text(_CROSSOVER_SOURCE, encoding="utf-8")
    document = with_strategy(class_name="Crossover", **changes)
    document["workspace"] = {"source": "external", "path": str(workspace)}
    return load_live_run_config(write_bot(tmp_path, document)).strategies[0]


def test_a_strategy_the_driver_runs_whole_is_not_refused() -> None:
    """The refusal has to be about the strategy, not about having one."""

    assert undriven_callbacks(CrossoverStrategy) == ()
    assert _driver(CrossoverStrategy).strategy_id == "crossover"


def test_a_declared_parameter_schedule_is_driven_rather_than_refused() -> None:
    """Declaring one is no longer a reason to be turned away at the door.

    What the backtest does with a schedule -- precompute an analyzed frame per
    interval and swap between them -- is not what a live run needs, and reading
    the refusal as "this driver cannot honour a schedule" confused the
    optimisation with the contract.
    """

    declaring = type(
        "Scheduled",
        (CrossoverStrategy,),
        {
            "param_schedule": [
                {
                    "start": "2026-01-01T00:00:00Z",
                    "end": "2026-06-01T00:00:00Z",
                    "params": {"fast": 3},
                }
            ]
        },
    )

    assert undriven_callbacks(declaring) == ()
    assert _driver(declaring).strategy_id == "crossover"


def test_a_parameter_the_strategy_does_not_declare_is_refused() -> None:
    """A misspelled parameter would otherwise run the default and say nothing."""

    with pytest.raises(LiveConfigError, match="lookbak"):
        LiveStrategyDriver(
            strategy_id="crossover",
            strategy_type=CrossoverStrategy,
            params={"lookbak": 5},
            instrument_ids=(PAIR,),
            requirements=_requirements(),
            capital_weight=1000.0,
        )


def test_a_callback_assigned_in_the_constructor_is_the_same_declaration() -> None:
    """The class does not show it, and the strategy does it anyway.

    A strategy binding an undriven callback onto ``self`` would slip past a
    check that only reads the class, and then run live with a grid ladder the
    driver never fills.
    """

    class Assigning(CrossoverStrategy):
        def __init__(self, **keywords: Any) -> None:
            super().__init__(**keywords)
            self.apply_filters = self._spec  # type: ignore[attr-defined]

        async def _spec(self, *arguments: Any, **keywords: Any) -> Any:
            return None

    assert undriven_callbacks(Assigning) == ()
    with pytest.raises(UnavailableCapabilityError, match="strategy.filters"):
        _driver(Assigning)


def test_one_instrument_being_decided_does_not_hide_another_instruments_position() -> None:
    """A strategy sizing one leg against another must not read the other as flat."""

    from ohlryn.application.live.driven_services import DriverTradeExecutor

    executor = DriverTradeExecutor(1_000.0)
    first, second = object(), object()

    executor.observe("A/USDT", first)  # type: ignore[arg-type]
    executor.observe("B/USDT", second)  # type: ignore[arg-type]

    assert executor.has_position("A/USDT")
    assert executor.has_position("B/USDT")

    executor.observe("A/USDT", None)

    assert not executor.has_position("A/USDT")
    assert executor.has_position("B/USDT")


def test_a_mark_a_later_tick_fails_to_refresh_is_not_dropped() -> None:
    """A pair whose price read fails this tick keeps its last known mark.

    ``mark`` is called with only what a tick managed to read, not the whole
    of what is held, so it has to merge into the snapshot rather than replace
    it -- otherwise a single failed read would zero that pair's unrealized
    profit out of equity instead of leaving it at its last known value.
    """

    from datetime import UTC, datetime

    from ohlryn.application.live.driven_services import DriverTradeExecutor
    from ohlryn.models.trade import PositionSide, Trade

    executor = DriverTradeExecutor(1_000.0)
    trade = Trade(
        pair="A/USDT",
        entry_date=datetime(2024, 1, 1, tzinfo=UTC),
        entry_price=100.0,
        side=PositionSide.LONG,
        stake_amount=100.0,
        amount=1.0,
        leverage=1,
        current_amount=1.0,
        strategy_id="s",
    )
    executor.observe("A/USDT", trade)

    executor.mark({"A/USDT": 110.0})
    assert executor.get_equity() == pytest.approx(1_000.0 + 10.0)

    executor.mark({})  # this tick's read of A/USDT failed
    assert executor.get_equity() == pytest.approx(1_000.0 + 10.0)


def test_a_strategy_cannot_read_candles_before_the_run_has_a_venue() -> None:
    """The refusal says what happened, rather than an AttributeError on None."""

    class Reading(CrossoverStrategy):
        def __init__(self, **keywords: Any) -> None:
            super().__init__(**keywords)
            self.dp.load_ohlcv_data("BTC/USDT:USDT", "1h")

    with pytest.raises(LiveConfigError, match="bound when the run starts"):
        _driver(Reading)


def test_every_callback_the_contract_has_is_either_driven_or_refused() -> None:
    """No callback may be neither, because neither is where a silent drop lives.

    A callback added to the contract and to nothing else would be inherited by
    every driven strategy, never asked, and never refused -- and this is the
    check that turns adding one into a decision someone has to make.
    """

    import inspect

    from ohlryn.application.live.driven_capabilities import (
        DRIVEN_CALLBACKS,
        UNDRIVEN_DECLARATIONS,
    )
    from ohlryn.strategy import IStrategy

    # Placement over the ladder a strategy declares, not over a strategy: the
    # engine calls this and the strategy answers `grid_entries` beneath it.
    plumbing = {"get_grid_entries_cache"}

    callbacks = {
        name
        for name, member in inspect.getmembers(IStrategy, inspect.iscoroutinefunction)
        if not name.startswith("_")
    }
    # Identity and admission are synchronous; weights may use services.
    for name in ("portfolio_request", "portfolio_rebalance_due"):
        assert inspect.isfunction(getattr(IStrategy, name))
        callbacks.add(name)
    accounted = set(DRIVEN_CALLBACKS) | set(UNDRIVEN_DECLARATIONS) | plumbing

    assert callbacks - accounted == set()
    assert set(DRIVEN_CALLBACKS).isdisjoint(UNDRIVEN_DECLARATIONS)
    assert set(DRIVEN_CALLBACKS) <= callbacks
    # Nothing is left on either half. The matrix is kept rather than deleted:
    # that it is empty is the fact worth reading, and the shape has to exist
    # for the next thing this driver cannot do to be stated in it.
    assert set(UNDRIVEN_DECLARATIONS) == set()


def test_instruments_are_walked_in_the_order_the_backtest_walks_them() -> None:
    """Both modes visit a strategy's instruments in the same order.

    The backtest sorts its pairs. A strategy carrying state from one instrument
    to the next would otherwise behave one way in research and another live,
    for a reason nothing in the strategy would explain.
    """

    driver = LiveStrategyDriver(
        strategy_id="crossover",
        strategy_type=CrossoverStrategy,
        params={},
        instrument_ids=("ZZZ/USDT:USDT", "AAA/USDT:USDT"),
        requirements=_requirements(),
        capital_weight=1000.0,
    )

    assert driver._instrument_ids == ("AAA/USDT:USDT", "ZZZ/USDT:USDT")


def test_a_stake_computed_off_a_frame_column_sizes_an_order() -> None:
    """A numpy scalar is what a strategy sizing from its own indicators returns.

    Only float64 subclasses float, so a gate spelled `(int, float)` drops an
    int64 or a float32 stake and the entry disappears with no diagnostic.
    """

    import numpy as np

    from ohlryn.application.live.driver import _entry_amount

    for stake in (np.int64(100), np.float32(100.0), np.float64(100.0), 100, 100.0):
        assert _entry_amount(stake, price=50.0, leverage=1.0) == 2.0

    for refused in (None, True, "100", float("nan"), float("inf"), 0, -1.0):
        assert _entry_amount(refused, price=50.0, leverage=1.0) is None


def test_a_strategy_id_that_would_make_two_decisions_spell_one_id_is_refused() -> None:
    """The client order id joins on ':', so one inside a part is ambiguous."""

    with pytest.raises(LiveConfigError, match="must not contain"):
        LiveStrategyDriver(
            strategy_id="team:crossover",
            strategy_type=CrossoverStrategy,
            params={},
            instrument_ids=(PAIR,),
            requirements=_requirements(),
            capital_weight=1000.0,
        )


# ---- the rules both modes read -------------------------------------------


def test_a_row_asking_both_ways_offers_long_first() -> None:
    """Something has to decide which side is looked at first, and both modes
    have to decide it the same way."""

    from ohlryn.models.trade import PositionSide
    from ohlryn.strategy import entry_signals

    both = entry_signals(enter_long=True, enter_short=True, can_short=True)

    assert both == (PositionSide.LONG, PositionSide.SHORT)
    assert entry_signals(enter_long=False, enter_short=True, can_short=True) == (
        PositionSide.SHORT,
    )
    assert entry_signals(enter_long=True, enter_short=False, can_short=True) == (PositionSide.LONG,)
    assert entry_signals(enter_long=False, enter_short=False, can_short=True) == ()


def test_a_strategy_that_cannot_short_is_not_shorted_by_its_own_signal() -> None:
    """`can_short` is the strategy's own statement about what it may hold.

    A row carrying a short signal from a strategy that declares it cannot short
    is a strategy whose exit column was written into the wrong place, and
    entering it would open a position it never asked to be able to hold.
    """

    from ohlryn.models.trade import PositionSide
    from ohlryn.strategy import entry_signals

    assert entry_signals(enter_long=False, enter_short=True, can_short=False) == ()
    assert entry_signals(enter_long=True, enter_short=True, can_short=False) == (PositionSide.LONG,)


def test_exit_profit_only_withholds_a_signalled_exit_from_a_losing_position() -> None:
    """And only a signalled one: `custom_exit` is asked separately and is not gated."""

    from ohlryn.models.trade import PositionSide
    from ohlryn.strategy import wants_signal_exit

    def asked(**changes: Any) -> bool:
        arguments: dict[str, Any] = {
            "exit_long": True,
            "exit_short": False,
            "side": PositionSide.LONG,
            "exit_profit_only": True,
            "unrealized_pnl": -1.0,
        }
        arguments.update(changes)
        return wants_signal_exit(**arguments)

    assert not asked()
    assert asked(unrealized_pnl=1.0)
    assert asked(exit_profit_only=False)
    # The flag that applies is the one for the side actually held.
    assert not asked(side=PositionSide.SHORT, unrealized_pnl=1.0)
    assert asked(side=PositionSide.SHORT, exit_short=True, unrealized_pnl=1.0)


def test_a_strategy_declares_the_sessions_it_trades_in(tmp_path: Path) -> None:
    """The calendar is a requirement both modes read, like margin and execution.

    A backtest resolves its profile's calendar and filters candles into it. The
    live side had no field for one, so it decided on every candle its venue
    published -- which is the same answer for a perpetual and a different one
    for anything with a session.
    """

    from ohlryn.calendar import CalendarId

    assert _resolved(tmp_path).calendar.id is (CalendarId.ALWAYS_OPEN)

    session_bound = _resolved(tmp_path, calendar="cme_globex")

    assert session_bound.calendar.id is CalendarId.CME_GLOBEX


def test_a_calendar_this_engine_does_not_ship_is_refused_while_it_is_read(
    tmp_path: Path,
) -> None:
    """A name nothing resolves would otherwise become a run around the clock."""

    with pytest.raises(LiveConfigError, match="calendar cannot be resolved"):
        _resolved(tmp_path, calendar="tokyo_lunch")


def test_a_calendar_closed_at_every_decision_is_refused_as_its_backtest_refuses_it(
    tmp_path: Path,
) -> None:
    """A perpetual's daily candle opens at 00:00 UTC, outside regular hours.

    Live would not stay idle: it holds each decision for the next open and
    trades the 24-hour candle there, which no backtest of the document ran.
    """

    with pytest.raises(LiveConfigError, match="its 1d candles open at 00:00 UTC"):
        _resolved(tmp_path, calendar="nyse_rth", timeframe="1d")


def test_a_stock_daily_strategy_decides_at_the_session_open_it_is_moved_to(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    (workspace / "strategies").mkdir(parents=True)
    (workspace / "strategies" / "crossover.py").write_text(_CROSSOVER_SOURCE, encoding="utf-8")
    document = with_strategy(class_name="Crossover", calendar="nyse_rth", timeframe="1d")
    document["workspace"] = {"source": "external", "path": str(workspace)}
    document["venue"]["market"] = "stock"

    [strategy] = load_live_run_config(write_bot(tmp_path, document)).strategies

    assert strategy.calendar.id.value == "nyse_rth"


@pytest.mark.parametrize("placement", ["local", "venue"])
@pytest.mark.parametrize("field", ["stop_loss", "take_profit"])
def test_where_protection_is_enforced_is_stated_by_the_strategy_config(
    tmp_path: Path, placement: str, field: str
) -> None:
    """A live-only question, because a backtest has no venue to rest an order at."""

    resolved = _resolved(tmp_path, **{field: placement})
    assert getattr(resolved, f"{field}_placement") == placement
    # The two are independent: stating one leaves the other where it was.
    other = "take_profit" if field == "stop_loss" else "stop_loss"
    assert getattr(resolved, f"{other}_placement") == "local"


def test_an_unstated_placement_is_the_one_the_backtest_does(tmp_path: Path) -> None:
    """Defaulting anywhere else would make the two modes disagree by omission."""

    resolved = _resolved(tmp_path)

    assert resolved.stop_loss_placement == "local"
    assert resolved.take_profit_placement == "local"


def test_a_stop_placement_this_engine_does_not_have_is_refused(tmp_path: Path) -> None:
    with pytest.raises(LiveConfigError, match="stop_loss must be one of"):
        _resolved(tmp_path, stop_loss="exchange")


def test_a_declared_entry_lead_is_read_as_seconds(tmp_path: Path) -> None:
    shared = _resolved(tmp_path, entry_lead_seconds=10)

    assert shared.entry_lead_seconds == pytest.approx(10.0)


def test_a_config_that_asks_for_nothing_decides_on_closed_candles(tmp_path: Path) -> None:
    # The default, and the behaviour of every run written before this existed.
    assert _resolved(tmp_path).entry_lead_seconds == 0.0


@pytest.mark.parametrize(
    "lead, message",
    [
        pytest.param(3600, "barely started", id="a whole candle"),
        pytest.param(7200, "barely started", id="longer than a candle"),
        pytest.param(-1, "must not be negative", id="negative"),
        pytest.param("10", "must be a number", id="text"),
        pytest.param(True, "must be a number", id="boolean"),
    ],
)
def test_an_entry_lead_that_cannot_mean_anything_is_refused(
    tmp_path: Path, lead: Any, message: str
) -> None:
    """A lead as long as the candle is a different strategy, not an early fill.

    Deciding at the start of a candle on that same candle is deciding on one
    bar of data that has barely been written -- which is a thing somebody might
    want, and is not the thing this field is for. It is refused by name rather
    than clamped, so nobody finds out from the fills.
    """

    with pytest.raises(LiveConfigError, match=message):
        _resolved(tmp_path, entry_lead_seconds=lead)


def test_the_manual_owner_is_not_a_strategy_id_a_config_may_declare(tmp_path: Path) -> None:
    """An operator's own holdings are kept under it; a strategy there would share them."""

    with pytest.raises(LiveConfigError, match="reserved for the operator's manual holdings"):
        _resolved(tmp_path, id="manual")


@pytest.mark.parametrize(
    "changes",
    [
        {"calendar": "nyse_rth", "timeframe": "1d", "session_bars_from": "30m"},
        {
            "calendar": "nyse_rth",
            "timeframe": "1d",
            "session_bars_from": "30m",
            "after_close_fill": "immediate",
        },
        {"calendar": "cme_globex", "after_close_fill": "immediate"},
    ],
)
def test_session_candles_and_fills_after_the_close_run_live(tmp_path, changes) -> None:
    resolved = _resolved(tmp_path, **changes)
    assert resolved.requirements.session_bars_from == changes.get("session_bars_from")
    assert resolved.requirements.after_close_fill == changes.get(
        "after_close_fill", "next_session_open"
    )


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"calendar": "us_rth", "timeframe": "1d", "session_bars_from": "30m"}, "needs nyse_rth"),
        (
            {"calendar": "nyse_rth", "timeframe": "1d", "session_bars_from": "1h"},
            "does not split the NYSE session",
        ),
        ({"calendar": "nyse_rth", "timeframe": "1h"}, "session edge at 09:30"),
    ],
)
def test_live_refuses_the_session_candles_a_backtest_refuses(tmp_path, changes, message) -> None:
    with pytest.raises(LiveConfigError, match=message):
        _resolved(tmp_path, **changes)


def test_a_session_candle_filled_at_the_next_open_is_not_entered_early(tmp_path) -> None:
    # Its backtest fills at the next session's open; a lead fills the evening
    # before and holds a night no backtest held.
    session = {"calendar": "nyse_rth", "timeframe": "1d", "session_bars_from": "30m"}
    with pytest.raises(LiveConfigError, match='after_close_fill: "immediate"'):
        _resolved(tmp_path, entry_lead_seconds=5, **session)

    entered_at_the_close = _resolved(
        tmp_path, entry_lead_seconds=5, after_close_fill="immediate", **session
    )
    assert entered_at_the_close.entry_lead_seconds == pytest.approx(5.0)
