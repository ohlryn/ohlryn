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

## 파라미터

config가 넣을 수 있는 값은 **클래스가 선언한 속성뿐**이고, 클래스 기본값이 그
타입의 출처입니다. 선언하지 않은 이름이나 타입이 다른 값은 거부됩니다 —
[막히는 지점 진단](troubleshooting.md)을 보세요.

## capability — 선언이 아니라 추론입니다

이 부분이 처음 쓸 때 가장 헷갈립니다. Ohlryn은 전략이 **어떤 콜백을
오버라이드했는지 보고** 필요한 capability를 스스로 판정한 뒤, 패키지의
capability 매니페스트와 대조합니다. `required_capabilities`로 직접 추가할 수도
있지만 주 경로는 추론입니다.

예를 들어 `get_entry_order`를 오버라이드하면 `strategy.callback.orders`가
필요해지는데, 이건 현재 `unsupported`입니다:

```
backtest error: Capability 'strategy.callback.orders' is unsupported; execution cannot continue
```

**콜백을 정의만 하고 안 써도 거부됩니다.** 정의 자체가 선언이기 때문입니다.
매니페스트는 `ohlryn/strategy/capabilities.json`에 있고, 상태와 의미는
[strategy 계약](../strategy-contract.md)이 소유합니다.

---
