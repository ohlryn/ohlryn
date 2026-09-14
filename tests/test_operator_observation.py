"""무엇을 어떻게 말하는가, 그리고 무엇을 말하지 않는가.

저장 계층이 사라지면서 그 계층의 계약을 보던 케이스도 함께 갔다. 남은 것은
문서의 모양(무엇이 들어가고 누락된 시각이 어떻게 표현되는가)과 비밀 제거다.
캔들 이력·로그·capital의 계약은 각각 지금 그것을 소유하는 곳에서 본다.
"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

NOW = datetime(2026, 9, 13, tzinfo=UTC)


def snapshot(value=1):
    return {
        "captured_at": NOW,
        "strategies": [
            {
                "strategy_id": "alpha",
                "charts": {"price": {"ma": {"color": "blue"}}},
                "instruments": [
                    {
                        "instrument_id": "BTC/USDT:USDT",
                        "timeframe": "1h",
                        "as_of": NOW,
                        "columns": ["date", "close", "ma", "enter_long"],
                        "rows": [
                            {
                                "date": NOW - timedelta(hours=1),
                                "close": 100,
                                "ma": value,
                                "enter_long": True,
                            }
                        ],
                    }
                ],
            }
        ],
        "streams": {},
        "risk": {"enabled": False, "status": "disabled", "strategies": []},
        "capital": {"availability": "unknown", "account": None, "strategies": []},
    }


def _analysis(count):
    return [
        {
            "date": NOW - timedelta(hours=count - n),
            "close": 100 + n,
            "ma": n,
            "enter_long": False,
        }
        for n in range(count)
    ]


async def test_actual_driver_publishes_dynamic_charts_and_causal_analyzed_rows(monkeypatch):
    from _live_driver_fixtures import CrossoverStrategy
    from test_live_strategy_driver import _drive

    from ohlryn.application.live.driver import LiveStrategyDriver

    class Charts(CrossoverStrategy):
        charts = {"price": {"fast_ma": {"color": "blue"}}}

        async def bot_start(self):
            self.charts["price"]["slow_ma"] = {"color": "red"}

    observed = []
    original = LiveStrategyDriver.on_tick

    async def capture(self, context):
        commands = await original(self, context)
        observed.append(self.operator_observation(context))
        return commands

    monkeypatch.setattr(LiveStrategyDriver, "on_tick", capture)
    await _drive(strategy_type=Charts)
    result = observed[-1]
    assert "slow_ma" in result["charts"]["price"]
    instrument = result["instruments"][0]
    assert "fast_ma" in instrument["columns"]
    assert "enter_long" in instrument["columns"]
    assert instrument["rows"]
    for row in instrument["rows"]:
        assert datetime.fromisoformat(row["date"]) + timedelta(hours=1) <= datetime.fromisoformat(
            instrument["as_of"]
        )
    assert result["capital"]["current_capital"] == 0.0
    assert result["capital"]["basis_at"] is not None


async def test_selection_records_actual_ranked_candidates_and_selected_side(monkeypatch):
    from test_live_strategy_driver import _tick_ranking

    from ohlryn.application.live.driver import LiveStrategyDriver

    observed = []
    original = LiveStrategyDriver.on_tick

    async def capture(self, context):
        commands = await original(self, context)
        observed.append(self.operator_observation(context))
        return commands

    monkeypatch.setattr(LiveStrategyDriver, "on_tick", capture)
    await _tick_ranking(instruments=("AAA/USDT:USDT", "ZZZ/USDT:USDT"))
    selection = observed[-1]["selection"]
    assert selection["capability"] == "cross_sectional"
    assert selection["dynamic_universe"] is False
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


async def test_analysis_rows_are_rebuilt_only_when_the_analysis_changes(monkeypatch):
    """분석이 그대로면 발행 문서도 다시 조립하지 않는다.

    닫힌 캔들의 분석은 몇 번을 물어도 같은 답이라 드라이버는 캔들마다 한 번만
    분석한다. 그런데 관측 발행은 그 캐시된 프레임 전체를 tick마다 다시 직렬화했다 --
    15분봉 전략을 5초 tick으로 돌리면 같은 답을 180번 만들어 버리는 셈이고, 저장 쪽은
    내용을 비교해 한 줄도 쓰지 않으므로 그 작업은 통째로 버려진다.
    """
    import pandas as pd

    from ohlryn.application.live.driver import LiveStrategyDriver

    def _context():
        return SimpleNamespace(ledger=SimpleNamespace(positions_of=lambda _: []))

    built = 0
    original = pd.DataFrame.iterrows

    def counting_iterrows(self):
        nonlocal built
        built += 1
        return original(self)

    monkeypatch.setattr(pd.DataFrame, "iterrows", counting_iterrows)

    driver = object.__new__(LiveStrategyDriver)
    frame = pd.DataFrame(
        {"close": [1.0, 2.0]},
        index=pd.DatetimeIndex([NOW, NOW + timedelta(minutes=15)], tz=UTC),
    )
    driver._requirements = SimpleNamespace(primary_timeframe="15m")
    driver._instrument_ids = ("BTC/USDT:USDT",)
    driver._strategy_by_instrument = {"BTC/USDT:USDT": SimpleNamespace(charts={})}
    driver._view = SimpleNamespace(get_analyzed_dataframe=lambda *a, **k: frame)
    driver._analyzed_through = {"BTC/USDT:USDT": NOW + timedelta(minutes=15)}
    driver._observed_rows = {}
    driver._now = NOW
    driver._ranks = None
    driver._ranked_candidates = []
    driver._selected_candidates = []
    driver._selection_at = None
    driver.strategy_id = "example"
    driver._default_strategy = SimpleNamespace(charts={})
    driver._executor = SimpleNamespace(current_capital=1000.0)
    driver._capital_weight = 1.0
    driver._capital_basis_at = None
    driver._universe_snapshot_identity = {}
    driver._instrument_universe = None

    first = driver.operator_observation(_context())["instruments"][0]["rows"]
    after_first = built
    second = driver.operator_observation(_context())["instruments"][0]["rows"]
    assert second == first
    assert built == after_first, "같은 분석을 다시 직렬화했다"

    # 새 캔들이 분석되면 다시 만든다.
    driver._analyzed_through["BTC/USDT:USDT"] = NOW + timedelta(minutes=30)
    driver.operator_observation(_context())
    assert built > after_first


def test_redaction_is_public_so_every_destination_cleans_the_same_line() -> None:
    """로그 목적지가 여러 개여도 같은 줄이 같은 방식으로 지워져야 한다.

    핸들러 안에 숨어 있으면 그 핸들러가 쓰지 않는 목적지가 비밀을 그대로 나른다.
    """
    from ohlryn.application.live.operator_observation import redact

    assert redact("key=abcdef", ("abcdef",)) == "key=[REDACTED]"
    # 짧은 비밀이 긴 비밀의 접두사여도 긴 쪽 꼬리가 남지 않는다.
    assert redact("token=abc123", ("abc", "abc123")) == "token=[REDACTED]"
    assert "secret" not in redact("Authorization: Bearer secret-value", ())
    assert redact("api_key=live-value", ()) == "api_key=[REDACTED]"
    assert redact("https://user:pw@host/path", ()) == "https://[REDACTED]@host/path"
    # 비밀이 없는 줄은 그대로다.
    assert redact("tick completed in 0.4s", ()) == "tick completed in 0.4s"
