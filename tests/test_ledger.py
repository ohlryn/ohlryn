from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from ohlryn.backtest.spec import (
    AccountSpec,
    CostComponentSpec,
    CostModelSpec,
    FixedFxRateSpec,
    FundingCostSpec,
    FxConversionSpec,
    FxRateSpec,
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
            max_leverage=leverage,
            short_enabled=False,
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
        funding=FundingCostSpec(enabled=funding_enabled),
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


def test_fixed_fx_spot_and_perp_share_account_currency_without_losing_native_receipts() -> None:
    """The fixed-rate slice uses the same arithmetic as the dated-rate fixture."""
    from ohlryn.backtest.ledger import AccountLedger

    account = AccountSpec(
        settlement_currency="USDT",
        initial_cash=1000,
        margin=MarginSpec(policy="cross", max_leverage=2, short_enabled=True),
        fx_conversion=FxConversionSpec(
            model="fixed_rate", rates=(FixedFxRateSpec("USD", "USDT", 1.1),)
        ),
    )
    spot = InstrumentSpec("AAPL", "AAPL", "USD", "spot", 1)
    perp = InstrumentSpec("BTC/USDT:USDT", "BTC", "USDT", "perpetual", 1)
    ledger = AccountLedger(account, (spot, perp), _cost_model(commission_rate=0.01))
    stock_open = ledger.open_position(
        position_id="stock",
        instrument_id="AAPL",
        side=PositionSide.LONG,
        quantity=1,
        reference_price=100,
        timestamp=_t(1),
        signal_time=_t(1),
    )
    ledger.open_position(
        position_id="perp",
        instrument_id="BTC/USDT:USDT",
        side=PositionSide.LONG,
        quantity=1,
        reference_price=100,
        timestamp=_t(1),
        signal_time=_t(1),
        leverage=2,
    )
    assert stock_open.execution_price == 100
    assert stock_open.native_execution_notional == 100
    assert stock_open.fx_rate == 1.1
    assert stock_open.commission == pytest.approx(1.1)
    assert ledger.cash == pytest.approx(887.9)
    t0 = ledger.record_equity(timestamp=_t(1), marks={"AAPL": 100, "BTC/USDT:USDT": 100})
    assert t0.equity == pytest.approx(997.9)
    assert t0.position_value == pytest.approx(210)

    ledger.apply_funding(position_id="perp", reference_price=90, timestamp=_t(2), rate=0.5 / 90)
    t1 = ledger.record_equity(timestamp=_t(2), marks={"AAPL": 110, "BTC/USDT:USDT": 90})
    assert t1.equity == pytest.approx(997.9 + 11 - 10 - 0.5)

    reduction = ledger.reduce_position(
        position_id="stock",
        quantity=0.5,
        reference_price=110,
        timestamp=_t(3),
        signal_time=_t(3),
    )
    assert reduction.native_execution_notional == pytest.approx(55)
    assert reduction.commission == pytest.approx(0.605)
    t2 = ledger.record_equity(timestamp=_t(3), marks={"AAPL": 110, "BTC/USDT:USDT": 90})
    assert t2.equity == pytest.approx(997.795)


def test_dated_fx_spot_partial_close_and_perp_funding_reconcile_in_account_currency(
    tmp_path,
) -> None:
    from ohlryn.backtest.fx import FxRateBook
    from ohlryn.backtest.ledger import AccountLedger

    fx_dir = tmp_path / "fx"
    fx_dir.mkdir()
    (fx_dir / "usd-usdt.csv").write_text(
        "observed_at,available_at,rate\n"
        "2026-01-01T00:58:00Z,2026-01-01T00:59:00Z,1.1\n"
        "2026-01-01T01:58:00Z,2026-01-01T01:59:00Z,1.2\n"
        "2026-01-01T02:58:00Z,2026-01-01T02:59:00Z,1.2\n",
        encoding="utf-8",
    )
    conversion = FxConversionSpec(
        "external_series", (FxRateSpec("USD", "USDT", "fx/usd-usdt", 3600),)
    )
    ledger = AccountLedger(
        AccountSpec(
            settlement_currency="USDT",
            initial_cash=1000,
            margin=MarginSpec(policy="cross", max_leverage=2, short_enabled=True),
            fx_conversion=conversion,
        ),
        (
            InstrumentSpec("AAPL", "AAPL", "USD", "spot", 1),
            InstrumentSpec("BTC/USDT:USDT", "BTC", "USDT", "perpetual", 1),
        ),
        _cost_model(commission_rate=0.01),
        fx_book=FxRateBook(conversion, data_dir=tmp_path),
    )
    entry = ledger.open_position(
        position_id="stock",
        instrument_id="AAPL",
        side=PositionSide.LONG,
        quantity=1,
        reference_price=100,
        timestamp=_t(1),
        signal_time=_t(1),
    )
    ledger.open_position(
        position_id="perp",
        instrument_id="BTC/USDT:USDT",
        side=PositionSide.LONG,
        quantity=1,
        reference_price=100,
        timestamp=_t(1),
        signal_time=_t(1),
        leverage=2,
    )
    assert entry.fx_available_at == _t(1) - timedelta(minutes=1)
    assert ledger.record_equity(
        timestamp=_t(1), marks={"AAPL": 100, "BTC/USDT:USDT": 100}
    ).equity == pytest.approx(997.9)
    ledger.apply_funding(position_id="perp", reference_price=90, timestamp=_t(2), rate=0.5 / 90)
    assert ledger.record_equity(
        timestamp=_t(2), marks={"AAPL": 110, "BTC/USDT:USDT": 90}
    ).equity == pytest.approx(1009.4)
    reduction = ledger.reduce_position(
        position_id="stock",
        quantity=0.5,
        reference_price=110,
        timestamp=_t(3),
        signal_time=_t(3),
    )
    assert reduction.native_commission == pytest.approx(0.55)
    assert reduction.commission == pytest.approx(0.66)
    final = ledger.record_equity(timestamp=_t(3), marks={"AAPL": 110, "BTC/USDT:USDT": 90})
    assert final.equity == pytest.approx(1008.74)
    assert final.realized_equity == pytest.approx(1007.74)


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

    def test_every_public_margin_policy_constructs(self) -> None:
        for policy in ("cash", "cross", "isolated"):
            assert _ledger(account=_account(policy=policy)).cash == 1000

    def test_cash_leverage_below_one_fails_fast(self) -> None:
        from ohlryn.backtest.spec import SpecValidationError

        account = AccountSpec(
            settlement_currency="USDT",
            initial_cash=1000,
            margin=MarginSpec(
                policy="cash",
                max_leverage=0.5,
                short_enabled=False,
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
                max_leverage=1,
                short_enabled=False,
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

    def test_empty_instruments_start_is_allowed_for_lazy_registration(self) -> None:
        # The registry may start empty (adapter registers lazily); the
        # fail-fast moves to the first fill on an unregistered instrument.
        ledger = _ledger(instruments=())

        assert ledger.snapshot().open_positions == ()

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


class TestIntrabarBounds:
    @pytest.mark.parametrize(
        ("worst", "best"),
        [
            # A long's candle high handed in as the worst mark, and its low as
            # the best: the two marking mistakes that make the recorded bound
            # claim the opposite of its own name.
            (13, 13),
            (10, 10),
        ],
    )
    def test_marks_that_do_not_bound_the_close_are_refused(
        self,
        worst: float,
        best: float,
    ) -> None:
        from ohlryn.backtest.spec import SpecValidationError

        ledger = _ledger()
        _open(ledger)

        with pytest.raises(SpecValidationError, match="bound the close-marked equity"):
            ledger.record_equity(
                timestamp=_t(1),
                marks={"TOY-USDT": 12},
                worst_marks={"TOY-USDT": worst},
                best_marks={"TOY-USDT": best},
            )


class TestRealizedEquity:
    def test_realized_equity_of_a_cash_account_excludes_the_open_mark(self) -> None:
        ledger = _ledger()
        _open(ledger)

        event = ledger.record_equity(timestamp=_t(1), marks={"TOY-USDT": 12})

        # Nine units bought at 11 cost 99 plus 0.099 commission, so the banked
        # capital is the opening cash less the commission — the 9.0 gain the
        # mark carries belongs to `equity`, not here.
        assert event.realized_equity == pytest.approx(1000 - 0.099)
        assert event.equity - event.realized_equity == pytest.approx(9.0)

    def test_realized_equity_of_a_margin_account_is_its_cash(self) -> None:
        ledger = _isolated_ledger()
        ledger.open_position(
            position_id="pos-1",
            instrument_id="TOY-USDT",
            side=PositionSide.LONG,
            quantity=10,
            reference_price=100,
            timestamp=_t(1),
            signal_time=_t(0),
            leverage=5,
        )

        event = ledger.record_equity(timestamp=_t(2), marks={"TOY-USDT": 104})

        assert event.realized_equity == event.cash == pytest.approx(999.0)

    def test_a_margin_realized_path_stays_exactly_flat_while_the_mark_moves(self) -> None:
        """The reason the policy branch exists rather than `equity - unrealized_pnl`."""

        ledger = _isolated_ledger()
        ledger.open_position(
            position_id="pos-1",
            instrument_id="TOY-USDT",
            side=PositionSide.LONG,
            quantity=10,
            reference_price=100,
            timestamp=_t(1),
            signal_time=_t(0),
            leverage=5,
        )

        realized = [
            ledger.record_equity(timestamp=_t(index), marks={"TOY-USDT": mark}).realized_equity
            for index, mark in enumerate((100.1, 103.7, 99.3, 107.11), start=2)
        ]

        assert len(set(realized)) == 1

    def test_realized_equity_without_positions_is_the_whole_account(self) -> None:
        ledger = _ledger()

        event = ledger.record_equity(timestamp=_t(0), marks={})

        assert event.realized_equity == event.equity == 1000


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


class TestRiskExitFields:
    def test_open_position_records_declared_stop_and_take_profit(self) -> None:
        ledger = _ledger()

        ledger.open_position(
            position_id="pos-1",
            instrument_id="TOY-USDT",
            side=PositionSide.LONG,
            quantity=1,
            reference_price=100,
            timestamp=_t(1),
            signal_time=_t(0),
            stop_loss=95.0,
            take_profit=110.0,
        )

        position = ledger.snapshot().open_positions[0]
        assert position.stop_loss == 95.0
        assert position.take_profit == 110.0

    def test_risk_prices_default_to_none(self) -> None:
        ledger = _ledger()
        _open(ledger)

        position = ledger.snapshot().open_positions[0]
        assert position.stop_loss is None
        assert position.take_profit is None

    @pytest.mark.parametrize("field", ["stop_loss", "take_profit"])
    def test_non_positive_risk_prices_are_rejected(self, field: str) -> None:
        from ohlryn.backtest.spec import SpecValidationError

        ledger = _ledger()

        with pytest.raises(SpecValidationError, match=field.replace("_", " ")):
            ledger.open_position(
                position_id="pos-1",
                instrument_id="TOY-USDT",
                side=PositionSide.LONG,
                quantity=1,
                reference_price=100,
                timestamp=_t(1),
                signal_time=_t(0),
                **{field: 0},
            )

    def test_close_records_signal_exit_reason_by_default(self) -> None:
        ledger = _ledger()
        _open(ledger)

        _, trade = ledger.close_position(
            position_id="pos-1",
            reference_price=14,
            timestamp=_t(3),
            signal_time=_t(2),
        )

        from ohlryn.backtest.ledger import ExitReason

        assert trade.exit_reason is ExitReason.SIGNAL

    @pytest.mark.parametrize("reason", ["stop_loss", "take_profit"])
    def test_close_records_explicit_risk_exit_reason(self, reason: str) -> None:
        from ohlryn.backtest.ledger import ExitReason

        ledger = _ledger()
        _open(ledger)

        _, trade = ledger.close_position(
            position_id="pos-1",
            reference_price=14,
            timestamp=_t(3),
            signal_time=_t(2),
            exit_reason=ExitReason(reason),
        )

        assert trade.exit_reason is ExitReason(reason)

    def test_close_rejects_untyped_exit_reason(self) -> None:
        from ohlryn.backtest.spec import SpecValidationError

        ledger = _ledger()
        _open(ledger)

        with pytest.raises(SpecValidationError, match="exit_reason"):
            ledger.close_position(
                position_id="pos-1",
                reference_price=14,
                timestamp=_t(3),
                signal_time=_t(2),
                exit_reason="stop_loss",
            )


def _isolated_ledger(initial_cash: int | float = 1000, leverage: int | float = 5):
    from ohlryn.backtest.ledger import AccountLedger

    account = AccountSpec(
        settlement_currency="USDT",
        initial_cash=initial_cash,
        margin=MarginSpec(
            policy="isolated",
            max_leverage=leverage,
            short_enabled=False,
        ),
    )
    return AccountLedger(account, (_instrument(),), _cost_model())


class TestIsolatedMarginAccounting:
    def test_isolated_entry_debits_only_commission(self) -> None:
        ledger = _isolated_ledger()

        fill = ledger.open_position(
            position_id="pos-1",
            instrument_id="TOY-USDT",
            side=PositionSide.LONG,
            quantity=10,
            reference_price=100,
            timestamp=_t(1),
            signal_time=_t(0),
            leverage=5,
        )

        # notional 1000, stake (margin) 200, commission 1.0
        assert fill.execution_notional == pytest.approx(1000.0)
        assert fill.commission == pytest.approx(1.0)
        assert fill.cash_delta == pytest.approx(-1.0)
        assert ledger.cash == pytest.approx(999.0)
        position = ledger.snapshot().open_positions[0]
        assert position.leverage == 5
        assert position.margin == pytest.approx(200.0)

    def test_isolated_entry_rejects_stake_beyond_free_margin(self) -> None:
        from ohlryn.backtest.spec import SpecValidationError

        ledger = _isolated_ledger(initial_cash=100)

        with pytest.raises(SpecValidationError, match="margin"):
            ledger.open_position(
                position_id="pos-1",
                instrument_id="TOY-USDT",
                side=PositionSide.LONG,
                quantity=10,
                reference_price=100,
                timestamp=_t(1),
                signal_time=_t(0),
                leverage=5,
            )
        assert ledger.cash == 100

    def test_isolated_close_credits_realized_pnl_minus_commission(self) -> None:
        ledger = _isolated_ledger()
        ledger.open_position(
            position_id="pos-1",
            instrument_id="TOY-USDT",
            side=PositionSide.LONG,
            quantity=10,
            reference_price=100,
            timestamp=_t(1),
            signal_time=_t(0),
            leverage=5,
        )

        fill, trade = ledger.close_position(
            position_id="pos-1",
            reference_price=110,
            timestamp=_t(2),
            signal_time=_t(1),
        )

        # realized gross 100, exit commission 1.1
        assert trade.gross_pnl == pytest.approx(100.0)
        assert fill.cash_delta == pytest.approx(100.0 - 1.1)
        assert ledger.cash == pytest.approx(1000 - 1.0 + 100.0 - 1.1)
        assert ledger.snapshot().open_positions == ()

    def test_isolated_equity_marks_unrealized_over_cash(self) -> None:
        ledger = _isolated_ledger()
        ledger.open_position(
            position_id="pos-1",
            instrument_id="TOY-USDT",
            side=PositionSide.LONG,
            quantity=10,
            reference_price=100,
            timestamp=_t(1),
            signal_time=_t(0),
            leverage=5,
        )

        event = ledger.record_equity(timestamp=_t(2), marks={"TOY-USDT": 104})

        assert event.unrealized_pnl == pytest.approx(40.0)
        assert event.equity == pytest.approx(999.0 + 40.0)

    def test_isolated_liquidation_close_records_the_reason(self) -> None:
        from ohlryn.backtest.ledger import ExitReason

        ledger = _isolated_ledger()
        ledger.open_position(
            position_id="pos-1",
            instrument_id="TOY-USDT",
            side=PositionSide.LONG,
            quantity=10,
            reference_price=100,
            timestamp=_t(1),
            signal_time=_t(0),
            leverage=5,
        )

        _, trade = ledger.close_position(
            position_id="pos-1",
            reference_price=80.5,
            timestamp=_t(2),
            signal_time=_t(2),
            exit_reason=ExitReason.LIQUIDATION,
        )

        assert trade.exit_reason is ExitReason.LIQUIDATION

    def test_leverage_above_account_limit_rejected(self) -> None:
        from ohlryn.backtest.spec import SpecValidationError

        ledger = _isolated_ledger(leverage=3)

        with pytest.raises(SpecValidationError, match="leverage"):
            ledger.open_position(
                position_id="pos-1",
                instrument_id="TOY-USDT",
                side=PositionSide.LONG,
                quantity=1,
                reference_price=100,
                timestamp=_t(1),
                signal_time=_t(0),
                leverage=4,
            )

    def test_cash_margin_rejects_leverage_above_one(self) -> None:
        from ohlryn.backtest.spec import SpecValidationError

        ledger = _ledger()

        with pytest.raises(SpecValidationError, match="leverage"):
            ledger.open_position(
                position_id="pos-1",
                instrument_id="TOY-USDT",
                side=PositionSide.LONG,
                quantity=1,
                reference_price=100,
                timestamp=_t(1),
                signal_time=_t(0),
                leverage=2,
            )


def _funding_cost_model() -> CostModelSpec:
    return CostModelSpec(
        commission=CostComponentSpec(enabled=True, model="proportional", rate=0.001),
        slippage=CostComponentSpec(enabled=False, model="none", rate=0),
        funding=FundingCostSpec(enabled=True),
    )


def _isolated_funding_ledger():
    from ohlryn.backtest.ledger import AccountLedger

    account = AccountSpec(
        settlement_currency="USDT",
        initial_cash=1000,
        margin=MarginSpec(
            policy="isolated",
            max_leverage=5,
            short_enabled=False,
        ),
    )
    return AccountLedger(account, (_instrument(),), _funding_cost_model())


class TestFundingAccrual:
    def _open(self, ledger):
        return ledger.open_position(
            position_id="pos-1",
            instrument_id="TOY-USDT",
            side=PositionSide.LONG,
            quantity=10,
            reference_price=100,
            timestamp=_t(1),
            signal_time=_t(0),
            leverage=5,
        )

    def test_cash_margin_still_rejects_enabled_funding(self) -> None:
        from ohlryn.backtest.spec import SpecValidationError

        with pytest.raises(SpecValidationError, match="funding"):
            _ledger(cost_model=_funding_cost_model())

    def test_isolated_margin_accepts_enabled_funding(self) -> None:
        ledger = _isolated_funding_ledger()

        assert ledger.cash == 1000

    def test_long_position_pays_positive_funding(self) -> None:
        ledger = _isolated_funding_ledger()
        self._open(ledger)
        cash_after_entry = ledger.cash

        event = ledger.apply_funding(
            position_id="pos-1",
            reference_price=100,
            timestamp=_t(2),
            rate=0.0001,
        )

        # notional 1000 * rate 0.0001 = 0.1 debit for a long position.
        assert event.amount == pytest.approx(0.1)
        assert ledger.cash == pytest.approx(cash_after_entry - 0.1)

    def test_negative_rate_credits_a_long_position(self) -> None:
        ledger = _isolated_funding_ledger()
        self._open(ledger)
        cash_after_entry = ledger.cash

        event = ledger.apply_funding(
            position_id="pos-1",
            reference_price=100,
            timestamp=_t(2),
            rate=-0.0001,
        )

        assert event.amount == pytest.approx(-0.1)
        assert ledger.cash == pytest.approx(cash_after_entry + 0.1)

    def test_each_funding_application_is_recorded_exactly_once(self) -> None:
        ledger = _isolated_funding_ledger()
        self._open(ledger)

        ledger.apply_funding(position_id="pos-1", reference_price=100, timestamp=_t(2), rate=0.0001)
        ledger.apply_funding(position_id="pos-1", reference_price=102, timestamp=_t(3), rate=0.0001)

        costs = ledger.snapshot().costs
        funding_events = [event for event in costs.events if event.component.value == "funding"]
        assert len(funding_events) == 2
        assert costs.funding_total == pytest.approx(0.1 + 0.102)

    def test_funding_requires_an_open_position(self) -> None:
        from ohlryn.backtest.spec import SpecValidationError

        ledger = _isolated_funding_ledger()

        with pytest.raises(SpecValidationError, match="position"):
            ledger.apply_funding(
                position_id="pos-1", reference_price=100, timestamp=_t(2), rate=0.0001
            )

    def test_funding_requires_an_explicit_observed_rate(self) -> None:
        ledger = _isolated_ledger()
        ledger.open_position(
            position_id="pos-1",
            instrument_id="TOY-USDT",
            side=PositionSide.LONG,
            quantity=10,
            reference_price=100,
            timestamp=_t(1),
            signal_time=_t(0),
            leverage=5,
        )

        with pytest.raises(TypeError, match="rate"):
            ledger.apply_funding(position_id="pos-1", reference_price=100, timestamp=_t(2))


class TestFundingWithMultiplier:
    def test_funding_notional_scales_with_the_instrument_multiplier(self) -> None:
        from ohlryn.backtest.ledger import AccountLedger

        account = AccountSpec(
            settlement_currency="USDT",
            initial_cash=10_000,
            margin=MarginSpec(
                policy="isolated",
                max_leverage=5,
                short_enabled=False,
            ),
        )
        ledger = AccountLedger(
            account,
            (_instrument(multiplier=10),),
            _funding_cost_model(),
        )
        ledger.open_position(
            position_id="pos-1",
            instrument_id="TOY-USDT",
            side=PositionSide.LONG,
            quantity=2,
            reference_price=100,
            timestamp=_t(1),
            signal_time=_t(0),
            leverage=5,
        )

        event = ledger.apply_funding(
            position_id="pos-1", reference_price=100, timestamp=_t(2), rate=0.0001
        )

        # notional = 100 * 2 * 10 = 2000; funding = 0.2
        assert event.amount == pytest.approx(0.2)


def _cross_ledger(initial_cash: int | float = 1000, leverage: int | float = 5):
    from ohlryn.backtest.ledger import AccountLedger

    account = AccountSpec(
        settlement_currency="USDT",
        initial_cash=initial_cash,
        margin=MarginSpec(
            policy="cross",
            max_leverage=leverage,
            short_enabled=False,
        ),
    )
    return AccountLedger(account, (_instrument(),), _cost_model())


class TestCrossMarginAccounting:
    def test_cross_construction_is_accepted(self) -> None:
        ledger = _cross_ledger()

        assert ledger.cash == 1000

    def test_cross_entry_and_close_use_margin_style_accounting(self) -> None:
        from ohlryn.backtest.ledger import ExitReason

        ledger = _cross_ledger()
        ledger.open_position(
            position_id="pos-1",
            instrument_id="TOY-USDT",
            side=PositionSide.LONG,
            quantity=10,
            reference_price=100,
            timestamp=_t(1),
            signal_time=_t(0),
            leverage=5,
        )
        assert ledger.cash == pytest.approx(1000 - 1.0)

        fill, trade = ledger.close_position(
            position_id="pos-1",
            reference_price=84,
            timestamp=_t(2),
            signal_time=_t(2),
            exit_reason=ExitReason.LIQUIDATION,
        )

        assert trade.gross_pnl == pytest.approx((84 - 100) * 10)
        assert fill.cash_delta == pytest.approx((84 - 100) * 10 - 0.84)
        assert trade.exit_reason is ExitReason.LIQUIDATION

    def test_account_stop_wipes_cash_to_zero(self) -> None:
        from ohlryn.backtest.ledger import ExitReason

        ledger = _cross_ledger()
        ledger.open_position(
            position_id="pos-1",
            instrument_id="TOY-USDT",
            side=PositionSide.LONG,
            quantity=10,
            reference_price=100,
            timestamp=_t(1),
            signal_time=_t(0),
            leverage=5,
        )
        ledger.close_position(
            position_id="pos-1",
            reference_price=84,
            timestamp=_t(2),
            signal_time=_t(2),
            exit_reason=ExitReason.LIQUIDATION,
        )

        ledger.apply_account_stop()

        assert ledger.cash == 0
        event = ledger.record_equity(timestamp=_t(2), marks={})
        assert event.equity == 0

    def test_account_stop_requires_cross_margin(self) -> None:
        from ohlryn.backtest.spec import SpecValidationError

        ledger = _isolated_ledger()

        with pytest.raises(SpecValidationError, match="cross"):
            ledger.apply_account_stop()

    def test_account_stop_requires_no_open_positions(self) -> None:
        from ohlryn.backtest.spec import SpecValidationError

        ledger = _cross_ledger()
        ledger.open_position(
            position_id="pos-1",
            instrument_id="TOY-USDT",
            side=PositionSide.LONG,
            quantity=1,
            reference_price=100,
            timestamp=_t(1),
            signal_time=_t(0),
            leverage=1,
        )

        with pytest.raises(SpecValidationError, match="open"):
            ledger.apply_account_stop()


def _add(ledger, *, price: int | float = 8, quantity: int | float = 10, hour: int = 2):
    return ledger.increase_position(
        position_id="pos-1",
        quantity=quantity,
        reference_price=price,
        timestamp=_t(hour),
        signal_time=_t(hour),
    )


class TestIncreasePositionCashMargin:
    def test_add_debits_notional_plus_commission_and_reaverages_entry(self) -> None:
        from ohlryn.models.trade import PositionEffect

        ledger = _ledger()
        _open(ledger, price=10, quantity=10)

        fill = _add(ledger, price=8, quantity=10)

        assert fill.effect is PositionEffect.ADD
        assert fill.execution_notional == pytest.approx(80.0)
        assert fill.commission == pytest.approx(0.08)
        assert fill.cash_delta == pytest.approx(-80.08)
        assert ledger.cash == pytest.approx(1000 - 100.1 - 80.08)
        position = ledger.snapshot().open_positions[0]
        assert position.quantity == pytest.approx(20.0)
        assert position.entry_execution_price == pytest.approx(9.0)
        assert position.entry_reference_price == pytest.approx(9.0)
        assert position.entry_commission == pytest.approx(0.18)
        assert position.adjustment_count == 1

    def test_add_keeps_first_entry_times_and_risk_prices(self) -> None:
        ledger = _ledger()
        ledger.open_position(
            position_id="pos-1",
            instrument_id="TOY-USDT",
            side=PositionSide.LONG,
            quantity=10,
            reference_price=10,
            timestamp=_t(1),
            signal_time=_t(0),
            stop_loss=7,
            take_profit=13,
        )

        _add(ledger, price=8, quantity=10)

        position = ledger.snapshot().open_positions[0]
        assert position.entry_time == _t(1)
        assert position.entry_signal_time == _t(0)
        assert position.stop_loss == 7
        assert position.take_profit == 13

    def test_add_insufficient_cash_fails_fast_without_mutation(self) -> None:
        from ohlryn.backtest.spec import SpecValidationError

        ledger = _ledger(account=_account(initial_cash=100))
        _open(ledger, price=10, quantity=9)
        cash_before = ledger.cash

        with pytest.raises(SpecValidationError, match="insufficient cash"):
            _add(ledger, price=8, quantity=10)

        assert ledger.cash == cash_before
        snapshot = ledger.snapshot()
        assert snapshot.open_positions[0].quantity == 9
        assert snapshot.open_positions[0].adjustment_count == 0
        assert len(snapshot.fills) == 1

    def test_add_unknown_position_fails_fast(self) -> None:
        from ohlryn.backtest.spec import SpecValidationError

        ledger = _ledger()

        with pytest.raises(SpecValidationError, match="unknown open ledger position_id"):
            _add(ledger)

    def test_add_rejects_nonpositive_quantity(self) -> None:
        from ohlryn.backtest.spec import SpecValidationError

        ledger = _ledger()
        _open(ledger, price=10, quantity=10)

        with pytest.raises(SpecValidationError, match="quantity"):
            _add(ledger, quantity=0)

    def test_close_after_add_realizes_pnl_from_weighted_average(self) -> None:
        ledger = _ledger()
        _open(ledger, price=10, quantity=10)
        _add(ledger, price=8, quantity=10)

        fill, trade = ledger.close_position(
            position_id="pos-1",
            reference_price=12,
            timestamp=_t(3),
            signal_time=_t(2),
        )

        assert trade.quantity == pytest.approx(20.0)
        assert trade.entry_execution_price == pytest.approx(9.0)
        assert trade.entry_commission == pytest.approx(0.18)
        assert trade.gross_pnl == pytest.approx((12 - 9) * 20)
        assert trade.net_pnl == pytest.approx(60 - 0.18 - 0.24)
        assert trade.adjustment_count == 1
        assert ledger.cash == pytest.approx(1000 + 60 - 0.18 - 0.24)

    def test_add_with_slippage_accumulates_entry_slippage(self) -> None:
        ledger = _ledger(cost_model=_cost_model(slippage_rate=0.01))
        _open(ledger, price=10, quantity=10)

        _add(ledger, price=8, quantity=10)

        position = ledger.snapshot().open_positions[0]
        # exec prices 10.1 and 8.08 -> weighted average 9.09; refs average 9
        assert position.entry_execution_price == pytest.approx(9.09)
        assert position.entry_reference_price == pytest.approx(9.0)
        assert position.entry_slippage == pytest.approx(1.0 + 0.8)

    def test_two_adds_record_unique_cost_applications(self) -> None:
        ledger = _ledger()
        _open(ledger, price=10, quantity=10)

        _add(ledger, price=8, quantity=10, hour=2)
        _add(ledger, price=6, quantity=10, hour=3)

        snapshot = ledger.snapshot()
        position = snapshot.open_positions[0]
        assert position.quantity == pytest.approx(30.0)
        assert position.entry_execution_price == pytest.approx(8.0)
        assert position.adjustment_count == 2
        commission_events = [
            event for event in snapshot.costs.events if event.component.value == "commission"
        ]
        assert len(commission_events) == 3
        assert len({event.application_id for event in commission_events}) == 3

    def test_equity_after_add_marks_full_quantity(self) -> None:
        ledger = _ledger()
        _open(ledger, price=10, quantity=10)
        _add(ledger, price=8, quantity=10)

        event = ledger.record_equity(timestamp=_t(3), marks={"TOY-USDT": 9})

        assert event.position_value == pytest.approx(180.0)
        assert event.equity == pytest.approx(ledger.cash + 180.0)


class TestIncreasePositionIsolatedMargin:
    def _open_isolated(self, ledger):
        return ledger.open_position(
            position_id="pos-1",
            instrument_id="TOY-USDT",
            side=PositionSide.LONG,
            quantity=10,
            reference_price=10,
            timestamp=_t(1),
            signal_time=_t(0),
            leverage=5,
        )

    def test_isolated_add_reserves_margin_and_debits_only_commission(self) -> None:
        ledger = _isolated_ledger()
        self._open_isolated(ledger)

        fill = _add(ledger, price=8, quantity=10)

        # add notional 80, add margin 16, commission 0.08
        assert fill.cash_delta == pytest.approx(-0.08)
        assert ledger.cash == pytest.approx(1000 - 0.1 - 0.08)
        position = ledger.snapshot().open_positions[0]
        assert position.margin == pytest.approx(100 / 5 + 80 / 5)
        assert position.entry_execution_price == pytest.approx(9.0)
        assert position.adjustment_count == 1

    def test_isolated_add_beyond_free_margin_fails_fast(self) -> None:
        from ohlryn.backtest.spec import SpecValidationError

        ledger = _isolated_ledger(initial_cash=21)
        self._open_isolated(ledger)

        with pytest.raises(SpecValidationError, match="free margin"):
            _add(ledger, price=10, quantity=10)

        assert ledger.snapshot().open_positions[0].margin == pytest.approx(20.0)

    def test_isolated_close_after_add_realizes_from_weighted_average(self) -> None:
        ledger = _isolated_ledger()
        self._open_isolated(ledger)
        _add(ledger, price=8, quantity=10)

        fill, trade = ledger.close_position(
            position_id="pos-1",
            reference_price=12,
            timestamp=_t(3),
            signal_time=_t(2),
        )

        assert trade.gross_pnl == pytest.approx((12 - 9) * 20)
        assert fill.cash_delta == pytest.approx(60 - 0.24)
        assert ledger.cash == pytest.approx(1000 - 0.1 - 0.08 + 60 - 0.24)

    def test_funding_after_add_accrues_on_full_quantity(self) -> None:
        ledger = _isolated_funding_ledger()
        ledger.open_position(
            position_id="pos-1",
            instrument_id="TOY-USDT",
            side=PositionSide.LONG,
            quantity=10,
            reference_price=10,
            timestamp=_t(1),
            signal_time=_t(0),
            leverage=5,
        )
        _add(ledger, price=8, quantity=10)

        event = ledger.apply_funding(
            position_id="pos-1", reference_price=9, timestamp=_t(3), rate=0.0001
        )

        # notional 9 * 20 = 180 -> funding 0.018
        assert event.amount == pytest.approx(0.018)


def _reduce(ledger, *, price: int | float = 12, quantity: int | float = 4, hour: int = 2):
    return ledger.reduce_position(
        position_id="pos-1",
        quantity=quantity,
        reference_price=price,
        timestamp=_t(hour),
        signal_time=_t(hour),
    )


class TestReducePositionCashMargin:
    def test_reduce_credits_notional_and_realizes_partial_pnl(self) -> None:
        from ohlryn.models.trade import PositionEffect

        ledger = _ledger()
        _open(ledger, price=10, quantity=10)

        fill = _reduce(ledger, price=12, quantity=4)

        assert fill.effect is PositionEffect.REDUCE
        assert fill.execution_notional == pytest.approx(48.0)
        assert fill.commission == pytest.approx(0.048)
        assert fill.cash_delta == pytest.approx(48.0 - 0.048)
        position = ledger.snapshot().open_positions[0]
        assert position.quantity == pytest.approx(6.0)
        assert position.entry_execution_price == pytest.approx(10.0)
        assert position.realized_pnl == pytest.approx((12 - 10) * 4)
        assert position.reduce_commission == pytest.approx(0.048)
        assert position.reduce_count == 1

    def test_close_after_reduce_nets_partial_and_final_legs(self) -> None:
        ledger = _ledger()
        _open(ledger, price=10, quantity=10)
        _reduce(ledger, price=12, quantity=4)

        _, trade = ledger.close_position(
            position_id="pos-1",
            reference_price=11,
            timestamp=_t(3),
            signal_time=_t(2),
        )

        assert trade.quantity == pytest.approx(6.0)
        assert trade.reduced_quantity == pytest.approx(4.0)
        assert trade.reduce_count == 1
        assert trade.gross_pnl == pytest.approx(8 + (11 - 10) * 6)
        exit_commission = 11 * 6 * 0.001
        assert trade.net_pnl == pytest.approx(14 - 0.1 - 0.048 - exit_commission)
        assert ledger.cash == pytest.approx(1000 + trade.net_pnl)

    def test_reduce_rejects_full_or_excess_quantity(self) -> None:
        from ohlryn.backtest.spec import SpecValidationError

        ledger = _ledger()
        _open(ledger, price=10, quantity=10)

        for quantity in (10, 11):
            with pytest.raises(SpecValidationError, match="full close"):
                _reduce(ledger, quantity=quantity)

    def test_reduce_unknown_position_fails_fast(self) -> None:
        from ohlryn.backtest.spec import SpecValidationError

        ledger = _ledger()

        with pytest.raises(SpecValidationError, match="unknown open ledger position_id"):
            _reduce(ledger)

    def test_two_reduces_accumulate_and_record_unique_costs(self) -> None:
        ledger = _ledger()
        _open(ledger, price=10, quantity=10)

        _reduce(ledger, price=12, quantity=4, hour=2)
        _reduce(ledger, price=9, quantity=3, hour=3)

        snapshot = ledger.snapshot()
        position = snapshot.open_positions[0]
        assert position.quantity == pytest.approx(3.0)
        assert position.realized_pnl == pytest.approx(8 + (9 - 10) * 3)
        assert position.reduce_count == 2
        commission_ids = {
            event.application_id
            for event in snapshot.costs.events
            if event.component.value == "commission"
        }
        assert len(commission_ids) == 3

    def test_equity_after_reduce_marks_remaining_quantity(self) -> None:
        ledger = _ledger()
        _open(ledger, price=10, quantity=10)
        _reduce(ledger, price=12, quantity=4)

        event = ledger.record_equity(timestamp=_t(3), marks={"TOY-USDT": 11})

        assert event.position_value == pytest.approx(66.0)
        assert event.equity == pytest.approx(ledger.cash + 66.0)


class TestReducePositionIsolatedMargin:
    def test_isolated_reduce_credits_realized_and_releases_margin(self) -> None:
        ledger = _isolated_ledger()
        ledger.open_position(
            position_id="pos-1",
            instrument_id="TOY-USDT",
            side=PositionSide.LONG,
            quantity=10,
            reference_price=10,
            timestamp=_t(1),
            signal_time=_t(0),
            leverage=5,
        )

        fill = _reduce(ledger, price=12, quantity=4)

        # realized 8, commission 0.048, margin 20 -> released 8 (4/10)
        assert fill.cash_delta == pytest.approx(8 - 0.048)
        position = ledger.snapshot().open_positions[0]
        assert position.margin == pytest.approx(20.0 * 0.6)
        assert position.realized_pnl == pytest.approx(8.0)

    def test_isolated_close_after_reduce_matches_cash_conservation(self) -> None:
        ledger = _isolated_ledger()
        ledger.open_position(
            position_id="pos-1",
            instrument_id="TOY-USDT",
            side=PositionSide.LONG,
            quantity=10,
            reference_price=10,
            timestamp=_t(1),
            signal_time=_t(0),
            leverage=5,
        )
        _reduce(ledger, price=12, quantity=4)

        _, trade = ledger.close_position(
            position_id="pos-1",
            reference_price=11,
            timestamp=_t(3),
            signal_time=_t(2),
        )

        assert trade.gross_pnl == pytest.approx(14.0)
        assert ledger.cash == pytest.approx(1000 - 0.1 + (8 - 0.048) + (6 - 0.066))


def _short_ledger(policy: str = "isolated", naked_short: bool = True, leverage: int = 5):
    from ohlryn.backtest.ledger import AccountLedger

    account = AccountSpec(
        settlement_currency="USDT",
        initial_cash=1000,
        margin=MarginSpec(
            policy=policy,
            max_leverage=leverage,
            short_enabled=naked_short,
        ),
    )
    return AccountLedger(account, (_instrument(),), _cost_model())


def _open_short(ledger, *, price: int | float = 10, quantity: int | float = 10, leverage=5):
    return ledger.open_position(
        position_id="pos-1",
        instrument_id="TOY-USDT",
        side=PositionSide.SHORT,
        quantity=quantity,
        reference_price=price,
        timestamp=_t(1),
        signal_time=_t(0),
        leverage=leverage,
    )


class TestShortPositions:
    def test_short_entry_requires_short_enabled(self) -> None:
        from ohlryn.backtest.spec import SpecValidationError

        with pytest.raises(SpecValidationError, match="short_enabled"):
            _open_short(_short_ledger(naked_short=False))

    def test_cash_margin_short_stays_rejected(self) -> None:
        from ohlryn.backtest.spec import SpecValidationError

        # The spec already rejects cash + short_enabled at construction;
        # a cash ledger without the flag still rejects the short entry itself.
        with pytest.raises(SpecValidationError, match="short_enabled"):
            _short_ledger(policy="cash", naked_short=True, leverage=1)
        ledger = _short_ledger(policy="cash", naked_short=False, leverage=1)
        with pytest.raises(SpecValidationError, match="short"):
            _open_short(ledger, leverage=1)

    def test_short_entry_reserves_margin_and_debits_commission(self) -> None:
        ledger = _short_ledger()

        fill = _open_short(ledger)

        # notional 100, margin 20, commission 0.1
        assert fill.cash_delta == pytest.approx(-0.1)
        position = ledger.snapshot().open_positions[0]
        assert position.side is PositionSide.SHORT
        assert position.margin == pytest.approx(20.0)

    def test_short_close_realizes_inverse_pnl(self) -> None:
        ledger = _short_ledger()
        _open_short(ledger)

        fill, trade = ledger.close_position(
            position_id="pos-1",
            reference_price=8,
            timestamp=_t(2),
            signal_time=_t(1),
        )

        # short 10@10 closed at 8: gross +20, exit commission 0.08
        assert trade.gross_pnl == pytest.approx(20.0)
        assert fill.cash_delta == pytest.approx(20.0 - 0.08)
        assert ledger.cash == pytest.approx(1000 - 0.1 + 20 - 0.08)

    def test_short_equity_marks_inverse_unrealized(self) -> None:
        ledger = _short_ledger()
        _open_short(ledger)

        event = ledger.record_equity(timestamp=_t(2), marks={"TOY-USDT": 11})

        assert event.unrealized_pnl == pytest.approx(-10.0)
        assert event.equity == pytest.approx(999.9 - 10.0)

    def test_short_add_and_reduce_stay_side_symmetric(self) -> None:
        ledger = _short_ledger()
        _open_short(ledger)

        add = ledger.increase_position(
            position_id="pos-1",
            quantity=10,
            reference_price=12,
            timestamp=_t(2),
            signal_time=_t(2),
        )
        reduce = ledger.reduce_position(
            position_id="pos-1",
            quantity=5,
            reference_price=9,
            timestamp=_t(3),
            signal_time=_t(3),
        )

        # avg entry (100+120)/20 = 11; reduce 5 @ 9 realizes (11-9)*5 = +10
        assert add.effect.value == "add"
        position = ledger.snapshot().open_positions[0]
        assert position.entry_execution_price == pytest.approx(11.0)
        assert position.realized_pnl == pytest.approx(10.0)
        assert reduce.cash_delta == pytest.approx(10.0 - 0.045)

    def test_short_funding_sign_credits_positive_rate(self) -> None:
        from ohlryn.backtest.ledger import AccountLedger

        account = AccountSpec(
            settlement_currency="USDT",
            initial_cash=1000,
            margin=MarginSpec(policy="isolated", max_leverage=5, short_enabled=True),
        )
        ledger = AccountLedger(account, (_instrument(),), _funding_cost_model())
        _open_short(ledger)

        event = ledger.apply_funding(
            position_id="pos-1", reference_price=10, timestamp=_t(2), rate=0.0001
        )

        # short receives positive funding: amount negative, cash increases
        assert event.amount == pytest.approx(-0.01)
        assert ledger.cash == pytest.approx(999.9 + 0.01)


class TestEquityIntrabarMarks:
    def test_default_marks_pin_min_and_max_to_the_close_equity(self) -> None:
        ledger = _ledger()
        _open(ledger, price=10, quantity=10)

        event = ledger.record_equity(timestamp=_t(2), marks={"TOY-USDT": 11})

        assert event.min_equity == event.equity
        assert event.max_equity == event.equity

    def test_worst_and_best_marks_bound_the_intrabar_equity(self) -> None:
        ledger = _ledger()
        _open(ledger, price=10, quantity=10)

        event = ledger.record_equity(
            timestamp=_t(2),
            marks={"TOY-USDT": 11},
            worst_marks={"TOY-USDT": 9.5},
            best_marks={"TOY-USDT": 12},
        )

        cash = ledger.cash
        assert event.equity == pytest.approx(cash + 110.0)
        assert event.min_equity == pytest.approx(cash + 95.0)
        assert event.max_equity == pytest.approx(cash + 120.0)

    def test_short_position_swaps_the_intrabar_bounds(self) -> None:
        ledger = _short_ledger()
        _open_short(ledger)

        event = ledger.record_equity(
            timestamp=_t(2),
            marks={"TOY-USDT": 10},
            worst_marks={"TOY-USDT": 11},
            best_marks={"TOY-USDT": 9},
        )

        # short: worst mark(11)는 -10, best mark(9)는 +10 unrealized.
        assert event.min_equity == pytest.approx(999.9 - 10.0)
        assert event.max_equity == pytest.approx(999.9 + 10.0)
        assert event.min_equity <= event.equity <= event.max_equity

    def test_partial_intrabar_marks_fail_fast(self) -> None:
        from ohlryn.backtest.spec import SpecValidationError

        ledger = _ledger()
        _open(ledger, price=10, quantity=10)

        with pytest.raises(SpecValidationError, match="worst_marks"):
            ledger.record_equity(
                timestamp=_t(2),
                marks={"TOY-USDT": 11},
                worst_marks={},
            )
        with pytest.raises(SpecValidationError, match="best_marks"):
            ledger.record_equity(
                timestamp=_t(2),
                marks={"TOY-USDT": 11},
                best_marks={"OTHER": 1},
            )

    def test_one_sided_bounds_default_the_other_side_to_close(self) -> None:
        ledger = _ledger()
        _open(ledger, price=10, quantity=10)

        event = ledger.record_equity(
            timestamp=_t(2),
            marks={"TOY-USDT": 11},
            worst_marks={"TOY-USDT": 9.5},
        )

        assert event.min_equity == pytest.approx(ledger.cash + 95.0)
        assert event.max_equity == event.equity


class TestInstrumentRegistration:
    def test_ledger_may_start_empty_and_register_lazily(self) -> None:
        from ohlryn.backtest.ledger import AccountLedger

        ledger = AccountLedger(_account(), (), _cost_model())
        ledger.register_instrument(_instrument())
        _open(ledger, price=10, quantity=10)

        assert ledger.snapshot().open_positions[0].instrument_id == "TOY-USDT"

    def test_unregistered_instrument_still_fails_fast_at_fill(self) -> None:
        from ohlryn.backtest.ledger import AccountLedger
        from ohlryn.backtest.spec import SpecValidationError

        ledger = AccountLedger(_account(), (), _cost_model())

        with pytest.raises(SpecValidationError, match="unknown account ledger instrument"):
            _open(ledger, price=10, quantity=10)

    def test_registration_rejects_duplicates_and_foreign_settlement(self) -> None:
        from ohlryn.backtest.spec import SpecValidationError

        ledger = _ledger()

        with pytest.raises(SpecValidationError, match="duplicate"):
            ledger.register_instrument(_instrument())
        with pytest.raises(SpecValidationError, match="settlement"):
            ledger.register_instrument(
                _instrument(instrument_id="FOO-KRW", settlement_currency="KRW")
            )

    def test_registration_requires_exact_spec_type(self) -> None:
        from ohlryn.backtest.ledger import AccountLedger
        from ohlryn.backtest.spec import SpecValidationError

        ledger = AccountLedger(_account(), (), _cost_model())

        with pytest.raises(SpecValidationError, match="InstrumentSpec"):
            ledger.register_instrument(object())


class TestIncreaseAfterReduce:
    def test_add_carries_reduce_state_and_costs_stay_unique(self) -> None:
        # reduce -> add -> reduce must keep realized accumulation and unique
        # cost application ids (regression: the add rebuild dropped them).
        ledger = _ledger()
        _open(ledger, price=10, quantity=10)
        _reduce(ledger, price=12, quantity=4, hour=2)

        ledger.increase_position(
            position_id="pos-1",
            quantity=4,
            reference_price=10,
            timestamp=_t(3),
            signal_time=_t(3),
        )
        position = ledger.snapshot().open_positions[0]
        assert position.realized_pnl == pytest.approx(8.0)
        assert position.reduce_count == 1
        assert position.reduced_quantity == pytest.approx(4.0)

        _reduce(ledger, price=11, quantity=3, hour=4)
        position = ledger.snapshot().open_positions[0]
        assert position.reduce_count == 2

    def test_close_after_reduce_then_add_reports_full_gross(self) -> None:
        ledger = _ledger()
        _open(ledger, price=10, quantity=10)
        _reduce(ledger, price=12, quantity=4, hour=2)
        ledger.increase_position(
            position_id="pos-1",
            quantity=4,
            reference_price=10,
            timestamp=_t(3),
            signal_time=_t(3),
        )

        _, trade = ledger.close_position(
            position_id="pos-1",
            reference_price=11,
            timestamp=_t(5),
            signal_time=_t(4),
        )

        # avg entry stays 10 (adds at 10): gross = 8 (partial) + (11-10)*10.
        assert trade.gross_pnl == pytest.approx(8.0 + 10.0)
        assert trade.reduce_count == 1
        assert trade.reduced_quantity == pytest.approx(4.0)


class TestFundingRateInput:
    def test_event_rate_settles_through_the_ledger(self) -> None:
        ledger = _isolated_funding_ledger()
        ledger.open_position(
            position_id="pos-1",
            instrument_id="TOY-USDT",
            side=PositionSide.LONG,
            quantity=10,
            reference_price=10,
            timestamp=_t(1),
            signal_time=_t(0),
            leverage=5,
        )

        event = ledger.apply_funding(
            position_id="pos-1", reference_price=10, timestamp=_t(2), rate=0.0005
        )

        # notional 100 at the observed settlement rate.
        assert event.amount == pytest.approx(0.05)
        assert ledger.cash == pytest.approx(1000 - 0.1 - 0.05)

    def test_rate_requires_a_finite_number(self) -> None:
        from ohlryn.backtest.spec import SpecValidationError

        ledger = _isolated_funding_ledger()
        ledger.open_position(
            position_id="pos-1",
            instrument_id="TOY-USDT",
            side=PositionSide.LONG,
            quantity=10,
            reference_price=10,
            timestamp=_t(1),
            signal_time=_t(0),
            leverage=5,
        )

        with pytest.raises(SpecValidationError, match="rate"):
            ledger.apply_funding(
                position_id="pos-1",
                reference_price=10,
                timestamp=_t(2),
                rate=float("nan"),
            )


def test_funding_rate_works_without_an_enabled_component() -> None:
    # Ledger arithmetic consumes the observed event rate. The engine-level
    # funding switch decides whether this primitive is called.
    ledger = _short_ledger(policy="isolated", naked_short=True)
    _open_short(ledger)

    event = ledger.apply_funding(
        position_id="pos-1", reference_price=10, timestamp=_t(2), rate=0.0001
    )
    assert event.amount == pytest.approx(-0.01)

    with pytest.raises(TypeError, match="rate"):
        ledger.apply_funding(position_id="pos-1", reference_price=10, timestamp=_t(3))
