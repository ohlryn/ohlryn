from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ohlryn.application.live.monitoring import RuntimeMonitorRecorder, StrategyMarketState
from ohlryn.application.live.observation import Availability, AvailabilityReason
from ohlryn.application.live.trade_store import SqliteTradeStore
from ohlryn.data import Candle, CandleFrame
from ohlryn.live import AccountBalance, AccountCashFlow, AccountCashFlowKind

_NOW = datetime(2026, 8, 28, 12, tzinfo=UTC)


@pytest.fixture
def store(tmp_path: Path):
    opened = SqliteTradeStore(tmp_path / "trades.db")
    try:
        yield opened
    finally:
        opened.close()


class _Market:
    balance_currency = "USDT"

    def __init__(self, *, balance_fails: bool = False, price_precision: object = 1) -> None:
        self.balance_fails = balance_fails
        self.price_calls: list[str] = []
        self.balance_calls = 0
        self.equity = 10_250
        # Whatever this venue answers when asked how it quotes an instrument --
        # including answers a venue has no business giving, which is what the
        # recorder has to survive.
        self.price_precision = price_precision

    async def get_balance(self, *, retry_rate_limit: bool = True) -> dict[str, AccountBalance]:
        self.balance_calls += 1
        if self.balance_fails:
            raise TimeoutError("private account name must not escape")
        return {
            "USDT": AccountBalance(
                total_equity=self.equity,
                total=10_000,
                free=8_000,
                used=2_000,
                unrealized_pnl=250,
            )
        }

    async def get_current_price(self, symbol: str) -> float:
        self.price_calls.append(symbol)
        return 60_100.0

    def get_price_precision(self, symbol: str) -> object:
        if isinstance(self.price_precision, BaseException):
            raise self.price_precision
        return self.price_precision

    async def get_account_cash_flows(
        self, start_date: datetime, end_date: datetime
    ) -> list[AccountCashFlow]:
        return [
            AccountCashFlow(
                exchange="demo",
                event_id="transfer-1",
                kind=AccountCashFlowKind.DEPOSIT,
                amount=500,
                asset="USDT",
                event_time=end_date - timedelta(days=1),
            )
        ]


class _Strategy:
    def __init__(self, strategy_id: str) -> None:
        self.strategy_id = strategy_id

    def monitor_market_state(self) -> StrategyMarketState:
        frame = CandleFrame(
            "BTC/USDT:USDT",
            timedelta(hours=1),
            (
                Candle(_NOW - timedelta(hours=2), 59_000, 60_000, 58_500, 59_500, 20),
                Candle(_NOW - timedelta(hours=1), 59_500, 60_200, 59_000, 60_000, 25),
            ),
        )
        return StrategyMarketState(
            strategy_id=self.strategy_id,
            primary_timeframe="1h",
            capital_weight=0.5,
            candles=(frame,),
        )


@pytest.mark.asyncio
async def test_monitor_holds_balance_and_deduplicated_prices_without_private_fields(
    store: SqliteTradeStore,
) -> None:
    market = _Market()
    recorder = RuntimeMonitorRecorder(store)

    await recorder.capture(
        at=_NOW,
        market=market,  # type: ignore[arg-type]
        strategies=(_Strategy("momentum"), _Strategy("redacted_5f7bfad4f8f43baf")),
    )

    result = await recorder.read()
    assert result.availability is Availability.AVAILABLE
    assert result.value is not None
    assert result.value.account.value is not None
    assert result.value.account.value.total_equity == 10_250
    assert result.value.account.value.baseline_equity == 10_250
    assert result.value.account.value.baseline_at == _NOW
    assert result.value.cash_flows.value is not None
    assert result.value.cash_flows.value.flows[0].kind == "deposit"
    assert result.value.strategies.value is not None
    assert result.value.strategies.value[0].instruments[0].current_price.value == 60_100
    assert len(result.value.strategies.value[0].instruments[0].candles) == 2
    assert market.price_calls == ["BTC/USDT:USDT"]


@pytest.mark.asyncio
async def test_monitor_uses_closed_candle_for_flat_candidate_without_price_request(
    store: SqliteTradeStore,
) -> None:
    market = _Market()
    recorder = RuntimeMonitorRecorder(store)

    await recorder.capture(
        at=_NOW,
        market=market,  # type: ignore[arg-type]
        strategies=(_Strategy("ranking"),),
        live_symbols=(),
    )

    result = (await recorder.read()).value
    assert result is not None
    assert result.strategies.value[0].instruments[0].current_price.value == 60_000
    assert market.price_calls == []


@pytest.mark.asyncio
async def test_account_failure_is_unknown_without_hiding_market_data(
    store: SqliteTradeStore,
) -> None:
    recorder = RuntimeMonitorRecorder(store)

    await recorder.capture(
        at=_NOW,
        market=_Market(balance_fails=True),  # type: ignore[arg-type]
        strategies=(_Strategy("momentum"),),
    )

    result = await recorder.read()
    assert result.value is not None
    assert "private account name" not in repr(result)
    assert result.value.account.availability is Availability.UNKNOWN
    assert result.value.account.reason is AvailabilityReason.ACCOUNT_OBSERVATION_FAILED
    assert result.value.strategies.availability is Availability.AVAILABLE


@pytest.mark.asyncio
async def test_account_balance_is_sampled_at_a_bounded_interval(store: SqliteTradeStore) -> None:
    market = _Market()
    recorder = RuntimeMonitorRecorder(store, account_interval=timedelta(minutes=1))

    await recorder.capture(at=_NOW, market=market, strategies=(_Strategy("momentum"),))  # type: ignore[arg-type]
    await recorder.capture(
        at=_NOW + timedelta(seconds=5),
        market=market,  # type: ignore[arg-type]
        strategies=(_Strategy("momentum"),),
    )
    await recorder.capture(
        at=_NOW + timedelta(minutes=1),
        market=market,  # type: ignore[arg-type]
        strategies=(_Strategy("momentum"),),
    )

    assert market.balance_calls == 2
    assert market.price_calls == ["BTC/USDT:USDT"] * 3


@pytest.mark.asyncio
async def test_nothing_captured_yet_is_said_rather_than_answered_empty(
    store: SqliteTradeStore,
) -> None:
    """A transport is attached before the run acquires anything it can observe."""

    result = await RuntimeMonitorRecorder(store).read()

    assert result.availability is Availability.UNKNOWN
    assert result.reason is AvailabilityReason.OBSERVATION_NOT_RECORDED
    assert result.value is None


@pytest.mark.asyncio
async def test_the_account_baseline_survives_the_process_that_first_observed_it(
    tmp_path: Path,
) -> None:
    """재시작이 기준점을 새로 잡으면 게시된 수익률 곡선이 끊긴다.

    baseline 은 프로세스보다 오래 살아야 하는 유일한 값이라 원장에 있다. 두 번째
    런은 계좌가 그동안 얼마가 됐든 첫 런이 인증한 지점에서 계속 잰다.
    """

    later = _Market()
    later.equity = 12_000

    first = SqliteTradeStore(tmp_path / "trades.db")
    try:
        await RuntimeMonitorRecorder(first).capture(
            at=_NOW,
            market=_Market(),  # type: ignore[arg-type]
            strategies=(_Strategy("momentum"),),
        )
    finally:
        first.close()

    second = SqliteTradeStore(tmp_path / "trades.db")
    try:
        recorder = RuntimeMonitorRecorder(second)
        await recorder.capture(
            at=_NOW + timedelta(days=1),
            market=later,  # type: ignore[arg-type]
            strategies=(_Strategy("momentum"),),
        )
        result = await recorder.read()
    finally:
        second.close()

    assert result.value is not None
    account = result.value.account.value
    assert account is not None
    assert account.total_equity == 12_000
    assert account.baseline_equity == 10_250
    assert account.baseline_at == _NOW


@pytest.mark.asyncio
async def test_a_run_never_overwrites_the_baseline_an_operator_certified(
    tmp_path: Path,
) -> None:
    """운영자가 인증한 기준점을 런이 관측한 잔고로 덮으면 import 가 조용히 지워진다.

    런은 자기가 본 첫 잔고를 인증할 수 있지만, 그것은 아무도 인증하지 않았을
    때뿐이다. 운영자가 증거와 함께 세운 기준점이 이미 있으면 런은 그것을 읽어 쓸
    뿐이고, 재시작 때마다 오늘 잔고로 바꿔 쓰지 않는다.
    """

    from ohlryn.application.live.capital import capital_evidence_digest

    certified_at = _NOW - timedelta(days=30)
    evidence = {
        "runtime_identity": "fixture-runtime",
        "exchange": "fixture",
        "amount": 500,
        "currency": "USDT",
        "effective_at": certified_at.isoformat(),
        "history_scope": "since_baseline",
        "source_reference": "operator-ledger-export",
    }
    evidence["evidence_sha256"] = capital_evidence_digest(evidence)

    store = SqliteTradeStore(tmp_path / "trades.db")
    try:
        await store.import_capital_evidence(
            evidence,
            runtime_identity="fixture-runtime",
            exchange="fixture",
            currency="USDT",
            strategy_ids={"momentum"},
            earliest_trade_at=None,
            now=_NOW,
        )
        recorder = RuntimeMonitorRecorder(store)
        await recorder.capture(
            at=_NOW,
            market=_Market(),  # type: ignore[arg-type]
            strategies=(_Strategy("momentum"),),
        )
        result = await recorder.read()
        stored = await store.account_baseline()
    finally:
        store.close()

    assert result.value is not None
    account = result.value.account.value
    assert account is not None
    # The venue says 10,250 right now. What a return is measured from is still
    # the 500 the operator certified, at the instant they certified it.
    assert account.total_equity == 10_250
    assert account.baseline_equity == 500
    assert account.baseline_at == certified_at
    assert stored is not None
    assert stored["source_reference"] == "operator-ledger-export"


@pytest.mark.asyncio
async def test_an_operator_import_reaches_this_surface_without_a_restart(
    tmp_path: Path,
) -> None:
    """운영자 import 는 런이 이미 인증해 둔 기준점도 대체한다. 재시작 전에.

    두 표면이 같은 행을 읽는다 — 이 관측과 capital 투영이다. 런이 시작할 때 읽은
    값을 끝까지 쥐고 있으면, import 뒤 한쪽은 옛 기준점을 다른 쪽은 새 기준점을
    말하고 그 불일치가 재시작까지 간다.
    """

    from ohlryn.application.live.capital import capital_evidence_digest

    store = SqliteTradeStore(tmp_path / "trades.db")
    try:
        recorder = RuntimeMonitorRecorder(store, account_interval=timedelta(minutes=1))
        await recorder.capture(
            at=_NOW,
            market=_Market(),  # type: ignore[arg-type]
            strategies=(_Strategy("momentum"),),
        )
        certified_at = _NOW - timedelta(days=90)
        evidence = {
            "runtime_identity": "fixture-runtime",
            "exchange": "fixture",
            "amount": 750,
            "currency": "USDT",
            "effective_at": certified_at.isoformat(),
            "history_scope": "since_baseline",
            "source_reference": "operator-ledger-export",
        }
        evidence["evidence_sha256"] = capital_evidence_digest(evidence)
        await store.import_capital_evidence(
            evidence,
            runtime_identity="fixture-runtime",
            exchange="fixture",
            currency="USDT",
            strategy_ids={"momentum"},
            earliest_trade_at=None,
            now=_NOW,
        )

        await recorder.capture(
            at=_NOW + timedelta(minutes=2),
            market=_Market(),  # type: ignore[arg-type]
            strategies=(_Strategy("momentum"),),
        )
        result = await recorder.read()
    finally:
        store.close()

    assert result.value is not None
    account = result.value.account.value
    assert account is not None
    assert account.baseline_equity == 750
    assert account.baseline_at == certified_at


async def test_the_venues_own_tick_size_reaches_the_snapshot(tmp_path) -> None:
    """거래소가 말한 자릿수는 가격 옆에 그대로 실린다."""

    store = SqliteTradeStore(tmp_path / "trades.db")
    try:
        recorder = RuntimeMonitorRecorder(store)
        await recorder.capture(
            at=datetime.now(UTC), market=_Market(price_precision=4), strategies=[_Strategy("s1")]
        )
        observed = (await recorder.read()).value
    finally:
        store.close()

    assert observed is not None
    assert observed.strategies.value[0].instruments[0].price_precision == 4


@pytest.mark.parametrize(
    "answer",
    [
        None,
        True,  # bool 은 int 지만 자릿수가 아니다
        2.5,  # 소수점 자리 수가 소수일 수 없다
        -1,  # 음수 자릿수는 거래소가 줄 수 있는 답이 아니다
        RuntimeError("venue exploded"),
    ],
    ids=["unstated", "bool", "fractional", "negative", "raised"],
)
async def test_an_answer_that_is_not_a_digit_count_reads_as_not_said(tmp_path, answer) -> None:
    """모른다와 지어낸다 사이에 중간은 없다 — 읽을 수 없는 답은 말하지 않은 것이다.

    거래소가 아예 터져도 tick size 만 잃고 시장 스냅샷 전체를 잃지는 않는다.
    가격은 화면이 없으면 안 되는 쪽이고 자릿수는 없어도 되는 쪽이다.
    """

    store = SqliteTradeStore(tmp_path / "trades.db")
    try:
        recorder = RuntimeMonitorRecorder(store)
        await recorder.capture(
            at=datetime.now(UTC),
            market=_Market(price_precision=answer),
            strategies=[_Strategy("s1")],
        )
        observed = (await recorder.read()).value
    finally:
        store.close()

    assert observed is not None
    instrument = observed.strategies.value[0].instruments[0]
    assert instrument.price_precision is None
    # 가격은 살아남는다.
    assert instrument.current_price.value == 60_100.0


@pytest.mark.asyncio
async def test_unchanged_candles_are_not_converted_again_but_a_rewritten_one_is(
    store: SqliteTradeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A daily strategy over 527 instruments converted 500 candles each on
    # every 5s capture: ~263k objects per tick for candles that change daily.
    import ohlryn.application.live.monitoring as monitoring

    converted: list[datetime] = []
    original = monitoring.MonitorCandle

    def counting(**fields):
        converted.append(fields["open_time"])
        return original(**fields)

    monkeypatch.setattr(monitoring, "MonitorCandle", counting)
    first = Candle(_NOW - timedelta(hours=2), 59_000, 60_000, 58_500, 59_500, 20)
    held = [first, Candle(_NOW - timedelta(hours=1), 59_500, 60_200, 59_000, 60_000, 25)]

    class Held(_Strategy):
        def monitor_market_state(self) -> StrategyMarketState:
            # Each read is a new frame over the provider's candle objects,
            # as InMemoryCandleReader slices return.
            frame = CandleFrame("BTC/USDT:USDT", timedelta(hours=1), tuple(held))
            return StrategyMarketState("ranking", "1h", 0.5, (frame,))

    recorder = RuntimeMonitorRecorder(store)

    async def closes() -> list[float]:
        await recorder.capture(at=_NOW, market=_Market(), strategies=(Held("ranking"),))  # type: ignore[arg-type]
        snapshot = (await recorder.read()).value
        assert snapshot is not None
        return [c.close for c in snapshot.strategies.value[0].instruments[0].candles]

    assert await closes() == [59_500, 60_000]
    assert len(converted) == 2
    assert await closes() == [59_500, 60_000]
    assert len(converted) == 2
    # The venue rewrites the newest candle under the same open time.
    held[-1] = Candle(_NOW - timedelta(hours=1), 59_500, 60_300, 59_000, 60_100, 26)
    assert await closes() == [59_500, 60_100]
    assert len(converted) == 4


@pytest.mark.asyncio
async def test_an_instrument_no_longer_shown_is_not_kept(store: SqliteTradeStore) -> None:
    recorder = RuntimeMonitorRecorder(store)
    await recorder.capture(at=_NOW, market=_Market(), strategies=(_Strategy("ranking"),))  # type: ignore[arg-type]
    assert list(recorder._candles._held) == [("ranking", "BTC/USDT:USDT")]
    await recorder.capture(at=_NOW, market=_Market(), strategies=())  # type: ignore[arg-type]
    assert recorder._candles._held == {}
