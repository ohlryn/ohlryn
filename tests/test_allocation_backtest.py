"""What the allocation rebalancing loop walks, pays for, and refuses.

The golden fixture was the loop's migration oracle: it was produced by the
engine this loop was ported from, running the scenarios below, before any of
this code existed. It was regenerated on 2026-09-18 when rebalances stopped
selling the whole book, so it is a regression pin now -- a number that moves
here is a behaviour change rather than a refactor, whatever the tests around it
say. What survives of the oracle is `divergence.decisions_before`, which keeps
the pre-migration engine's own decisions so the parity claim stays checkable.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import pandas as pd
import pandas_market_calendars as mcal
import pytest

from ohlryn.allocation import AllocationContext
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
    """Top-two momentum, falling back to cash when nothing has positive momentum."""

    universe = ("AAA", "BBB", "CCC", "DDD")
    defensive = "CASH"

    def compute_weights(self, context: AllocationContext) -> dict[str, float]:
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

    Between them they cover both execution modes, slippage and commission, a
    prelisted symbol, a start-date filter and explicitly requested rebalancing
    dates.
    """
    sessions = scenario_sessions()
    return {
        "monthly-next-open-prelisting": {
            "prices": scenario_prices(prelisting="DDD"),
            "arguments": {
                "initial_capital": 25_000.0,
                "commission_rate": 0.002,
                "slippage_rate": 0.0025,
                "frequency": RebalanceFrequency.MONTHLY,
                "execution_mode": ExecutionMode.NEXT_OPEN,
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


def scenario_engine(name: str) -> AllocationBacktester:
    """The loop a scenario configures, before it has walked anything.

    Separate from `run_scenario` because publishing reads provenance off the
    engine -- the prices it loaded, the strategy it held -- and an engine that
    ran and was discarded cannot be asked.
    """

    scenario = golden_scenarios()[name]
    return AllocationBacktester(
        strategy=Rotation(), price_data=scenario["prices"], **scenario["arguments"]
    )


def run_scenario(name: str) -> AllocationRun:
    return scenario_engine(name).run()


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
            }
            for record in run.rebalances
        ],
        "final_weights": {
            symbol: repr(float(weight)) for symbol, weight in sorted(run.final_weights.items())
        },
    }


@pytest.mark.parametrize("name", sorted(golden_scenarios()))
def test_the_loop_still_decides_exactly_what_it_used_to(name: str) -> None:
    """A regression pin now, and it says so.

    This fixture was the pre-migration engine's own output, and the point of it
    was that regenerating it from here would only prove the port agrees with
    itself. That held until 2026-09-18, when the loop stopped selling the whole
    book and re-buying it every period -- a deliberate divergence, because a
    rebalance that leaves a holding where it is should not pay to move it.

    So the oracle is gone and this is a regression pin. What replaces the oracle
    is the assertion below it: across every scenario and every rebalance, *when*
    and *what* the loop decides is still identical to the engine it came from.
    Only the cost of getting there moved. The fixture records both.
    """
    golden = json.loads(FIXTURE.read_text(encoding="utf-8"))
    expected = golden["scenarios"][name]
    actual = run_scenario(name)
    # libm can differ in the last bits of the synthetic OHLC and resulting cash flows.
    expected_dates, expected_equity = zip(*expected["equity"], strict=True)
    assert [str(day) for day in actual.equity_curve["date"]] == list(expected_dates)
    assert actual.equity_curve["equity"].tolist() == pytest.approx(
        list(map(float, expected_equity)), rel=1e-12, abs=1e-9
    )
    for record, snapshot in zip(
        observed(actual)["rebalances"], expected["rebalances"], strict=True
    ):
        for key in ("portfolio_value", "commission"):
            assert float(record.pop(key)) == pytest.approx(
                float(snapshot.pop(key)), rel=1e-12, abs=1e-9
            )
        assert record == snapshot
    assert actual.final_weights == pytest.approx(
        {symbol: float(weight) for symbol, weight in expected["final_weights"].items()},
        rel=1e-12,
        abs=1e-12,
    )


@pytest.mark.parametrize("name", sorted(golden_scenarios()))
def test_only_what_a_rebalance_costs_diverged_from_the_ported_engine(name: str) -> None:
    """The divergence is turnover-shaped, and this checks it against the old engine.

    The test above compares the run to a fixture this commit regenerated, so it
    cannot say anything about the engine the loop was ported from. This one can:
    `divergence.decisions_before` holds the pre-migration engine's own decisions,
    lifted out of the fixture as it stood at `a7b8471` before the rest of it was
    overwritten. Without that block the parity claim would rest on one
    measurement taken at migration time and never checked again.

    So if a future change moves a rebalance date or a target weight, this fails
    -- and that is a different kind of change than the one the fixture documents.
    """
    golden = json.loads(FIXTURE.read_text(encoding="utf-8"))
    decisions = golden["divergence"]["unchanged"]
    before = golden["divergence"]["decisions_before"][name]
    observed_now = observed(run_scenario(name))["rebalances"]
    assert [{key: rebalance[key] for key in decisions} for rebalance in observed_now] == before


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


def test_an_instant_outside_the_calendar_is_returned_unchanged() -> None:
    """Synthetic date seams in research data are not calendar defects."""
    seam = pd.Timestamp("2019-07-04", tz="UTC")
    assert session_instant(NYSE, seam, SessionPoint.CLOSE) == seam

    trading = pd.Timestamp("2019-07-03", tz="UTC")
    assert session_instant(NYSE, trading, SessionPoint.CLOSE) > trading


def test_a_rebalance_records_what_it_actually_traded() -> None:
    """The engine already prices every symbol it moves; this keeps the result.

    Without it an allocation run can say what it *held* but not what it
    *traded*, which is the one thing a fill ledger is for.
    """

    dates = pd.date_range("2024-01-01", periods=120, freq="D", tz="UTC")
    price_data = {
        symbol: pd.DataFrame(
            {"date": dates, "open": base, "high": base, "low": base, "close": base}
        )
        for symbol, base in (("AAA", 100.0), ("BBB", 50.0))
    }

    class Half:
        def compute_weights(self, context):
            return {"AAA": 0.5, "BBB": 0.5}

    run = AllocationBacktester(
        strategy=Half(),
        price_data=price_data,
        initial_capital=10_000.0,
        commission_rate=0.001,
    ).run()

    assert len(run.rebalances) >= 2
    later = run.rebalances[1]
    assert later.fills, "a rebalance has to record what it traded"

    # Every sell before every buy, because that is the order the cash moves in.
    # Not one of each: a rebalance may be all sells, all buys, or neither.
    sides = [fill.side for fill in later.fills]
    assert sides == ["SELL"] * sides.count("SELL") + ["BUY"] * sides.count("BUY")

    # The per-symbol shares add up to what the rebalance actually paid.
    assert sum(fill.commission for fill in later.fills) == pytest.approx(later.commission)

    # And each fill explains its own notional.
    for fill in later.fills:
        assert fill.notional == pytest.approx(fill.quantity * fill.price)
        assert fill.quantity > 0
        assert fill.price > 0


def test_the_first_rebalance_sells_nothing() -> None:
    """The first rebalance starts from cash, so it has nothing to sell."""

    dates = pd.date_range("2024-01-01", periods=80, freq="D", tz="UTC")
    price_data = {
        "AAA": pd.DataFrame({"date": dates, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0})
    }

    class All:
        def compute_weights(self, context):
            return {"AAA": 1.0}

    run = AllocationBacktester(strategy=All(), price_data=price_data).run()

    first = run.rebalances[0]
    assert [fill.side for fill in first.fills] == ["BUY"]


def _flat_prices(symbols: tuple[str, ...], periods: int = 120):
    dates = pd.date_range("2024-01-01", periods=periods, freq="D", tz="UTC")
    return {
        symbol: pd.DataFrame(
            {"date": dates, "open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0}
        )
        for symbol in symbols
    }


def test_a_holding_that_does_not_move_is_not_traded() -> None:
    """A target that leaves a weight where it is produces no fill.

    Selling and re-buying it would charge commission and slippage on a position
    that never moved. A real account does not do that, and neither does the
    live planner.
    """

    class Half:
        def compute_weights(self, context):
            return {"AAA": 0.5, "BBB": 0.5}

    run = AllocationBacktester(
        strategy=Half(),
        price_data=_flat_prices(("AAA", "BBB")),
        initial_capital=10_000.0,
        # 수수료가 있으면 그것을 문 만큼 NAV 가 줄고 목표 수량도 따라 준다 --
        # 작지만 진짜 차이이고, 그것을 흡수하는 것이 tolerance 의 일이다.
        # 여기서 보려는 것은 "안 움직인 것을 돌리지 않는다" 하나다.
        commission_rate=0.0,
    ).run()

    assert len(run.rebalances) >= 2
    # 첫 회는 현금에서 들어가므로 산다. 그 뒤로는 가격도 비중도 그대로다.
    assert run.rebalances[0].fills
    for rebalance in run.rebalances[1:]:
        assert rebalance.fills == (), "움직이지 않은 책을 다시 돌렸다"
        assert rebalance.commission == 0.0


def test_the_drift_a_commission_causes_is_absorbed_by_the_tolerance() -> None:
    """Paying commission shrinks NAV and so the targets. A tolerance absorbs it."""

    class Half:
        def compute_weights(self, context):
            return {"AAA": 0.5, "BBB": 0.5}

    def run_with(tolerance: float):
        return AllocationBacktester(
            strategy=Half(),
            price_data=_flat_prices(("AAA", "BBB")),
            initial_capital=10_000.0,
            commission_rate=0.001,
            rebalance_tolerance_pct=tolerance,
        ).run()

    # Without a tolerance the drift the commission caused is traded back. It is
    # tiny and it decays -- see `_execute` -- but it is not nothing.
    untolerated = run_with(0.0).rebalances
    assert untolerated[1].fills != ()
    # At the kind of tolerance the kernel runs with, it is left alone.
    assert run_with(1.0).rebalances[1].fills == ()

    # `docs/allocation-backtest.md` quotes these two figures, so pin those and
    # not a band around them. A bound of "under 0.2%" would let the residual
    # double while the documented 0.1001% went quietly stale -- which is the
    # only thing this assertion exists to prevent.
    traded = [
        sum(fill.notional for fill in rebalance.fills) / rebalance.portfolio_value
        for rebalance in untolerated[1:]
    ]
    assert len(traded) >= 2, "'decays' needs more than one measurement to mean anything"
    assert traded[0] == pytest.approx(0.001001, rel=1e-3), (
        f"the documented first-round residual moved: {traded}"
    )
    # Each round trades back the drift the last round's commission caused, so
    # it falls by roughly the commission rate -- three orders of magnitude here.
    assert traded[1] == pytest.approx(0.000001001, rel=1e-3), (
        f"the documented decay moved: {traded}"
    )


def test_only_the_difference_is_traded_when_the_target_moves() -> None:
    """When the target moves, only the difference is traded."""

    class Drifting:
        def __init__(self) -> None:
            self.calls = 0

        def compute_weights(self, context):
            self.calls += 1
            return {"AAA": 0.5, "BBB": 0.5} if self.calls == 1 else {"AAA": 0.6, "BBB": 0.4}

    run = AllocationBacktester(
        strategy=Drifting(),
        price_data=_flat_prices(("AAA", "BBB")),
        initial_capital=10_000.0,
        commission_rate=0.0,
    ).run()

    second = run.rebalances[1]
    traded = {fill.symbol: (fill.side, fill.quantity) for fill in second.fills}
    # 50% -> 60% buys the 10%, not the whole 50 shares.
    assert traded["AAA"][0] == "BUY"
    assert traded["AAA"][1] == pytest.approx(10.0, rel=1e-3)
    assert traded["BBB"][0] == "SELL"
    assert traded["BBB"][1] == pytest.approx(10.0, rel=1e-3)


def test_a_drift_inside_the_tolerance_is_left_alone() -> None:
    """The kernel's own rule: a small drift is not worth paying to correct."""

    class Nudging:
        def __init__(self) -> None:
            self.calls = 0

        def compute_weights(self, context):
            self.calls += 1
            # A target 0.5% off, which is inside a 1% tolerance.
            return {"AAA": 0.5, "BBB": 0.5} if self.calls == 1 else {"AAA": 0.505, "BBB": 0.495}

    def run_with(tolerance: float):
        return AllocationBacktester(
            strategy=Nudging(),
            price_data=_flat_prices(("AAA", "BBB")),
            initial_capital=10_000.0,
            commission_rate=0.0,
            rebalance_tolerance_pct=tolerance,
        ).run()

    assert run_with(1.0).rebalances[1].fills == ()
    # At tolerance 0 it matches exactly -- the default, with no hidden policy.
    assert run_with(0.0).rebalances[1].fills != ()


def test_the_tolerance_is_ranged_like_the_kernel_is() -> None:
    class FullyInvested:
        def compute_weights(self, context):
            return {"AAA": 1.0}

    for bad in (-1.0, 101.0):
        with pytest.raises(ValueError, match="rebalance_tolerance_pct"):
            AllocationBacktester(
                strategy=FullyInvested(),
                price_data=_flat_prices(("AAA",)),
                rebalance_tolerance_pct=bad,
            )


def _allocation_spec(**overrides):
    from ohlryn.backtest.allocation.spec import AllocationSpec

    fields = {
        "strategy": "half",
        "universe": ["AAA", "BBB"],
        "initial_capital": 10_000.0,
        "commission_rate": 0.001,
        "slippage_rate": 0.0,
        "frequency": "monthly",
        "execution_mode": "close",
        "reporting_currency": "USD",
    }
    return AllocationSpec(**{**fields, **overrides})


def test_an_allocation_spec_answers_what_a_run_manifest_asks() -> None:
    """The four `RunSpec` questions, and the gate a manifest puts them through.

    Nothing in the tree constructed one of these before, so the Protocol's
    second implementer -- the whole reason `RunSpec` exists -- went unexercised.
    """

    from ohlryn.backtest.artifacts import _copy_spec
    from ohlryn.backtest.spec import RunSpec, SpecProvenance

    spec = _allocation_spec()
    assert isinstance(spec, RunSpec)
    assert spec.provenance() == SpecProvenance(strategy_ids=("half",), data_ids=("AAA", "BBB"))

    # The universe is what this run read, so it is what `data_fingerprints` covers.
    assert spec.provenance().data_ids == spec.universe

    copied = _copy_spec(spec)
    assert type(copied) is type(spec)
    assert copied.fingerprint() == spec.fingerprint()
    assert copied.snapshot() == spec.snapshot()


def test_an_allocation_spec_fingerprint_cannot_be_moved_after_it_is_taken() -> None:
    """`params` is frozen all the way down, not just at the top.

    A shallow copy keeps the promise only for the keys: a caller holding a
    nested dict could still change what the digest described.
    """

    nested = {"bands": {"upper": 1}}
    spec = _allocation_spec(params={"nested": nested, "flat": 1})
    taken = spec.fingerprint()

    nested["bands"]["upper"] = 2
    assert spec.fingerprint() == taken, "a nested mutable moved the digest"

    with pytest.raises(TypeError):
        spec.params["flat"] = 2  # type: ignore[index]
    with pytest.raises(TypeError):
        spec.params["nested"]["bands"]["upper"] = 3  # type: ignore[index]


def test_an_allocation_spec_universe_survives_the_copy_round_trip() -> None:
    """`copy()` rehydrates from the snapshot, where the universe is a list."""

    spec = _allocation_spec(universe=("AAA", "BBB", "CCC"))
    assert spec.copy().universe == ("AAA", "BBB", "CCC")
    # Omitted rather than `None`: the default already is an empty mapping, so
    # accepting `None` too would only buy an annotation that lies about it.
    assert _allocation_spec().params == {}
