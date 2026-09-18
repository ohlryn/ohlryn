"""KIS 계좌를 allocation 커널에 붙이는 자리. 주문 호출은 테스트가 실패시킨다."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from ohlryn.allocation import build_dry_run_plan
from ohlryn.allocation.models import PlannedOrderSide, PlanStatus
from ohlryn.application.allocation import (
    AllocationAccountLock,
    AllocationRunInProgress,
    KisAllocationReader,
)
from ohlryn.live import (
    AccountBalance,
    ExchangeOrder,
    ExchangePosition,
    ExchangePositionDirection,
    ExchangePositionSide,
    OrderSide,
    OrderStatus,
    TimeInForce,
)
from ohlryn.models.trade import OrderType

_FINGERPRINT = "a" * 64


def _position(symbol: str, quantity: float, price: float) -> ExchangePosition:
    return ExchangePosition(
        symbol=symbol,
        leverage=1.0,
        mark_price=price,
        avg_price=price,
        position_side=ExchangePositionSide.BOTH,
        direction=ExchangePositionDirection.LONG,
        position_amount=quantity,
        initial_margin=price * quantity,
        maintenance_margin=0.0,
        unrealized_pnl=0.0,
    )


def _order(symbol: str, side: OrderSide, ordered: float, executed: float) -> ExchangeOrder:
    from datetime import UTC, datetime

    return ExchangeOrder(
        order_id="1",
        client_order_id="",
        symbol=symbol,
        status=OrderStatus.PENDING,
        type=OrderType.LIMIT,
        side=side,
        position_side=ExchangePositionSide.BOTH,
        price=100.0,
        avg_price=0.0,
        orig_qty=ordered,
        exec_qty=executed,
        exec_quote=0.0,
        time_in_force=TimeInForce.GTC,
        updated_at=datetime(2026, 9, 17, tzinfo=UTC),
    )


class FakeReadClient:
    """세 읽기만 답하고, 쓰기를 받으면 테스트를 실패시킨다."""

    def __init__(self, *, cash=10_000.0, positions=(), open_orders=()) -> None:
        self._cash = cash
        self._positions = list(positions)
        self._open_orders = list(open_orders)
        self.reads: list[str] = []

    async def get_balance(self, *, retry_rate_limit: bool = True):
        self.reads.append("balance")
        return {
            "USD": AccountBalance(
                total_equity=self._cash,
                total=self._cash,
                free=self._cash,
                used=0.0,
                unrealized_pnl=0.0,
            )
        }

    async def get_positions(self, *, retry_rate_limit: bool = True):
        self.reads.append("positions")
        return list(self._positions)

    async def get_open_orders(self, symbol=None, *, retry_rate_limit: bool = True):
        self.reads.append("open_orders")
        return list(self._open_orders)

    async def create_order(self, *a, **k):
        pytest.fail("a dry-run reached the venue's order path")

    async def cancel_order(self, *a, **k):
        pytest.fail("a dry-run reached the venue's cancel path")


def _reader(client, *, expected=_FINGERPRINT) -> KisAllocationReader:
    return KisAllocationReader(
        client=client, account_fingerprint=_FINGERPRINT, expected_account_fingerprint=expected
    )


# ---- 스냅샷 -------------------------------------------------------------


async def test_the_three_reads_become_one_snapshot() -> None:
    client = FakeReadClient(
        cash=5_000.0,
        positions=(_position("SPY", 10, 500.0), _position("QQQ", 4, 480.0)),
        open_orders=(_order("SPY", OrderSide.BUY, 3, 1),),
    )

    snapshot = await _reader(client).read_snapshot()

    assert snapshot.cash_usd == Decimal("5000.0")
    assert [h.symbol for h in snapshot.holdings] == ["QQQ", "SPY"]
    # 미체결 3 중 1 체결 → 남은 2
    assert snapshot.open_orders[0].quantity == 2
    assert sorted(client.reads) == ["balance", "open_orders", "positions"]


async def test_a_mismatched_account_is_refused_before_anything_is_read() -> None:
    client = FakeReadClient()

    # 잘못된 계좌로 세운 계획은 모양도 숫자도 그럴듯해서 눈으로 못 가른다.
    with pytest.raises(ValueError, match="fingerprint"):
        await _reader(client, expected="b" * 64).read_snapshot()
    assert client.reads == []


async def test_a_fractional_holding_is_refused_rather_than_rounded() -> None:
    client = FakeReadClient(positions=(_position("SPY", 10.5, 500.0),))

    # 반올림하면 계좌에 없는 포지션을 놓고 계획한다.
    with pytest.raises(ValueError, match="whole"):
        await _reader(client).read_snapshot()


async def test_a_resting_sell_is_not_carried_as_a_buy() -> None:
    client = FakeReadClient(
        open_orders=(
            _order("SPY", OrderSide.BUY, 3, 0),
            _order("QQQ", OrderSide.SELL, 5, 0),
        )
    )

    snapshot = await _reader(client).read_snapshot()

    # 방향이 뒤집히면 planner 가 반대 매매를 계획한다. 매수만 있는 픽스처로는
    # 그 규칙이 지워져도 드러나지 않는다.
    sides = {order.symbol: order.side for order in snapshot.open_orders}
    assert sides["SPY"] is PlannedOrderSide.BUY
    assert sides["QQQ"] is PlannedOrderSide.SELL


async def test_a_fully_filled_resting_order_is_not_carried() -> None:
    client = FakeReadClient(open_orders=(_order("SPY", OrderSide.BUY, 3, 3),))

    assert (await _reader(client).read_snapshot()).open_orders == ()


# ---- 관통 ---------------------------------------------------------------


async def test_a_live_snapshot_plans_and_the_same_input_hashes_the_same() -> None:
    client = FakeReadClient(cash=10_000.0, positions=(_position("SPY", 10, 500.0),))
    snapshot = await _reader(client).read_snapshot()

    plan = build_dry_run_plan(
        snapshot=snapshot,
        target_weights={"SPY": Decimal("0.6"), "QQQ": Decimal("0.4")},
        market_prices={"SPY": Decimal("500"), "QQQ": Decimal("400")},
        allowed_universe={"SPY", "QQQ"},
        capital_utilization_pct=Decimal("95"),
        rebalance_tolerance_pct=Decimal("1"),
    )
    again = build_dry_run_plan(
        snapshot=await _reader(
            FakeReadClient(cash=10_000.0, positions=(_position("SPY", 10, 500.0),))
        ).read_snapshot(),
        target_weights={"SPY": Decimal("0.6"), "QQQ": Decimal("0.4")},
        market_prices={"SPY": Decimal("500"), "QQQ": Decimal("400")},
        allowed_universe={"SPY", "QQQ"},
        capital_utilization_pct=Decimal("95"),
        rebalance_tolerance_pct=Decimal("1"),
    )

    assert plan.status in (PlanStatus.READY, PlanStatus.NO_TRADE)
    # 같은 계좌 상태에 같은 입력이면 같은 계획이다.
    assert plan.intent_hash == again.intent_hash


async def test_a_resting_order_blocks_the_plan_rather_than_being_ignored() -> None:
    client = FakeReadClient(
        cash=10_000.0,
        positions=(_position("SPY", 10, 500.0),),
        open_orders=(_order("SPY", OrderSide.BUY, 3, 0),),
    )
    snapshot = await _reader(client).read_snapshot()

    plan = build_dry_run_plan(
        snapshot=snapshot,
        target_weights={"SPY": Decimal("1.0")},
        market_prices={"SPY": Decimal("500")},
        allowed_universe={"SPY"},
        capital_utilization_pct=Decimal("95"),
        rebalance_tolerance_pct=Decimal("1"),
    )

    # 계좌에 이미 걸린 주문이 있으면 막히는 것이 정상 동작이다.
    assert plan.status is PlanStatus.BLOCKED


# ---- 프로세스 락 ---------------------------------------------------------


def test_one_account_cannot_be_planned_twice_at_once(tmp_path: Path) -> None:
    with AllocationAccountLock(_FINGERPRINT, root=tmp_path):
        # 둘을 동시에 돌리면 운영자가 두 계획 중 어느 것이 계좌의 상태인지
        # 가를 수 없다. 기다리게 하지 않고 거절한다.
        with pytest.raises(AllocationRunInProgress):
            with AllocationAccountLock(_FINGERPRINT, root=tmp_path):
                pass


def test_two_accounts_do_not_wait_for_each_other(tmp_path: Path) -> None:
    with (
        AllocationAccountLock("a" * 64, root=tmp_path),
        AllocationAccountLock("b" * 64, root=tmp_path),
    ):
        pass


def test_the_lock_is_released_for_the_next_run(tmp_path: Path) -> None:
    with AllocationAccountLock(_FINGERPRINT, root=tmp_path):
        pass
    with AllocationAccountLock(_FINGERPRINT, root=tmp_path):
        pass


def test_a_fingerprint_that_is_not_a_directory_name_is_refused(tmp_path: Path) -> None:
    # 상태 루트 밖으로 걸어 나가는 값을 디렉터리 이름으로 쓰지 않는다.
    with pytest.raises(ValueError, match="directory name"):
        AllocationAccountLock("../escape", root=tmp_path)


# ---- 문서와 CLI ---------------------------------------------------------


def _document(tmp_path: Path, **overrides) -> Path:
    import json

    document = {
        "account": {
            "credentials": {
                "app_key_env": "ALLOC_APP_KEY",
                "app_secret_env": "ALLOC_APP_SECRET",
                "account_no_env": "ALLOC_ACCOUNT_NO",
            },
            "expected_account_fingerprint": _FINGERPRINT,
            "state_directory": str(tmp_path / "state"),
        },
        "strategy": {
            "workspace": str(tmp_path / "workspace"),
            "name": "EqualWeight",
            "universe": ["SPY", "QQQ"],
            "lookback_days": 400,
        },
        "plan": {
            "capital_utilization_pct": 95,
            "rebalance_tolerance_pct": 1,
        },
    }
    for section, changes in overrides.items():
        if changes is None:
            document.pop(section, None)
        else:
            document[section].update(changes)
    path = tmp_path / "allocation.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def test_a_document_is_checked_before_the_account_is_touched(tmp_path: Path) -> None:
    from ohlryn.application.allocation.document import read_request

    request = read_request(_document(tmp_path))

    assert request.universe == ("QQQ", "SPY")
    assert request.strategy_name == "EqualWeight"
    assert request.lookback_days == 400
    assert request.capital_utilization_pct == Decimal("95")
    assert request.expected_fingerprint == _FINGERPRINT


def test_a_document_without_an_expected_account_is_refused(tmp_path: Path) -> None:
    from ohlryn.application.allocation.document import AllocationDocumentError, read_request

    # 없으면 어느 계좌에 붙었는지 실행이 스스로 가릴 수 없다.
    with pytest.raises(AllocationDocumentError, match="expected_account_fingerprint"):
        read_request(_document(tmp_path, account={"expected_account_fingerprint": ""}))


def test_a_document_without_a_universe_is_refused(tmp_path: Path) -> None:
    from ohlryn.application.allocation.document import AllocationDocumentError, read_request

    with pytest.raises(AllocationDocumentError, match="universe"):
        read_request(_document(tmp_path, strategy={"universe": []}))


def test_the_strategy_a_backtest_walks_is_the_one_a_dry_run_plans_with(
    tmp_path: Path,
) -> None:
    """같은 전략 클래스가 두 엔진에 들어간다 — 그게 이 프레임워크의 주장이다."""

    from ohlryn.application.allocation.document import load_strategy, read_request
    from ohlryn.backtest.allocation import AllocationBacktester

    strategies = tmp_path / "workspace" / "strategies"
    strategies.mkdir(parents=True)
    (strategies / "equal_weight.py").write_text(
        "from collections.abc import Mapping\n"
        "\n"
        "\n"
        "class EqualWeight:\n"
        "    def compute_weights(self, context) -> Mapping[str, float]:\n"
        "        symbols = sorted(context.price_data)\n"
        "        return {symbol: 1 / len(symbols) for symbol in symbols}\n",
        encoding="utf-8",
    )

    strategy = load_strategy(read_request(_document(tmp_path)))

    # 라이브 dry-run 이 로드한 그 객체가 백테스트 엔진에도 그대로 들어간다.
    assert (
        AllocationBacktester(strategy=strategy, price_data=_daily_frames(("SPY", "QQQ")))
        is not None
    )


def _daily_frames(symbols: tuple[str, ...]):
    import pandas as pd

    dates = pd.date_range("2025-01-01", periods=400, freq="D", tz="UTC")
    return {
        symbol: pd.DataFrame(
            {
                "date": dates,
                "open": 100.0,
                "high": 101.0,
                "low": 99.0,
                "close": 100.0,
                "volume": 1000.0,
            }
        )
        for symbol in symbols
    }


# ---- execute: 조립하는 자리 -------------------------------------------------
#
# 이 아래가 없으면 reader·lock·loader·render 는 각각 테스트가 있는데 그것들을
# 순서대로 엮는 함수만 없다. 여기의 보장은 전부 *순서*이고, 실행되지 않는
# 순서는 아무도 검사하지 않는 순서다.


class FakeConnector(FakeReadClient):
    """`KisAllocationClient` 를 만족하는 가짜. 부른 것을 전부 기록한다."""

    def __init__(
        self, *, fingerprint: str = _FINGERPRINT, on_initialize=None, on_balance=None, **kwargs
    ) -> None:
        super().__init__(**kwargs)
        self.calls: list[str] = []
        self.closed = False
        self._fingerprint = fingerprint
        self._on_initialize = on_initialize
        self._on_balance = on_balance

    @property
    def account_fingerprint(self) -> str:
        return self._fingerprint

    @property
    def masked_account(self) -> str:
        return "****6602-01"

    async def initialize(self) -> None:
        self.calls.append("initialize")
        if self._on_initialize is not None:
            self._on_initialize()

    async def close(self) -> None:
        self.calls.append("close")
        self.closed = True

    async def get_balance(self, *, retry_rate_limit: bool = True):
        self.calls.append("get_balance")
        if self._on_balance is not None:
            self._on_balance()
        return await super().get_balance(retry_rate_limit=retry_rate_limit)

    async def get_positions(self, *, retry_rate_limit: bool = True):
        self.calls.append("get_positions")
        return await super().get_positions(retry_rate_limit=retry_rate_limit)

    async def get_open_orders(self, symbol=None, *, retry_rate_limit: bool = True):
        self.calls.append("get_open_orders")
        return await super().get_open_orders(symbol, retry_rate_limit=retry_rate_limit)

    async def fetch_ohlcv(self, symbol, timeframe, limit=1000, since=None):
        self.calls.append("fetch_ohlcv")
        return _frames_reaching_today((symbol,))[symbol]

    async def get_current_price(self, symbol: str) -> float:
        self.calls.append("get_current_price")
        return 100.0


def _frames_reaching_today(symbols: tuple[str, ...]):
    """오늘까지 닿는 일봉. 커널은 완료된 달의 신호를 요구하고 stale 을 거절한다."""

    import pandas as pd

    end = pd.Timestamp.now(tz="UTC").normalize()
    dates = pd.date_range(end - pd.Timedelta(days=799), end, freq="D", tz="UTC")
    return {
        symbol: pd.DataFrame(
            {
                "date": dates,
                "open": 100.0,
                "high": 101.0,
                "low": 99.0,
                "close": 100.0,
                "volume": 1000.0,
            }
        )
        for symbol in symbols
    }


class _EqualWeight:
    def compute_weights(self, context):
        symbols = sorted(context.price_data)
        return {symbol: 1 / len(symbols) for symbol in symbols}


def _dry_run_request(tmp_path: Path, **changes):
    from ohlryn.application.allocation.document import AllocationRunRequest

    fields = {
        "credential_envs": {"app_key_env": "K", "app_secret_env": "S", "account_no_env": "A"},
        "expected_fingerprint": _FINGERPRINT,
        "state_directory": tmp_path / "state",
        "testnet": True,
        "workspace": tmp_path / "workspace",
        "strategy_name": "EqualWeight",
        "strategy_params": {},
        "universe": ("QQQ", "SPY"),
        "lookback_days": 730,
        "capital_utilization_pct": Decimal("95"),
        "rebalance_tolerance_pct": Decimal("1"),
        # dry-run 은 이것을 안 쓴다. 제출만 요구한다.
        "limit_offset_pct": None,
    }
    fields.update(changes)
    return AllocationRunRequest(**fields)


async def test_the_run_touches_only_reads_and_always_closes(tmp_path: Path) -> None:
    from ohlryn.application.allocation.dry_run import execute

    connector = FakeConnector(cash=10_000.0)

    plan, _snapshot, masked = await execute(
        _dry_run_request(tmp_path), _EqualWeight(), connector=connector
    )

    assert masked == "****6602-01"
    assert plan is not None
    # 이 목록이 이 실행이 거래소에 한 전부다. 쓰기가 하나라도 들어오면 여기서 보인다.
    assert set(connector.calls) == {
        "initialize",
        "get_balance",
        "get_positions",
        "get_open_orders",
        "fetch_ohlcv",
        "get_current_price",
        "close",
    }
    assert connector.closed


async def test_the_wrong_account_is_refused_before_the_venue_is_contacted(
    tmp_path: Path,
) -> None:
    """fingerprint 는 생성자 인자의 순수 digest다 — 확인에 접속이 필요 없다."""

    from ohlryn.application.allocation.dry_run import execute

    connector = FakeConnector(fingerprint="b" * 64)

    with pytest.raises(ValueError, match="fingerprint"):
        await execute(_dry_run_request(tmp_path), _EqualWeight(), connector=connector)

    # initialize 가 돌았다면 엉뚱한 계좌의 live bearer token 을 발급해
    # 디스크에 저장한 뒤에 거절한 것이다.
    assert "initialize" not in connector.calls


async def test_the_lock_is_held_before_the_connection_is_opened(tmp_path: Path) -> None:
    """두 실행이 각자 토큰을 발급하고 같은 캐시 파일을 덮어쓰고 나서야 서로를 발견하면 안 된다.

    `initialize()` 는 OAuth 토큰과 approval key 를 발급하고 토큰을 디스크에
    쓴다. 읽기 직전에 잡는 락은 그것을 하나도 막지 못한다 — 그래서 probe 가
    `initialize` 안에서 돈다. 읽기 안에서 돌면 락을 아래로 내려도 통과한다.
    """

    from ohlryn.application.allocation.dry_run import execute

    state = tmp_path / "state"
    refused_at: list[str] = []

    def probe(moment: str):
        def second_run_tries_to_start() -> None:
            try:
                with AllocationAccountLock(_FINGERPRINT):
                    pass
            except AllocationRunInProgress:
                refused_at.append(moment)

        return second_run_tries_to_start

    connector = FakeConnector(on_initialize=probe("initialize"), on_balance=probe("get_balance"))
    await execute(
        _dry_run_request(tmp_path, state_directory=state), _EqualWeight(), connector=connector
    )

    # 접속하는 동안에도 이미 잡혀 있어야 한다.
    assert refused_at == ["initialize", "get_balance"]


async def test_the_connection_is_closed_even_when_the_plan_fails(tmp_path: Path) -> None:
    from ohlryn.application.allocation.dry_run import execute

    connector = FakeConnector(positions=(_position("SPY", 10.5, 500.0),))

    with pytest.raises(ValueError, match="whole, non-negative"):
        await execute(_dry_run_request(tmp_path), _EqualWeight(), connector=connector)

    assert connector.closed


@pytest.mark.parametrize("testnet", [True, False])
def test_the_document_chooses_the_gateway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, testnet: bool
) -> None:
    """모의투자로 리허설할 수 없으면 생애 첫 실행이 실계좌다."""

    import ohlryn.live
    from ohlryn.application.allocation.document import build_connector

    for variable in ("KIS_K", "KIS_S", "KIS_A"):
        monkeypatch.setenv(variable, "x")

    built: dict[str, object] = {}

    class _Recorder:
        def __init__(self, **kwargs) -> None:
            built.update(kwargs)

    monkeypatch.setattr(ohlryn.live, "KisUsStockClient", _Recorder)
    build_connector(
        _dry_run_request(
            tmp_path,
            testnet=testnet,
            credential_envs={
                "app_key_env": "KIS_K",
                "app_secret_env": "KIS_S",
                "account_no_env": "KIS_A",
            },
        )
    )

    # 문서가 말한 대로 간다. 기본값으로 실전에 떨어지지 않는다.
    assert built["testnet"] is testnet
    # 토큰 캐시가 계좌 아래에 있다. 평평하면 같은 state root 를 쓰는 두 계좌가
    # 서로의 토큰을 덮어쓰는데, 락은 계좌별이라 그 둘을 줄 세우지 않는다.
    assert _FINGERPRINT in str(built["token_cache_path"])


def test_a_document_that_does_not_say_which_gateway_is_refused_rather_than_guessed(
    tmp_path: Path,
) -> None:
    from ohlryn.application.allocation.document import AllocationDocumentError, read_request

    with pytest.raises(AllocationDocumentError, match="testnet must be true or false"):
        read_request(_document(tmp_path, account={"testnet": "yes"}))


def _snapshot_for(plan) -> object:
    """render 는 확인 토큰을 찍으므로 스냅샷을 받는다."""

    from ohlryn.allocation.models import AccountSnapshot

    return AccountSnapshot(
        account_fingerprint=_FINGERPRINT,
        cash_usd=Decimal("500"),
        holdings=(),
        open_orders=(),
    )


def test_the_rendered_plan_carries_no_account_number(tmp_path: Path) -> None:
    from ohlryn.allocation.models import DryRunPlan
    from ohlryn.application.allocation.dry_run import render

    plan = DryRunPlan(
        status=PlanStatus.NO_TRADE,
        account_nav=Decimal("10000"),
        deployable_nav=Decimal("9500"),
        target_quantities={"SPY": 11},
        orders=(),
        estimated_residual_cash_usd=Decimal("500"),
        intent_hash="c" * 64,
    )

    text = render(plan, _snapshot_for(plan), "****6602-01")

    assert "****6602-01" in text
    assert "6602-01" == text.splitlines()[0].split("****")[1]
    # 주문을 찍고 아무 말도 없으면 주문을 낸 실행처럼 읽힌다.
    assert "nothing was submitted" in text


def test_the_dry_run_lives_under_live_rather_than_beside_backtest(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """dry-run 은 실계좌를 읽는다 — 과거를 걷는 백테스트가 아니다."""

    from ohlryn.cli import main

    with pytest.raises(SystemExit):
        main(["allocation", "dry-run", "--config", "x"])


def test_the_cli_reports_a_bad_document_without_reaching_a_venue(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from ohlryn.cli import main

    path = tmp_path / "broken.json"
    path.write_text("{not json", encoding="utf-8")

    assert main(["live", "allocation-dry-run", "--config", str(path)]) == 2
    assert "allocation error" in capsys.readouterr().err
