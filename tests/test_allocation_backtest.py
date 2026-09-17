"""What the allocation rebalancing loop walks, pays for, and refuses.

The golden fixture is the loop's migration oracle: it was produced by the engine
this loop was ported from, running the scenarios below, before any of this code
existed. A number that moves here is a behaviour change rather than a refactor,
whatever the tests around it say.
"""

from __future__ import annotations

import json
import math
from decimal import Decimal
from pathlib import Path
from typing import Any

import pandas as pd
import pandas_market_calendars as mcal
import pytest

from ohlryn.allocation import AllocationContext, ForcedDefense
from ohlryn.backtest.allocation import (
    AllocationBacktester,
    AllocationPriceError,
    AllocationRun,
    ExecutionMode,
    RebalanceFrequency,
    SessionPoint,
    session_instant,
)
from ohlryn.backtest.allocation.schedule import (
    is_completed_month_end,
    scheduled_sessions,
    snap_to_sessions,
)
from ohlryn.calendar import CalendarId, get_calendar

FIXTURE = Path(__file__).parent / "fixtures" / "allocation-backtest-v1.json"
NYSE = get_calendar(CalendarId.NYSE_RTH)

_SHAPES: dict[str, tuple[float, float, float, float, float]] = {
    "AAA": (50.0, 0.30, 0.35, 210.0, 0.0),
    "BBB": (80.0, 0.10, 0.20, 330.0, 1.3),
    "CCC": (30.0, -0.15, 0.45, 150.0, 2.6),
    "DDD": (60.0, 0.05, 0.12, 410.0, 3.9),
    "CASH": (100.0, 0.01, 0.0, 1.0, 0.0),
}


def scenario_sessions() -> pd.DatetimeIndex:
    """The real NYSE sessions the golden scenarios walk."""
    days = mcal.get_calendar("NYSE").valid_days(start_date="2018-01-01", end_date="2019-12-31")
    return pd.DatetimeIndex(pd.to_datetime(days, utc=True)).normalize()


def scenario_prices(*, prelisting: str | None = None) -> dict[str, pd.DataFrame]:
    """Closed-form OHLC frames: no randomness, so no library version can move them."""
    sessions = scenario_sessions()
    frames: dict[str, pd.DataFrame] = {}
    for symbol, (base, drift, amplitude, period, phase) in _SHAPES.items():
        closes = [
            base
            * math.exp(
                drift * index / 252.0 + amplitude * math.sin(2 * math.pi * index / period + phase)
            )
            for index in range(len(sessions))
        ]
        opens = [
            closes[0] if index == 0 else closes[index - 1] * (1 + 0.003 * math.sin(index * 2.1))
            for index in range(len(closes))
        ]
        lows = [min(open_, close) * 0.994 for open_, close in zip(opens, closes, strict=True)]
        if prelisting == symbol:
            for index in range(250):
                closes[index] = float("nan")
                opens[index] = float("nan")
                lows[index] = float("nan")
        frames[symbol] = pd.DataFrame(
            {
                "date": sessions,
                "open": opens,
                "high": [max(o, c) * 1.005 for o, c in zip(opens, closes, strict=True)],
                "low": lows,
                "close": closes,
                "volume": [1_000_000.0] * len(closes),
            }
        )
    return frames


class Rotation:
    """Top-two momentum with a cash defense; the defense can also be forced."""

    universe = ("AAA", "BBB", "CCC", "DDD")
    defensive = "CASH"

    def compute_weights(self, context: AllocationContext) -> dict[str, float]:
        if context.forced_defense is not None:
            return {self.defensive: 1.0}
        scores: dict[str, float] = {}
        for symbol in self.universe:
            closes = context.price_data[symbol]["close"].dropna()
            if len(closes) < 130:
                continue
            score = float(closes.iloc[-1]) / float(closes.iloc[-130]) - 1.0
            if math.isfinite(score):
                scores[symbol] = score
        chosen = [
            symbol
            for symbol, score in sorted(scores.items(), key=lambda item: (-item[1], item[0]))[:2]
            if score > 0
        ]
        if not chosen:
            return {self.defensive: 1.0}
        return {symbol: 1.0 / len(chosen) for symbol in chosen}


def golden_scenarios() -> dict[str, dict[str, Any]]:
    """The scenario arguments the fixture pins, by name.

    Between them they cover both execution modes, a stop loss that forces
    defense, slippage and commission, a prelisted symbol, a start-date filter and
    explicitly requested rebalancing dates.
    """
    sessions = scenario_sessions()
    return {
        "monthly-next-open-stop-loss": {
            "prices": scenario_prices(prelisting="DDD"),
            "arguments": {
                "initial_capital": 25_000.0,
                "commission_rate": 0.002,
                "slippage_rate": 0.0025,
                "frequency": RebalanceFrequency.MONTHLY,
                "execution_mode": ExecutionMode.NEXT_OPEN,
                "portfolio_stop_loss": 0.06,
                "start_date": pd.Timestamp("2018-06-01", tz="UTC"),
            },
        },
        "requested-dates-close": {
            "prices": scenario_prices(),
            "arguments": {
                "initial_capital": 10_000.0,
                "commission_rate": 0.003,
                "execution_mode": ExecutionMode.CLOSE,
                "rebalance_dates": [
                    pd.Timestamp(moment, tz="UTC")
                    for moment in pd.date_range("2018-01-01", "2019-12-01", freq="MS")
                ],
            },
        },
        "weekly-close": {
            "prices": scenario_prices(),
            "arguments": {
                "initial_capital": 10_000.0,
                "commission_rate": 0.001,
                "frequency": RebalanceFrequency.WEEKLY,
                "execution_mode": ExecutionMode.CLOSE,
                "start_date": sessions[400],
            },
        },
    }


def run_scenario(name: str) -> AllocationRun:
    scenario = golden_scenarios()[name]
    return AllocationBacktester(
        strategy=Rotation(), price_data=scenario["prices"], **scenario["arguments"]
    ).run()


def observed(run: AllocationRun) -> dict[str, Any]:
    """The full result as comparable text: every float at full precision."""
    return {
        "equity": [
            [str(row.date), repr(float(row.equity))]
            for row in run.equity_curve.itertuples(index=False)
        ],
        "rebalances": [
            {
                "signal_date": str(record.signal_date),
                "signal_as_of": str(record.signal_as_of),
                "execution_date": str(record.execution_date),
                "execution_at": str(record.execution_at),
                "target_weights": {
                    symbol: repr(float(weight))
                    for symbol, weight in sorted(record.target_weights.items())
                },
                "portfolio_value": repr(float(record.portfolio_value)),
                "commission": repr(float(record.commission)),
                "forced_defense": None
                if record.forced_defense is None
                else record.forced_defense.value,
            }
            for record in run.rebalances
        ],
        "final_weights": {
            symbol: repr(float(weight)) for symbol, weight in sorted(run.final_weights.items())
        },
    }


@pytest.mark.parametrize("name", sorted(golden_scenarios()))
def test_the_loop_reproduces_the_engine_it_was_ported_from(name: str) -> None:
    """The oracle is the pre-migration engine, not this loop's own output.

    The fixture was generated by running these scenarios through the engine this
    code replaces. Regenerating it from here would only prove the port agrees
    with itself.
    """
    golden = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert observed(run_scenario(name)) == golden["scenarios"][name]


# ── What the loop decides ───────────────────────────────────────────────────


def flat_prices(
    sessions: pd.DatetimeIndex,
    closes: dict[str, list[float]],
    *,
    opens: dict[str, list[float]] | None = None,
    lows: dict[str, list[float]] | None = None,
) -> dict[str, pd.DataFrame]:
    return {
        symbol: pd.DataFrame(
            {
                "date": sessions,
                "open": (opens or {}).get(symbol, values),
                "low": (lows or {}).get(symbol, values),
                "close": values,
            }
        )
        for symbol, values in closes.items()
    }


class Fixed:
    """Always asks for the same target, recording every context it was given."""

    def __init__(self, weights: dict[str, float]) -> None:
        self.weights = weights
        self.seen: list[AllocationContext] = []

    def compute_weights(self, context: AllocationContext) -> dict[str, float]:
        self.seen.append(context)
        return dict(self.weights)


def test_a_monthly_run_rebalances_on_the_last_session_of_each_completed_month() -> None:
    sessions = scenario_sessions()[:90]
    strategy = Fixed({"AAA": 1.0})
    run = AllocationBacktester(
        strategy=strategy,
        price_data=flat_prices(sessions, {"AAA": [100.0] * len(sessions)}),
        commission_rate=0.0,
    ).run()

    decided = [pd.Timestamp(record.signal_date) for record in run.rebalances]
    assert decided[0] == sessions[0]
    for moment in decided[1:]:
        assert is_completed_month_end(moment, NYSE)
    assert {moment.month for moment in decided[1:]} == {1, 2, 3, 4}


def test_a_month_whose_last_session_is_missing_produces_no_decision() -> None:
    """A month cut short by the data is not a completed month.

    Deciding on it would mean rebalancing on partial information and calling the
    result a month-end signal.
    """
    sessions = list(scenario_sessions())
    month_end = next(
        index for index, moment in enumerate(sessions) if is_completed_month_end(moment, NYSE)
    )

    complete = scheduled_sessions(
        sessions[: month_end + 1], frequency=RebalanceFrequency.MONTHLY, calendar=NYSE
    )
    truncated = scheduled_sessions(
        sessions[:month_end], frequency=RebalanceFrequency.MONTHLY, calendar=NYSE
    )

    assert complete == {sessions[0], sessions[month_end]}
    assert truncated == {sessions[0]}


def test_frequencies_group_the_sessions_they_claim_to() -> None:
    sessions = list(scenario_sessions()[:60])

    daily = scheduled_sessions(sessions, frequency=RebalanceFrequency.DAILY, calendar=NYSE)
    weekly = scheduled_sessions(sessions, frequency=RebalanceFrequency.WEEKLY, calendar=NYSE)
    biweekly = scheduled_sessions(sessions, frequency=RebalanceFrequency.BIWEEKLY, calendar=NYSE)

    assert daily == set(sessions)
    assert len(weekly) > len(biweekly)
    assert weekly >= {sessions[0]} and biweekly >= {sessions[0]}
    # A weekly group ends on its last session, so the next session starts a week.
    for moment in weekly - {sessions[0], sessions[-1]}:
        following = sessions[sessions.index(moment) + 1]
        assert following.isocalendar().week != moment.isocalendar().week


def test_a_biweekly_group_is_two_weeks_wide_and_starts_where_the_year_does() -> None:
    """Counting fortnights is easy to get half a week wrong, and nothing else says so.

    `len(weekly) > len(biweekly)` survives any phase shift of the grouping, so
    the boundary itself has to be pinned.
    """
    sessions = list(scenario_sessions()[:120])
    biweekly = scheduled_sessions(sessions, frequency=RebalanceFrequency.BIWEEKLY, calendar=NYSE)

    groups = {session.isocalendar().week // 2 for session in biweekly - {sessions[0]}}
    assert len(groups) == len(biweekly - {sessions[0]})
    for session in biweekly - {sessions[0], sessions[-1]}:
        following = sessions[sessions.index(session) + 1]
        assert following.isocalendar().week // 2 != session.isocalendar().week // 2


def test_a_frequency_the_grouping_does_not_know_is_refused_not_guessed() -> None:
    """Falling through to the grouping written last is a silent fourth frequency.

    The loop normalizes before calling this, but the function is reachable on its
    own, and an unrecognised value used to mean monthly-without-the-month-end
    filter — a schedule nobody asked for, returned without complaint.
    """
    sessions = list(scenario_sessions()[:60])

    with pytest.raises(ValueError, match="nonsense"):
        scheduled_sessions(sessions, frequency="nonsense", calendar=NYSE)
    assert scheduled_sessions(sessions, frequency="weekly", calendar=NYSE) == scheduled_sessions(
        sessions, frequency=RebalanceFrequency.WEEKLY, calendar=NYSE
    )


def test_a_requested_date_that_is_not_a_session_snaps_forward() -> None:
    sessions = list(scenario_sessions()[:60])
    new_year = pd.Timestamp("2018-01-01", tz="UTC")
    assert new_year not in sessions

    resolved = snap_to_sessions([new_year], sessions)

    assert resolved == {sessions[0]}
    assert next(iter(resolved)) > new_year


def test_a_requested_date_past_the_data_falls_back_to_the_last_session() -> None:
    sessions = list(scenario_sessions()[:60])
    assert snap_to_sessions([pd.Timestamp("2030-01-01", tz="UTC")], sessions) == {sessions[-1]}


def test_requested_dates_replace_the_frequency_entirely() -> None:
    sessions = scenario_sessions()[:90]
    prices = flat_prices(sessions, {"AAA": [100.0] * len(sessions)})
    run = AllocationBacktester(
        strategy=Fixed({"AAA": 1.0}),
        price_data=prices,
        frequency=RebalanceFrequency.DAILY,
        rebalance_dates=[sessions[10], sessions[40]],
        commission_rate=0.0,
    ).run()

    assert [pd.Timestamp(record.signal_date) for record in run.rebalances] == [
        sessions[10],
        sessions[40],
    ]


def test_a_close_fill_prices_the_session_that_decided_it() -> None:
    sessions = scenario_sessions()[:5]
    prices = flat_prices(
        sessions,
        {"AAA": [100.0, 110.0, 120.0, 130.0, 140.0]},
        opens={"AAA": [90.0, 91.0, 92.0, 93.0, 94.0]},
    )
    run = AllocationBacktester(
        strategy=Fixed({"AAA": 1.0}),
        price_data=prices,
        frequency=RebalanceFrequency.DAILY,
        execution_mode=ExecutionMode.CLOSE,
        commission_rate=0.0,
    ).run()

    first = run.rebalances[0]
    assert first.execution_date == first.signal_date
    assert first.execution_at == first.signal_as_of
    # Bought 100 shares of a 100 close: the next session's close is the equity.
    assert run.equity_curve["equity"].iloc[1] == pytest.approx(11_000.0)


def test_a_next_open_fill_pays_the_gap_the_decision_could_not_see() -> None:
    sessions = scenario_sessions()[:5]
    prices = flat_prices(
        sessions,
        {"AAA": [100.0, 110.0, 120.0, 130.0, 140.0]},
        opens={"AAA": [100.0, 200.0, 210.0, 220.0, 230.0]},
    )
    strategy = Fixed({"AAA": 1.0})
    run = AllocationBacktester(
        strategy=strategy,
        price_data=prices,
        frequency=RebalanceFrequency.DAILY,
        execution_mode=ExecutionMode.NEXT_OPEN,
        commission_rate=0.0,
    ).run()

    first = run.rebalances[0]
    assert pd.Timestamp(first.signal_date) == sessions[0]
    assert pd.Timestamp(first.execution_date) == sessions[1]
    assert first.signal_as_of == session_instant(NYSE, sessions[0], SessionPoint.CLOSE)
    assert first.execution_at == session_instant(NYSE, sessions[1], SessionPoint.OPEN)
    # 10,000 at an open of 200 is 50 shares, marked at that session's 110 close.
    assert run.equity_curve["equity"].iloc[1] == pytest.approx(5_500.0)


def test_a_target_never_sees_a_row_later_than_its_own_session() -> None:
    sessions = scenario_sessions()[:40]
    strategy = Fixed({"AAA": 1.0})
    AllocationBacktester(
        strategy=strategy,
        price_data=flat_prices(sessions, {"AAA": list(range(100, 100 + len(sessions)))}),
        frequency=RebalanceFrequency.DAILY,
    ).run()

    for context in strategy.seen:
        latest = max(frame["date"].max() for frame in context.price_data.values())
        assert latest <= pd.Timestamp(context.as_of)


class CashWhenForced:
    """Holds one asset until the loop tells it defense was forced."""

    def compute_weights(self, context: AllocationContext) -> dict[str, float]:
        if context.forced_defense is not None:
            return {"CASH": 1.0}
        return {"AAA": 1.0}


def test_a_stop_loss_forces_defense_and_says_why() -> None:
    sessions = scenario_sessions()[:6]
    prices = flat_prices(
        sessions, {"AAA": [100.0, 100.0, 80.0, 80.0, 80.0, 80.0], "CASH": [10.0] * 6}
    )
    run = AllocationBacktester(
        strategy=CashWhenForced(),
        price_data=prices,
        frequency=RebalanceFrequency.MONTHLY,
        commission_rate=0.0,
        portfolio_stop_loss=0.1,
    ).run()

    forced = [record for record in run.rebalances if record.forced_defense is not None]
    assert [record.forced_defense for record in forced] == [ForcedDefense.PORTFOLIO_STOP_LOSS]
    assert dict(forced[0].target_weights) == {"CASH": 1.0}
    assert dict(run.final_weights) == {"CASH": 1.0}


def test_a_strategy_is_told_defense_was_forced_without_searching_its_parameters() -> None:
    sessions = scenario_sessions()[:6]
    prices = flat_prices(sessions, {"AAA": [100.0, 100.0, 70.0, 70.0, 70.0, 70.0]})
    strategy = Fixed({"AAA": 1.0})
    AllocationBacktester(
        strategy=strategy,
        price_data=prices,
        params={"lookback": 3},
        commission_rate=0.0,
        portfolio_stop_loss=0.1,
    ).run()

    forced = [context for context in strategy.seen if context.forced_defense is not None]
    assert forced, "a 30% drawdown did not force defense"
    assert forced[0].forced_defense is ForcedDefense.PORTFOLIO_STOP_LOSS
    assert dict(forced[0].params) == {"lookback": 3}


def test_a_stop_loss_fires_once_until_the_next_scheduled_rebalance() -> None:
    """A stop loss is a state, not a per-session test: it latches until rescheduled."""
    sessions = scenario_sessions()[:45]
    closes = [100.0] * 5 + [60.0] * (len(sessions) - 5)
    prices = flat_prices(sessions, {"AAA": closes})

    once = AllocationBacktester(
        strategy=Fixed({"AAA": 1.0}),
        price_data=prices,
        rebalance_dates=[sessions[0]],
        commission_rate=0.0,
        portfolio_stop_loss=0.1,
    ).run()
    rescheduled = AllocationBacktester(
        strategy=Fixed({"AAA": 1.0}),
        price_data=prices,
        rebalance_dates=[sessions[0], sessions[20]],
        commission_rate=0.0,
        portfolio_stop_loss=0.1,
    ).run()

    assert [record.forced_defense is not None for record in once.rebalances] == [False, True]
    assert [record.forced_defense is not None for record in rescheduled.rebalances] == [
        False,
        True,
        False,
        True,
    ]


def test_commission_and_slippage_are_both_charged_on_a_full_turnover() -> None:
    sessions = scenario_sessions()[:3]
    prices = flat_prices(sessions, {"AAA": [100.0] * 3, "BBB": [100.0] * 3})

    free = AllocationBacktester(
        strategy=Fixed({"AAA": 1.0}),
        price_data=prices,
        frequency=RebalanceFrequency.DAILY,
        commission_rate=0.0,
    ).run()
    charged = AllocationBacktester(
        strategy=Fixed({"AAA": 1.0}),
        price_data=prices,
        frequency=RebalanceFrequency.DAILY,
        commission_rate=0.001,
        slippage_rate=0.002,
    ).run()

    assert free.equity_curve["equity"].iloc[-1] == pytest.approx(10_000.0)
    assert charged.equity_curve["equity"].iloc[-1] < free.equity_curve["equity"].iloc[-1]
    assert charged.rebalances[0].commission == pytest.approx(10_000.0 * 0.001, rel=1e-9)


def test_a_symbol_that_has_not_listed_yet_is_skipped_rather_than_failing() -> None:
    sessions = scenario_sessions()[:10]
    late = [float("nan")] * 4 + [50.0] * 6
    prices = flat_prices(sessions, {"AAA": [100.0] * 10, "LATE": late})
    run = AllocationBacktester(
        strategy=Fixed({"AAA": 0.5, "LATE": 0.5}),
        price_data=prices,
        frequency=RebalanceFrequency.DAILY,
        commission_rate=0.0,
    ).run()

    # Before listing the target's half stays in cash; after it, it is bought.
    assert run.final_weights == pytest.approx({"AAA": 0.5, "LATE": 0.5})
    assert run.equity_curve["equity"].iloc[0] == pytest.approx(10_000.0)


def test_a_missing_close_for_something_held_stops_the_run() -> None:
    sessions = scenario_sessions()[:6]
    closes = [100.0, 100.0, float("nan"), 100.0, 100.0, 100.0]
    with pytest.raises(AllocationPriceError, match=r"close prices for held positions.*AAA"):
        AllocationBacktester(
            strategy=Fixed({"AAA": 1.0}),
            price_data=flat_prices(sessions, {"AAA": closes}),
            frequency=RebalanceFrequency.DAILY,
        ).run()


def test_a_missing_close_for_an_unheld_target_stops_the_run() -> None:
    sessions = scenario_sessions()[:6]
    prices = flat_prices(
        sessions,
        {"AAA": [100.0] * 6, "BBB": [100.0, 100.0, 100.0, float("nan"), 100.0, 100.0]},
    )
    targets = [{"AAA": 1.0}, {"AAA": 1.0}, {"AAA": 1.0}, {"BBB": 1.0}]

    class Switching:
        def compute_weights(self, context: AllocationContext) -> dict[str, float]:
            return targets.pop(0)

    with pytest.raises(AllocationPriceError, match=r"close prices for rebalance valuation.*BBB"):
        AllocationBacktester(
            strategy=Switching(),
            price_data=prices,
            frequency=RebalanceFrequency.DAILY,
        ).run()


def test_a_missing_low_stops_the_run_before_it_marks_a_survivable_session() -> None:
    sessions = scenario_sessions()[:6]
    lows = {"AAA": [90.0, 90.0, float("nan"), 90.0, 90.0, 90.0]}
    with pytest.raises(AllocationPriceError, match=r"low prices for held positions.*AAA"):
        AllocationBacktester(
            strategy=Fixed({"AAA": 1.0}),
            price_data=flat_prices(sessions, {"AAA": [100.0] * 6}, lows=lows),
            frequency=RebalanceFrequency.MONTHLY,
        ).run()


def test_a_close_fill_is_also_validated_against_the_session_low() -> None:
    """The low matters only when the fill happens on the session that decided it.

    A `NEXT_OPEN` decision is filled the following session, so this session's low
    says nothing about it and the same data must run.
    """
    sessions = scenario_sessions()[:6]
    prices = flat_prices(
        sessions,
        {"AAA": [100.0] * 6, "BBB": [100.0] * 6},
        lows={"BBB": [90.0, 90.0, 90.0, float("nan"), 90.0, 90.0]},
    )

    class Switching:
        """Moves into a symbol it is not holding on the fourth session."""

        def __init__(self) -> None:
            self.seen = 0

        def compute_weights(self, context: AllocationContext) -> dict[str, float]:
            self.seen += 1
            return {"AAA": 1.0} if self.seen < 4 else {"BBB": 1.0}

    with pytest.raises(AllocationPriceError, match=r"low prices for rebalance valuation.*BBB"):
        AllocationBacktester(
            strategy=Switching(),
            price_data=prices,
            frequency=RebalanceFrequency.DAILY,
            execution_mode=ExecutionMode.CLOSE,
        ).run()

    AllocationBacktester(
        strategy=Switching(),
        price_data=prices,
        frequency=RebalanceFrequency.DAILY,
        execution_mode=ExecutionMode.NEXT_OPEN,
    ).run()


def test_a_missing_open_stops_a_next_open_fill() -> None:
    sessions = scenario_sessions()[:6]
    opens = {"AAA": [100.0, -1.0, 100.0, 100.0, 100.0, 100.0]}
    with pytest.raises(AllocationPriceError, match=r"open prices for rebalance execution.*AAA"):
        AllocationBacktester(
            strategy=Fixed({"AAA": 1.0}),
            price_data=flat_prices(sessions, {"AAA": [100.0] * 6}, opens=opens),
            frequency=RebalanceFrequency.DAILY,
            execution_mode=ExecutionMode.NEXT_OPEN,
        ).run()


def test_a_book_worth_nothing_at_the_low_ends_the_run_at_zero() -> None:
    sessions = scenario_sessions()[:8]
    closes = [100.0] * 8
    lows = {"AAA": [90.0, 90.0, 1e-12, 90.0, 90.0, 90.0, 90.0, 90.0]}
    run = AllocationBacktester(
        strategy=Fixed({"AAA": 1.0}),
        price_data=flat_prices(sessions, {"AAA": closes}, lows=lows),
        frequency=RebalanceFrequency.DAILY,
        commission_rate=0.001,
    ).run()

    assert run.equity_curve["equity"].iloc[-1] == 0.0
    assert len(run.equity_curve) == 3
    assert run.final_weights == {}


def test_a_start_date_shortens_the_walk_without_shortening_the_history() -> None:
    sessions = scenario_sessions()[:60]
    strategy = Fixed({"AAA": 1.0})
    run = AllocationBacktester(
        strategy=strategy,
        price_data=flat_prices(sessions, {"AAA": [100.0 + index for index in range(60)]}),
        frequency=RebalanceFrequency.DAILY,
        start_date=sessions[40],
    ).run()

    assert pd.Timestamp(run.equity_curve["date"].iloc[0]) == sessions[40]
    assert len(run.equity_curve) == 20
    first_seen = strategy.seen[0]
    assert len(first_seen.price_data["AAA"]) == 41


def test_a_run_with_one_session_produces_nothing_to_report() -> None:
    sessions = scenario_sessions()[:1]
    run = AllocationBacktester(
        strategy=Fixed({"AAA": 1.0}),
        price_data=flat_prices(sessions, {"AAA": [100.0]}),
    ).run()

    assert run.equity_curve.empty
    assert list(run.equity_curve.columns) == ["date", "equity"]
    assert run.rebalances == ()
    assert run.final_weights == {}


# ── What the loop refuses to be configured with ─────────────────────────────


def test_a_frequency_or_mode_given_as_a_string_still_means_what_it_says() -> None:
    """A configuration dialect hands these over as strings, and identity would miss.

    The failure this pins is silent: an unrecognised `"next_open"` would fill at
    the close, charging none of the overnight gap the mode exists to charge.
    """
    sessions = scenario_sessions()[:40]
    prices = flat_prices(
        sessions,
        {"AAA": [100.0 + index for index in range(40)]},
        opens={"AAA": [200.0 + index for index in range(40)]},
    )
    arguments: dict[str, Any] = {"price_data": prices, "commission_rate": 0.0}

    as_text = AllocationBacktester(
        strategy=Fixed({"AAA": 1.0}), frequency="weekly", execution_mode="next_open", **arguments
    ).run()
    as_enum = AllocationBacktester(
        strategy=Fixed({"AAA": 1.0}),
        frequency=RebalanceFrequency.WEEKLY,
        execution_mode=ExecutionMode.NEXT_OPEN,
        **arguments,
    ).run()

    assert observed(as_text) == observed(as_enum)
    assert as_text.rebalances[0].execution_date != as_text.rebalances[0].signal_date

    with pytest.raises(ValueError, match="fortnightly"):
        AllocationBacktester(strategy=Fixed({"AAA": 1.0}), frequency="fortnightly", **arguments)


def test_the_two_parameters_that_moved_out_of_params_are_refused_there() -> None:
    """Both relocations fail silently, so presence in `params` is rejected.

    A strategy still reading `_force_defense` would go risk-on while the run
    booked a forced defense, and a configuration carrying the threshold only in
    `params` would run with no stop loss at all.
    """
    sessions = scenario_sessions()[:6]
    prices = flat_prices(sessions, {"AAA": [100.0] * 6})

    with pytest.raises(ValueError, match="forced_defense"):
        AllocationBacktester(
            strategy=Fixed({"AAA": 1.0}), price_data=prices, params={"_force_defense": False}
        )
    with pytest.raises(ValueError, match="portfolio_stop_loss argument"):
        AllocationBacktester(
            strategy=Fixed({"AAA": 1.0}), price_data=prices, params={"portfolio_stop_loss": 0.1}
        )

    # The caller that passes it both ways, as a config dialect makes it do, is fine.
    AllocationBacktester(
        strategy=Fixed({"AAA": 1.0}),
        price_data=prices,
        params={"portfolio_stop_loss": 0.1},
        portfolio_stop_loss=0.1,
    )


def test_a_threshold_that_disagrees_with_the_parameter_bag_is_refused() -> None:
    """Two readers of one number stay equal only until somebody edits one side.

    A `{**base, "portfolio_stop_loss": ...}` override applied after the argument
    was computed would stop out at one figure while every report reading
    `params` stated another, and nothing downstream could see the difference.
    """
    sessions = scenario_sessions()[:6]
    prices = flat_prices(sessions, {"AAA": [100.0] * 6})

    with pytest.raises(ValueError, match="one value"):
        AllocationBacktester(
            strategy=Fixed({"AAA": 1.0}),
            price_data=prices,
            params={"portfolio_stop_loss": 0.06},
            portfolio_stop_loss=0.10,
        )

    # A loop-only threshold is the declared design and says nothing contradictory.
    AllocationBacktester(strategy=Fixed({"AAA": 1.0}), price_data=prices, portfolio_stop_loss=0.10)

    # What is compared is the number, so a dialect that stores the threshold as
    # text or as a Decimal and passes it both ways has stated one value, not two.
    for spelling in ("0.10", Decimal("0.10"), 0.1):
        AllocationBacktester(
            strategy=Fixed({"AAA": 1.0}),
            price_data=prices,
            params={"portfolio_stop_loss": spelling},
            portfolio_stop_loss=spelling,
        )


def test_a_threshold_that_is_not_a_number_is_refused_from_either_side() -> None:
    """One definition of a threshold, so one answer wherever the value came from."""
    sessions = scenario_sessions()[:6]
    prices = flat_prices(sessions, {"AAA": [100.0] * 6})

    with pytest.raises(ValueError, match="not a number"):
        AllocationBacktester(
            strategy=Fixed({"AAA": 1.0}),
            price_data=prices,
            params={"portfolio_stop_loss": "high"},
            portfolio_stop_loss=0.10,
        )
    with pytest.raises(ValueError, match="not a number"):
        AllocationBacktester(
            strategy=Fixed({"AAA": 1.0}), price_data=prices, portfolio_stop_loss="high"
        )

    class Unconvertible:
        """Claims to be a number and then refuses, the way a sized array does."""

        def __float__(self) -> float:
            raise TypeError("length-1 arrays only")

    with pytest.raises(ValueError, match="not a number"):
        AllocationBacktester(
            strategy=Fixed({"AAA": 1.0}), price_data=prices, portfolio_stop_loss=Unconvertible()
        )


def test_a_threshold_outside_the_drawdown_band_is_refused() -> None:
    """Outside the band the loop accepts the value and then never stops out.

    `nan` and a negative threshold both fail `>= threshold` forever, and one at
    or above 1 asks for a drawdown the bankruptcy check would already have ended
    the run on. Each of them reads as "protected" at the call site and behaves as
    "no stop loss", which is the failure worth refusing rather than running.
    """
    sessions = scenario_sessions()[:6]
    prices = flat_prices(sessions, {"AAA": [100.0] * 6})

    for refused in (float("nan"), float("inf"), -0.1, 1.0, 1.5):
        with pytest.raises(ValueError, match="drawdown fraction"):
            AllocationBacktester(
                strategy=Fixed({"AAA": 1.0}), price_data=prices, portfolio_stop_loss=refused
            )

    # Zero is how the loop is told there is no stop loss, so it stays legal, and
    # so does every spelling of a real threshold inside the band.
    for accepted in (0.0, 0.06, 0.999, "0.15", Decimal("0.2")):
        AllocationBacktester(
            strategy=Fixed({"AAA": 1.0}), price_data=prices, portfolio_stop_loss=accepted
        )


def test_a_threshold_in_params_is_held_to_the_same_band() -> None:
    """The two readers agree on the number, so they agree on what a number may be."""
    sessions = scenario_sessions()[:6]
    prices = flat_prices(sessions, {"AAA": [100.0] * 6})

    with pytest.raises(ValueError, match="drawdown fraction"):
        AllocationBacktester(
            strategy=Fixed({"AAA": 1.0}),
            price_data=prices,
            params={"portfolio_stop_loss": -0.1},
            portfolio_stop_loss=-0.1,
        )


def test_a_scheduled_rebalance_supersedes_a_stop_loss_decided_the_same_session() -> None:
    """Pinned because it is surprising, not because it is desirable.

    A session can both stop out and be a scheduled rebalancing session, and the
    loop deliberately does both. Under `NEXT_OPEN` neither is filled that
    session, so the defensive target decided first is still waiting when the
    scheduled target replaces it: that decision is dropped and leaves no trace,
    while under `CLOSE` the same session books both fills. This is what the
    engine this loop was ported from did, and changing it is a policy decision
    rather than a port, so it is fixed here where it can be seen.
    """
    sessions = scenario_sessions()[:6]
    prices = flat_prices(
        sessions,
        {"AAA": [100.0, 100.0, 100.0, 60.0, 60.0, 60.0], "CASH": [10.0] * 6},
    )
    arguments: dict[str, Any] = {
        "price_data": prices,
        "rebalance_dates": [sessions[0], sessions[3]],
        "commission_rate": 0.0,
        "portfolio_stop_loss": 0.1,
    }

    deferred = AllocationBacktester(
        strategy=CashWhenForced(), execution_mode=ExecutionMode.NEXT_OPEN, **arguments
    ).run()
    immediate = AllocationBacktester(
        strategy=CashWhenForced(), execution_mode=ExecutionMode.CLOSE, **arguments
    ).run()

    def decided(run: AllocationRun) -> list[tuple[int, ForcedDefense | None]]:
        return [
            (list(sessions).index(pd.Timestamp(record.signal_date)), record.forced_defense)
            for record in run.rebalances
        ]

    stopped_out = (3, ForcedDefense.PORTFOLIO_STOP_LOSS)
    scheduled = (3, None)

    # Filling at the close books both decisions the fourth session made.
    assert stopped_out in decided(immediate)
    assert scheduled in decided(immediate)
    # Deferring the fill keeps only the second of them.
    assert stopped_out not in decided(deferred)
    assert scheduled in decided(deferred)
    # The latch clears with it, so the stop loss fires again on the next session
    # and is filled on the one after: exposure is delayed, not abandoned.
    assert (4, ForcedDefense.PORTFOLIO_STOP_LOSS) in decided(deferred)


def test_an_instant_outside_the_calendar_is_returned_unchanged() -> None:
    """Synthetic date seams in research data are not calendar defects."""
    seam = pd.Timestamp("2019-07-04", tz="UTC")
    assert session_instant(NYSE, seam, SessionPoint.CLOSE) == seam

    trading = pd.Timestamp("2019-07-03", tz="UTC")
    assert session_instant(NYSE, trading, SessionPoint.CLOSE) > trading
