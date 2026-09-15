# 전략 작성

전략은 `workspace/strategies/` 아래의 평범한 Python 파일입니다. 파일은 신뢰된
코드로 취급되어 import 시점에 실행되고, 클래스는 **이름으로 명시 선택**됩니다
(`config`의 `class_name`). 파일명이나 "첫 번째 클래스" 같은 추론은 없습니다.
[strategy loader 계약](../strategy-loader.md)을 보세요.

`examples/guide-walkthrough/workspace/strategies/crossover.py`에서:

```python
from types import MappingProxyType

from ohlryn.strategy import IStrategy


class CrossoverStrategy(IStrategy):
    can_short = False
    custom_leverage = 1
    fast: int = 10
    slow: int = 40
    stake_amount: float = 2_000.0

    parameter_contracts = MappingProxyType({
        "fast": {"kind": "number", "schedulable": True, "effect": "recompute-indicators"},
        "slow": {"kind": "number", "schedulable": True, "effect": "recompute-indicators"},
        "stake_amount": {"kind": "number", "schedulable": True, "effect": "runtime-only"},
    })

    async def calculate_indicators(self, pair, dataframe):
        dataframe["fast_ma"] = dataframe["close"].rolling(self.fast).mean()
        dataframe["slow_ma"] = dataframe["close"].rolling(self.slow).mean()
        dataframe["above"] = dataframe["fast_ma"] > dataframe["slow_ma"]
        return dataframe

    async def calculate_entry_trend(self, pair, dataframe):
        dataframe["enter_long"] = (
            dataframe["above"] & ~dataframe["above"].shift(1, fill_value=False)
        ).astype(int)
        return dataframe

    async def calculate_exit_trend(self, pair, dataframe):
        dataframe["exit_long"] = (
            ~dataframe["above"] & dataframe["above"].shift(1, fill_value=False)
        ).astype(int)
        return dataframe

    async def custom_stake_amount(self, current_time, pair, current_rate, side):
        return self.stake_amount
```

## 콜백이 언제 무엇을 받는가

세 시그널 콜백은 **분석 parameter set마다 한 번**, 그 종목의 실행된 타임라인
**전체**를 받습니다. 캔들마다 한 번이 아니며 parameter schedule이 없으면 런당
한 번입니다. 그래서 `rolling`·`shift` 같은 벡터 연산을 그대로 쓸 수 있습니다.

엔진은 이 analysis pass를 위해 pandas Copy-on-Write working frame 하나를 소유하고
`indicators → entry → exit` 순서로 이어서 전달합니다. 파생 컬럼과 시그널 컬럼을
제자리에서 추가·수정한 뒤 같은 frame을 반환하면 됩니다. 방어적인
`dataframe.copy()`는 필요 없습니다. 새 DataFrame을 만들어 반환하는 방식도 계속
지원합니다. parameter schedule variant는 각각 별도 shallow working frame을 가지며,
pandas가 관리하는 쓰기로 분리되기 전까지 raw OHLCV buffer를 공유합니다.

이 설계에는 대가가 하나 있습니다. **시그널은 자기 행의 함수여야 하며, 받은
프레임의 길이의 함수여서는 안 됩니다.** `dataframe.iloc[-1]`이나 `len(dataframe)`을
읽으면 자기 미래를 보게 됩니다. 인과성은 콜백이 못 보게 막아서가 아니라
`tests/test_indicator_pipeline_causality.py`의 대조로 지켜집니다.

그리고 **캔들 N의 시그널은 캔들 N+1의 시가에 체결됩니다.** 마지막 캔들의
시그널은 체결될 다음 시가가 없으므로 체결되지 않습니다.

반환한 프레임은 인덱스·행 수·행 순서·`date`·OHLCV 값을 **정확히 보존**해야
합니다. 컬럼을 더하는 것은 자유롭습니다.

## 지표 라이브러리 쓰기

위 크로스오버는 이동평균을 직접 계산합니다. rolling 평균 두 개라면 그게 맞는
분량입니다. 다만 Wilder로 평활한 ATR이나 Supertrend가 필요해지는 순간, 인라인으로
쓴다는 것은 warm-up과 평활 계열과 퇴화 봉 처리를 직접 떠안는다는 뜻입니다.

`ohlryn.indicators`가 그런 것 55개를 소유합니다. 패키지 루트는 이 함수들을
재수출하지 않으므로 이름이 아니라 모듈을 import합니다.

```python
import ohlryn.indicators as indicators


async def calculate_indicators(self, pair, dataframe):
    dataframe["atr"] = indicators.atr(dataframe, length=14)
    dataframe["rsi"] = indicators.rsi(dataframe, length=self.rsi_length)
    bands = indicators.bollinger_bands(dataframe, length=20, multiplier=2.0)
    dataframe["bb_upper"] = bands["upper"]
    dataframe["bb_lower"] = bands["lower"]
    return dataframe
```

첫 호출 전에 알아 둘 것이 셋 있습니다.

- **모든 함수가 컬럼이 아니라 프레임 전체를 받습니다.** `close`만 읽는 `sma`조차
  `indicators.sma(dataframe, length=20)`으로 부릅니다. 프레임은 변경되지 않고
  인덱스가 보존되므로 대입하면 그대로 정렬됩니다. 어떤 컬럼이 필요한지는
  [지표 레퍼런스](../indicators.md)가 함수별로 열거합니다.
- **warm-up 행은 `NaN`이고, 그게 일을 합니다.** 판독은 이력이 충분해질 때까지
  부재하며, 나중 행에서 거꾸로 채워지지 않습니다. 그대로 비교하십시오 —
  값이 없는 동안 `dataframe["rsi"] < 30`은 `False`이고, 그게 원하는 동작입니다.
  `fillna`에 손을 뻗으면 엔진이 없다고 보장한 자리에 지어낸 판독을 집어넣게
  됩니다.
- **일부는 Series가 아니라 프레임을 돌려줍니다.** `bollinger_bands`, `macd`,
  `stochastic`, `adx`, `supertrend` 같은 다중선 지표는 `pandas.DataFrame`을
  돌려주며 컬럼은 함수별로 문서화돼 있습니다. 프레임을 통째로 이어 붙이지 말고
  필요한 컬럼을 이름으로 꺼내 쓰십시오.

반환된 Series는 자기 callable의 이름을 달고 나오므로,
`dataframe.assign(rsi=indicators.rsi(dataframe))`도 평범한 컬럼 대입도 결과가
`close`와 충돌하지 않습니다.

지표는 다른 파생 컬럼과 마찬가지로 종목의 전체 타임라인에 대해 한 번 계산되므로
위의 인과성 규칙이 그대로 적용됩니다. 라이브러리는 자기가 쓰는 행보다 앞을 읽지
않으며, 그 주위에 작성하는 콜백에 대해서는
`tests/test_indicator_pipeline_causality.py`가 그것을 붙듭니다.

필요한 지표가 없으면 인라인으로 계산하십시오. 라이브러리는 편의이지 관문이
아닙니다 — 파생 컬럼이 여기서 나왔을 것을 요구하는 곳은 엔진에 없습니다.

## 파라미터

config가 넣을 수 있는 값은 **클래스가 선언한 속성뿐**이고, 클래스 기본값이 그
타입의 출처입니다. 선언하지 않은 이름이나 타입이 다른 값은 거부됩니다 —
[막히는 지점 진단](troubleshooting.md)을 보세요.

## capability — 선언이 아니라 추론입니다

이 부분이 처음 쓸 때 가장 헷갈립니다. Ohlryn은 전략이 **어떤 콜백을
오버라이드했는지 보고** 필요한 capability를 스스로 판정한 뒤, 패키지의
capability 매니페스트와 대조합니다. `required_capabilities`로 직접 추가할 수도
있지만 주 경로는 추론입니다.

예를 들어 계약에서 이미 빠진 이름인 `apply_filters`를 정의하면
`strategy.filters`가 필요해지는데, 이건 현재 `unsupported`입니다:

```
backtest error: Capability 'strategy.filters' is unsupported; execution cannot continue
```

**콜백을 정의만 하고 안 써도 거부됩니다.** 정의 자체가 선언이기 때문입니다.
매니페스트는 `ohlryn/strategy/capabilities.json`에 있고, 상태와 의미는
[strategy 계약](../strategy-contract.md)이 소유합니다.

---
