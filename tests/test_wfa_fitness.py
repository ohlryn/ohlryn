"""What makes one candidate beat another, and when the arithmetic has no answer."""

from __future__ import annotations

import math
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from ohlryn._validation import SpecValidationError
from ohlryn.backtest.report_definitions import REPORT_DEFINITIONS
from ohlryn.backtest.reporting import (
    CanonicalReportModel,
    DatasetAvailability,
    DatasetState,
    EquityPoint,
    ReportSourceIdentity,
    TradeResult,
)
from ohlryn.wfa import (
    CONFIDENCE_SAMPLE_CAP,
    STANDARD_FITNESS,
    FitnessObservation,
    FitnessScore,
    cagr,
    calmar,
    net_trade_returns,
    resolve_standard_fitness,
    sortino,
    sqn,
)

_EPOCH = datetime(2024, 1, 1, tzinfo=UTC)
_CAPITAL = 1_000.0


def _source() -> ReportSourceIdentity:
    return ReportSourceIdentity(
        artifact_schema_version=1,
        run_id="wfa-fitness",
        artifact_content_fingerprint="a" * 64,
        manifest_fingerprint="b" * 64,
        engine_version="test",
        reporting_currency="USDT",
    )


def _trade(index: int, net_pnl: float, *, gross_pnl: float | None = None) -> TradeResult:
    return TradeResult(
        trade_id=f"t{index:03d}",
        identity_kind="synthetic",
        strategy_id="example",
        instrument_id="TOY-USDT",
        side="long",
        opened_at=_EPOCH + timedelta(days=index),
        closed_at=_EPOCH + timedelta(days=index, hours=1),
        quantity=1.0,
        gross_pnl=net_pnl if gross_pnl is None else gross_pnl,
        net_pnl=net_pnl,
    )


def _observation(
    net_results: list[float],
    *,
    equity: list[float] | None = None,
    span_days: int | None = None,
    gross_results: list[float] | None = None,
) -> FitnessObservation:
    """One finished run whose trades return the amounts handed in."""

    trades = tuple(
        _trade(index, value, gross_pnl=None if gross_results is None else gross_results[index])
        for index, value in enumerate(net_results)
    )
    if equity is None:
        equity = [_CAPITAL, _CAPITAL + sum(net_results)]
    last = span_days if span_days is not None else max(len(equity) - 1, 1)
    steps = [
        _EPOCH + timedelta(days=round(last * position / max(len(equity) - 1, 1)))
        for position in range(len(equity))
    ]
    present = DatasetAvailability(DatasetState.PRESENT)
    model = CanonicalReportModel(
        source=_source(),
        equity=tuple(
            EquityPoint(timestamp=moment, equity=value)
            for moment, value in zip(steps, equity, strict=True)
        ),
        trades=trades,
        equity_availability=present,
        trades_availability=present,
        costs_availability=DatasetAvailability(DatasetState.UNAVAILABLE, "no-ledger"),
        liquidations_availability=DatasetAvailability(DatasetState.UNAVAILABLE, "none"),
    )
    return FitnessObservation(report=model)


class TestReturnBasis:
    def test_returns_are_priced_after_costs(self) -> None:
        """Selecting on the pre-cost result would leave commission out entirely.

        The candidates that pay the most commission are the ones that trade most
        often, so a search blind to it leans toward frequency for a reason that
        is not about the market.
        """

        observation = _observation([5.0, 5.0], gross_results=[50.0, 50.0])

        assert net_trade_returns(observation.report) == [5.0 / 1_000.0, 5.0 / 1_005.0]

    def test_capital_compounds_in_the_order_trades_opened(self) -> None:
        # The denominator is the capital that sized the trade, so the second
        # trade is scored against what the first one left behind.
        returns = net_trade_returns(_observation([100.0, 100.0]).report)

        assert returns == [100.0 / 1000.0, 100.0 / 1100.0]

    def test_a_trade_with_no_stated_net_result_is_dropped(self) -> None:
        """A producer may state the gross result and not the net one.

        Scoring it against the gross figure would price one trade before costs
        and its neighbours after them, which is not a basis at all.
        """

        present = DatasetAvailability(DatasetState.PRESENT)
        priced, unpriced = _trade(0, 100.0), _trade(1, 0.0)
        unpriced = replace(unpriced, net_pnl=None, gross_pnl=50.0)
        model = CanonicalReportModel(
            source=_source(),
            equity=(
                EquityPoint(timestamp=_EPOCH, equity=_CAPITAL),
                EquityPoint(timestamp=_EPOCH + timedelta(days=2), equity=_CAPITAL + 150.0),
            ),
            trades=(priced, unpriced),
            equity_availability=present,
            trades_availability=present,
            costs_availability=DatasetAvailability(DatasetState.UNAVAILABLE, "no-ledger"),
            liquidations_availability=DatasetAvailability(DatasetState.UNAVAILABLE, "none"),
        )

        assert net_trade_returns(model) == [100.0 / _CAPITAL]

    def test_a_run_that_loses_everything_reports_no_returns(self) -> None:
        # Every later trade would be a share of nothing.
        assert net_trade_returns(_observation([-1000.0, 50.0]).report) is None


class TestSqn:
    def test_the_score_is_mean_over_dispersion_scaled_by_the_sample(self) -> None:
        results = [10.0, -5.0, 20.0, -2.0, 8.0]
        observation = _observation(results)
        returns = net_trade_returns(observation.report)
        assert returns is not None
        mean = sum(returns) / len(returns)
        deviation = math.sqrt(sum((value - mean) ** 2 for value in returns) / (len(returns) - 1))

        expected = mean / deviation * math.sqrt(len(returns))
        assert sqn(observation).value == pytest.approx(expected)

    def test_the_sample_scaling_stops_at_the_cap(self) -> None:
        """Otherwise trading more often beats trading better.

        At an identical edge per trade an uncapped root scores four times the
        trades twice as well, so the search would drift toward frequency rather
        than toward edge. Past the cap the count stops entering the score, which
        is what this pins: the scaling is the cap's root, not the sample's.
        """

        results = [10.0, -5.0] * (CONFIDENCE_SAMPLE_CAP - 25)
        assert len(results) > CONFIDENCE_SAMPLE_CAP
        observation = _observation(results)
        returns = net_trade_returns(observation.report)
        assert returns is not None
        mean = sum(returns) / len(returns)
        deviation = math.sqrt(sum((value - mean) ** 2 for value in returns) / (len(returns) - 1))

        assert sqn(observation).value == pytest.approx(
            mean / deviation * math.sqrt(CONFIDENCE_SAMPLE_CAP)
        )
        assert sqn(observation).value != pytest.approx(mean / deviation * math.sqrt(len(returns)))

    def test_one_trade_has_no_dispersion_to_divide_by(self) -> None:
        score = sqn(_observation([10.0]))

        assert not score.scored
        assert score.reason is not None
        assert "two scored trades" in score.reason

    def test_identical_returns_have_no_dispersion_either(self) -> None:
        # Constructed so the compounding denominator does not separate them.
        score = sqn(_observation([0.0, 0.0, 0.0]))

        assert not score.scored
        assert score.reason is not None
        assert "dispersion" in score.reason


class TestSortino:
    def test_only_the_dispersion_that_hurt_is_counted(self) -> None:
        observation = _observation([10.0, -5.0, 20.0, -2.0, 8.0])

        assert sortino(observation).value > sqn(observation).value

    def test_the_downside_is_taken_over_every_trade_not_only_the_losers(self) -> None:
        """Two bad trades out of many is a small downside, not a tight one.

        Measuring the spread within the losers alone would report a candidate
        that rarely loses as one whose losses are erratic.
        """

        returns = net_trade_returns(_observation([10.0, 10.0, 10.0, -5.0]).report)
        assert returns is not None
        expected_downside = math.sqrt(sum(min(value, 0.0) ** 2 for value in returns) / len(returns))
        mean = sum(returns) / len(returns)

        assert sortino(_observation([10.0, 10.0, 10.0, -5.0])).value == pytest.approx(
            mean / expected_downside * math.sqrt(len(returns))
        )

    def test_a_run_that_never_lost_has_no_downside_to_divide_by(self) -> None:
        score = sortino(_observation([10.0, 20.0]))

        assert not score.scored
        assert score.reason is not None
        assert "downside" in score.reason


class TestTimeBasedScores:
    def test_cagr_is_the_metric_the_engine_already_publishes(self) -> None:
        """A second implementation would be a second answer on the same run."""

        observation = _observation([100.0], equity=[1_000.0, 1_100.0], span_days=365)
        published = REPORT_DEFINITIONS.build("growth-profile", observation.report)

        assert cagr(observation).value == pytest.approx(published.metrics["cagr"].value)

    def test_calmar_divides_that_growth_by_the_published_drawdown(self) -> None:
        observation = _observation([100.0], equity=[1_000.0, 800.0, 1_100.0], span_days=365)
        growth = REPORT_DEFINITIONS.build("growth-profile", observation.report)
        summary = REPORT_DEFINITIONS.build("generic-summary", observation.report)
        depth = abs(summary.metrics["mtm_mdd"].value)

        assert depth > 0
        assert calmar(observation).value == pytest.approx(growth.metrics["cagr"].value / depth)

    def test_a_run_that_never_declined_has_no_drawdown_to_divide_by(self) -> None:
        score = calmar(_observation([100.0], equity=[1_000.0, 1_100.0], span_days=365))

        assert not score.scored
        assert score.reason is not None
        assert "drawdown" in score.reason


class TestVocabulary:
    def test_the_sample_cap_is_the_published_number(self) -> None:
        # The cap is part of what the fitness is, not an implementation choice:
        # documents and reports quote it, so moving it changes the contract.
        assert CONFIDENCE_SAMPLE_CAP == 100

    def test_the_shipped_names_are_exactly_the_four_declared(self) -> None:
        assert sorted(STANDARD_FITNESS) == ["cagr", "calmar", "sortino", "sqn"]

    @pytest.mark.parametrize("name", ["cagr", "calmar", "sortino", "sqn"])
    def test_each_name_resolves_to_its_function(self, name: str) -> None:
        assert resolve_standard_fitness(name) is STANDARD_FITNESS[name]

    @pytest.mark.parametrize("name", ["sharpe", "SQN", "", 1, None])
    def test_a_name_outside_the_vocabulary_is_refused(self, name: object) -> None:
        # A document can only name what shipped, so no document can reach code
        # the process reading it did not already import.
        with pytest.raises(SpecValidationError, match="must be one of"):
            resolve_standard_fitness(name)

    def test_larger_is_better_for_every_shipped_function(self) -> None:
        """The direction is stated once so no implementation has to negate.

        An objective expressed as a loss fails silently when a sign is dropped:
        the search selects the worst candidate in every window and the schedule
        that comes out looks ordinary.
        """

        weak = _observation(
            [10.0, -5.0, 8.0, -6.0], equity=[1_000.0, 900.0, 1_007.0], span_days=365
        )
        strong = _observation(
            [30.0, -1.0, 28.0, -2.0], equity=[1_000.0, 990.0, 1_055.0], span_days=365
        )

        for name, function in STANDARD_FITNESS.items():
            weak_score, strong_score = function(weak), function(strong)
            assert weak_score.scored and strong_score.scored, name
            assert strong_score.value > weak_score.value, name


class TestScoreShape:
    def test_a_score_states_either_a_value_or_a_reason(self) -> None:
        # Both would let a caller read a number and a refusal from one answer.
        with pytest.raises(SpecValidationError):
            FitnessScore(value=1.0, reason="also this")
        with pytest.raises(SpecValidationError):
            FitnessScore()

    def test_a_non_finite_value_is_refused(self) -> None:
        from ohlryn.wfa import scored

        with pytest.raises(SpecValidationError, match="must be finite"):
            scored(math.inf)
