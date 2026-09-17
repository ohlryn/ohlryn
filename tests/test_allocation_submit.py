"""제출은 계획이 아니다. 여기서부터 실제 돈이 움직인다."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from ohlryn.allocation.models import PlanStatus
from ohlryn.live import AmbiguousOrderSubmission, DefinitiveOrderRejection
from tests.test_allocation_kis import (  # noqa: F401 - 픽스처 재사용
    FakeConnector,
    _dry_run_request,
    _EqualWeight,
    _frames_reaching_today,
    _order,
    _position,
)


class FakeTrader(FakeConnector):
    """읽기 fake 에 주문만 더한다. 무엇을 냈는지 기록한다."""

    def __init__(self, *, fail_at: int | None = None, failure=None, **kwargs) -> None:
        super().__init__(**kwargs)
        self.placed: list[tuple[str, str, int, float]] = []
        self._fail_at = fail_at
        self._failure = failure

    async def create_order(
        self,
        symbol,
        side,
        order_type,
        amount,
        client_order_id=None,
        price=None,
        params=None,
        reduce_only=False,
    ):
        from ohlryn.live.models import (
            ExchangeOrder,
            ExchangePositionSide,
            OrderSide,
            OrderStatus,
            TimeInForce,
        )
        from ohlryn.models.trade import OrderType

        index = len(self.placed) + 1
        if self._fail_at == index:
            raise self._failure
        self.placed.append((symbol, side, int(amount), float(price)))
        from datetime import UTC, datetime

        return ExchangeOrder(
            order_id=f"ODNO{index}",
            client_order_id="",
            symbol=symbol,
            status=OrderStatus.PENDING,
            type=OrderType.LIMIT,
            side=OrderSide.BUY if side == "BUY" else OrderSide.SELL,
            position_side=ExchangePositionSide.BOTH,
            price=float(price),
            avg_price=0.0,
            orig_qty=float(amount),
            exec_qty=0.0,
            exec_quote=0.0,
            time_in_force=TimeInForce.DAY,
            updated_at=datetime.now(UTC),
        )


def _submit_request(tmp_path: Path, **changes):
    return _dry_run_request(tmp_path, limit_offset_pct=Decimal("0.5"), **changes)


async def _plan_first(tmp_path: Path, trader: FakeTrader):
    """계획을 먼저 뽑는다 — 운영자가 dry-run 을 읽는 그 단계."""

    from ohlryn.application.allocation.session import plan_account

    return await plan_account(_submit_request(tmp_path), _EqualWeight(), trader)


def _confirm(session) -> str:
    """dry-run 이 찍어 주는 확인 토큰."""

    from ohlryn.application.allocation.submit import confirmation_token

    return confirmation_token(session.plan, session.snapshot)


async def test_a_plan_the_account_moved_past_is_refused(tmp_path: Path) -> None:
    """확인한 것과 지금 계산한 것이 다르면 아무것도 내지 않는다."""

    from ohlryn.application.allocation.submit import AllocationSubmitError, execute

    trader = FakeTrader(cash=10_000.0)

    with pytest.raises(AllocationSubmitError, match="not the plan you confirmed"):
        await execute(
            _submit_request(tmp_path), _EqualWeight(), confirm="not-the-hash", connector=trader
        )

    assert trader.placed == []


async def test_a_price_tick_does_not_invalidate_the_confirmation(tmp_path: Path) -> None:
    """커널의 `intent_hash` 는 시세를 digest 한다 — 그것으로 확인했으면 장중에 매번 거절된다.

    확인 토큰은 계좌와 의도만 담는다. 시장이 얼마나 움직여도 되는지는
    `limit_offset_pct` 가 말한다.
    """

    from ohlryn.application.allocation.submit import execute

    session = await _plan_first(tmp_path, FakeTrader(cash=10_000.0))
    confirm = _confirm(session)

    class TicksUp(FakeTrader):
        async def get_current_price(self, symbol: str) -> float:
            return await super().get_current_price(symbol) + 0.01

    ticked = TicksUp(cash=10_000.0)
    _, _, sent = await execute(
        _submit_request(tmp_path), _EqualWeight(), confirm=confirm, connector=ticked
    )

    assert sent, "시세가 한 틱 움직였다고 리밸런스를 거절하면 장중에 쓸 수 없다"
    # 커널 해시였다면 달라졌을 것이다.
    ticked_session = await _plan_first(tmp_path, TicksUp(cash=10_000.0))
    assert ticked_session.plan.intent_hash != session.plan.intent_hash
    assert _confirm(ticked_session) == confirm


async def test_a_confirmed_plan_is_submitted(tmp_path: Path) -> None:
    from ohlryn.application.allocation.submit import execute

    trader = FakeTrader(cash=10_000.0)
    session = await _plan_first(tmp_path, trader)
    assert session.plan.status is PlanStatus.READY

    _, _, sent = await execute(
        _submit_request(tmp_path), _EqualWeight(), confirm=_confirm(session), connector=trader
    )

    assert len(sent) == len(session.plan.orders)
    assert [order.symbol for order in sent] == [order.symbol for order in session.plan.orders]
    assert all(order.venue_order_id.startswith("ODNO") for order in sent)


async def test_a_buy_reaches_up_and_a_sell_reaches_down(tmp_path: Path) -> None:
    """지정가를 기준가 그대로 내면 리밸런스가 체결되기보다 호가에 남는다."""

    from ohlryn.allocation.models import PlannedOrder, PlannedOrderSide
    from ohlryn.application.allocation.submit import _limit_price

    buy = PlannedOrder(
        symbol="SPY",
        side=PlannedOrderSide.BUY,
        quantity=1,
        reference_price=Decimal("100"),
        estimated_notional=Decimal("100"),
    )
    sell = PlannedOrder(
        symbol="SPY",
        side=PlannedOrderSide.SELL,
        quantity=1,
        reference_price=Decimal("100"),
        estimated_notional=Decimal("100"),
    )

    assert _limit_price(buy, Decimal("0.5")) == Decimal("100.5")
    assert _limit_price(sell, Decimal("0.5")) == Decimal("99.5")


async def test_the_price_is_rounded_once_by_whoever_knows_the_instrument() -> None:
    """여기서 먼저 반올림하고 커넥터가 또 하면 경계값이 1틱 움직인다.

    $2.99 기준가에 0.5% 는 한 번 반올림하면 3.00, 두 번 하면 3.01 이다.
    """

    from decimal import ROUND_HALF_UP

    from ohlryn.allocation.models import PlannedOrder, PlannedOrderSide
    from ohlryn.application.allocation.submit import _limit_price

    order = PlannedOrder(
        symbol="PENNY",
        side=PlannedOrderSide.BUY,
        quantity=1,
        reference_price=Decimal("2.99"),
        estimated_notional=Decimal("2.99"),
    )

    raw = _limit_price(order, Decimal("0.5"))
    # 커넥터가 종목의 정밀도로 한 번만 반올림한다.
    assert raw.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) == Decimal("3.00")
    # 여기서 미리 깎았다면 3.01 이 됐을 값이다.
    assert raw != raw.quantize(Decimal("0.0001"))


async def test_submitting_without_an_offset_is_refused(tmp_path: Path) -> None:
    """얼마나 양보할지는 실행 비용에 대한 정책이다. 커넥터가 대신 고르지 않는다."""

    from ohlryn.application.allocation.submit import AllocationSubmitError, execute

    trader = FakeTrader()
    request = _dry_run_request(tmp_path, limit_offset_pct=None)

    with pytest.raises(AllocationSubmitError, match="limit_offset_pct"):
        await execute(request, _EqualWeight(), confirm="x", connector=trader)

    assert trader.placed == []


@pytest.mark.parametrize(
    "failure",
    [
        DefinitiveOrderRejection("kis", "40310000", "주문가능수량 초과"),
        AmbiguousOrderSubmission("kis", "no-answer", "답이 없다"),
    ],
)
async def test_submission_stops_at_the_first_order_that_does_not_land(
    tmp_path: Path, failure
) -> None:
    """취소와 반대다 — 주문은 서로 독립이 아니다.

    각 주문이 현금을 쓰거나 만들고, 뒤 주문은 앞 주문이 만들었어야 할 계좌에
    맞춰 크기가 정해졌다. 실패를 지나 계속하면 한 계획의 일부를 다른 계획의
    가정 위에서 실행하는 것이다.
    """

    from ohlryn.application.allocation.submit import AllocationSubmitStopped, execute

    trader = FakeTrader(cash=10_000.0, fail_at=1, failure=failure)
    session = await _plan_first(tmp_path, FakeTrader(cash=10_000.0))
    assert len(session.plan.orders) >= 2

    with pytest.raises(AllocationSubmitStopped) as caught:
        await execute(
            _submit_request(tmp_path), _EqualWeight(), confirm=_confirm(session), connector=trader
        )

    # 첫 주문에서 멈췄으므로 아무것도 안 들어갔고, 남은 수를 말한다.
    assert trader.placed == []
    assert caught.value.sent == ()
    assert caught.value.unsent == len(session.plan.orders)


async def test_what_already_went_in_is_carried_on_the_failure(tmp_path: Path) -> None:
    """원장이 없으므로 예외가 그것이 존재하는 유일한 자리다."""

    from ohlryn.application.allocation.submit import AllocationSubmitStopped, execute

    session = await _plan_first(tmp_path, FakeTrader(cash=10_000.0))
    assert len(session.plan.orders) >= 2
    trader = FakeTrader(
        cash=10_000.0,
        fail_at=2,
        failure=AmbiguousOrderSubmission("kis", "no-answer", "답이 없다"),
    )

    with pytest.raises(AllocationSubmitStopped) as caught:
        await execute(
            _submit_request(tmp_path), _EqualWeight(), confirm=_confirm(session), connector=trader
        )

    assert len(caught.value.sent) == 1
    assert caught.value.sent[0].venue_order_id == "ODNO1"
    assert caught.value.unsent == len(session.plan.orders) - 1


async def test_a_rotation_is_refused_before_the_sell_goes_in(tmp_path: Path) -> None:
    """계획은 NAV 로 사고 거래소는 현금으로 청구한다.

    이미 투자된 계좌를 돌리면 매도가 먼저 나가는데 그것도 지정가라, 매수가
    들어가는 순간 현금이 아직 없다. 거래소가 매수를 거절하면 살아 있는
    매도와 없는 매수만 남는다 — 첫 실패에서 멈추는 것이 피하려던 그 상태에
    다른 길로 도착한다.
    """

    from ohlryn.application.allocation.submit import AllocationSubmitError, execute
    from ohlryn.live.models import AccountBalance

    class FullyInvested(FakeTrader):
        """현금은 거의 없고 보유로 차 있다 — 회전이 필요한 계좌."""

        def __init__(self, **kwargs):
            super().__init__(positions=(_position("SPY", 100, 100.0),), **kwargs)

        async def get_balance(self, *, retry_rate_limit: bool = True):
            return {
                "USD": AccountBalance(
                    total_equity=10_000.0,
                    total=10_000.0,
                    free=5.0,  # 주문 가능 현금은 이것뿐이다
                    used=0.0,
                    unrealized_pnl=0.0,
                )
            }

    # 확인은 같은 계좌 모양에서 뽑아야 토큰이 맞는다 — 운영자가 dry-run 을
    # 읽은 그 계좌다.
    session = await _plan_first(tmp_path, FullyInvested())
    assert any(o.side.value == "BUY" for o in session.plan.orders)
    trader = FullyInvested()

    with pytest.raises(AllocationSubmitError, match="cannot go in one run"):
        await execute(
            _submit_request(tmp_path),
            _EqualWeight(),
            confirm=_confirm(session),
            connector=trader,
        )

    # 매도조차 나가지 않았다. 반쪽 리밸런스를 만들지 않는다.
    assert trader.placed == []


async def test_a_blocked_plan_is_never_submitted(tmp_path: Path) -> None:
    """커널이 BLOCKED 를 내는 것이 정상 동작이고, 제출은 그것을 뚫지 않는다.

    미체결이 있다는 것은 이 planner 가 다룰 수 없는 상태라는 뜻이다. 그 위에
    리밸런스를 얹으면 계획이 세지 않은 주문과 겹쳐서 크기가 정해진다.
    """

    from ohlryn.application.allocation.submit import AllocationSubmitError, execute
    from ohlryn.live.models import OrderSide

    resting = _order("SPY", OrderSide.BUY, 3, 1)
    trader = FakeTrader(cash=10_000.0, open_orders=(resting,))
    session = await _plan_first(tmp_path, FakeTrader(cash=10_000.0, open_orders=(resting,)))
    assert session.plan.status is PlanStatus.BLOCKED

    with pytest.raises(AllocationSubmitError, match="blocked"):
        await execute(
            _submit_request(tmp_path), _EqualWeight(), confirm=_confirm(session), connector=trader
        )

    assert trader.placed == []


async def test_no_failure_leaves_the_loop_without_what_was_already_sent(
    tmp_path: Path,
) -> None:
    """커넥터는 거래소에 닿기 전에도 거절한다.

    마스터 행에 가격 정밀도나 주문 단위가 없으면 `round_price`·`round_amount` 가
    `ValueError` 를 낸다. 그것이 제출 어휘가 아니라고 그냥 지나가면 이미
    들어간 주문이 실계좌에 남은 채 기록이 사라진다 — `sent` 는 여기에만 있다.
    """

    from ohlryn.application.allocation.submit import AllocationSubmitStopped, execute

    class RefusesBeforeTheVenue(FakeTrader):
        async def create_order(self, symbol, side, order_type, amount, **kwargs):
            if len(self.placed) == 1:
                raise ValueError(f"kis publishes no price precision for {symbol}")
            return await super().create_order(symbol, side, order_type, amount, **kwargs)

    session = await _plan_first(tmp_path, FakeTrader(cash=10_000.0))
    assert len(session.plan.orders) >= 2
    trader = RefusesBeforeTheVenue(cash=10_000.0)

    with pytest.raises(AllocationSubmitStopped) as caught:
        await execute(
            _submit_request(tmp_path), _EqualWeight(), confirm=_confirm(session), connector=trader
        )

    assert len(caught.value.sent) == 1
    assert len(trader.placed) == 1
    # 그리고 이 주문은 거래소에 닿은 적이 없다고 말한다.
    assert "never reached the venue" in str(caught.value)


@pytest.mark.parametrize(
    ("offset", "why"),
    [
        (Decimal("5"), "0.5 오타 — 리밸런스 전체를 5% 통과해 체결"),
        (Decimal("-0.5"), "부호 반대 — 시장 반대편에 걸려 아무것도 안 붙는다"),
        (Decimal("100"), "매도가 0 원"),
        (Decimal("150"), "매도가 음수"),
    ],
)
async def test_an_offset_that_would_price_an_order_wrong_is_refused(
    tmp_path: Path, offset: Decimal, why: str
) -> None:
    """문서가 말해야 한다는 것이 아무 값이나 돼도 된다는 뜻은 아니다.

    planner 는 자매 퍼센트 둘을 명시적으로 범위 검사한다. 이것만 안 하고
    있었고, 이것이 실제 주문의 가격을 정한다.
    """

    from ohlryn.application.allocation.submit import AllocationSubmitError, execute

    trader = FakeTrader(cash=10_000.0)

    with pytest.raises(AllocationSubmitError, match="limit_offset_pct"):
        await execute(
            _dry_run_request(tmp_path, limit_offset_pct=offset),
            _EqualWeight(),
            confirm="x",
            connector=trader,
        )

    assert trader.placed == [], why


async def test_the_rendered_result_carries_no_account_number(tmp_path: Path) -> None:
    from ohlryn.application.allocation.submit import execute, render

    trader = FakeTrader(cash=10_000.0)
    session = await _plan_first(tmp_path, trader)
    plan2, masked, sent = await execute(
        _submit_request(tmp_path), _EqualWeight(), confirm=_confirm(session), connector=trader
    )

    text = render(plan2, masked, sent)

    assert "****6602-01" in text
    assert "6602-01" == text.splitlines()[0].split("****")[1]
    # 지정가라는 것과 안 채워지면 남는다는 것을 매번 말한다.
    assert "rests until the close" in text
