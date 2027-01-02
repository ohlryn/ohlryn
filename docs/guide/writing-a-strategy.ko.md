---
title: "Python 전략 작성"
section: "전략 연구"
purpose: "진입과 청산 조건을 작성하고 설정에서 사용할 클래스를 지정합니다."
---

# 전략 작성

## 새 프로젝트의 전략 고치기

`my-project`에서 `strategies/my_strategy.py`를 엽니다. 예제는 상대강도지수(RSI)가
30 미만이면 진입하고 60을 넘으면 청산합니다. 진입 기준을 30에서 35로 고쳐
저장하고 다시 실행하세요.

```bash
ohlryn backtest configs/my-strategy.jsonc --run-id revised-strategy
```

0.1.0a3 이하에서는 경로 앞에 `--config`를 붙이세요. 새 결과는 `runs/revised-strategy`에 저장됩니다. `configs/my-strategy.jsonc`의
종목이나 봉 길이를 바꿨다면 백테스트 전에 [그 설정으로 시세를 다시 받으세요](market-data.md).

**다음** · [수정한 전략으로 모의 거래하기](paper-trading.md).

## 이동평균 전략 예제

전략은 언제 거래를 시작하고 끝낼지 계산하는 Python 코드입니다.
먼저 아래의 `examples/guide-walkthrough/workspace/strategies/crossover.py`를 보세요.
전략 파일은 `workspace/strategies/`에 두고, 설정 파일의 `class_name`에 클래스 이름을 적습니다.

Ohlryn은 그 이름과 같은 클래스를 고릅니다. 파일 이름이나 처음 발견한 클래스로
추측하지 않습니다. 신뢰할 수 있는 코드만 불러오세요. Python 파일을 불러오면
파일의 최상위 코드가 실행됩니다. 자세한 규칙은 [전략 로더 계약](../strategy-loader.md)에 있습니다.

```python
from typing import Annotated

from ohlryn.strategy import IStrategy, ScheduleEffect


class CrossoverStrategy(IStrategy):
    can_short = False
    custom_leverage = 1
    fast: Annotated[int, ScheduleEffect.RECOMPUTE_INDICATORS] = 10
    slow: Annotated[int, ScheduleEffect.RECOMPUTE_INDICATORS] = 40
    stake_amount: Annotated[float, ScheduleEffect.RUNTIME_ONLY] = 2_000.0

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

## 콜백은 언제 무엇을 받는가

**콜백(callback)**은 Ohlryn이 전략에서 호출하는 함수입니다. 신호를 분석할 때는
`calculate_indicators`, `calculate_entry_trend`, `calculate_exit_trend`를 이 순서로 호출합니다.

각 함수는 해당 종목의 **실행 구간 전체 데이터**를 받습니다. 캔들마다 호출하는 것이 아니라,
분석할 설정값 묶음마다 한 번씩 호출합니다. 날짜별 설정 변경이 없으면 실행당 한 번입니다.
pandas의 `rolling`과 `shift`로 각 행의 값을 계산할 수 있습니다.

받은 데이터에 지표·신호 열을 추가한 뒤 반환하세요. Ohlryn은 pandas의
Copy-on-Write 작업용 DataFrame 하나를 지표→진입→청산 함수에 차례로 넘깁니다.
방어적으로 `dataframe.copy()`를 할 필요는 없습니다. 새 DataFrame을 반환해도 됩니다.
날짜별 설정 조합마다 별도의 얕은 복사본을 쓰며, 원본 OHLCV는 pandas를 통해 값을
쓸 때 분리되기 전까지 공유합니다.

실행 전에 다음 두 가지를 확인하세요.

1. **그 행의 시각에 알 수 있는 정보만 쓰세요.** `dataframe.iloc[-1]`이나
   `len(dataframe)`으로 전체 실행을 보고 신호를 만들면 미래 정보를 쓸 수 있습니다.
   Ohlryn은 콜백에서 미래 행을 숨기지 않습니다.
   `tests/test_indicator_pipeline_causality.py`가 비교 검사로 이 문제를 확인합니다.
2. **입력 행을 바꾸지 마세요.** 인덱스, 행 수, 행 순서, `date`, OHLCV 값은
   정확히 유지해야 합니다. 새 열을 추가하는 것은 괜찮습니다.

N번째 캔들의 신호는 **N+1번째 캔들의 시가**에 체결됩니다.
마지막 캔들의 신호는 다음 시가가 없어서 체결되지 않습니다.
예제의 신호와 거래 결과를 비교할 때 이 시차를 확인하세요.

## 지표 라이브러리 쓰기

ATR·Supertrend 등 내장 지표 55개를 사용하려면 `ohlryn.indicators` 모듈을 직접 가져오세요.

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

목록에 없는 지표는 전략에서 직접 계산해도 됩니다.

## 작업별 콜백 찾기

기본 동작을 바꿀 때만 해당 콜백을 구현하세요. [지정가 진입](#지정가-진입)과 [지정가 익절](#지정가로-익절하기) 예제를 참고하세요.

<div class="field-list" markdown="1">

| 작업 | 콜백 | 적용 방법 |
|---|---|---|
| 포지션을 나눠서 진입·청산 | `adjust_trade_position` | `position_adjustment_enable = True`; `max_position_adjustments`로 횟수 제한 |
| 시장가 대신 지정가 주문 | `get_entry_order`, `get_exit_order`, `get_adjust_order` | 백테스트는 `order_type`, `price`, `fallback_to_market`(캔들이 그 가격에 못 미쳤을 때)만 읽습니다. `time_in_force_seconds`와 `max_retries`는 실제로 기다렸다가 재주문하는 라이브 driver에서만 의미가 있습니다 |
| 봉 마감이 아니라 봉 진행 중 가격이 특정 수준에 닿는 순간 진입 | `long_entry_target`, `short_entry_target` | 그 가격을 반환합니다. [가격이 닿는 순간 진입하기](#가격이-닿는-순간-진입하기)를 보세요 |
| 손절·익절 가격을 기본값에서 바꾸기 | `custom_stop_loss`, `custom_take_profit` | `None`을 반환하면 기본값을 유지합니다. 전달되는 `StopLossTakeProfitContext`가 호출 이유를 알려줍니다: `initial_entry`, `position_adjustment`, `update` |
| 신호 열이 다루지 않는 이유로 청산 | `custom_exit` | `False`를 반환하면 유지, `(True, "이유")`를 반환하면 그 이유로 청산합니다 |
| 정해진 가격대에서 거래("그리드") | `grid_entries` | 종목별로 `get_grid_entries_cache`가 캐시합니다. 캐시를 다른 조건에서 무효화해야 할 때만 이것도 바꿔 구현하세요 |
| 여러 종목이 동시에 조건을 만족할 때 어느 것을 진입할지 순위 매기기·거르기 | `rank_candidates` | 봉 마감마다 한 번, 내 전략이 자기 종목들에서 만든 `EntryCandidate` 전체를 대상으로 실행됩니다. 다른 전략의 후보는 따로 순위를 매깁니다 |
| 진입 수량을 정하거나 아예 거부하기 | `custom_stake_amount`, `confirm_trade_entry` | 기본 수량은 전략에 배정된 자본 전체, 기본 확인은 항상 `True`입니다 |

</div>

표의 콜백에는 기본 동작이 있습니다 — 아무것도 바꾸지 않은
전략은 배정된 자본 전체로 시장가 주문을 내고, 손절·그리드·포지션 조정은 전혀
하지 않습니다. `get_exit_order`와 `get_adjust_order`는
[전략 계약](../strategy-contract.md)의 이관 원장에 override 0건으로 나오는데,
조사한 전략들은 두 콜백의 기본 동작을 사용했습니다. 둘 다 `get_entry_order`와
같이 백테스트와 라이브에서 실행됩니다.

포트폴리오 전략(`portfolio_rebalance_enable`)은 이 콜백으로 주문을 내지 않습니다.
리밸런싱은 전략의 `execution` 선언대로 시장가나 지정가 사다리로 나갑니다
([주문 방식](../portfolio-rebalance.md)).

[콜백별 인자·반환 타입·오류 조건](../strategy-contract.md)

## 지정가 진입

원하는 가격에 주문을 미리 걸려면 전략에 `get_entry_order`를 추가하세요.
아래 예제는 기준가가 100이면 롱은 99에 매수하고 숏은 101에 매도하도록 주문합니다.
가격이 특정 수준을 돌파한 뒤 진입하려면 [돌파 진입](#가격이-닿는-순간-진입하기)을 사용하세요.

```python
from ohlryn.models.trade import OrderSpec

async def get_entry_order(
    self, current_time, pair, price,
    side, retry_count, tag,
):
    limit = price * (1 - 0.01 * side.value)
    return OrderSpec.limit(
        price=limit,
        time_in_force_seconds=60,
    )
```

**미체결 시** 봇은 60초가 지나면 취소를 요청합니다. 위 예제는 여기서 끝납니다.
지정가로 한 번 더 시도하려면 위 함수를 다음과 같이 바꾸세요.

```python
from ohlryn.models.trade import OrderSpec, OrderType

async def get_entry_order(
    self, current_time, pair, price,
    side, retry_count, tag,
):
    return OrderSpec(
        order_type=OrderType.LIMIT,
        price=price * (1 - 0.01 * side.value),
        time_in_force_seconds=60,
        max_retries=1,
        fallback_to_market=False,
    )
```

봇은 취소를 확인한 후 재주문합니다. 지정가 시도가 모두 미체결로 끝난 뒤
시장가로 진입하려는 경우에만 `fallback_to_market=True`로 바꾸세요.

**부분 체결 시** 주문이 종료되면 재시도도 끝납니다. 처음 요청한 수량을 다시 주문하지 않습니다.
주문이 끝나기 전에는 같은 전략·종목의 일반 청산을 포함한 새 판단이 보류될 수 있습니다.

**[실거래 주문 정책](live-orders.md#주문-정책-우선순위)을 확인하세요.**
설정이 콜백보다 우선할 수 있습니다. 봉 단위 백테스트는 지정가와 시장가 전환 조건을
적용하지만 초 단위 대기와 재시도는 재현하지 않습니다.

## 지정가로 익절하기

전략의 `live.take_profit`을 `"venue"`로 설정하고 `custom_take_profit`에서
`OrderType.LIMIT`을 반환하세요. 아래 예시는 진입할 때 보유량의 절반을
진입가보다 5% 유리한 가격에 미리 걸어 둡니다. 전량을 익절하려면 `percent`를 생략합니다.

```python
from ohlryn.models.trade import (
    OrderType, StopLossTakeProfitContext,
    TakeProfitRequest,
)

async def custom_take_profit(
    self, current_time, trade,
    current_rate, side, context,
):
    initial = StopLossTakeProfitContext.INITIAL_ENTRY
    if context is initial:
        factor = 1 + 0.05 * side.value
        return TakeProfitRequest(
            price=trade.entry_price * factor,
            percent=0.5,
            order_type=OrderType.LIMIT,
        )
    return None
```

| 전략 응답 | `local` | `venue` |
|---|---|---|
| 가격 또는 기본 `MARKET` 요청 | 엔진이 목표가 도달 시 시장가 청산 | 거래소 조건부 시장가 익절 |
| `LIMIT` 요청 | 지원하지 않음 | 거래소에 청산 지정가 등록 |

실제 적용 위치가 로컬이면 지정가 요청은 오류가 됩니다. 일반 청산 신호가 발생한 뒤
어떻게 주문할지는 `get_exit_order`가 정합니다. 수동 보유분은 [운영자 가이드](operator-controls.md)를 참고하세요.

Python 백테스트는 지정가에 닿으면 그 가격에, 더 유리한 가격으로 봉이 열리면
시가에 체결합니다. 지정가 체결에는 슬리피지를 더하지 않습니다. 대기한 익절 주문에는
선택 사항인 `cost_model.maker_commission`을 적용합니다. 예를 들어 0.02%는
`0.0002`입니다. 이 값이 없거나 새 주문이 즉시 체결되면 `commission`을 적용합니다.
봉 데이터는 실제 호가 순서나 부분 체결을 재현하지 않습니다. Rust 백테스트는
이 수수료 옵션을 지원하지 않습니다.

## 가격이 닿는 순간 진입하기

신호 행은 그 봉이 마감될 때 읽히고, 기본 진입은 그 즉시 시장가로 이루어집니다.
`long_entry_target`과 `short_entry_target`을 쓰면 진입이 가격을 기다리게 할 수
있습니다. 전략이 가격을 정하면 다음 봉이 진행되는 동안 시장이 그 가격에 닿는
순간 포지션이 열립니다.

```python
async def long_entry_target(self, context, tag):
    return context.market_price * 1.0003  # in once the price is 0.03% higher

async def short_entry_target(self, context, tag):
    return context.market_price * 0.9997  # in once the price is 0.03% lower
```

각 콜백은 해당 방향의 신호가 켜져 있고 그 종목에 포지션이 없을 때만 호출됩니다.

**받는 값.** `EntryTargetContext`에는 `time`, `pair`, 그리고 지금 진입하면 받을
가격인 `market_price`가 들어 있습니다. 백테스트에서는 다음 봉의 시가, 라이브에서는
현재가입니다. `candle_open`은 백테스트에서는 그 시가이고 라이브에서는 `None`입니다.
현재 봉의 다른 값은 제공하지 않으므로 봉의 고가나 저가를 미리 보고 가격을 정할 수
없습니다.

**반환값.**

| 반환 | 의미 |
|---|---|
| `context.market_price` (기본값) | 콜백이 없는 것처럼 지금 진입 |
| 가격 | 그 가격까지 기다림 |
| `(가격, tag)` | 그 가격까지 기다리고 진입에 태그를 붙임 |
| `None` | 이번 진입을 하지 않음 |
| `EntryCandidate` | `rank_candidates`를 재정의한 전략에서만 의미가 있으며, 그 밖에서는 진입하지 않음 |

**가격이 작동하는 방향.** 롱은 가격이 그 수준까지 오르기를, 숏은 내리기를
기다립니다. 시장이 이미 지나간 수준, 즉 현재가 이하의 롱 가격은 곧바로 시장가로
진입하므로 시장보다 낮은 롱 가격이 더 싼 체결을 뜻하지 않습니다. 눌림에서 사려면
`get_entry_order`로 지정가 주문을 내세요.

**체결 방식.**

| | 백테스트 | 라이브 |
|---|---|---|
| 시장이 이미 그 가격을 지남 | 봉의 시가에 체결 | 시장가 주문으로 진입 |
| 아직 닿지 않음 | 봉의 고가(롱)나 저가(숏)가 닿으면 그 가격에 체결 | 거래소에 stop-market 주문이 걸려 있다가 가격이 닿으면 체결 |
| 봉이 끝날 때까지 닿지 않음 | 진입하지 않음 | 걸린 주문을 회수 |

라이브 체결은 트리거 순간부터의 시장가 체결이므로 그 가격을 넘어 체결될 수 있고,
백테스트는 그 가격 자체에 체결합니다. 가격을 정했다는 것은 전략이 진입 방식에 이미
답했다는 뜻이므로 이때는 `get_entry_order`를 묻지 않습니다. 콜백이 시장가를 돌려줄
때만 묻습니다.

손절과 익절은 다른 진입과 마찬가지로 체결된 가격에서 계산됩니다.
랭킹 전략에서는 두 모드가 다릅니다. 백테스트는 봉이 닿은 가격을 그 가격의 후보로
제시하지만, 라이브는 시장이 이미 지난 가격만 후보로 제시합니다. 라이브의 후보는
지금 일어날 진입이어야 하기 때문입니다.

## 파라미터

설정에서 값을 바꾸려면 먼저 전략 클래스에 속성을 선언하세요.
이 속성을 **파라미터**, 즉 전략의 조절 가능한 설정값이라고 부릅니다.
기본값이 필요한 자료형을 정합니다. 없는 이름이나 다른 자료형의 값을 넣으면
실행을 거부합니다. [막히는 지점 진단](troubleshooting.md)을 보세요.

## 지원 기능 자동 판별

Ohlryn은 전략에서 바꿔 구현한 콜백을 보고 필요한 기능을 알아냅니다.
그 기능을 패키지의 지원 목록인 capability manifest와 비교합니다.
`required_capabilities`로 필요한 기능을 더 적을 수도 있습니다.

예를 들어 예전 콜백인 `apply_filters`를 정의하면 `strategy.filters`가 필요합니다.
현재 이 기능은 `unsupported`이므로 다음과 같이 거부됩니다.

```
backtest error: Capability 'strategy.filters' is unsupported; execution cannot continue
```

그 함수를 실제로 호출하지 않아도 검사합니다.
기능별 상태는 `ohlryn/strategy/capabilities.json`에서 확인하고,
상태의 뜻은 [전략 계약](../strategy-contract.md)을 보세요.

---
