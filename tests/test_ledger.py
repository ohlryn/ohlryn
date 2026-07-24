from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from ohlryn.backtest.spec import (
    AccountSpec,
    CostComponentSpec,
    CostModelSpec,
    InstrumentSpec,
    MarginSpec,
)
from ohlryn.models.trade import PositionSide


def _account(initial_cash: int | float = 1000, policy: str = "cash") -> AccountSpec:
    leverage = 1 if policy == "cash" else 5
    return AccountSpec(
        settlement_currency="USDT",
        initial_cash=initial_cash,
        margin=MarginSpec(
            policy=policy,
            leverage=leverage,
            borrow_enabled=False,
            naked_short_enabled=False,
        ),
    )


def _instrument(
    instrument_id: str = "TOY-USDT",
    settlement_currency: str = "USDT",
    multiplier: int | float = 1,
) -> InstrumentSpec:
    return InstrumentSpec(
        id=instrument_id,
        currency="TOY",
        settlement_currency=settlement_currency,
        instrument_type="spot",
        multiplier=multiplier,
        tick_size=0.01,
        quantity_step=0.01,
    )


def _cost_model(
    commission_rate: int | float = 0.001,
    slippage_rate: int | float = 0,
    funding_enabled: bool = False,
) -> CostModelSpec:
    return CostModelSpec(
        commission=CostComponentSpec(enabled=True, model="proportional", rate=commission_rate),
        slippage=(
            CostComponentSpec(enabled=True, model="proportional", rate=slippage_rate)
            if slippage_rate
            else CostComponentSpec(enabled=False, model="none", rate=0)
        ),
        funding=(
            CostComponentSpec(enabled=True, model="fixed_rate", rate=0.0001)
            if funding_enabled
            else CostComponentSpec(enabled=False, model="none", rate=0)
        ),
    )


def _ledger(**overrides):
    from ohlryn.backtest.ledger import AccountLedger

    arguments = {
        "account": _account(),
        "instruments": (_instrument(),),
        "cost_model": _cost_model(),
    }
    arguments.update(overrides)
    return AccountLedger(**arguments)


_T0 = datetime(2026, 1, 1, tzinfo=UTC)


def _t(hours: int) -> datetime:
    return _T0 + timedelta(hours=hours)


def _open(ledger, *, price: int | float = 11, quantity: int | float = 9, hour: int = 1):
    return ledger.open_position(
        position_id="pos-1",
        instrument_id="TOY-USDT",
        side=PositionSide.LONG,
        quantity=quantity,
        reference_price=price,
        timestamp=_t(hour),
        signal_time=_t(hour - 1),
    )


class TestLedgerConstruction:
    def test_cash_ledger_starts_at_initial_cash_with_no_events(self) -> None:
        ledger = _ledger()

        snapshot = ledger.snapshot()

        assert ledger.cash == 1000
        assert snapshot.cash == 1000
        assert snapshot.open_positions == ()
        assert snapshot.fills == ()
        assert snapshot.trades == ()
        assert snapshot.equity == ()
        assert snapshot.costs.events == ()

    @pytest.mark.parametrize("policy", ["cross", "isolated"])
    def test_non_cash_margin_fails_fast(self, policy: str) -> None:
        from ohlryn.backtest.spec import SpecValidationError

        with pytest.raises(SpecValidationError, match="cash margin"):
            _ledger(account=_account(policy=policy))

    def test_cash_leverage_below_one_fails_fast(self) -> None:
        from ohlryn.backtest.spec import SpecValidationError

        account = AccountSpec(
            settlement_currency="USDT",
            initial_cash=1000,
            margin=MarginSpec(
                policy="cash",
                leverage=0.5,
                borrow_enabled=False,
                naked_short_enabled=False,
            ),
        )

        with pytest.raises(SpecValidationError, match="leverage"):
            _ledger(account=account)

    def test_fx_conversion_fails_fast(self) -> None:
        from ohlryn.backtest.spec import FxConversionSpec, FxRateSpec, SpecValidationError

        account = AccountSpec(
            settlement_currency="USDT",
            initial_cash=1000,
            margin=MarginSpec(
                policy="cash",
                leverage=1,
                borrow_enabled=False,
                naked_short_enabled=False,
            ),
            fx_conversion=FxConversionSpec(
                model="external_series",
                rates=(FxRateSpec("KRW", "USDT", "krw-usdt-daily"),),
            ),
        )

        with pytest.raises(SpecValidationError, match="FX"):
            _ledger(account=account)

    def test_enabled_funding_fails_fast(self) -> None:
        from ohlryn.backtest.spec import SpecValidationError

        with pytest.raises(SpecValidationError, match="funding"):
            _ledger(cost_model=_cost_model(funding_enabled=True))

    def test_mixed_settlement_currency_fails_fast(self) -> None:
        from ohlryn.backtest.spec import SpecValidationError

        with pytest.raises(SpecValidationError, match="settlement"):
            _ledger(instruments=(_instrument(settlement_currency="KRW"),))

    def test_duplicate_instrument_id_fails_fast(self) -> None:
        from ohlryn.backtest.spec import SpecValidationError

        with pytest.raises(SpecValidationError, match="duplicate"):
            _ledger(instruments=(_instrument(), _instrument()))

    def test_empty_instruments_fail_fast(self) -> None:
        from ohlryn.backtest.spec import SpecValidationError

        with pytest.raises(SpecValidationError, match="instrument"):
            _ledger(instruments=())


class TestOpenPosition:
    def test_long_open_debits_notional_plus_commission(self) -> None:
        ledger = _ledger()

        fill = _open(ledger)

        assert fill.execution_price == 11
        assert fill.execution_notional == 99.0
        assert fill.commission == pytest.approx(0.099)
        assert fill.slippage == 0
        assert fill.cash_delta == pytest.approx(-99.099)
        assert ledger.cash == pytest.approx(1000 - 99.099)
        snapshot = ledger.snapshot()
        assert [position.position_id for position in snapshot.open_positions] == ["pos-1"]
        assert snapshot.open_positions[0].entry_execution_price == 11

    def test_slippage_worsens_long_entry_price_and_is_recorded_separately(self) -> None:
        ledger = _ledger(cost_model=_cost_model(slippage_rate=0.01))

        fill = _open(ledger, price=100, quantity=1)

        assert fill.execution_price == pytest.approx(101.0)
        assert fill.slippage == pytest.approx(1.0)
        components = [event.component.value for event in ledger.snapshot().costs.events]
        assert components == ["commission", "slippage"]

    def test_short_open_fails_fast_under_cash_margin(self) -> None:
        from ohlryn.backtest.spec import SpecValidationError

        ledger = _ledger()

        with pytest.raises(SpecValidationError, match="short"):
            ledger.open_position(
                position_id="pos-1",
                instrument_id="TOY-USDT",
                side=PositionSide.SHORT,
                quantity=1,
                reference_price=11,
                timestamp=_t(1),
                signal_time=_t(0),
            )

    def test_insufficient_cash_rejects_entry(self) -> None:
        from ohlryn.backtest.spec import SpecValidationError

        ledger = _ledger(account=_account(initial_cash=99))

        with pytest.raises(SpecValidationError, match="cash"):
            _open(ledger)
        assert ledger.cash == 99
        assert ledger.snapshot().fills == ()

    def test_unknown_instrument_rejects_entry(self) -> None:
        from ohlryn.backtest.spec import SpecValidationError

        ledger = _ledger()

        with pytest.raises(SpecValidationError, match="instrument"):
            ledger.open_position(
                position_id="pos-1",
                instrument_id="OTHER-USDT",
                side=PositionSide.LONG,
                quantity=1,
                reference_price=11,
                timestamp=_t(1),
                signal_time=_t(0),
            )

    def test_duplicate_position_id_rejects_entry(self) -> None:
        from ohlryn.backtest.spec import SpecValidationError

        ledger = _ledger()
        _open(ledger, quantity=1)

        with pytest.raises(SpecValidationError, match="position_id"):
            _open(ledger, quantity=1, hour=2)

    def test_fill_before_signal_rejects_entry(self) -> None:
        from ohlryn.backtest.spec import SpecValidationError

        ledger = _ledger()

        with pytest.raises(SpecValidationError, match="signal"):
            ledger.open_position(
                position_id="pos-1",
                instrument_id="TOY-USDT",
                side=PositionSide.LONG,
                quantity=1,
                reference_price=11,
                timestamp=_t(0),
                signal_time=_t(1),
            )


class TestClosePosition:
    def test_close_credits_notional_minus_commission_and_realizes_pnl(self) -> None:
        ledger = _ledger()
        _open(ledger)

        fill, trade = ledger.close_position(
            position_id="pos-1",
            reference_price=14,
            timestamp=_t(3),
            signal_time=_t(2),
        )

        assert fill.execution_notional == pytest.approx(126.0)
        assert fill.commission == pytest.approx(0.126)
        assert fill.cash_delta == pytest.approx(126.0 - 0.126)
        assert trade.gross_pnl == pytest.approx(27.0)
        assert trade.net_pnl == pytest.approx(27.0 - 0.099 - 0.126)
        assert trade.entry_execution_price == 11
        assert trade.exit_execution_price == 14
        assert ledger.cash == pytest.approx((1000 - 99.099) + (126.0 - 0.126))
        assert ledger.snapshot().open_positions == ()
        assert [item.position_id for item in ledger.snapshot().trades] == ["pos-1"]

    def test_close_unknown_position_fails(self) -> None:
        from ohlryn.backtest.spec import SpecValidationError

        ledger = _ledger()

        with pytest.raises(SpecValidationError, match="position"):
            ledger.close_position(
                position_id="pos-1",
                reference_price=14,
                timestamp=_t(3),
                signal_time=_t(2),
            )

    def test_cash_is_additive_across_the_position_lifecycle(self) -> None:
        ledger = _ledger()
        entry = _open(ledger)
        exit_fill, _ = ledger.close_position(
            position_id="pos-1",
            reference_price=14,
            timestamp=_t(3),
            signal_time=_t(2),
        )

        assert ledger.cash == 1000 + entry.cash_delta + exit_fill.cash_delta

    def test_cost_ledger_records_each_application_exactly_once(self) -> None:
        ledger = _ledger()
        _open(ledger)
        ledger.close_position(
            position_id="pos-1",
            reference_price=14,
            timestamp=_t(3),
            signal_time=_t(2),
        )

        costs = ledger.snapshot().costs
        assert costs.commission_total == pytest.approx(0.099 + 0.126)
        assert costs.slippage_total == 0
        assert costs.funding_total == 0
        application_ids = [event.application_id for event in costs.events]
        assert len(application_ids) == len(set(application_ids)) == 4


class TestEquity:
    def test_equity_without_positions_is_cash(self) -> None:
        ledger = _ledger()

        event = ledger.record_equity(timestamp=_t(0), marks={})

        assert event.equity == 1000
        assert event.cash == 1000
        assert event.unrealized_pnl == 0

    def test_equity_marks_open_long_position_to_market(self) -> None:
        ledger = _ledger()
        _open(ledger)

        event = ledger.record_equity(timestamp=_t(1), marks={"TOY-USDT": 12})

        assert event.equity == pytest.approx((1000 - 99.099) + 9 * 12)
        assert event.unrealized_pnl == pytest.approx((12 - 11) * 9)

    def test_equity_requires_marks_for_exactly_the_open_instruments(self) -> None:
        from ohlryn.backtest.spec import SpecValidationError

        ledger = _ledger()
        _open(ledger)

        with pytest.raises(SpecValidationError, match="mark"):
            ledger.record_equity(timestamp=_t(1), marks={})
        with pytest.raises(SpecValidationError, match="mark"):
            ledger.record_equity(
                timestamp=_t(1),
                marks={"TOY-USDT": 12, "OTHER-USDT": 5},
            )

    def test_equity_sums_marked_value_across_open_instruments(self) -> None:
        ledger = _ledger(
            instruments=(
                _instrument(),
                _instrument(instrument_id="ALT-USDT", multiplier=10),
            ),
        )
        _open(ledger)
        ledger.open_position(
            position_id="pos-2",
            instrument_id="ALT-USDT",
            side=PositionSide.LONG,
            quantity=2,
            reference_price=5,
            timestamp=_t(1),
            signal_time=_t(0),
        )

        event = ledger.record_equity(timestamp=_t(2), marks={"TOY-USDT": 12, "ALT-USDT": 6})

        expected_cash = 1000 - 99.099 - (2 * 5 * 10 * 1.001)
        assert event.cash == pytest.approx(expected_cash)
        assert event.position_value == pytest.approx(9 * 12 + 2 * 6 * 10)
        assert event.unrealized_pnl == pytest.approx((12 - 11) * 9 + (6 - 5) * 2 * 10)
        assert event.equity == pytest.approx(expected_cash + 9 * 12 + 2 * 6 * 10)

    def test_equity_timestamps_must_strictly_increase(self) -> None:
        from ohlryn.backtest.spec import SpecValidationError

        ledger = _ledger()
        ledger.record_equity(timestamp=_t(0), marks={})

        with pytest.raises(SpecValidationError, match="strictly"):
            ledger.record_equity(timestamp=_t(0), marks={})


class TestDeterminism:
    def _run_lifecycle(self):
        ledger = _ledger()
        ledger.record_equity(timestamp=_t(0), marks={})
        _open(ledger)
        ledger.record_equity(timestamp=_t(1), marks={"TOY-USDT": 12})
        ledger.close_position(
            position_id="pos-1",
            reference_price=14,
            timestamp=_t(3),
            signal_time=_t(2),
        )
        ledger.record_equity(timestamp=_t(3), marks={})
        return ledger.snapshot()

    def test_identical_inputs_produce_identical_snapshots(self) -> None:
        first = self._run_lifecycle()
        second = self._run_lifecycle()

        assert first == second

    def test_snapshot_containers_are_immutable_tuples(self) -> None:
        snapshot = self._run_lifecycle()

        assert isinstance(snapshot.open_positions, tuple)
        assert isinstance(snapshot.fills, tuple)
        assert isinstance(snapshot.trades, tuple)
        assert isinstance(snapshot.equity, tuple)
