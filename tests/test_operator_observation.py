"""무엇을 어떻게 말하는가, 그리고 무엇을 말하지 않는가.

저장 계층이 사라지면서 그 계층의 계약을 보던 케이스도 함께 갔다. 남은 것은
문서의 모양(무엇이 들어가고 누락된 시각이 어떻게 표현되는가)과 비밀 제거다.
캔들 이력·로그·capital의 계약은 각각 지금 그것을 소유하는 곳에서 본다.
"""

from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace

from ohlryn.application.live.driven_services import DriverTradeExecutor

NOW = datetime(2026, 9, 13, tzinfo=UTC)
INSTRUMENT = "BTC/USDT:USDT"


async def test_actual_driver_publishes_dynamic_charts_and_answers_with_causal_rows(monkeypatch):
    from _live_driver_fixtures import CrossoverStrategy
    from test_live_strategy_driver import _drive

    from ohlryn.application.live.driver import LiveStrategyDriver

    class Charts(CrossoverStrategy):
        charts = {"price": {"fast_ma": {"color": "blue"}}}

        async def bot_start(self):
            self.charts["price"]["slow_ma"] = {"color": "red"}

    observed = []
    original = LiveStrategyDriver.on_candle_close

    async def capture(self, context):
        commands = await original(self, context)
        document = self.operator_observation(context)
        instrument_id = document["instruments"][0]["instrument_id"]
        observed.append((document, self.analyzed_rows(instrument_id), self._now))
        return commands

    monkeypatch.setattr(LiveStrategyDriver, "on_candle_close", capture)
    await _drive(strategy_type=Charts)
    result, rows, as_of = observed[-1]
    assert "slow_ma" in result["charts"]["price"]
    instrument = result["instruments"][0]
    # 문서는 분석이 있다는 것만 말하고, 그 내용은 물었을 때 프레임에서 나온다.
    assert instrument["analyzed"] is True
    assert "rows" not in instrument
    assert rows
    assert {"fast_ma", "enter_long"} <= set(rows[0])
    for row in rows:
        assert datetime.fromisoformat(row["date"]) + timedelta(hours=1) <= as_of
    assert result["capital"]["current_capital"] == 0.0
    assert result["capital"]["basis_at"] is not None


async def test_selection_records_actual_ranked_candidates_and_selected_side(monkeypatch):
    from test_live_strategy_driver import _tick_ranking

    from ohlryn.application.live.driver import LiveStrategyDriver

    observed = []
    original = LiveStrategyDriver.on_candle_close

    async def capture(self, context):
        commands = await original(self, context)
        observed.append(self.operator_observation(context))
        return commands

    monkeypatch.setattr(LiveStrategyDriver, "on_candle_close", capture)
    await _tick_ranking(instruments=("AAA/USDT:USDT", "ZZZ/USDT:USDT"))
    selection = observed[-1]["selection"]
    assert selection["capability"] == "cross_sectional"
    assert [row["instrument_id"] for row in selection["candidates"]] == [
        "ZZZ/USDT:USDT",
        "AAA/USDT:USDT",
    ]
    assert selection["selected"][0]["side"] == "long"
    assert selection["selected"][0]["instrument_id"] == "ZZZ/USDT:USDT"


def test_a_missing_instant_is_published_as_null_and_a_naive_one_is_still_refused():
    """분석 행의 결측 시각은 관측의 정상 상태다 — 발행을 멈출 이유가 아니다.

    상위 timeframe을 붙이면 대응 봉이 없는 구간의 시각 열이 비는데, pandas는 그걸
    `NaT`로 표현하고 `NaT`는 `datetime`의 서브클래스다. 그것을 계약 위반으로 다루면
    행 하나가 그 run의 관측 발행 전체를 멈추고, 화면은 포지션까지 잃는다. 같은 함수가
    비유한 float를 이미 null로 바꾸는 것과 같은 이유로 결측 시각도 null이다.

    모르는 시각과 없는 시각은 다르다. tz 없는 실제 시각은 계속 거부한다 — 그건 어느
    순간을 가리키는지 말하지 않은 값이다.
    """
    import pandas as pd
    import pytest

    from ohlryn.application.live.operator_observation import json_value

    assert json_value(pd.NaT) is None
    assert json_value({"date_1d": pd.NaT, "close": 1.5}) == {"date_1d": None, "close": 1.5}
    assert json_value([pd.NaT, datetime(2026, 9, 13, tzinfo=UTC)]) == [
        None,
        "2026-09-13T00:00:00.000000+00:00",
    ]

    with pytest.raises(ValueError, match="timezone"):
        json_value(datetime(2026, 9, 13))


def _context():
    return SimpleNamespace(ledger=SimpleNamespace(positions_of=lambda _: []))


def _frame(bars, columns=("close",)):
    import numpy as np
    import pandas as pd

    return pd.DataFrame(
        {name: np.arange(bars, dtype=float) for name in columns},
        index=pd.DatetimeIndex([NOW + timedelta(minutes=15 * n) for n in range(bars)], tz=UTC),
    )


def _driver(frame):
    """런 없이 드라이버를 세워, 관측이 분석 프레임을 어떻게 다루는지만 본다."""
    from ohlryn.application.live.driver import LiveStrategyDriver

    driver = object.__new__(LiveStrategyDriver)
    driver._requirements = SimpleNamespace(primary_timeframe="15m")
    driver._instrument_ids = (INSTRUMENT,)
    driver._strategy_by_instrument = {INSTRUMENT: SimpleNamespace(charts={})}
    driver._view = SimpleNamespace(
        get_analyzed_dataframe=lambda *a, **k: frame,
        has_analyzed=lambda *a: frame is not None,
    )
    driver._now = NOW
    driver._ranks = None
    driver._portfolio = SimpleNamespace(state=None)
    driver._ranked_candidates = []
    driver._selected_candidates = []
    driver._selection_selected_candidates = []
    driver._candidate_rows = None
    driver._selection_at = None
    driver._selection_universe_snapshot_identity = None
    driver.strategy_id = "example"
    driver._default_strategy = SimpleNamespace(charts={})
    driver._executor = DriverTradeExecutor(1000.0)
    driver._capital_weight = 1.0
    driver._capital_basis_at = None
    driver._universe_snapshot_identity = {}
    driver._instrument_universe = None
    driver._candle = timedelta(minutes=15)
    driver._signals = {}
    driver._held = {}
    return driver


def _converted_row_counts(monkeypatch):
    """행 단위 변환이 일어날 때마다 그 대상 행 수를 기록한다 — 호출당 한 항목."""
    import pandas as pd

    converted = []
    original = pd.DataFrame.iterrows

    def counting_iterrows(self):
        converted.append(len(self))
        return original(self)

    monkeypatch.setattr(pd.DataFrame, "iterrows", counting_iterrows)
    return converted


def test_publishing_the_document_converts_no_analysis_row_at_all(monkeypatch):
    """문서는 분석의 모양만 싣는다 — tick마다 프레임을 직렬화하지 않는다.

    보유 프레임은 `max(5000, budget + 500)`봉이고 행별 dict로 바꾸면 프레임 자체의
    열두 배쯤 된다. 그 사본을 종목마다 들고 분석이 움직일 때마다 다시 만드는 값을
    이 엔진 안의 누구도 읽지 않았다 -- 유일한 소비자는 한 종목의 한 구간을 묻고,
    그 답은 물었을 때 프레임에서 나온다.
    """
    converted = _converted_row_counts(monkeypatch)

    instrument = _driver(_frame(64)).operator_observation(_context())["instruments"][0]

    assert "rows" not in instrument
    assert instrument["analyzed"] is True
    assert converted == [], "발행이 분석 프레임을 직렬화했다"


def _retained_view(*instruments):
    """실제 데이터 뷰에 종목마다 dtype이 섞인 분석 프레임을 하나씩 보관해 둔다."""
    from ohlryn.data import CandleFrame, InMemoryCandleReader
    from ohlryn.strategy import StrategyDataView

    bars = 64
    sources = [
        CandleFrame(
            instrument,
            timedelta(minutes=15),
            [
                {
                    "open_time": NOW + timedelta(minutes=15 * n),
                    "open": 100.0,
                    "high": 110.0,
                    "low": 90.0,
                    "close": 105.0,
                    "volume": 10.0,
                }
                for n in range(bars)
            ],
        )
        for instrument in instruments
    ]
    view = StrategyDataView(InMemoryCandleReader(sources), clock=lambda: _AFTER_RETAINED)
    for instrument in instruments:
        analyzed = view.load_ohlcv_data(instrument, "15m")
        # 열마다 따로 붙여 블록을 여러 개로 만든다 -- 전략이 지표를 하나씩 더하는 모양이다.
        analyzed["fast_ma"] = analyzed["close"]
        analyzed["signal"] = range(len(analyzed))
        analyzed["enter_long"] = analyzed["close"] > 100.0
        view.publish_analyzed(instrument, "15m", analyzed)
    return view


_AFTER_RETAINED = NOW + timedelta(minutes=15 * 64)


def _block_references(frame):
    """보관 프레임의 블록들이 들고 있는 copy-on-write 참조 수."""

    return sum(len(block.refs.referenced_blocks) for block in frame._mgr.blocks)


def test_publishing_the_document_leaves_no_reference_on_the_retained_analysis():
    """문서를 몇 번 만들어도 보관 분석 프레임에 흔적이 쌓이지 않는다.

    pandas의 copy-on-write는 슬라이스 하나마다 원본 블록마다 weakref를 단다. 죽은
    참조는 블록당 수백 개가 차야 치워지므로, 매 tick 종목마다 `iloc[:stop]`을 하나씩
    만들면 그만큼이 종목 수에 비례해 남는다 -- the ranking example 527종목에서 약 460MB였고,
    pymalloc이 그 arena를 돌려주지 않아 RSS가 그 높이에 고정됐다. 문서가 원한 것은
    "분석이 있는가"뿐이라 프레임을 만들 이유가 없다.
    """
    view = _retained_view(INSTRUMENT)
    driver = _driver(None)
    driver._view = view
    driver._now = _AFTER_RETAINED
    retained, _rows = view.analyzed_extent(INSTRUMENT, "15m", _AFTER_RETAINED, _AFTER_RETAINED)
    before = _block_references(retained)

    for _ in range(20):
        driver.operator_observation(_context())

    assert _block_references(retained) == before


def test_the_document_says_which_instruments_hold_analysis_without_reading_it():
    """분석이 있는 종목, 거래하지만 아직 분석이 없는 종목, 뷰가 없는 run을 가른다."""
    other = "ETH/USDT:USDT"
    driver = _driver(None)
    driver._instrument_ids = (INSTRUMENT, other)
    driver._strategy_by_instrument = {
        INSTRUMENT: driver._default_strategy,
        other: driver._default_strategy,
    }
    driver._view = _retained_view(INSTRUMENT)
    driver._now = _AFTER_RETAINED

    instruments = driver.operator_observation(_context())["instruments"]

    assert [(row["instrument_id"], row["analyzed"]) for row in instruments] == [
        (INSTRUMENT, True),
        (other, False),
    ]
    assert all("columns" not in row for row in instruments)

    driver._view = None
    assert [row["analyzed"] for row in driver.operator_observation(_context())["instruments"]] == [
        False,
        False,
    ]


def test_a_request_converts_its_own_window_and_not_the_retained_frame(monkeypatch):
    """조회는 자기가 물은 구간만 dict로 만든다.

    좁히기를 변환 뒤에 하면 마지막 세 봉을 묻는 요청도 보유분 전체를 만들어 놓고
    버린다. 프레임에서 먼저 자르므로 변환 비용이 응답 크기에 비례한다.
    """
    frame = _frame(5_000)
    driver = _driver(frame)
    converted = _converted_row_counts(monkeypatch)

    window = driver.analyzed_rows(INSTRUMENT, limit=3)

    assert converted == [3]
    assert [row["close"] for row in window] == [4997.0, 4998.0, 4999.0]


def test_a_past_period_converts_only_its_own_rows_and_nothing_when_it_predates_memory(
    monkeypatch,
):
    """끝이 과거인 구간은 그 구간 안의 행만 변환하고, 보유분보다 앞선 구간은 하나도 변환하지 않는다.

    끝 경계 없이 `since`만 받으면 거기서부터 지금까지를 모두 dict로 만든 뒤 호출자가
    `< end`로 버린다. 과거로 깊이 스크롤할수록 버리는 양이 커져, 같은 크기 페이지의
    비용이 깊이에 비례했다. `limit`은 끝 경계 뒤에 걸려 구간의 최신 쪽을 남긴다.
    """
    frame = _frame(5_000)
    driver = _driver(frame)
    converted = _converted_row_counts(monkeypatch)

    since = frame.index[1000].to_pydatetime()
    until = frame.index[1010].to_pydatetime()
    window = driver.analyzed_rows(INSTRUMENT, since=since, until=until)
    capped = driver.analyzed_rows(INSTRUMENT, since=since, until=until, limit=3)
    before_memory = driver.analyzed_rows(
        INSTRUMENT, since=NOW - timedelta(days=30), until=NOW - timedelta(days=1)
    )

    assert converted == [10, 3, 0]
    assert [row["close"] for row in window] == [float(n) for n in range(1000, 1010)]
    assert [row["close"] for row in capped] == [1007.0, 1008.0, 1009.0]
    assert before_memory == []


def test_a_window_carries_the_same_values_publishing_everything_would_have():
    """응답 계약은 그대로다 -- 바뀐 것은 언제 얼마나 변환하는가뿐이다."""
    from ohlryn.application.live.operator_observation import json_value

    frame = _frame(8, columns=("close", "ma", "enter_long"))
    driver = _driver(frame)
    published = [
        {**json_value(row.to_dict()), "date": json_value(opened)}
        for opened, row in frame.iterrows()
    ]

    assert driver.analyzed_rows(INSTRUMENT) == published
    assert driver.analyzed_rows(INSTRUMENT, limit=3) == published[-3:]
    since = frame.index[5].to_pydatetime()
    assert driver.analyzed_rows(INSTRUMENT, since=since) == published[5:]
    # 두 경계가 함께 오면 좁은 쪽이 남는다.
    assert driver.analyzed_rows(INSTRUMENT, since=since, limit=2) == published[-2:]


def test_an_instrument_this_run_does_not_trade_is_told_apart_from_an_empty_window():
    """거래하지 않는 종목은 `None`, 아직 볼 것이 없는 종목은 빈 창이다.

    소비자는 `None`을 받으면 지표 없는 정본 캔들로 물러선다. 아직 분석이 없는 종목을
    `None`으로 답하면, 이 run이 곧 분석할 종목의 차트가 조용히 다른 출처로 바뀐다.

    빈 창이 되는 경로가 둘이라 둘 다 본다 — 종목은 거래하지만 분석 프레임이 아직
    비어 있는 경우(운영 중 대부분의 시작 구간)와, run이 데이터 뷰조차 갖기 전.
    """
    from ohlryn.data.frames import empty_strategy_frame

    assert _driver(_frame(4)).analyzed_rows("ETH/USDT:USDT") is None

    # 거래하는 종목이지만 볼 행이 없다. `get_analyzed_dataframe`가 실제로 주는 값이다.
    assert _driver(empty_strategy_frame()).analyzed_rows(INSTRUMENT) == []

    without_view = _driver(_frame(4))
    without_view._view = None
    assert without_view.analyzed_rows(INSTRUMENT) == []


def test_a_since_without_a_timezone_is_refused_but_any_offset_is_accepted():
    """`since`는 순간을 가리켜야 하지만 UTC여야 하지는 않다.

    tz 없는 값은 어느 순간인지 말하지 않았으므로 거부한다 — 발행되는 시각을 거부하는
    것과 같은 이유다. 거부를 pandas에 맡기면 dtype 비교 오류가 호출자에게 나가는데,
    그건 호출자가 무엇을 잘못했는지 말해 주지 않는다.

    반대로 offset이 UTC가 아닌 값은 정상 입력이다. 이 레포의 `require_utc_datetime`은
    offset 0만 허용하므로 여기 쓰면 지금 올바르게 답하는 경로를 막는다.
    """
    import pytest

    driver = _driver(_frame(8))

    with pytest.raises(ValueError, match="timezone"):
        driver.analyzed_rows(INSTRUMENT, since=datetime(2026, 9, 13))
    # 종목을 찾기 전에 거부한다 — 요청이 온전한지가 어느 종목을 물었는지에 달릴 수 없다.
    with pytest.raises(ValueError, match="timezone"):
        driver.analyzed_rows("ETH/USDT:USDT", since=datetime(2026, 9, 13))
    with pytest.raises(ValueError, match="until must name a timezone"):
        driver.analyzed_rows(INSTRUMENT, until=datetime(2026, 9, 13))

    ahead = timezone(timedelta(hours=9))
    at_utc = NOW + timedelta(minutes=15 * 5)
    assert driver.analyzed_rows(INSTRUMENT, since=at_utc.astimezone(ahead)) == (
        driver.analyzed_rows(INSTRUMENT, since=at_utc)
    )


def test_a_negative_limit_is_refused_rather_than_answered_from_the_wrong_end():
    """음수 `limit`은 `iloc[-limit:]`에서 앞을 버리는 답이 된다 — 창이 아니다."""
    import pytest

    driver = _driver(_frame(8))

    with pytest.raises(ValueError, match="negative"):
        driver.analyzed_rows(INSTRUMENT, limit=-3)


def test_redaction_is_public_so_every_destination_cleans_the_same_line() -> None:
    """로그 목적지가 여러 개여도 같은 줄이 같은 방식으로 지워져야 한다.

    핸들러 안에 숨어 있으면 그 핸들러가 쓰지 않는 목적지가 비밀을 그대로 나른다.
    """
    from ohlryn.application.live.operator_observation import redact

    assert redact("key=abcdef-value", ("abcdef-value",)) == "key=[REDACTED]"
    # 짧은 비밀이 긴 비밀의 접두사여도 긴 쪽 꼬리가 남지 않는다.
    assert (
        redact("token=abcdef-value-and-more", ("abcdef-value", "abcdef-value-and-more"))
        == "token=[REDACTED]"
    )
    assert "secret" not in redact("Authorization: Bearer secret-value", ())
    assert redact("api_key=live-value", ()) == "api_key=[REDACTED]"
    assert redact("https://user:pw@host/path", ()) == "https://[REDACTED]@host/path"
    # 비밀이 없는 줄은 그대로다.
    assert redact("tick completed in 0.4s", ()) == "tick completed in 0.4s"


def test_an_account_number_split_into_fields_is_removed_by_its_field_name() -> None:
    """계좌번호는 CANO·ACNT_PRDT_CD 로 쪼개져 실려서 통째 값 일치로는 못 지운다."""
    from ohlryn.application.live.operator_observation import redact

    query = "GET /inquire-balance?CANO=12345678&ACNT_PRDT_CD=01&OVRS_EXCG_CD=NASD"
    assert redact(query, ("12345678-01",)) == (
        "GET /inquire-balance?CANO=[REDACTED]&ACNT_PRDT_CD=[REDACTED]&OVRS_EXCG_CD=NASD"
    )
    assert redact('{"CANO": "12345678", "ACNT_PRDT_CD": "01"}', ()) == (
        '{"CANO": [REDACTED], "ACNT_PRDT_CD": [REDACTED]}'
    )


def test_only_an_instrument_traded_by_an_override_names_its_own_charts():
    """나머지 종목은 전략의 charts로 그린다 -- 같은 값을 종목마다 싣지 않는다."""
    from ohlryn.server.console.operator import charts_for

    overridden = "ETH/USDT:USDT"
    driver = _driver(_frame(4))
    driver._default_strategy = SimpleNamespace(charts={"price": {"ma": {}}})
    driver._instrument_ids = (INSTRUMENT, overridden)
    driver._strategy_by_instrument = {
        INSTRUMENT: driver._default_strategy,
        overridden: SimpleNamespace(charts={"price": {"fast": {}}}),
    }

    document = driver.operator_observation(_context())

    assert ["charts" in row for row in document["instruments"]] == [False, True]
    assert charts_for(document, INSTRUMENT) == {"price": {"ma": {}}}
    assert charts_for(document, overridden) == {"price": {"fast": {}}}


def test_a_ranking_is_converted_once_however_often_the_document_is_built():
    """같은 선정 결과의 `ranking_data`는 한 번만 변환한다 -- 선정은 다음 선정까지 그대로다.

    선정 안에서 진입이 하나씩 늘어나는 것은 그대로 보인다. 진입은 같은 선정에
    덧붙는 것이라 변환을 다시 할 이유가 아니다.
    """
    from ohlryn.models.trade import PositionSide

    def candidate(pair, score):
        return SimpleNamespace(pair=pair, side=PositionSide.LONG, ranking_data={"score": score})

    driver = _driver(_frame(4))
    first, second = candidate("AAA/USDT:USDT", 2.0), candidate("BBB/USDT:USDT", 1.0)
    driver._ranked_candidates = [first, second]

    before = driver.operator_observation(_context())["selection"]
    driver._selection_selected_candidates.append(first)
    after = driver.operator_observation(_context())["selection"]

    assert before["selected"] == []
    assert [row["instrument_id"] for row in after["selected"]] == ["AAA/USDT:USDT"]
    assert all(
        old is new for old, new in zip(before["candidates"], after["candidates"], strict=True)
    )

    driver._ranked_candidates = [candidate("AAA/USDT:USDT", 3.0)]
    ranked_again = driver.operator_observation(_context())["selection"]["candidates"]
    assert ranked_again == [
        {"instrument_id": "AAA/USDT:USDT", "side": "long", "ranking_data": {"score": 3.0}}
    ]
