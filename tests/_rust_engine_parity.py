"""Scenarios the Rust candle loop must reproduce from the Python engine.

The Rust crate in ``crates/ohlryn-engine`` mirrors the Python candle loop. What
keeps the two from drifting apart is a fixture both sides read: this module runs
each scenario through the Python engine and records the trades, every fill
with the costs it was charged, every funding settlement and every equity bar;
the crate's ``python_parity`` test replays the same candles through
a Rust strategy with the same rules and must land on the same records.

The fixture also carries warm-up budget cases: a timeframe, the informative
timeframes read beside it and a ``required_history_bars`` setting, with the
per-timeframe budget and the earliest candle the Python engine loads for them.
``Backtester::history_start`` in the crate must name the same candle.

The fixture is only a guard if it is current. ``test_rust_engine_parity``
reruns these scenarios and compares them with the file, so a change to the
Python loop that moves a result fails there until the fixture is rewritten --
and a rewritten fixture fails ``cargo test`` until the Rust loop agrees.

The strategy reads its signals from the scenario rather than computing them.
The fixture is about the loop -- event order, fills, costs, sizing -- and a
signal both sides are handed cannot differ between them. Everything the
strategy does decide (stake, leverage, stops, targets, additions, ranking) is a
fixed rule written the same way in ``crates/ohlryn-engine/tests/python_parity.rs``.

A run may instead hold a portfolio target. Its strategy decides each cycle from
the closes it is shown, by a rule both sides write the same way, and the loop's
portfolio stage walks the account to that target -- sizing, lot steps and
minimums (the scenario's instruments), closes, resizes and the transaction's
budget are what those scenarios hold the Rust stage to.

Rewrite the fixture with ``uv run python -m tests._rust_engine_parity``.
"""

from __future__ import annotations

import ast
import bisect
import json
import random
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, cast

import pandas as pd

from ohlryn.backtest.engine import Backtester, StrategyRun
from ohlryn.backtest.engine.candle_cache import AFTER_CLOSE
from ohlryn.backtest.engine.data import HistoricalDataSource, strategy_calendar_frame
from ohlryn.backtest.engine.loop import _after_close_fills, _runtime_candle_frame
from ohlryn.backtest.engine.market import MarketType
from ohlryn.backtest.engine.positions import _proportional_component
from ohlryn.backtest.engine.sessions import instant_runs, order_windows
from ohlryn.backtest.spec import CostModelSpec, FundingCostSpec, InstrumentSpec, InstrumentType
from ohlryn.calendar import get_calendar
from ohlryn.data.pipeline import session_candles
from ohlryn.models.trade import (
    GridEntry,
    PositionSide,
    StopLossTakeProfitContext,
    TakeProfitRequest,
)
from ohlryn.strategy import (
    IntervalSchedule,
    IStrategy,
    PortfolioData,
    PortfolioStrategy,
    PortfolioWeight,
    ScheduleEffect,
    TargetDecision,
    merge_informative_pair,
)
from ohlryn.warmup import resolve_warmup_budget

FIXTURE_PATH = (
    Path(__file__).resolve().parents[1]
    / "crates"
    / "ohlryn-engine"
    / "tests"
    / "fixtures"
    / "python_parity.json"
)
FIXTURE_VERSION = 8

_EPOCH = datetime(2026, 1, 1, tzinfo=UTC)
_TIMEFRAME = "1h"
_TIMEFRAME_STEPS = {
    "15m": timedelta(minutes=15),
    "30m": timedelta(minutes=30),
    "1h": timedelta(hours=1),
    "2h": timedelta(hours=2),
    "4h": timedelta(hours=4),
    "1d": timedelta(days=1),
}
_VENUE = "example-venue"
_STRATEGY_ID = "parity"
_SIGNALS = ("enter_long", "enter_short", "exit_long", "exit_short")

# Closed trades keep whatever the engine last held in these two, and the two
# engines leave different residue there. Profit and cost fields already cover a
# closed trade, so these are compared only while a trade is open.
OPEN_ONLY_TRADE_FIELDS = frozenset({"current_amount", "current_stake_amount"})
TRADE_FIELDS = (
    "pair",
    "strategy_id",
    "side",
    "entry_date",
    "exit_date",
    "entry_price",
    "exit_price",
    "stake_amount",
    "amount",
    "current_amount",
    "current_stake_amount",
    "current_average_price",
    "initial_stop_loss",
    "pnl",
    "pnl_pct",
    "fees",
    "slippage",
    "funding_fee",
    "is_open",
    "nr_of_successful_entries",
    "exit_tag",
)
EQUITY_FIELDS = ("equity", "capital", "min_equity")
# One record per fill across the run, in the order the engine numbered them. These
# are what the canonical order and cost datasets are projected from.
ORDER_FIELDS = (
    "order_id",
    "pair",
    "effect",
    "timestamp",
    "requested_price",
    "fill_price",
    "amount",
    "fees",
    "slippage",
    "realized_pnl",
)
FUNDING_FIELDS = ("timestamp", "pair", "strategy_id", "amount")


@dataclass(frozen=True)
class StrategyRules:
    """The decisions the parity strategy makes, identical on both sides.

    Prices are fractions of the entry price; the addition threshold is compared
    with ``Trade.calculate_unrealized_pnl_pct`` at the candle open.
    """

    leverage: int
    stake_fraction: float
    stop_fraction: float
    trailing_fraction: float | None
    take_profit_fraction: float | None
    add_below_profit: float | None = None
    add_stake: float = 0.0
    # An addition sized as this fraction of ``get_capital`` instead of
    # ``add_stake``, the account's marked equity when ``add_capital_unrealized``.
    add_capital_fraction: float | None = None
    add_capital_unrealized: bool = False
    max_additions: int | None = None
    max_open_trades: int | None = None
    # A target that takes this fraction of the position instead of all of it.
    take_profit_percent: float | None = None
    # A partial close moves the stop this fraction beyond the entry fill.
    partial_stop_fraction: float | None = None
    # Entries read the drawn entry signal this many candles late. A schedule
    # may move it, which recomputes the strategy's analyzed frame.
    signal_lag: int = 0
    # Resting long levels at these fractions below the previous candle's
    # close; a fresh position is sized like a signalled entry, and every later
    # level adds ``grid_stake``.
    grid_fractions: tuple[float, ...] = ()
    grid_stake: float = 0.0
    # Longs enter only while the informative candle merged onto the candle rose
    # (its close over its open), shorts only while it fell.
    informative: str | None = None
    # The stake scales by the close over the open of the last candle the
    # strategy sees closed when it enters -- read through its data view.
    stake_by_bar: bool = False
    # ``custom_exit`` closes a position whose unrealized profit at the rate it
    # is asked at is over this fraction.
    exit_above_profit: float | None = None
    # Asked again, the target moves to this fraction beyond the rate it is
    # asked at.
    moving_take_profit_fraction: float | None = None


@dataclass(frozen=True)
class PortfolioRules:
    """The decisions a portfolio parity strategy makes, identical on both sides.

    Cycles are ``interval_hours`` apart from ``anchor_hours`` past the epoch and
    counted from that anchor. A cycle listed as unavailable, kept or in cash
    answers that way; any other ranks its pairs by the move from the first to
    the last close it is shown, longs the best ``long_count`` and shorts the
    worst ``short_count``, each weighted ``1 + 10 * |move|`` within the
    invested ``1 - cash_weight``. With ``declare_slots`` the strategy also
    declares those counts, and a target must fill them exactly. A fresh slot's
    stop sits ``stop_fraction`` from its fill.
    """

    leverage: int
    interval_hours: int
    anchor_hours: int
    history_bars: int
    min_history_bars: int
    long_count: int
    short_count: int
    cash_weight: float
    stop_fraction: float | None = None
    unavailable_cycles: tuple[int, ...] = ()
    keep_cycles: tuple[int, ...] = ()
    cash_cycles: tuple[int, ...] = ()
    declare_slots: bool = True
    capital_basis: str = "account_equity"
    limit_ceiling_bps: float | None = None


@dataclass(frozen=True)
class Run:
    """One strategy of a scenario: its id, timeframe, pairs and rules."""

    strategy_id: str
    timeframe: str
    pairs: tuple[str, ...]
    rules: StrategyRules
    capital_weight: float = 1.0
    # (commission, slippage, funding) for this strategy alone; the run's
    # rates apply when unset.
    costs: tuple[float, float, bool] | None = None
    # A portfolio target in place of the signal rules.
    portfolio: PortfolioRules | None = None
    # (start hour, end hour, parameters): half-open windows from the epoch in
    # which the schedule moves ``stake_fraction`` and ``signal_lag``.
    schedule: tuple[tuple[int, int, dict[str, Any]], ...] = ()
    # The calendar the strategy reads candles and decides in, and where its
    # stop and target rest. A 24-hour pair is still priced around the clock.
    calendar: str | None = None
    stop_loss_placement: str = "local"
    take_profit_placement: str = "local"
    # When a decision on a session's last candle fills.
    after_close_fill: str = "next_session_open"
    # The finer timeframe its daily candles are built from, one per session.
    session_bars_from: str | None = None


@dataclass(frozen=True)
class Scenario:
    name: str
    description: str
    rules: StrategyRules
    pairs: tuple[str, ...]
    candles: int
    seed: int
    margin_mode: str
    commission_rate: float
    slippage_rate: float
    apply_funding_fee: bool
    signal_probability: float
    initial_capital: float = 10_000.0
    maintenance_margin_rate: float = 0.01
    # (pair, candle index, extreme as a fraction of the open): a candle forced
    # to reach far from its open -- below it when the fraction is under one,
    # above it otherwise -- with a fresh position open against the move, for
    # scenarios about what resolves first.
    shocks: tuple[tuple[str, int, float], ...] = field(default_factory=tuple)
    # The finest timeframe, which ``candles`` counts. A coarser timeframe a run
    # trades is aggregated from it, so the two never disagree about a price.
    base_timeframe: str = _TIMEFRAME
    # Several strategies, each with its own timeframe and pairs. Left empty, the
    # scenario is one strategy trading every pair on the base timeframe.
    runs: tuple[Run, ...] = ()
    # (pair, base candle index): a long held open through that step, on
    # whichever timeframe the pair's strategy trades -- for scenarios about
    # what a step does to a position with no candle of its own there.
    holds: tuple[tuple[str, int], ...] = field(default_factory=tuple)
    # (pair, quantity step, minimum quantity, minimum notional) the instrument
    # registry declares; with any, every pair is declared.
    instruments: tuple[tuple[str, float | None, float | None, float | None], ...] = ()
    # (pair, base candle index) left out of the base-timeframe candles a
    # strategy trades, while the coarser candles built from them keep it.
    gaps: tuple[tuple[str, int], ...] = ()
    # (pair, base candle index, factor): the candle opens at the previous close
    # times ``factor`` -- a gap through whatever rests between the two.
    gap_opens: tuple[tuple[str, int, float], ...] = ()

    # Exact OHLC and one entry signal for small execution-policy regressions.
    scripted_bars: tuple[tuple[float, float, float, float], ...] = ()
    entry_side: str = "long"
    scripted_entry_index: int = 1
    stock_pairs: tuple[str, ...] = ()
    # (pair, calendar): a market that closes. Its candles are those overlapping
    # the calendar, and it is priced only while the calendar takes orders.
    pair_sessions: tuple[tuple[str, str], ...] = ()

    def pair_calendars(self) -> dict[str, str]:
        sessions = dict(self.pair_sessions)
        return {
            pair: "nyse_rth" if pair in self.stock_pairs else sessions.get(pair, "always_open")
            for pair in self.pairs
        }

    def strategy_runs(self) -> tuple[Run, ...]:
        return self.runs or (Run(_STRATEGY_ID, self.base_timeframe, self.pairs, self.rules),)


def _stop_scenario(side: str, path: str) -> Scenario:
    sign = 1 if side == "long" else -1

    def bar(open_, high, low, close):
        values = [100 + sign * (value - 100) for value in (open_, high, low, close)]
        return (values[0], max(values[1:3]), min(values[1:3]), values[3])

    quiet = bar(100, 101, 99, 100)
    hit = bar(100, 115, 99, 110)
    bars = [quiet, quiet, hit, bar(110, 111, 109, 110), quiet]
    if path == "later_hit":
        bars[2] = quiet
        bars[3] = hit
    elif path == "not_hit":
        bars[2] = quiet
        bars[3] = bar(108, 115, 107, 110)
        bars[4] = bar(110, 111, 109, 110)
    elif path == "gap_stop":
        bars[2] = quiet
        bars[3] = bar(90, 92, 88, 90)
    elif path == "full_tp_gap":
        bars[2] = quiet
        bars[3] = bar(115, 116, 114, 115)
    return Scenario(
        name=f"partial_stop_{side}_{path}",
        description=(
            f"{side} {path}: partial TP updates the stop, "
            "ordinary gaps and full TP retain their fills."
        ),
        rules=StrategyRules(
            leverage=2,
            stake_fraction=0.2,
            stop_fraction=0.05,
            trailing_fraction=None,
            take_profit_fraction=0.1,
            take_profit_percent=None if path.startswith("full_tp") else 0.5,
            partial_stop_fraction=0.05,
        ),
        pairs=("AAA/USDT:USDT",),
        candles=len(bars),
        seed=0,
        margin_mode="cross",
        commission_rate=0.0005,
        slippage_rate=0.0002,
        apply_funding_fee=False,
        signal_probability=0.0,
        scripted_bars=tuple(bars),
        entry_side=side,
    )


STOP_SCENARIOS = tuple(
    _stop_scenario(side, path)
    for side in ("long", "short")
    for path in ("entry_hit", "later_hit", "not_hit", "gap_stop", "full_tp", "full_tp_gap")
)


SCENARIOS: tuple[Scenario, ...] = (
    *STOP_SCENARIOS,
    Scenario(
        name="cross_signals_stops_additions_funding",
        description=(
            "Two perpetuals under cross margin: signalled long and short entries, "
            "signal exits, an initial and trailing stop, a full take profit, "
            "additions on a loss, commission, slippage and 8h funding."
        ),
        rules=StrategyRules(
            leverage=3,
            stake_fraction=0.25,
            stop_fraction=0.04,
            trailing_fraction=0.06,
            take_profit_fraction=0.07,
            add_below_profit=-1.5,
            add_stake=50.0,
            max_additions=2,
        ),
        pairs=("AAA/USDT:USDT", "BBB/USDT:USDT"),
        candles=480,
        seed=20260924,
        margin_mode="cross",
        commission_rate=0.0005,
        slippage_rate=0.0002,
        apply_funding_fee=True,
        signal_probability=0.05,
    ),
    Scenario(
        name="isolated_liquidation_before_stop",
        description=(
            "Isolated margin at 5x with a stop placed beyond the liquidation price: "
            "a crash under a long and a spike over a short must liquidate before "
            "the stop is looked at, while the rest keeps trading."
        ),
        rules=StrategyRules(
            leverage=5,
            stake_fraction=0.2,
            stop_fraction=0.25,
            trailing_fraction=None,
            take_profit_fraction=0.08,
        ),
        pairs=("AAA/USDT:USDT", "BBB/USDT:USDT"),
        candles=240,
        seed=7,
        margin_mode="isolated",
        commission_rate=0.0004,
        slippage_rate=0.0,
        apply_funding_fee=False,
        signal_probability=0.06,
        shocks=(
            ("AAA/USDT:USDT", 120, 0.7),
            ("AAA/USDT:USDT", 200, 0.7),
            ("BBB/USDT:USDT", 160, 1.3),
        ),
    ),
    Scenario(
        name="ranked_entries_under_open_trade_budget",
        description=(
            "Three perpetuals competing for two open-trade slots: candidates are "
            "ranked in reverse pair order and the budget decides who enters."
        ),
        rules=StrategyRules(
            leverage=2,
            stake_fraction=0.3,
            stop_fraction=0.05,
            trailing_fraction=0.05,
            take_profit_fraction=0.06,
            max_open_trades=2,
        ),
        pairs=("AAA/USDT:USDT", "BBB/USDT:USDT", "CCC/USDT:USDT"),
        candles=360,
        seed=42,
        margin_mode="cross",
        commission_rate=0.0005,
        slippage_rate=0.0001,
        apply_funding_fee=False,
        signal_probability=0.08,
    ),
    Scenario(
        name="mixed_timeframes_one_pair",
        description=(
            "An hourly and a 15-minute strategy on one perpetual: every price, stop "
            "and resting target is read from the finest candle of the step, and a "
            "stop is refreshed only on its own strategy's candle."
        ),
        rules=StrategyRules(
            leverage=3,
            stake_fraction=0.3,
            stop_fraction=0.02,
            trailing_fraction=0.03,
            take_profit_fraction=0.03,
        ),
        pairs=("AAA/USDT:USDT",),
        candles=1440,
        seed=271,
        margin_mode="cross",
        commission_rate=0.0005,
        slippage_rate=0.0002,
        apply_funding_fee=True,
        signal_probability=0.04,
        base_timeframe="15m",
        runs=(
            Run(
                "hourly",
                "1h",
                ("AAA/USDT:USDT",),
                StrategyRules(3, 0.3, 0.02, 0.03, 0.03, take_profit_percent=0.5),
                capital_weight=0.5,
            ),
            Run(
                "quarterly",
                "15m",
                ("AAA/USDT:USDT",),
                StrategyRules(2, 0.3, 0.015, None, 0.02),
                capital_weight=0.5,
            ),
        ),
    ),
    Scenario(
        name="per_strategy_costs",
        description=(
            "Two strategies on the same two perpetuals, one charged its own higher "
            "commission and slippage with funding off, the other on the run's costs."
        ),
        rules=StrategyRules(
            leverage=2,
            stake_fraction=0.2,
            stop_fraction=0.04,
            trailing_fraction=0.05,
            take_profit_fraction=0.06,
        ),
        pairs=("AAA/USDT:USDT", "BBB/USDT:USDT"),
        candles=360,
        seed=2712,
        margin_mode="cross",
        commission_rate=0.0005,
        slippage_rate=0.0002,
        apply_funding_fee=True,
        signal_probability=0.06,
        runs=(
            Run(
                "costly",
                "1h",
                ("AAA/USDT:USDT", "BBB/USDT:USDT"),
                StrategyRules(2, 0.2, 0.04, 0.05, 0.06),
                capital_weight=0.5,
                costs=(0.002, 0.001, False),
            ),
            Run(
                "default",
                "1h",
                ("AAA/USDT:USDT", "BBB/USDT:USDT"),
                StrategyRules(3, 0.2, 0.03, None, 0.05),
                capital_weight=0.5,
            ),
        ),
    ),
    Scenario(
        name="cross_liquidation_across_timeframes",
        description=(
            "Cross margin at high leverage with an hourly strategy on one pair and a "
            "15-minute one on the other: a crash on a quarter-hour step liquidates the "
            "account while the hourly pair has no candle of its own."
        ),
        rules=StrategyRules(
            leverage=20,
            stake_fraction=0.45,
            stop_fraction=0.5,
            trailing_fraction=None,
            take_profit_fraction=None,
        ),
        pairs=("AAA/USDT:USDT", "BBB/USDT:USDT"),
        candles=480,
        seed=2711,
        margin_mode="cross",
        commission_rate=0.0004,
        slippage_rate=0.0,
        apply_funding_fee=False,
        signal_probability=0.15,
        base_timeframe="15m",
        shocks=(("BBB/USDT:USDT", 301, 0.8),),
        holds=(("AAA/USDT:USDT", 303),),
        runs=(
            Run(
                "hourly",
                "1h",
                ("AAA/USDT:USDT",),
                StrategyRules(20, 0.45, 0.5, None, None),
                capital_weight=0.5,
            ),
            Run(
                "quarterly",
                "15m",
                ("BBB/USDT:USDT",),
                StrategyRules(20, 0.45, 0.5, None, None),
                capital_weight=0.5,
            ),
        ),
    ),
    Scenario(
        name="portfolio_rebalance_long_short",
        description=(
            "A long/short portfolio target over four perpetuals, rebalanced every six "
            "hours: cycles skipped for too little history and for an undecidable cycle, "
            "a kept cycle, a cycle in cash, new slots sized from a budget the account "
            "can only partly fund, slots resized up and down, dropped and flipped slots "
            "closed, lot steps and minimums leaving dust, funding, and stops that halt "
            "a transaction until the next target."
        ),
        rules=StrategyRules(2, 0.0, 0.0, None, None),
        pairs=("AAA/USDT:USDT", "BBB/USDT:USDT", "CCC/USDT:USDT", "DDD/USDT:USDT"),
        candles=240,
        seed=31337,
        margin_mode="cross",
        commission_rate=0.0005,
        slippage_rate=0.0002,
        apply_funding_fee=True,
        signal_probability=0.1,
        runs=(
            Run(
                "portfolio",
                "1h",
                ("AAA/USDT:USDT", "BBB/USDT:USDT", "CCC/USDT:USDT", "DDD/USDT:USDT"),
                StrategyRules(2, 0.0, 0.0, None, None),
                portfolio=PortfolioRules(
                    leverage=2,
                    interval_hours=6,
                    anchor_hours=1,
                    history_bars=8,
                    min_history_bars=10,
                    long_count=2,
                    short_count=1,
                    cash_weight=0.0,
                    stop_fraction=0.03,
                    unavailable_cycles=(5,),
                    keep_cycles=(8,),
                    cash_cycles=(12,),
                    declare_slots=False,
                ),
            ),
        ),
        instruments=(
            ("AAA/USDT:USDT", 0.01, None, 5.0),
            ("BBB/USDT:USDT", 0.1, 1.0, None),
            ("CCC/USDT:USDT", None, None, None),
            ("DDD/USDT:USDT", 0.001, None, None),
        ),
    ),
    Scenario(
        name="portfolio_retries_under_its_own_costs",
        description=(
            "The long/short portfolio charged its own higher commission and slippage, "
            "which the transaction's spend estimate does not price, and a minimum "
            "quantity on one pair: transactions left short of their target retry on "
            "later candles within their fixed budget and amounts, a target whose slot "
            "is below the minimum is not entered, and a kept cycle after one does not "
            "enter it either."
        ),
        rules=StrategyRules(2, 0.0, 0.0, None, None),
        pairs=("AAA/USDT:USDT", "BBB/USDT:USDT", "CCC/USDT:USDT", "DDD/USDT:USDT"),
        candles=240,
        seed=31337,
        margin_mode="cross",
        commission_rate=0.0005,
        slippage_rate=0.0002,
        apply_funding_fee=True,
        signal_probability=0.1,
        runs=(
            Run(
                "portfolio",
                "1h",
                ("AAA/USDT:USDT", "BBB/USDT:USDT", "CCC/USDT:USDT", "DDD/USDT:USDT"),
                StrategyRules(2, 0.0, 0.0, None, None),
                costs=(0.002, 0.001, True),
                portfolio=PortfolioRules(
                    leverage=2,
                    interval_hours=6,
                    anchor_hours=1,
                    history_bars=8,
                    min_history_bars=10,
                    long_count=2,
                    short_count=1,
                    cash_weight=0.0,
                    stop_fraction=0.03,
                    unavailable_cycles=(5,),
                    keep_cycles=(15,),
                    cash_cycles=(12,),
                    declare_slots=False,
                ),
            ),
        ),
        instruments=(
            ("AAA/USDT:USDT", 0.01, None, 5.0),
            ("BBB/USDT:USDT", 0.1, 1.0, None),
            ("CCC/USDT:USDT", None, None, None),
            ("DDD/USDT:USDT", 0.001, 24.0, None),
        ),
    ),
    Scenario(
        name="portfolio_cycle_lost_to_a_liquidation",
        description=(
            "The long/short portfolio at 8x under isolated margin: a crash liquidates a "
            "held long on the first candle of a cycle whose target keeps it, so that "
            "target is not entered on that candle or any later one of the cycle, and the "
            "next cycle keeps it, which does not enter it either."
        ),
        rules=StrategyRules(8, 0.0, 0.0, None, None),
        pairs=("AAA/USDT:USDT", "BBB/USDT:USDT", "CCC/USDT:USDT", "DDD/USDT:USDT"),
        candles=240,
        seed=31337,
        margin_mode="isolated",
        commission_rate=0.0005,
        slippage_rate=0.0002,
        apply_funding_fee=True,
        signal_probability=0.1,
        shocks=(("AAA/USDT:USDT", 139, 0.8),),
        runs=(
            Run(
                "portfolio",
                "1h",
                ("AAA/USDT:USDT", "BBB/USDT:USDT", "CCC/USDT:USDT", "DDD/USDT:USDT"),
                StrategyRules(8, 0.0, 0.0, None, None),
                portfolio=PortfolioRules(
                    leverage=8,
                    interval_hours=6,
                    anchor_hours=1,
                    history_bars=8,
                    min_history_bars=10,
                    long_count=2,
                    short_count=1,
                    cash_weight=0.0,
                    unavailable_cycles=(5,),
                    keep_cycles=(24,),
                    cash_cycles=(12,),
                    declare_slots=False,
                ),
            ),
        ),
        instruments=(
            ("AAA/USDT:USDT", 0.01, None, 5.0),
            ("BBB/USDT:USDT", 0.1, 1.0, None),
            ("CCC/USDT:USDT", None, None, None),
            ("DDD/USDT:USDT", 0.001, None, None),
        ),
    ),
    Scenario(
        name="portfolio_beside_a_signal_strategy",
        description=(
            "An hourly portfolio target and a 15-minute signal strategy sharing the "
            "account and two pairs: the portfolio's pairs ignore their own signals, "
            "both strategies draw on one capital, the portfolio rebalances on the "
            "first quarter-hour of its cycle and its budget is its weight of the "
            "whole account's equity."
        ),
        rules=StrategyRules(2, 0.0, 0.0, None, None),
        pairs=("AAA/USDT:USDT", "BBB/USDT:USDT", "CCC/USDT:USDT"),
        candles=960,
        seed=4242,
        margin_mode="cross",
        commission_rate=0.0005,
        slippage_rate=0.0002,
        apply_funding_fee=False,
        signal_probability=0.05,
        base_timeframe="15m",
        runs=(
            Run(
                "portfolio",
                "1h",
                ("AAA/USDT:USDT", "BBB/USDT:USDT", "CCC/USDT:USDT"),
                StrategyRules(3, 0.0, 0.0, None, None),
                capital_weight=0.6,
                portfolio=PortfolioRules(
                    leverage=3,
                    interval_hours=4,
                    anchor_hours=0,
                    history_bars=6,
                    min_history_bars=6,
                    long_count=1,
                    short_count=1,
                    cash_weight=0.0,
                    stop_fraction=0.04,
                ),
            ),
            Run(
                "signals",
                "15m",
                ("AAA/USDT:USDT", "BBB/USDT:USDT"),
                StrategyRules(2, 0.3, 0.02, 0.03, 0.03),
                capital_weight=0.4,
            ),
        ),
    ),
    Scenario(
        name="parameter_schedule_windows",
        description=(
            "A schedule moves a runtime-only stake and an indicator lag in two windows "
            "with a gap between them; outside the windows the original parameters "
            "apply, and past the last end the last window holds."
        ),
        rules=StrategyRules(2, 0.2, 0.04, 0.05, 0.05),
        pairs=("AAA/USDT:USDT", "BBB/USDT:USDT"),
        candles=360,
        seed=3141,
        margin_mode="cross",
        commission_rate=0.0005,
        slippage_rate=0.0002,
        apply_funding_fee=False,
        signal_probability=0.07,
        runs=(
            Run(
                "scheduled",
                "1h",
                ("AAA/USDT:USDT", "BBB/USDT:USDT"),
                StrategyRules(2, 0.2, 0.04, 0.05, 0.05),
                schedule=(
                    (48, 120, {"stake_fraction": 0.1, "signal_lag": 1}),
                    (200, 260, {"signal_lag": 2}),
                ),
            ),
        ),
    ),
    Scenario(
        name="informative_join_over_missing_candles",
        description=(
            "A 15-minute strategy gated by the hourly candle merged onto it, with "
            "15-minute candles missing where an hourly row would join: the row joins "
            "only on its closing candle, and the older row carries over the gap."
        ),
        rules=StrategyRules(2, 0.25, 0.03, 0.04, 0.04),
        pairs=("AAA/USDT:USDT",),
        candles=960,
        seed=1618,
        margin_mode="cross",
        commission_rate=0.0005,
        slippage_rate=0.0002,
        apply_funding_fee=False,
        signal_probability=0.08,
        base_timeframe="15m",
        gaps=tuple(("AAA/USDT:USDT", index) for index in (103, 207, 311, 415, 519, 150, 600)),
        runs=(
            Run(
                "gated",
                "15m",
                ("AAA/USDT:USDT",),
                StrategyRules(2, 0.25, 0.03, 0.04, 0.04, informative="1h"),
            ),
        ),
    ),
    Scenario(
        name="grid_levels_fill_and_add",
        description=(
            "Resting long levels below the previous close open a position at the "
            "level or at an open that gapped through it, later levels add a fixed "
            "stake, and the ladder is drawn again once the position is closed."
        ),
        rules=StrategyRules(2, 0.15, 0.06, None, 0.03),
        pairs=("AAA/USDT:USDT", "BBB/USDT:USDT"),
        candles=360,
        seed=5772,
        margin_mode="cross",
        commission_rate=0.0005,
        slippage_rate=0.0002,
        apply_funding_fee=True,
        signal_probability=0.03,
        gap_opens=tuple(
            (pair, index, 0.97)
            for pair in ("AAA/USDT:USDT", "BBB/USDT:USDT")
            for index in (40, 130, 220, 310)
        ),
        runs=(
            Run(
                "grid",
                "1h",
                ("AAA/USDT:USDT", "BBB/USDT:USDT"),
                StrategyRules(
                    2, 0.15, 0.06, None, 0.03, grid_fractions=(0.01, 0.02, 0.035), grid_stake=150.0
                ),
            ),
        ),
    ),
    Scenario(
        name="weighted_additions_from_capital",
        description=(
            "Two weighted strategies on the same two perpetuals add to losing positions "
            "with a share of what get_capital answers in the addition callback: one of "
            "its weighted realized capital, the other of the whole account's marked "
            "equity, open losses included, times its weight."
        ),
        rules=StrategyRules(3, 0.2, 0.08, None, 0.06),
        pairs=("AAA/USDT:USDT", "BBB/USDT:USDT"),
        candles=480,
        seed=6180,
        margin_mode="cross",
        commission_rate=0.0005,
        slippage_rate=0.0002,
        apply_funding_fee=True,
        signal_probability=0.05,
        runs=(
            Run(
                "realized",
                "1h",
                ("AAA/USDT:USDT", "BBB/USDT:USDT"),
                StrategyRules(
                    3,
                    0.2,
                    0.08,
                    None,
                    0.06,
                    add_below_profit=-1.0,
                    add_capital_fraction=0.05,
                    max_additions=3,
                ),
                capital_weight=0.6,
            ),
            Run(
                "marked",
                "1h",
                ("AAA/USDT:USDT", "BBB/USDT:USDT"),
                StrategyRules(
                    2,
                    0.2,
                    0.08,
                    None,
                    0.06,
                    add_below_profit=-1.0,
                    add_capital_fraction=0.05,
                    add_capital_unrealized=True,
                    max_additions=3,
                ),
                capital_weight=0.4,
            ),
        ),
    ),
)


# Same decisions and candles, changing only the account budget or order ceiling.
_portfolio_base = next(s for s in SCENARIOS if s.name == "portfolio_beside_a_signal_strategy")
SCENARIOS += tuple(
    replace(
        _portfolio_base,
        name=name,
        description=description,
        runs=(
            replace(
                _portfolio_base.runs[0],
                portfolio=replace(_portfolio_base.runs[0].portfolio, **options),
            ),
            _portfolio_base.runs[1],
        ),
    )
    for name, description, options in (
        (
            "portfolio_realized_budget",
            "A mixed account portfolio sizes from realized capital, excluding open PnL.",
            {"capital_basis": "realized"},
        ),
        (
            "portfolio_ladder_at_ceiling",
            "Slippage equal to the ladder ceiling permits the same fills as market orders.",
            {"limit_ceiling_bps": 2.0},
        ),
        (
            "portfolio_ladder_past_ceiling",
            "Slippage past the ladder ceiling prevents every portfolio order; "
            "the other strategy still trades.",
            {"limit_ceiling_bps": 1.0},
        ),
    )
)

SCENARIOS += (
    Scenario(
        name="stock_daily_open_close",
        description=(
            "Stock daily rows execute at NYSE opens and value the account at closes, "
            "without future intraday ranges at the open."
        ),
        rules=StrategyRules(2, 0.3, 0.0, None, None),
        pairs=("SPY",),
        candles=90,
        seed=42,
        margin_mode="cross",
        commission_rate=0.0005,
        slippage_rate=0.0002,
        apply_funding_fee=False,
        signal_probability=0.15,
        base_timeframe="1d",
        stock_pairs=("SPY",),
    ),
)

_stock_base = next(s for s in SCENARIOS if s.name == "stock_daily_open_close")
SCENARIOS += (
    replace(
        _stock_base, name="stock_daily_stop", rules=replace(_stock_base.rules, stop_fraction=0.02)
    ),
)

# January 5 supplies the entry signal, January 6 opens it and reaches TP
# intraday. Only January 7's open can fill it; a 20% stop cannot mask TP.
for _partial in (False, True):
    SCENARIOS += (
        replace(
            _stock_base,
            name="stock_daily_partial_take_profit" if _partial else "stock_daily_take_profit",
            rules=replace(
                _stock_base.rules,
                stop_fraction=0.2,
                take_profit_fraction=0.1,
                take_profit_percent=0.5 if _partial else None,
            ),
            candles=8,
            signal_probability=0,
            scripted_entry_index=4,
            scripted_bars=((100, 101, 99, 100),) * 5
            + ((100, 115, 99, 105), (107, 109, 106, 108), (108, 109, 107, 108)),
        ),
    )


# A 24-hour pair whose strategy keeps US regular hours: it reads and decides
# only on the hourly candles that overlap 14:30-21:00 UTC, the 14:00 one too,
# though it opens before the session and so decides nothing. The pair is still
# priced, funded and liquidated around the clock; a stop or target the strategy
# watches acts only in session, one resting at the venue on any candle.
# Built here rather than assembled: a document declaring an hourly us_rth
# strategy on a 24-hour market is refused before it runs, since its candles run
# across the session open. These scenarios pin what the loop does underneath.
_session_rules = StrategyRules(
    leverage=3,
    stake_fraction=0.3,
    stop_fraction=0.015,
    trailing_fraction=0.02,
    take_profit_fraction=0.03,
)
SCENARIOS += tuple(
    Scenario(
        name=f"session_calendar_{placement}_protections",
        description=(
            "A us_rth strategy on a perpetual priced around the clock, its stop and "
            f"target held {'by the strategy' if placement == 'local' else 'at the venue'}."
        ),
        rules=_session_rules,
        pairs=("AAA/USDT:USDT",),
        candles=480,
        seed=20261018,
        margin_mode="cross",
        commission_rate=0.0005,
        slippage_rate=0.0002,
        apply_funding_fee=True,
        signal_probability=0.2,
        runs=(
            Run(
                "rth",
                "1h",
                ("AAA/USDT:USDT",),
                _session_rules,
                calendar="us_rth",
                stop_loss_placement=placement,
                take_profit_placement=placement,
            ),
        ),
    )
    for placement in ("local", "venue")
)
SCENARIOS += (
    Scenario(
        name="calendars_differ_on_one_pair",
        description=(
            "Three strategies share a perpetual: one around the clock, one in CME hours, "
            "one on 4h candles in US hours with a stop at the venue. Each decides in its "
            "own calendar on the pair's one market."
        ),
        rules=_session_rules,
        pairs=("AAA/USDT:USDT", "BBB/USDT:USDT"),
        candles=480,
        seed=99,
        margin_mode="cross",
        commission_rate=0.0005,
        slippage_rate=0.0002,
        apply_funding_fee=True,
        signal_probability=0.08,
        runs=(
            Run("clock", "1h", ("AAA/USDT:USDT",), _session_rules, capital_weight=0.3),
            Run(
                "cme",
                "1h",
                ("AAA/USDT:USDT", "BBB/USDT:USDT"),
                replace(_session_rules, stop_fraction=0.03),
                capital_weight=0.3,
                calendar="cme_globex",
            ),
            Run(
                "rth4h",
                "4h",
                ("AAA/USDT:USDT",),
                replace(_session_rules, stop_fraction=0.02, take_profit_fraction=None),
                capital_weight=0.4,
                calendar="us_rth",
                stop_loss_placement="venue",
            ),
        ),
    ),
    # Cycles at 14:00 UTC fall on a candle the calendar keeps but that opens
    # before the session, so the portfolio decides there and cannot order.
    replace(
        _portfolio_base,
        name="portfolio_in_a_session",
        description="A portfolio whose calendar is US hours orders only while it takes orders.",
        runs=(
            replace(
                _portfolio_base.runs[0],
                calendar="us_rth",
                portfolio=replace(_portfolio_base.runs[0].portfolio, anchor_hours=2),
            ),
            _portfolio_base.runs[1],
        ),
    ),
    # CME's daily break is 22:00-23:00 UTC in winter. The 22:00 two-hour
    # candle overlaps the reopening, so the calendar keeps it, but it opens in
    # the break: the cycle decided there waits to order.
    replace(
        _portfolio_base,
        name="portfolio_decides_in_a_break",
        description="A portfolio deciding on a candle that opens in its calendar's break.",
        base_timeframe="2h",
        candles=120,
        runs=(
            replace(
                _portfolio_base.runs[0],
                timeframe="2h",
                calendar="cme_globex",
                portfolio=replace(_portfolio_base.runs[0].portfolio, interval_hours=2),
            ),
        ),
    ),
    # CME closes 22:00-23:00 UTC each weekday and from Friday 22:00 to Sunday
    # 23:00. A decision on the last hour before a close fills at the close on
    # the perpetual's own candle, and the next session's first candle does
    # not act on it again; the strategy beside it waits for the reopening.
    Scenario(
        name="fills_after_the_close",
        description=(
            "A cme_globex strategy filling decisions on a session's last candle at the "
            "close, beside one filling them at the next session's open."
        ),
        rules=_session_rules,
        pairs=("AAA/USDT:USDT",),
        candles=480,
        seed=11,
        margin_mode="cross",
        commission_rate=0.0005,
        slippage_rate=0.0002,
        apply_funding_fee=True,
        signal_probability=0.3,
        runs=(
            Run(
                "close",
                "1h",
                ("AAA/USDT:USDT",),
                _session_rules,
                capital_weight=0.5,
                calendar="cme_globex",
                after_close_fill="immediate",
            ),
            Run(
                "open",
                "1h",
                ("AAA/USDT:USDT",),
                replace(_session_rules, stop_fraction=0.03),
                capital_weight=0.5,
                calendar="cme_globex",
            ),
        ),
    ),
    # Daily candles built per NYSE session from the perpetual's half hours,
    # which mark it around the clock. A session candle executes at its open,
    # where its own range is not known yet: a stop or target is judged on the
    # half hours. One pair fills at the next session's open, the other at
    # the close. New Year's Day and Martin Luther King Jr. Day have no session.
    Scenario(
        name="session_candles_from_half_hours",
        description=(
            "nyse_rth session candles of perpetuals built from 30m candles, filled at the "
            "next session's open and at the close."
        ),
        rules=_session_rules,
        pairs=("AAA/USDT:USDT", "BBB/USDT:USDT"),
        candles=1440,
        seed=13,
        margin_mode="cross",
        commission_rate=0.0005,
        slippage_rate=0.0002,
        apply_funding_fee=True,
        signal_probability=0.3,
        base_timeframe="30m",
        runs=(
            Run(
                "open",
                "1d",
                ("AAA/USDT:USDT",),
                replace(
                    _session_rules, stop_fraction=0.02, take_profit_fraction=0.02, stake_by_bar=True
                ),
                capital_weight=0.4,
                calendar="nyse_rth",
                session_bars_from="30m",
            ),
            Run(
                "close",
                "1d",
                ("BBB/USDT:USDT",),
                replace(
                    _session_rules, stop_fraction=0.02, take_profit_fraction=0.02, stake_by_bar=True
                ),
                capital_weight=0.4,
                calendar="nyse_rth",
                session_bars_from="30m",
                after_close_fill="immediate",
            ),
            # Beside a session strategy, an hourly one on the same perpetual:
            # the half hours still price it first.
            Run(
                "hourly",
                "1h",
                ("BBB/USDT:USDT",),
                replace(_session_rules, signal_lag=0),
                capital_weight=0.2,
            ),
        ),
    ),
    # The same session candles, filling at the close and managing what they
    # hold there: a trailing stop moves, a losing position adds, a profitable
    # one exits and the target moves on the fill row after the close -- and
    # none of them again at the next session's open, which reads the same
    # candle. One stop is watched by the strategy, the other rests at the venue.
    Scenario(
        name="session_candles_managed_at_the_close",
        description=(
            "nyse_rth session candles of perpetuals filling at the close, adding to a losing "
            "position and trailing its stop once per session candle."
        ),
        rules=_session_rules,
        pairs=("AAA/USDT:USDT", "BBB/USDT:USDT"),
        candles=1440,
        seed=23,
        margin_mode="cross",
        commission_rate=0.0005,
        slippage_rate=0.0002,
        apply_funding_fee=True,
        signal_probability=0.1,
        base_timeframe="30m",
        runs=(
            # Held over several sessions by its stop alone.
            Run(
                "local_stop",
                "1d",
                ("AAA/USDT:USDT",),
                replace(
                    _session_rules,
                    stop_fraction=0.25,
                    trailing_fraction=0.05,
                    take_profit_fraction=None,
                ),
                capital_weight=0.5,
                calendar="nyse_rth",
                session_bars_from="30m",
                after_close_fill="immediate",
            ),
            Run(
                "venue_stop",
                "1d",
                ("BBB/USDT:USDT",),
                replace(
                    _session_rules,
                    stop_fraction=0.25,
                    trailing_fraction=0.05,
                    take_profit_fraction=None,
                    add_below_profit=0.0,
                    add_stake=150.0,
                    max_additions=3,
                    exit_above_profit=0.03,
                    moving_take_profit_fraction=0.04,
                ),
                capital_weight=0.5,
                calendar="nyse_rth",
                stop_loss_placement="venue",
                session_bars_from="30m",
                after_close_fill="immediate",
            ),
        ),
    ),
    Scenario(
        name="market_closed_outside_its_session",
        description=(
            "A market that closes outside US hours: no price, stop or decision on the "
            "candle that overlaps the session but opens before it."
        ),
        rules=_session_rules,
        pairs=("AAA/USDT:USDT",),
        candles=480,
        seed=5,
        margin_mode="cross",
        commission_rate=0.0005,
        slippage_rate=0.0002,
        apply_funding_fee=False,
        signal_probability=0.2,
        runs=(Run("rth", "1h", ("AAA/USDT:USDT",), _session_rules),),
        pair_sessions=(("AAA/USDT:USDT", "us_rth"),),
    ),
)


# Cash uses the same sizing, fills and costs. These copies keep the asymmetric
# account/portfolio workloads while asking only for paid-for long exposure.
for _source_name in (
    "weighted_additions_from_capital",
    "portfolio_retries_under_its_own_costs",
    "portfolio_beside_a_signal_strategy",
):
    _source = next(s for s in SCENARIOS if s.name == _source_name)
    SCENARIOS += (
        replace(
            _source,
            name="cash_" + _source_name,
            description="Cash account: " + _source.description,
            margin_mode="cash",
            maintenance_margin_rate=0.0,
            apply_funding_fee=False,
            rules=replace(_source.rules, leverage=1),
            runs=tuple(
                replace(
                    run,
                    rules=replace(run.rules, leverage=1),
                    costs=None if run.costs is None else (*run.costs[:2], False),
                    portfolio=None
                    if run.portfolio is None
                    else replace(run.portfolio, leverage=1, long_count=2, short_count=0),
                )
                for run in _source.runs
            ),
        ),
    )
SCENARIOS += tuple(
    replace(
        s,
        name="cash_" + s.name,
        margin_mode="cash",
        maintenance_margin_rate=0.0,
        rules=replace(s.rules, leverage=1),
    )
    for s in STOP_SCENARIOS
    if s.entry_side == "long"
)
SCENARIOS += (
    Scenario(
        name="cash_increase_retries_only_its_round_trip_quantity",
        initial_capital=1000.0,
        description="An increase exceeds ledger free margin by one ulp: one retry keeps "
        "the order's requested fee, rewrites filled quantity and stake, and "
        "debits only the actual filled commission from account capital.",
        rules=StrategyRules(
            1,
            0.5468352088856309,
            1.0,
            None,
            None,
            add_below_profit=-1.0,
            add_stake=452.6179559054834,
            max_additions=1,
        ),
        pairs=("AAA/USDT",),
        candles=6,
        seed=0,
        margin_mode="cash",
        maintenance_margin_rate=0.0,
        commission_rate=0.001,
        slippage_rate=0.0005,
        apply_funding_fee=False,
        signal_probability=0.0,
        scripted_bars=((121.64724219333291, 122, 121, 121.64724219333291),) * 3
        + ((94.54791499234807, 95, 94, 94.54791499234807),) * 3,
    ),
    Scenario(
        name="cash_all_in_crash_and_fee_negative_free_cash",
        description="Both strategies and pairs compete for cash; the all-in entry's fee "
        "leaves negative free cash and a crash cannot liquidate the paid holding.",
        rules=StrategyRules(1, 1.0, 1.0, None, None),
        pairs=("AAA/USDT", "BBB/USDT"),
        candles=5,
        seed=0,
        margin_mode="cash",
        maintenance_margin_rate=0.0,
        commission_rate=0.001,
        slippage_rate=0.0005,
        apply_funding_fee=False,
        signal_probability=0.0,
        scripted_bars=(
            (100, 101, 99, 100),
            (100, 101, 99, 100),
            (100, 101, 99, 100),
            (100, 101, 0.05, 100),
            (100, 101, 99, 100),
        ),
        scripted_entry_index=1,
        runs=(
            Run("first", "1h", ("AAA/USDT", "BBB/USDT"), StrategyRules(1, 1.0, 1.0, None, None)),
            Run("second", "1h", ("AAA/USDT", "BBB/USDT"), StrategyRules(1, 1.0, 1.0, None, None)),
        ),
    ),
)


@dataclass(frozen=True)
class HistoryCase:
    """One strategy's warm-up budget: what it reads and what its setting asks."""

    name: str
    timeframe: str
    informative_timeframes: tuple[str, ...]
    #: ``None`` where the settings carry no ``required_history_bars`` at all.
    required_history_bars: int | dict[str, int] | None


HISTORY_CASES: tuple[HistoryCase, ...] = (
    HistoryCase("nothing_stated_takes_the_default", "1h", (), None),
    HistoryCase("a_stated_zero_asks_for_no_history", "1h", (), 0),
    HistoryCase("a_setting_under_the_default_is_the_budget", "1h", (), 400),
    HistoryCase("a_setting_over_the_default_is_the_budget", "1h", (), 1500),
    HistoryCase("counted_in_bars_of_the_primary_timeframe", "15m", (), 6000),
    HistoryCase(
        "the_deepest_primary_over_its_informatives",
        "15m",
        ("1h", "4h"),
        {"15m": 20000, "1h": 1000, "4h": 1000},
    ),
    HistoryCase(
        "an_informative_budget_reaching_past_the_primary",
        "15m",
        ("1h", "4h"),
        {"15m": 6000, "1h": 1000, "4h": 1000},
    ),
    HistoryCase(
        "small_declarations_on_every_timeframe_are_each_budget",
        "1h",
        ("4h", "1d"),
        {"1h": 200, "4h": 150, "1d": 80},
    ),
    HistoryCase(
        "a_timeframe_stating_zero_adds_nothing",
        "1h",
        ("4h",),
        {"1h": 80, "4h": 0},
    ),
    HistoryCase("a_scalar_applies_to_every_timeframe_read", "15m", ("1h",), 2000),
)


class _ReadsHistoryOnly(IStrategy):
    async def calculate_indicators(self, pair, dataframe):
        return dataframe.copy()

    async def calculate_entry_trend(self, pair, dataframe):
        return dataframe.copy()

    async def calculate_exit_trend(self, pair, dataframe):
        return dataframe.copy()


def run_history_case(case: HistoryCase) -> dict[str, Any]:
    """The budget and the earliest candle the Python engine loads for one case."""

    pair = "AAA/USDT:USDT"
    stated = (
        {}
        if case.required_history_bars is None
        else {"required_history_bars": case.required_history_bars}
    )
    backtester = Backtester(
        start_date=_EPOCH,
        end_date=_EPOCH + timedelta(days=1),
        strategy_runs=[
            StrategyRun(
                timeframe=case.timeframe,
                pairs=[pair],
                strategy_cls=_ReadsHistoryOnly,
                strategy_id=_STRATEGY_ID,
                informative_timeframes=case.informative_timeframes,
                **stated,
            )
        ],
        data_dir="/nonexistent",
        market_type="crypto",
        exchange=_VENUE,
        initial_capital=10_000.0,
        commission_rate=0.0,
        slippage_rate=0.0,
        margin_mode="cross",
        maintenance_margin_rate=0.01,
        apply_funding_fee=False,
        pair_session_map={pair: "always_open"},
    )
    budget = resolve_warmup_budget(case.timeframe, case.informative_timeframes, **stated)
    return {
        "name": case.name,
        "timeframe": case.timeframe,
        "informative_timeframes": list(case.informative_timeframes),
        "required_history_bars": case.required_history_bars,
        "start_ms": _milliseconds(_EPOCH),
        "expected": {
            "budget": [[timeframe, bars] for timeframe, bars in budget.items()],
            "history_start_ms": _milliseconds(backtester.history_start()),
        },
    }


def _round(value: float) -> float:
    # Candle prices are written with a fixed precision so the JSON text is the
    # exact binary value both sides parse.
    return round(value, 6)


def build_candles(scenario: Scenario) -> dict[str, dict[str, list]]:
    """Deterministic OHLCV and signal columns per pair."""

    rng = random.Random(scenario.seed)
    shocks = {(pair, index): extreme for pair, index, extreme in scenario.shocks}
    gap_opens = {(pair, index): factor for pair, index, factor in scenario.gap_opens}
    frames: dict[str, dict[str, list]] = {}
    for pair_index, pair in enumerate(scenario.pairs):
        price = 100.0 * (1 + 0.5 * pair_index)
        columns: dict[str, list] = {
            name: [] for name in ("date", "open", "high", "low", "close", "volume", *_SIGNALS)
        }
        for index in range(scenario.candles):
            open_ = _round(price * gap_opens.get((pair, index), 1.0))
            close = _round(open_ * (1 + rng.gauss(0.0, 0.012)))
            high = _round(max(open_, close) * (1 + abs(rng.gauss(0.0, 0.006))))
            low = _round(min(open_, close) * (1 - abs(rng.gauss(0.0, 0.006))))
            extreme = shocks.get((pair, index))
            if extreme is not None and extreme < 1:
                low = _round(open_ * extreme)
                close = _round(max(low, close * 0.8))
            elif extreme is not None:
                high = _round(open_ * extreme)
                close = _round(min(high, close * 1.2))
            step = _TIMEFRAME_STEPS[scenario.base_timeframe]
            columns["date"].append(int((_EPOCH + index * step).timestamp() * 1000))
            columns["open"].append(open_)
            columns["high"].append(high)
            columns["low"].append(low)
            columns["close"].append(close)
            columns["volume"].append(_round(1_000.0 + 500.0 * rng.random()))
            for signal in _SIGNALS:
                columns[signal].append(int(rng.random() < scenario.signal_probability))
            price = close
        if scenario.scripted_bars:
            for index, bar in enumerate(scenario.scripted_bars):
                for name, value in zip(("open", "high", "low", "close"), bar, strict=True):
                    columns[name][index] = value
                for signal in _SIGNALS:
                    columns[signal][index] = int(
                        index == scenario.scripted_entry_index
                        and signal == f"enter_{scenario.entry_side}"
                    )
        for shocked_pair, index, extreme in scenario.shocks:
            if shocked_pair == pair:
                _hold_into(columns, index, "enter_long" if extreme < 1 else "enter_short")
        frames[pair] = columns
    return frames


def _hold_into(columns: dict[str, list], index: int, entry: str) -> None:
    """Arrange signals so a fresh position is open when candle ``index`` opens.

    Both exits fire well before the shock to flatten whatever was open, entries
    stay quiet until the ``entry`` signal two candles out, and nothing else
    fires before the shock resolves.
    """

    for offset in range(index - 12, index + 1):
        for signal in _SIGNALS:
            columns[signal][offset] = 0
    columns["exit_long"][index - 10] = 1
    columns["exit_short"][index - 10] = 1
    columns[entry][index - 3] = 1


def build_funding(scenario: Scenario) -> dict[str, dict[str, list]]:
    """An 8h settlement series per pair, covering the whole run."""

    if not scenario.apply_funding_fee:
        return {}
    rng = random.Random(scenario.seed + 1)
    series: dict[str, dict[str, list]] = {}
    span = scenario.candles * _TIMEFRAME_STEPS[scenario.base_timeframe]
    settlements = int(span / timedelta(hours=8)) + 1
    for pair in scenario.pairs:
        series[pair] = {
            "date": [
                int((_EPOCH + index * timedelta(hours=8)).timestamp() * 1000)
                for index in range(settlements)
            ],
            "funding_rate": [round(rng.uniform(-0.0003, 0.0006), 8) for _ in range(settlements)],
        }
    return series


_CANDLE_COLUMNS = ("date", "open", "high", "low", "close", "volume")


def aggregate(columns: dict[str, list], base: str, timeframe: str) -> dict[str, list]:
    """``timeframe`` candles built from the base ones, so both tell one story."""

    if timeframe == base:
        return {name: list(columns[name]) for name in _CANDLE_COLUMNS}
    width = int(_TIMEFRAME_STEPS[timeframe].total_seconds() * 1000)
    groups: dict[int, list[int]] = {}
    for index, stamp in enumerate(columns["date"]):
        groups.setdefault(stamp - stamp % width, []).append(index)
    result: dict[str, list] = {name: [] for name in _CANDLE_COLUMNS}
    for start, rows in groups.items():
        result["date"].append(start)
        result["open"].append(columns["open"][rows[0]])
        result["high"].append(max(columns["high"][row] for row in rows))
        result["low"].append(min(columns["low"][row] for row in rows))
        result["close"].append(columns["close"][rows[-1]])
        result["volume"].append(_round(sum(columns["volume"][row] for row in rows)))
    return result


def build_inputs(scenario: Scenario) -> tuple[dict, dict]:
    """Candles per timeframe and pair, and each strategy's signals per pair.

    A single-strategy scenario keeps the signals drawn with its base candles.
    Several strategies each draw their own, on their own timeframe's candles.
    """

    base = build_candles(scenario)
    runs = scenario.strategy_runs()
    candles: dict[str, dict[str, dict[str, list]]] = {}
    for run in runs:
        for pair in run.pairs:
            candles.setdefault(run.timeframe, {})[pair] = (
                _session_columns(base[pair], run)
                if run.session_bars_from is not None
                else aggregate(base[pair], scenario.base_timeframe, run.timeframe)
            )
            if run.session_bars_from is not None:
                candles.setdefault(run.session_bars_from, {})[pair] = aggregate(
                    base[pair], scenario.base_timeframe, run.session_bars_from
                )
            if run.rules.informative is not None:
                candles.setdefault(run.rules.informative, {})[pair] = aggregate(
                    base[pair], scenario.base_timeframe, run.rules.informative
                )
    for pair, index in sorted(scenario.gaps, key=lambda gap: -gap[1]):
        columns = candles[scenario.base_timeframe][pair]
        for name in _CANDLE_COLUMNS:
            del columns[name][index]
    # A closing market's stored candles, as its source loads them.
    for pair, calendar in scenario.pair_sessions:
        for timeframe, pairs in candles.items():
            if pair in pairs:
                kept = _kept_dates(pairs[pair], calendar, "always_open", timeframe)
                pairs[pair] = {
                    name: [
                        value
                        for stamp, value in zip(pairs[pair]["date"], pairs[pair][name], strict=True)
                        if stamp in kept
                    ]
                    for name in _CANDLE_COLUMNS
                }
    signals: dict[str, dict[str, dict[str, list]]] = {}
    for index, run in enumerate(runs):
        rng = random.Random(scenario.seed + 7919 * (index + 1))
        for pair in run.pairs:
            dates = candles[run.timeframe][pair]["date"]
            signals.setdefault(run.strategy_id, {})[pair] = (
                {name: list(base[pair][name]) for name in _SIGNALS}
                if not scenario.runs
                or (scenario.scripted_bars and run.timeframe == scenario.base_timeframe)
                else {
                    name: [int(rng.random() < scenario.signal_probability) for _ in dates]
                    for name in _SIGNALS
                }
            )
        if scenario.runs and run.timeframe == scenario.base_timeframe:
            # A shock on a base-timeframe pair finds a fresh position open
            # against it, as it does in a single-strategy scenario.
            for pair, shocked_at, extreme in scenario.shocks:
                if pair in run.pairs:
                    _hold_into(
                        signals[run.strategy_id][pair],
                        shocked_at,
                        "enter_long" if extreme < 1 else "enter_short",
                    )
        base_step = _TIMEFRAME_STEPS[scenario.base_timeframe]
        steps_per_candle = int(_TIMEFRAME_STEPS[run.timeframe] / base_step)
        for pair, held_at in scenario.holds:
            if scenario.runs and pair in run.pairs:
                _hold_into(
                    signals[run.strategy_id][pair], held_at // steps_per_candle, "enter_long"
                )
    if scenario.margin_mode == "cash":
        # Valid cash result scenarios request longs. Permission failures have
        # separate public-provider tests, so no cash fixture masks an error.
        for pairs in signals.values():
            for columns in pairs.values():
                columns["enter_short"] = [0] * len(columns["enter_short"])
    return candles, signals


def _session_columns(columns: dict[str, list], run: Run) -> dict[str, list]:
    """A run's session candles, built from its finer candles as its data view builds them."""

    frame = pd.DataFrame(
        {"date": _datetimes(columns["date"]), **{n: columns[n] for n in _CANDLE_COLUMNS[1:]}}
    )
    built, _missing = session_candles(
        frame, _TIMEFRAME_STEPS[cast(str, run.session_bars_from)], get_calendar("nyse_rth")
    )
    return {
        "date": [int(at.timestamp() * 1000) for at in built["date"]],
        **{name: built[name].tolist() for name in _CANDLE_COLUMNS[1:]},
    }


def _datetimes(milliseconds: list[int]) -> pd.DatetimeIndex:
    return pd.to_datetime(milliseconds, unit="ms", utc=True).as_unit("ns")


def _iso(hours: int) -> str:
    return (_EPOCH + timedelta(hours=hours)).isoformat()


def _parity_strategy(
    rules: StrategyRules,
    candles: dict[str, dict[str, list]],
    drawn: dict[str, dict[str, list]],
    timeframe: str,
    schedule: tuple[tuple[int, int, dict[str, Any]], ...] = (),
) -> type[IStrategy]:
    dates = {pair: columns["date"] for pair, columns in candles.items()}
    signals = {
        pair: {name: dict(zip(dates[pair], columns[name], strict=True)) for name in _SIGNALS}
        for pair, columns in drawn.items()
    }

    class ParityStrategy(IStrategy):
        custom_leverage = rules.leverage
        can_short = True
        position_adjustment_enable = rules.add_below_profit is not None
        max_position_adjustments = rules.max_additions
        max_open_trades = rules.max_open_trades
        informative_timeframes = (rules.informative,) if rules.informative else ()
        stake_fraction: Annotated[float, ScheduleEffect.RUNTIME_ONLY] = rules.stake_fraction
        signal_lag: Annotated[int, ScheduleEffect.RECOMPUTE_INDICATORS] = rules.signal_lag
        param_schedule = [
            {"start": _iso(start), "end": _iso(end), "params": dict(params)}
            for start, end, params in schedule
        ]

        async def calculate_indicators(self, pair, dataframe):
            rows = dataframe.copy()
            if rules.informative is None:
                return rows
            informative = self.dp.load_ohlcv_data(pair, rules.informative)
            merged = merge_informative_pair(rows, informative, timeframe, rules.informative)
            merged.index = rows.index
            return merged

        async def calculate_entry_trend(self, pair, dataframe):
            rows = self._signal_columns(pair, dataframe, ("enter_long", "enter_short"))
            for name in ("enter_long", "enter_short"):
                rows[name] = rows[name].shift(self.signal_lag, fill_value=0)
            if rules.informative is not None:
                rose = rows[f"close_{rules.informative}"] > rows[f"open_{rules.informative}"]
                fell = rows[f"close_{rules.informative}"] < rows[f"open_{rules.informative}"]
                rows["enter_long"] = (rows["enter_long"].astype(bool) & rose).astype(int)
                rows["enter_short"] = (rows["enter_short"].astype(bool) & fell).astype(int)
            return rows

        async def calculate_exit_trend(self, pair, dataframe):
            return self._signal_columns(pair, dataframe, ("exit_long", "exit_short"))

        def _signal_columns(self, pair, dataframe, names):
            rows = dataframe.copy()
            keys = [int(stamp.timestamp() * 1000) for stamp in pd.DatetimeIndex(rows["date"])]
            for name in names:
                rows[name] = [signals[pair][name].get(key, 0) for key in keys]
            return rows

        async def custom_stake_amount(self, current_time, pair, current_rate, side):
            stake = self.get_capital() * self.stake_fraction
            if rules.stake_by_bar:
                bar = self.dp.get_latest_bar(pair, timeframe, current_time)
                stake *= bar["close"] / bar["open"]
            return stake

        async def custom_stop_loss(self, current_time, trade, current_rate, side, context):
            sign = 1.0 if side == PositionSide.LONG else -1.0
            if context == StopLossTakeProfitContext.INITIAL_ENTRY:
                return trade.entry_price * (1 - sign * rules.stop_fraction)
            if (
                context == StopLossTakeProfitContext.POSITION_ADJUSTMENT
                and rules.partial_stop_fraction is not None
            ):
                return trade.entry_price * (1 + sign * rules.partial_stop_fraction)
            if context == StopLossTakeProfitContext.UPDATE and rules.trailing_fraction:
                trail = current_rate * (1 - sign * rules.trailing_fraction)
                if trade.stop_loss is None:
                    return trail
                return max(trade.stop_loss, trail) if sign > 0 else min(trade.stop_loss, trail)
            return None

        async def custom_take_profit(self, current_time, trade, current_rate, side, context):
            if (
                context == StopLossTakeProfitContext.UPDATE
                and rules.moving_take_profit_fraction is not None
            ):
                sign = 1.0 if side == PositionSide.LONG else -1.0
                return current_rate * (1 + sign * rules.moving_take_profit_fraction)
            if context != StopLossTakeProfitContext.INITIAL_ENTRY:
                return None
            if rules.take_profit_fraction is None:
                return None
            sign = 1.0 if side == PositionSide.LONG else -1.0
            price = trade.entry_price * (1 + sign * rules.take_profit_fraction)
            if rules.take_profit_percent is None:
                return price
            return TakeProfitRequest(price=price, percent=rules.take_profit_percent)

        async def custom_exit(self, current_time, pair, trade, current_rate, **kwargs):
            if rules.exit_above_profit is None:
                return False
            return trade.calculate_unrealized_pnl_pct(current_rate) > rules.exit_above_profit

        async def adjust_trade_position(
            self, current_time, trade, current_rate, current_profit, **kwargs
        ):
            if rules.add_below_profit is not None and current_profit < rules.add_below_profit:
                if rules.add_capital_fraction is not None:
                    capital = self.get_capital(include_unrealized=rules.add_capital_unrealized)
                    return capital * rules.add_capital_fraction
                return rules.add_stake
            return None

    strategy: type[IStrategy] = ParityStrategy
    if rules.grid_fractions:
        # Declaring grid entries puts a strategy on the grid stage, so only the
        # scenario about that stage declares them.
        closes = {pair: columns["close"] for pair, columns in candles.items()}

        class GridParityStrategy(ParityStrategy):
            async def grid_entries(self, current_time, pair):
                now = int(current_time.timestamp() * 1000)
                previous = bisect.bisect_left(dates[pair], now) - 1
                if previous < 0:
                    return []
                close = closes[pair][previous]
                return [
                    GridEntry(
                        level=level,
                        price=close * (1 - fraction),
                        position_side=PositionSide.LONG,
                        stake_amount=rules.grid_stake,
                    )
                    for level, fraction in enumerate(rules.grid_fractions, start=1)
                ]

        strategy = GridParityStrategy

    if rules.max_open_trades is None:
        # Declaring a ranking of its own puts a strategy on the ranked entry
        # path, so only the scenarios about that path declare one.
        return strategy

    class RankingParityStrategy(strategy):  # type: ignore[valid-type,misc]
        async def rank_candidates(self, current_time, candidates):
            return sorted(candidates, key=lambda candidate: candidate.pair, reverse=True)

    return RankingParityStrategy


def _portfolio_strategy(rules: PortfolioRules) -> type[IStrategy]:
    anchor = _EPOCH + timedelta(hours=rules.anchor_hours)
    interval = timedelta(hours=rules.interval_hours)

    from ohlryn.strategy.portfolio_execution import LimitLadder, MarketOrders

    class PortfolioParityStrategy(PortfolioStrategy):
        capital_basis = rules.capital_basis
        execution = (
            MarketOrders()
            if rules.limit_ceiling_bps is None
            else LimitLadder((rules.limit_ceiling_bps,))
        )
        custom_leverage = rules.leverage
        can_short = True
        data = PortfolioData(
            history_bars=rules.history_bars,
            min_history_bars=rules.min_history_bars,
            long_count=rules.long_count if rules.declare_slots else None,
            short_count=rules.short_count if rules.declare_slots else None,
        )
        schedule = IntervalSchedule(anchor=anchor, interval=interval)

        async def compute_target(self, context):
            cycle = (context.data_through - anchor) // interval
            vars(self).setdefault("decisions", []).append(cycle)
            if cycle in rules.unavailable_cycles:
                return TargetDecision.unavailable("scripted")
            if cycle in rules.keep_cycles:
                return TargetDecision.keep()
            if cycle in rules.cash_cycles:
                return TargetDecision.cash()
            moves = []
            for pair in sorted(context.price_data):
                closes = context.price_data[pair]["close"]
                if len(closes) >= 2:
                    moves.append((pair, float(closes.iloc[-1]) / float(closes.iloc[0]) - 1))
            if len(moves) < rules.long_count + rules.short_count:
                return TargetDecision.unavailable("too few pairs")
            ranked = sorted(moves, key=lambda move: (-move[1], move[0]))
            chosen = [(pair, move, PositionSide.LONG) for pair, move in ranked[: rules.long_count]]
            chosen += [
                (pair, move, PositionSide.SHORT) for pair, move in ranked[::-1][: rules.short_count]
            ]
            raws = [1 + 10 * abs(move) for _, move, _ in chosen]
            total = sum(raws)
            return TargetDecision.allocate(
                tuple(
                    PortfolioWeight(pair, side, (1 - rules.cash_weight) * raw / total)
                    for (pair, _, side), raw in zip(chosen, raws, strict=True)
                ),
                cash_weight=rules.cash_weight,
            )

        async def custom_stop_loss(self, current_time, trade, current_rate, side, context):
            if context != StopLossTakeProfitContext.INITIAL_ENTRY or rules.stop_fraction is None:
                return None
            sign = 1.0 if side == PositionSide.LONG else -1.0
            return trade.entry_price * (1 - sign * rules.stop_fraction)

    return PortfolioParityStrategy


def _instruments(scenario: Scenario) -> list[InstrumentSpec] | None:
    if not scenario.instruments:
        return None
    return [
        InstrumentSpec(
            id=pair,
            currency=pair.split("/")[0],
            settlement_currency="QUOTE",
            instrument_type=InstrumentType.PERPETUAL,
            multiplier=1,
            quantity_step=step,
            min_quantity=minimum,
            min_notional=notional,
        )
        for pair, step, minimum, notional in scenario.instruments
    ]


def simulate(scenario: Scenario) -> tuple[Backtester, list, pd.DataFrame]:
    """Run one scenario through the Python engine."""

    candles, signals = build_inputs(scenario)
    funding = build_funding(scenario)
    runs = scenario.strategy_runs()
    step = _TIMEFRAME_STEPS[scenario.base_timeframe]
    first = _EPOCH
    last = _EPOCH + (scenario.candles - 1) * step
    session_map = scenario.pair_calendars()
    market_map = {
        pair: (MarketType.STOCK if pair in scenario.stock_pairs else MarketType.CRYPTO, _VENUE)
        for pair in scenario.pairs
    }
    source = HistoricalDataSource(
        start_date=first,
        end_date=last + step,
        data_dir=Path("/nonexistent"),
        market_type=MarketType.CRYPTO,
        exchange=_VENUE,
        pair_session_map=session_map,
    )
    for timeframe, pairs in candles.items():
        for pair, columns in pairs.items():
            dates = _datetimes(columns["date"])
            frame = pd.DataFrame(
                {"date": dates, **{name: columns[name] for name in _CANDLE_COLUMNS[1:]}}
            )
            frame.index = pd.DatetimeIndex(frame["date"])
            frame.index.name = None
            source.dataframes[(pair, timeframe)] = frame
    for pair in scenario.pairs:
        series = funding.get(pair, {"date": [], "funding_rate": []})
        source.dataframes[(pair, "8h", "funding_rate")] = pd.DataFrame(
            {
                "date": _datetimes(series["date"]),
                "funding_rate": pd.Series(series["funding_rate"], dtype="float64"),
            }
        )

    backtester = Backtester(
        start_date=first,
        end_date=last + step,
        strategy_runs=[
            StrategyRun(
                timeframe=run.timeframe,
                pairs=list(run.pairs),
                strategy_cls=(
                    _portfolio_strategy(run.portfolio)
                    if run.portfolio is not None
                    else _parity_strategy(
                        run.rules,
                        {pair: candles[run.timeframe][pair] for pair in run.pairs},
                        signals[run.strategy_id],
                        run.timeframe,
                        run.schedule,
                    )
                ),
                strategy_id=run.strategy_id,
                capital_weight=run.capital_weight,
                informative_timeframes=(run.rules.informative,) if run.rules.informative else (),
                calendar=run.calendar,
                stop_loss_placement=run.stop_loss_placement,
                take_profit_placement=run.take_profit_placement,
                after_close_fill=run.after_close_fill,
                session_bars_from=run.session_bars_from,
            )
            for run in runs
        ],
        data_dir="/nonexistent",
        market_type="crypto",
        exchange=_VENUE,
        initial_capital=scenario.initial_capital,
        commission_rate=scenario.commission_rate,
        slippage_rate=scenario.slippage_rate,
        margin_mode=scenario.margin_mode,
        maintenance_margin_rate=scenario.maintenance_margin_rate,
        apply_funding_fee=scenario.apply_funding_fee,
        strategy_cost_models={
            run.strategy_id: CostModelSpec(
                commission=_proportional_component(run.costs[0]),
                slippage=_proportional_component(run.costs[1]),
                funding=FundingCostSpec(enabled=run.costs[2]),
            )
            for run in runs
            if run.costs is not None
        },
        pair_session_map=session_map,
        pair_market_map=market_map,
        data_provider=source,
        instruments=_instruments(scenario),
    )
    trades, equity = backtester.run()
    return backtester, trades, equity


def _daily_candles(scenario, candles):
    from ohlryn.backtest.engine.loop import _runtime_candle_frame

    result = {}
    for pair in scenario.stock_pairs:
        raw = pd.DataFrame(candles["1d"][pair])
        raw["date"] = _datetimes(raw["date"].tolist())
        runtime = _runtime_candle_frame(raw, pair, "1d", {pair: (MarketType.STOCK, _VENUE)})
        result[pair] = [
            {
                "source_ms": _milliseconds(row.source_timestamp),
                "open_ms": _milliseconds(row.date),
                "close_ms": _milliseconds(row.available_at),
                "close": row.close,
                "low": row.session_low,
                "high": row.session_high,
            }
            for row in runtime.itertuples()
        ]
    return result


def _kept_dates(columns, calendar: str, market_calendar: str, timeframe: str) -> set[int] | None:
    """The open times of the candles ``calendar`` keeps; None when it is the market's own."""

    frame = pd.DataFrame(
        {"date": _datetimes(columns["date"]), **{n: columns[n] for n in _CANDLE_COLUMNS[1:]}}
    )
    kept = strategy_calendar_frame(frame, calendar, market_calendar, timeframe)
    return None if kept is None else {int(stamp.timestamp() * 1000) for stamp in kept["date"]}


def _sessions(scenario, candles, funding) -> dict[str, Any]:
    """The calendars' order windows and each strategy's kept candles, as a provider sends them."""

    # Every instant the Rust loop steps on: a session strategy's candles are
    # built from, and priced on, the finer ones.
    instants = [
        stamp
        for run in scenario.strategy_runs()
        for pair in run.pairs
        for timeframe in (run.timeframe, run.session_bars_from)
        if timeframe is not None
        for stamp in candles[timeframe][pair]["date"]
    ]
    instants += [stamp for series in funding.values() for stamp in series["date"]]
    if scenario.stock_pairs:
        instants += [
            row[key]
            for rows in _daily_candles(scenario, candles).values()
            for row in rows
            for key in ("open_ms", "close_ms")
        ]
    pairs = scenario.pair_calendars()
    calendars = {run.calendar for run in scenario.strategy_runs() if run.calendar is not None}
    bars: dict[str, dict[str, list[list[int]]]] = {}
    for run in scenario.strategy_runs():
        if run.calendar is None or run.session_bars_from is not None:
            continue
        for pair in run.pairs:
            dates = candles[run.timeframe][pair]["date"]
            kept = _kept_dates(
                candles[run.timeframe][pair], run.calendar, pairs[pair], run.timeframe
            )
            if kept is not None:
                bars.setdefault(run.strategy_id, {})[pair] = instant_runs(
                    dates, (stamp in kept for stamp in dates)
                )
    # Fill rows after the close, from the loop's own function: each pair is
    # priced on its finest candles.
    fills: dict[str, dict[str, list[list[float]]]] = {}
    for run in scenario.strategy_runs():
        if run.after_close_fill != "immediate":
            continue
        for pair in run.pairs:
            finest = min(
                (
                    other.session_bars_from or other.timeframe
                    for other in scenario.strategy_runs()
                    if pair in other.pairs
                ),
                key=lambda timeframe: _TIMEFRAME_STEPS[timeframe],
            )
            kept = (
                None
                if run.session_bars_from is not None
                else _kept_dates(
                    candles[run.timeframe][pair], run.calendar, pairs[pair], run.timeframe
                )
            )
            filled = _after_close_fills(
                _runtime_candle_frame(
                    _frame(candles[run.timeframe][pair], kept),
                    pair,
                    run.timeframe,
                    {pair: (MarketType.CRYPTO, _VENUE)},
                    session_bars=run.session_bars_from is not None,
                ),
                market=_frame(candles[finest][pair], None),
                calendar=get_calendar(run.calendar or pairs[pair]),
                timeframe=run.timeframe,
            )
            rows = filled[filled[AFTER_CLOSE]] if AFTER_CLOSE in filled.columns else filled[:0]
            fills.setdefault(run.strategy_id, {})[pair] = [
                [int(at.timestamp() * 1000), float(price)]
                for at, price in zip(rows["date"], rows["open"], strict=True)
            ]
    return {
        "pairs": pairs,
        "windows": order_windows({*pairs.values(), *calendars}, instants),
        "bars": bars,
        "fills": fills,
    }


def _frame(columns, kept: set[int] | None) -> pd.DataFrame:
    """A pair's candles as the loop holds them, only those ``kept`` when given."""

    frame = pd.DataFrame(
        {"date": _datetimes(columns["date"]), **{n: columns[n] for n in _CANDLE_COLUMNS[1:]}}
    )
    if kept is not None:
        frame = frame[[int(at.timestamp() * 1000) in kept for at in frame["date"]]]
    frame.index = pd.DatetimeIndex(frame["date"])
    return frame


def run_scenario(scenario: Scenario) -> dict[str, Any]:
    """Run one scenario through the Python engine and project its results."""

    candles, signals = build_inputs(scenario)
    funding = build_funding(scenario)
    runs = scenario.strategy_runs()
    step = _TIMEFRAME_STEPS[scenario.base_timeframe]
    first = _EPOCH
    last = _EPOCH + (scenario.candles - 1) * step
    backtester, trades, equity = simulate(scenario)
    # A provider gates every run by its sessions. A scenario without a
    # calendar of its own replays both with and without them.
    sessions = _sessions(scenario, candles, funding)
    gated = bool(scenario.pair_sessions) or any(run.calendar is not None for run in runs)
    return {
        "name": scenario.name,
        "description": scenario.description,
        "config": {
            "timeframe": scenario.base_timeframe,
            "start_ms": _milliseconds(first),
            # A strict run also steps on funding settlements, through the run's end.
            "end_ms": _milliseconds(last + step if scenario.stock_pairs or gated else last),
            **(
                {"daily_candles": _daily_candles(scenario, candles)} if scenario.stock_pairs else {}
            ),
            "gated": gated,
            "sessions": {"pairs": sessions["pairs"], "windows": sessions["windows"]},
            "strict_market_orders": backtester._strict_market_orders,
            "initial_capital": scenario.initial_capital,
            "commission_rate": scenario.commission_rate,
            "slippage_rate": scenario.slippage_rate,
            "margin_mode": scenario.margin_mode,
            "maintenance_margin_rate": scenario.maintenance_margin_rate,
            "apply_funding_fee": scenario.apply_funding_fee,
            "instruments": {
                pair: {"quantity_step": step, "min_quantity": minimum, "min_notional": notional}
                for pair, step, minimum, notional in scenario.instruments
            },
            "strategies": [
                {
                    "strategy_id": run.strategy_id,
                    "timeframe": run.timeframe,
                    "pairs": list(run.pairs),
                    "capital_weight": run.capital_weight,
                    "rules": _rules(run.rules),
                    "portfolio": None if run.portfolio is None else _portfolio_rules(run.portfolio),
                    "schedule": [
                        {
                            "start_ms": _milliseconds(_EPOCH + timedelta(hours=start)),
                            "end_ms": _milliseconds(_EPOCH + timedelta(hours=end)),
                            "params": params,
                        }
                        for start, end, params in run.schedule
                    ],
                    "costs": None
                    if run.costs is None
                    else {
                        "commission_rate": run.costs[0],
                        "slippage_rate": run.costs[1],
                        "apply_funding_fee": run.costs[2],
                    },
                    **(
                        {
                            "calendar": run.calendar,
                            "watched_stop": run.stop_loss_placement == "local",
                            "watched_target": run.take_profit_placement == "local",
                            "session_bars": sessions["bars"].get(run.strategy_id, {}),
                            "after_close_fills": sessions["fills"].get(run.strategy_id, {}),
                            "session_bars_from": run.session_bars_from,
                        }
                        if run.calendar is not None
                        else {}
                    ),
                }
                for run in runs
            ],
        },
        "candles": candles,
        "signals": signals,
        "funding": funding,
        "expected": {
            "trades": [project_trade(trade) for trade in trades],
            "orders": project_orders(trades),
            "funding": project_funding(backtester),
            "equity": project_equity(equity),
        },
    }


def _rules(rules: StrategyRules) -> dict[str, Any]:
    return {
        "leverage": rules.leverage,
        "stake_fraction": rules.stake_fraction,
        "stop_fraction": rules.stop_fraction,
        "trailing_fraction": rules.trailing_fraction,
        "take_profit_fraction": rules.take_profit_fraction,
        "add_below_profit": rules.add_below_profit,
        "add_stake": rules.add_stake,
        **(
            {
                "add_capital_fraction": rules.add_capital_fraction,
                "add_capital_unrealized": rules.add_capital_unrealized,
            }
            if rules.add_capital_fraction is not None
            else {}
        ),
        "max_additions": rules.max_additions,
        "max_open_trades": rules.max_open_trades,
        "take_profit_percent": rules.take_profit_percent,
        **(
            {"partial_stop_fraction": rules.partial_stop_fraction}
            if rules.partial_stop_fraction is not None
            else {}
        ),
        "signal_lag": rules.signal_lag,
        "grid_fractions": list(rules.grid_fractions),
        "grid_stake": rules.grid_stake,
        "informative": rules.informative,
        **({"stake_by_bar": True} if rules.stake_by_bar else {}),
        **(
            {"exit_above_profit": rules.exit_above_profit}
            if rules.exit_above_profit is not None
            else {}
        ),
        **(
            {"moving_take_profit_fraction": rules.moving_take_profit_fraction}
            if rules.moving_take_profit_fraction is not None
            else {}
        ),
    }


def _portfolio_rules(rules: PortfolioRules) -> dict[str, Any]:
    return {
        "leverage": rules.leverage,
        "interval_hours": rules.interval_hours,
        "anchor_hours": rules.anchor_hours,
        "history_bars": rules.history_bars,
        "min_history_bars": rules.min_history_bars,
        "long_count": rules.long_count,
        "short_count": rules.short_count,
        "cash_weight": rules.cash_weight,
        "stop_fraction": rules.stop_fraction,
        "unavailable_cycles": list(rules.unavailable_cycles),
        "keep_cycles": list(rules.keep_cycles),
        "cash_cycles": list(rules.cash_cycles),
        "declare_slots": rules.declare_slots,
        **(
            {"capital_basis": rules.capital_basis}
            if rules.capital_basis != "account_equity"
            else {}
        ),
        **(
            {"limit_ceiling_bps": rules.limit_ceiling_bps}
            if rules.limit_ceiling_bps is not None
            else {}
        ),
    }


def _milliseconds(value: datetime | None) -> int | None:
    return None if value is None else int(value.timestamp() * 1000)


def project_trade(trade) -> dict[str, Any]:
    record: dict[str, Any] = {}
    for name in TRADE_FIELDS:
        if name in OPEN_ONLY_TRADE_FIELDS and not trade.is_open:
            continue
        # The closing order's tag is where the Python trade keeps why it closed.
        value = trade.custom_data.get(name) if name == "exit_tag" else getattr(trade, name)
        if isinstance(value, datetime):
            value = _milliseconds(value)
        elif isinstance(value, PositionSide):
            value = "long" if value == PositionSide.LONG else "short"
        record[name] = value
    return record


def project_orders(trades) -> list[dict[str, Any]]:
    """Every filled order across the run, in the engine's fill numbering."""
    fills = [(trade, order) for trade in trades for order in trade.orders if order.is_filled]
    fills.sort(key=lambda fill: int(fill[1].order_id))
    return [
        {
            "order_id": int(order.order_id),
            "pair": trade.pair,
            "effect": order.position_effect.name.lower(),
            "timestamp": _milliseconds(order.timestamp),
            "requested_price": order.price,
            "fill_price": order.avg_price,
            "amount": order.amount,
            "fees": order.fees,
            "slippage": order.slippage,
            "realized_pnl": order.realized_pnl,
        }
        for trade, order in fills
    ]


def project_funding(backtester) -> list[dict[str, Any]]:
    """Every funding settlement, ordered by time and then by the position it settled."""
    records = []
    for event in backtester.executor.recorded_cost_events():
        if event.component.value != "funding":
            continue
        # The ledger names a settlement after its position, and a position after
        # the (pair, strategy_id) slot that opened it.
        position_id = event.application_id.split(":funding:", 1)[0]
        pair, strategy_id = ast.literal_eval(position_id.rsplit("#", 1)[0])
        records.append(
            {
                "timestamp": _milliseconds(event.timestamp),
                "pair": pair,
                "strategy_id": strategy_id,
                "amount": float(event.amount),
            }
        )
    records.sort(key=lambda record: (record["timestamp"], record["pair"], record["strategy_id"]))
    return records


def project_equity(equity: pd.DataFrame) -> list[dict[str, Any]]:
    return [
        {
            "timestamp": _milliseconds(pd.Timestamp(index).to_pydatetime()),
            **{name: float(row[name]) for name in EQUITY_FIELDS},
        }
        for index, row in equity.iterrows()
    ]


def build_fixture() -> dict[str, Any]:
    return {
        "version": FIXTURE_VERSION,
        "trade_fields": list(TRADE_FIELDS),
        "open_only_trade_fields": sorted(OPEN_ONLY_TRADE_FIELDS),
        "equity_fields": list(EQUITY_FIELDS),
        "order_fields": list(ORDER_FIELDS),
        "funding_fields": list(FUNDING_FIELDS),
        "scenarios": [run_scenario(scenario) for scenario in SCENARIOS],
        "history_cases": [run_history_case(case) for case in HISTORY_CASES],
    }


def _dump(value: Any, depth: int = 0) -> str:
    """JSON with one record per line.

    Objects nest one key per line; a list of records puts each record on its
    own line and a list of values stays on one. A changed trade or bar is then
    one changed line, and the file stays small enough to review.
    """

    pad = " " * depth
    if isinstance(value, dict):
        if not value:
            return "{}"
        items = [
            f"{pad} {json.dumps(key)}: {_dump(value[key], depth + 1)}" for key in sorted(value)
        ]
        return "{\n" + ",\n".join(items) + f"\n{pad}}}"
    if isinstance(value, list) and value and all(isinstance(item, dict) for item in value):
        if all(_is_record(item) for item in value):
            rows = [f"{pad} {_compact(item)}" for item in value]
        else:
            rows = [f"{pad} {_dump(item, depth + 1)}" for item in value]
        return "[\n" + ",\n".join(rows) + f"\n{pad}]"
    return _compact(value)


def _compact(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _is_record(value: dict) -> bool:
    return not any(isinstance(item, (dict, list)) for item in value.values())


def write_fixture(path: Path = FIXTURE_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_dump(build_fixture()) + "\n")


if __name__ == "__main__":
    write_fixture()
    print(f"wrote {FIXTURE_PATH}")
