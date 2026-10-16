# 전략 소스 계약

이 문서는 전략 소스를 `vector-backtester`에서 Ohlryn으로 이관하기 위한
canonical 목록입니다. **공개 메커니즘만** 서술합니다. 전략 구현, 파라미터,
데이터, 결과, 운영 임계값, 선택 방법론은 담지 않습니다.

목록의 기준선은 `vector-backtester` `origin/main`의 `4327cba`입니다. 조사는 base
인터페이스, 백테스트와 라이브 호출 지점, 추적 중인 전략 서브클래스 58개의 모양을
다뤘습니다. 아래 개수는 **호환성 증거이지 어떤 전략이나 파라미터에 대한 보증이
아닙니다.**

그 조사에서 나온 직접·추이적 소스 의존성 표면은 모두 공개 Ohlryn, private vector
확장, 외부 workspace, 또는 명시적으로 유보된 패키지 결정 중 하나에 속합니다. 이
문서는 그 경계를 서술합니다. 바탕이 된 호출 개수는 다시 적지 않습니다. 그 개수는
사설 기준선에서 측정된 값이라 기준선과 함께 어긋나지만, 그것이 보여주는 경계는
그렇지 않기 때문입니다.

## import와 정체성 계약

새 전략 소스는 콜백 계약을 `ohlryn.strategy` 파사드에서, 콜백에 보이는
canonical 도메인 값을 `ohlryn.models.trade`에서 import합니다. 기존 전략의 이관은
**import만 바꾸는 재작성**입니다.

| 기존 import | canonical Ohlryn import |
|---|---|
| `vector_backtester.simulator.interface.IStrategy` | `ohlryn.strategy.IStrategy` |
| `vector_backtester.models.trade`의 콜백 타입 | `ohlryn.models.trade`의 같은 이름 |
| `vector_backtester.simulator.data.DataProvider` | `ohlryn.strategy.DataProvider` |
| `vector_backtester.interfaces.IRepository` | `ohlryn.strategy.Repository` |
| `vector_backtester.simulator.position_manager.PositionManager` | `ohlryn.strategy.TradeExecutor` |

`ohlryn.strategy.interface`는 Ohlryn의 호환 모듈입니다. 계약 객체를 재수출할 뿐
래퍼 서브클래스를 결코 만들지 않습니다. 따라서
`ohlryn.strategy.interface.IStrategy is ohlryn.strategy.IStrategy`입니다. 콜백
도메인 값은 `ohlryn.models.trade`에서 canonical화되며, `ohlryn.strategy`도
`ohlryn.strategy.interface`도 그 이름들을 수출하지 않습니다. 나중에 vector 소비자
import를 갱신할 때는 `ohlryn.models.trade`를 직접 가리켜야 하고 어떤 호환 타입
모듈도 들이지 말아야 합니다. 그 소비자 변경은 Ohlryn 밖에 남으며 전략 계약
패키지에 구현되어서는 안 됩니다.

구체적인 vector 전용 타입, 라이브 거래소 객체, 전략 카탈로그, builder/filter
구현은 Ohlryn 의존성이 되지 않습니다. 그런 구체 객체를 import하거나 그것에 대해
타입 검사를 하는 전략은 private 어댑터나 의도된 이후의 공개 계약이 필요합니다.
**import 정체성을 래퍼 서브클래스로 흉내 내서는 안 됩니다.**

## 클래스 속성

소스 호환 base 클래스는 아래 클래스 속성을 노출합니다.

| 속성 | 기본값 | 의미 |
|---|---:|---|
| `custom_leverage` | `1` | 전략이 요청하는 레버리지 |
| `can_short` | `True` | 숏 진입을 낼 수 있는지 |
| `position_adjustment_enable` | `False` | 포지션 조정 콜백 활성화 |
| `max_position_adjustments` | `None` | 선택적 조정 횟수 상한 |
| `exit_profit_only` | `False` | 일반 청산 시그널을 이익 포지션으로 제한 |
| `max_open_trades` | `None` | 선택적 종목 간 동시 보유 상한 |
| `param_schedule` | `[]` | legacy 파라미터 스케줄 입력. 해석은 아직 공개가 아님 |
| `parameter_contracts` | `{}` | 계속 읽는 기존 클래스 수준 스케줄링 메타데이터 |
| `indicator_param_keys` | `[]` | legacy 소스 호환 속성. canonical 스케줄링 권위가 아님 |
| `charts` | `{}` | 표시용 메타데이터. 실행 입력이 아님 |
| `required_capabilities` | `frozenset()` | 실행 전에 요구되는 추가 manifest capability ID |

요청 구간 이전에 전략이 필요로 하는 이력은 클래스 속성이 아닙니다. 설정에서
`timeframe` 옆에 적는 전략의 `required_history_bars`이며, 엔진은 전략이 읽는 모든
timeframe에 대해 적어도 `required_history_bars[timeframe]`개 봉을 읽습니다. live와
resume은 정확히 그만큼이고, full backtest는 timeframe·전략 중 가장 깊은 시작점부터 공유
source 하나를 읽습니다. 설정이
없는 전략만 기본 1000개를 받고, 0을 적으면 시작 전 이력을 요청하지 않습니다. 작은 선언도 그대로
따르므로, 80개 봉에서 시작한 지수이동평균은 1000개에서 시작한 것과 같지 않습니다.
지표가 실제로 필요한 이력을 선언하세요.
클래스 속성 `warmup_bars`는 퇴역했습니다. 예전에는 설정과 함께 읽혀서 같은 예산이
두 번 적혔고, 그중 하나는 근거가 된 파라미터가 바뀌어도 따라 바뀌지 않는 코드에
있었습니다. 아직 그것을 선언한 전략은 — 클래스든, 부모 클래스든, 인스턴스든 —
`preflight_strategy`가 `RetiredDeclarationError`로 거부하고, primary timeframe의
`required_history_bars`로 옮길 값을 알려 줍니다.

backtest checkpoint hook인 `checkpoint_state_version`, `export_backtest_state()`,
`restore_backtest_state()`도 같은 방식으로 퇴역했습니다. 이제 엔진이 전략 상태를 직접
판정합니다. `bot_start()` 뒤 자기 속성을 하나도 바꾸지 않은 전략의 런은 checkpoint를
남기고, 바꾼 전략은 full로 실행합니다(backtest engine 문서의 checkpoint 절 참고).
호출되지 않을 hook을 아직 선언한 전략은 거부합니다.

### 파라미터 메타데이터 소유권

`Annotated` 클래스 속성 하나로 타입, 기본값, 스케줄 가능 여부와 지표 영향을
선언합니다. 타입은 `int`, `float`, `bool`을 지원합니다. 메타데이터가 있는
클래스에서 일반 속성은 설정할 수 있지만 스케줄할 수 없습니다.
```python
from typing import Annotated

from ohlryn.strategy import IStrategy, ScheduleEffect


class MomentumStrategy(IStrategy):
    lookback: Annotated[int, ScheduleEffect.RECOMPUTE_INDICATORS] = 20
    risk_percent: Annotated[float, ScheduleEffect.RUNTIME_ONLY] = 0.01
```

지연 평가되는 annotation에서는 `Annotated`와 `ScheduleEffect`를 그 이름으로
import해야 합니다. 별칭은 소스 resolver가 지원하지 않습니다. `float` annotation의
기본값도 `float`여야 합니다.

`resolve_parameter_contracts(MomentumStrategy)`는 이 선언을 기존
`ParameterContract` 매핑(`kind`, `schedulable`, `effect`)으로 바꿉니다. 부모
클래스의 annotation과 선택된 자식 클래스의 기본값을 읽되 전략을 생성하지는
않습니다. WFA 스케줄 생성에는 반환한 매핑을 `parameter_contracts`로 넘깁니다.
같은 매핑을 백테스트·라이브 검증, 지표 재사용, 배포 지문이 사용합니다.
이벤트 기반 엔진이 이 선언을 소비합니다. 클래스가 스케줄 불가로 선언한 파라미터를
스케줄하는 설정과, 선언된 `kind`와 타입이 다른 스케줄 값은 실행 전에 거절하며,
선언된 effect가 구간 변경 시 지표 상태를 다시 만들지 정합니다.

기존 `parameter_contracts` 매핑도 계속 읽습니다. 한 클래스에서 이 매핑과
`Annotated`를 섞으면 거부합니다. 잘못된 annotation이나 타입에 맞지 않는
기본값도 실행 전에 거부합니다. 기존 매핑에서는 여전히 `schedulable: False`를
선언할 수 있습니다.

`indicator_param_keys`와 기존 `runtime_only_param_keys`는 스케줄 메타데이터가
없는 전략에서만 변경 효과를 판정하는 fallback입니다. `Annotated` 효과를
덮어쓰지 않습니다. 선언의 권위는 전략 소스에 있으며 JSONC·스케줄 파일이
이를 다시 정의하지 않습니다.

Rust 전략은 `IStrategy::scheduled_params`에서 정적 목록을 선언합니다.

```rust
use ohlryn_engine::strategy::{ScheduleEffect, ScheduledParam};

fn scheduled_params(&self) -> &'static [ScheduledParam] {
    const PARAMS: &[ScheduledParam] = &[
        ScheduledParam::new("lookback", ScheduleEffect::RecomputeIndicators),
        ScheduledParam::new("risk", ScheduleEffect::RuntimeOnly),
        ScheduledParam::unscheduled("cache_hint", ScheduleEffect::RuntimeOnly),
    ];
    PARAMS
}
```

`unscheduled`는 WFA/grid에서 분석 프레임을 재사용하는 값이지만 날짜별
`param_schedule`에서는 바꿀 수 없게 합니다. 새 목록이 비어 있지 않으면 기존
`schedulable_keys`·`runtime_only_param_keys`보다 우선합니다. 기존 메서드만
구현한 전략의 동작은 유지됩니다. 메타데이터는 스케줄 분석 조합을 만들 때
읽으며 봉마다 읽지 않습니다. 실제 값 적용은 `apply_schedule_params`가 맡습니다.

기준선 조사에서 `custom_leverage`는 45개 서브클래스, `can_short`는 17개,
`position_adjustment_enable`은 23개, `max_position_adjustments`는 1개,
`exit_profit_only`는 2개, `max_open_trades`는 2개, `warmup_bars`는 3개, `charts`는
31개에서 override되어 있었습니다. 이 개수들이 과거 속성들을 소스 이관 표면의
일부로 만듭니다. 이후 `warmup_bars`는 퇴역했고, 그 override는
`required_history_bars` 설정으로 옮겨 갑니다. canonical 파라미터 메타데이터 소유권과 resolver는 위에
정의돼 있습니다.

## 콜백 목록

모든 콜백은 비동기입니다. 세 시그널 메서드는 추상입니다. 나머지 메서드는 중립적인
소스 호환 기본값을 가집니다. 엔진은 시그널과 생애주기 그룹만 실행하며, 다른 콜백이
존재한다는 사실이 범용 엔진 실행을 주장하지 않습니다.

세 시그널 콜백은 vector-backtester의 Python 전략 표면을 명시적인
`pandas.DataFrame → pandas.DataFrame` 계약으로 유지합니다. 기존 전략은 canonical
base 클래스 import만 Ohlryn으로 바꾸고 세 시그널 콜백 모양은 그대로 둘 수
있습니다. 반면 entry target 콜백은 명시적인
`EntryTargetContext(time, pair, market_price, candle_open)`와 기존 `tag`를
받습니다 — `market_price`는 런타임의 체결 가능한 가격을 보존하고, `candle_open`은
노출되는 유일한 현재 캔들 값입니다. 전략은 벡터화된 pandas 연산으로 파생 지표와
불리언 시그널 컬럼을 더할 수 있습니다. analysis pass 하나에서 엔진은 shallow
Copy-on-Write working frame 하나를 소유하고 세 시그널 콜백에 순서대로 전달합니다.
콜백은 제자리에서 수정한 같은 frame이나 새 DataFrame을 반환할 수 있으며 방어적
deep copy는 필요 없습니다. parameter schedule variant는 서로 다른 working frame을
받되 변경되지 않은 raw buffer를 공유합니다. 전략 뷰는 aware UTC `date` 컬럼과
그와 동일한, 안정적으로 오름차순인 유일한 UTC `DatetimeIndex`를 씁니다. 도메인
`CandleFrame`은 `open_time`을 유지합니다. 엔진이 소유하는 인덱스, 행 순서,
`date`, OHLCV 값, canonical dtype은 콜백 경계에서 불변입니다. `DataProvider`는
raw와 analyzed 프레임을 변경이 격리된 pandas Copy-on-Write 스냅샷으로
노출합니다. 읽기 전용 스냅샷은 물리 버퍼를 공유하고 pandas가 관리하는 쓰기에서
분리됩니다 — 호출자는 저수준 NumPy 버퍼에 강제로 써서는 안 됩니다. object-dtype
확장 컬럼 안에 중첩된 변경 가능한 Python 객체는 재귀 복사되지 않고 전략 소유로
남습니다.
analyzed 컬럼 이름은 유일한 정확 문자열이어야 합니다. 명시적 point-in-time
읽기는 구간 종료가 컷오프 이하인 봉만 포함하며, 그것을 소비하는 생애주기는
`backtest-engine.md`에 정의돼 있습니다. `EntryTargetContext`는 엔진 소유입니다 —
백테스트 루프는 자기 현재 raw 캔들에서, 라이브 엔진은 자기 raw 현재 캔들
소스에서 그것을 만듭니다. `DataProvider`는 현재 캔들 raw 필드를 **의도적으로**
노출하지 않으므로, 전략이 context를 우회해 고가·저가·종가를 읽을 수 없습니다.
예전의 위치 인자 `current_rate` target 콜백 시그니처에는 호환 어댑터가
없습니다 — 라이브 틱과 백테스트 시가의 의미가 다르기 때문입니다.

이미 canonical 전략 DataFrame을 가진 Python 소스 어댑터는 그 raw 프레임을
`StrategyDataView.publish_raw`로 직접 publish할 수 있습니다. DataFrame →
`CandleFrame` → DataFrame 왕복을 피하는 검증된 빠른 경로입니다. 조립된 시계의
interval-complete 컷오프를 적용하며, canonical 컬럼·UTC 인덱스·구간·
Copy-on-Write 격리 계약을 약화시키지 않습니다.

인터페이스 호환이 capability 패리티를 뜻하지는 않습니다. 실행 가능한 런타임이 각
선택 그룹으로 무엇을 하는지는 그 capability manifest가 진술하며, 실행하지 않는
그룹은 조용히 무시되는 대신 **거부**됩니다.

| 그룹 | 콜백 | 기준선 override 수 | 계약/기본값 |
|---|---|---:|---|
| lifecycle | `bot_start()` | 15 | 무동작 |
| lifecycle | `bot_end()` | 4 | 호환용 무동작. 아래 불일치 참조 |
| signals | `calculate_indicators(pair, dataframe)` | 51 | 추상 |
| signals | `calculate_entry_trend(pair, dataframe)` | 49 | 추상 |
| signals | `calculate_exit_trend(pair, dataframe)` | 47 | 추상 |
| entry | `confirm_trade_entry(current_time, pair, side)` | 6 | `True` |
| entry | `custom_stake_amount(current_time, pair, current_rate, side)` | 45 | 주입된 자본 |
| entry | `long_entry_target(context, tag)` | 2 | `context.market_price`(지금 진입). 가격을 돌려주면 다음 봉 안에 시장이 그 가격까지 오를 때까지 기다림: 이미 지나 있으면 백테스트는 시가, 라이브는 시장가로, 아니면 그 가격에 체결하며 라이브에서는 봉이 끝나면 회수되는 stop-market 대기 주문. `None`은 진입 거부. 랭킹은 `EntryCandidate`를 돌려줄 수 있음. [가이드](guide/writing-a-strategy.md#가격이-닿는-순간-진입하기) 참고 |
| entry | `short_entry_target(context, tag)` | 2 | `context.market_price`(지금 진입). 가격을 돌려주면 다음 봉 안에 시장이 그 가격까지 내릴 때까지 기다림: 이미 지나 있으면 백테스트는 시가, 라이브는 시장가로, 아니면 그 가격에 체결하며 라이브에서는 봉이 끝나면 회수되는 stop-market 대기 주문. `None`은 진입 거부. 랭킹은 `EntryCandidate`를 돌려줄 수 있음. [가이드](guide/writing-a-strategy.md#가격이-닿는-순간-진입하기) 참고 |
| order | `get_entry_order(...)` | 1 | 주어진 가격의 시장가 주문. 지정가 레벨은 두 모드가 함께 존중하고, 유효기간·재시도는 라이브 driver만 읽으며, 시장가 fallback은 캔들 해상도에서 시장가 주문이 된다 |
| order | `get_exit_order(...)` | 0 | 위와 같으며, 전략이 선택한 청산에서만 묻는다 |
| order | `get_adjust_order(...)` | 0 | 위와 같으며, 전략이 선택한 증감에서만 묻는다 |
| exit/risk | `custom_exit(current_time, pair, trade, current_rate)` | 20 | `False` |
| exit/risk | `custom_stop_loss(current_time, trade, current_rate, side, context)` | 41 | `None` |
| exit/risk | `custom_take_profit(current_time, trade, current_rate, side, context)` | 16 | `None` |
| exit/risk | `after_close_position(current_time, pair, trade)` | 11 | 무동작 |
| adjustment | `adjust_trade_position(...)` | 16 | `None` |
| grid | `grid_entries(current_time, pair)` | 8 | 빈 리스트 |
| ranking | `rank_candidates(current_time, candidates)` | 3 | 입력 순서 그대로 |

`get_grid_entries_cache`는 기준선에서 사용자 override가 아니라 상속된 헬퍼이며,
Ohlryn은 그 캐시 헬퍼 계약을 유지합니다. 기준선의 filter 콜백은 유지하지
않습니다 — 그 뒤의 builder/filter 결합을 **의도적으로** 복제하지 않기
때문입니다. 비어 있지 않은 legacy filter 요청은 미지원이라 무시되는 대신
실패하며, 그 콜백을 여전히 정의하는 전략도 마찬가지입니다. 아무것도 그것을
호출하지 않으므로, 정의만 해두면 그 코드는 틀린 게 아니라 **도달 불가능한 채로**
남게 됩니다. 필터링하는 전략은 이미 소유한 시그널 콜백 안에서 그렇게 합니다.

기준선에는 Python `bot_end` override가 넷 있지만, 그 Python `IStrategy`는 그
메서드를 선언하지 않았고 감사된 어떤 기준선 Python 호출 지점도 그것을 호출하지
않았습니다. Ohlryn은 소스 호환을 위해 Python 무동작을 선언합니다. 공개 엔진은
`bot_start`를 정확히 한 번 호출하고 `bot_end`는 호출하지 않으므로,
`strategy.callback.lifecycle`은 그 단서와 함께 `supported`입니다. private Rust
동작이나 더 넓은 런타임은 이 좁은 생애주기 계약이 함의하지 않습니다.

## 콜백 도메인 값

canonical `ohlryn.models.trade` 모듈은 콜백 주석과 반환에 쓰이는 정확한 객체들을
수출합니다.

- `PositionSide`: `LONG=1`, `SHORT=-1`.
- `StopLossTakeProfitContext`: `initial_entry`, `position_adjustment`, `update`.
- `OrderType`·`PositionEffect`·`OrderSpec`·`Order`: 전략의 주문 의도와 콜백에
  보이는 실행 기록입니다. 실행은 유보돼 있습니다. `ohlryn.models.trade`에
  있습니다. 실거래 체결은 nullable `Order.reference_price`도 보존합니다.
  금액 단위·signed 퍼센트·legacy 측정 가용성은
  [실거래 슬리피지 기록](live-execution.md#recorded-live-slippage)을 따릅니다.
- `TakeProfitRequest`: 가격과 선택적 `percent`·`amount`·`tag`.
  `amount`는 수량이며 다른 모든 수량과 마찬가지로 계약 수로 셉니다. 따라서
  multiplier를 선언한 종목에서는 base 단위가 아니라 계약 수입니다.
- `EntryCandidate`: pair, 전략 ID, side, 진입가, tag, 랭킹 데이터.
- `GridEntry`: 레벨, 가격, side, stake 금액, 체결 상태.
- `Trade`: 콜백에 보이는 변경 가능한 포지션 뷰. 진입/청산 필드, 현재
  수량/stake/평균가, 스톱·익절 상태, 실현 지표, 주문 개수, 전략 ID, custom
  데이터를 포함합니다.

이 계약은 전략 소스가 필요로 하는 생성과 관측을 정의합니다. 엔진은 여기에 더해
시장 진입과 청산, 비례 체결 회계, 아티팩트 직렬화를 소유합니다. 범용 거래 실행과
청산 적용은 여전히 이후 엔진 capability에 속합니다.

## 주입되는 서비스와 실제 사용 표면

`IStrategy(timeframe, trade_executor, data_provider, repository, filters=None)`가
위치 인자 생성자 모양을 보존합니다. 엔진은 생성 이후에 `strategy_id`를
설정합니다.

아래 표면들은 세는 대신 서술합니다. 이유는 이 문서 첫머리에 적은 것과 같습니다.

- 전략은 `self.get_capital()`로 자본을 묻습니다. 계정의 실현 자본(백테스트는
  장부 현금, 라이브는 지갑 잔고)에 그 전략의 `capital_weight`를 곱한 몫이며,
  두 엔진에서 같습니다. `self.get_capital(include_unrealized=True)`는 **전체 계좌
  평가자산 × 해당 weight**를 반환합니다. 잔고에 모든 전략·수동 보유의 미실현
  손익을 더하고 weight를 한 번 곱합니다. 배정 기준이며 사용 가능한 증거금은
  아닙니다. 라이브는 최근 잔고·계좌 손익 관측을, 백테스트는 모든 보유의 현재
  mark를 사용합니다. 계좌 손익이나 필수 mark가 없으면 명시적으로 실패합니다.

  **호환성 변경:** 종전 True는 자기 전략의 손익만 weight 없이 더했습니다.
  기존 옵션 사용자(예: sizing·resize)는 이제 다른 소유자의 손익에도 반응합니다.
  default/False는 기존 실현 자본을 유지합니다. 별도 공개 자산 API는 추가하지 않습니다.
- native 포트폴리오는 기존 bool 옵션을
  `strategy_params: {"capital_basis": "realized"}` 또는
  `strategy_params: {"capital_basis": "account_equity"}`로 선택합니다.
  `PortfolioStrategy` 기본값은 `account_equity`이며, 하위 전략이 선언한
  `realized` 기본값은 유지합니다. 구형 포트폴리오 클래스는 설정을 받으려면
  `capital_basis`를 선언해야 합니다. 일반 callback은 기존 bool을 명시적으로
  선택하며 `get_capital()`의 실현잔고 기본값은 바뀌지 않습니다. 다른 값은
  검증에서 실패합니다. 선택은 고정 예산과 함께 저장하므로 변경 시 새 target/사이클이
  필요하며 기존 목표를 자동으로 다시 채우지 않습니다.
- `TradeExecutor.get_capital`은 같은 `include_unrealized` 옵션을 지원하고
  `IStrategy`가 전략 id를 전달합니다. 기존 `get_equity` 진단은 자기 포지션
  평가를 유지합니다. `has_position`, 그리고 weight 전 계좌 실현잔고인
  `current_capital`도 유지합니다. 전략은 `current_capital` 직접 읽기나
  `executor.get_trades` 대신 `get_capital`을 사용해야 합니다.
- `DataProvider`는 방어적 OHLCV·analyzed DataFrame과, 자족적이고 불변인
  point-in-time 최신 봉 매핑을 노출합니다. `OpenInterestProvider`·
  `TakerVolumeProvider`·`FundingRateProvider`는 별도의 선택적 capability입니다.
  앞의 둘은 런이 그것을 진술한 곳에서 제공되며, 읽는 전략의 timeframe이 아니라
  **각 시리즈 자신의 timeframe**으로 한정됩니다 — [market data
  계약](market-data.md)을 보세요. 공개 변경 가능 `dataframes` 저장소와
  `start_date`/`end_date` 생애주기 필드는 최소 프로토콜의 일부가 아닙니다.
  엔진에서 시장 읽기는 `bot_start` 동안 비어 있고, 캔들 이벤트마다 현재 prefix까지만
  전진합니다.
- `Repository`는 키/값 상태와 거래 이력을 노출합니다. 실행 가능한 거래 이력
  의존성이며, 구체 executor와 교체 가능하지 않습니다.

이 프로토콜들은 전략 소스가 **무엇을 요청할 수 있는지**를 서술합니다. 엔진은
다중 전략·종목 cross/isolated 실행에 market read, 인메모리 repository,
계좌 기반 executor를 주입합니다. 이 backtest service는 시뮬레이션 scope이며
live transport나 durable deployment store가 아닙니다. 리스크 정책은 여기에
없습니다. 엔진은 계좌 단위 리스크 상태에 따라 전략의 노출을 줄이거나 닫지
않습니다. 그 리스크를 관리하는 프로세스는 엔진 밖에서 돌며 운영자 명령 API로
조치합니다.

## capability preflight

설치된 패키지 안에 실려 나가는 `ohlryn/strategy/capabilities.json`이 현재 제공
상태와 소유 상태의 기계 판독 소스입니다. 모든 capability는 정확히 하나의
상태를 가집니다.

- `supported`: 현재 공개 패키지에서 사용 가능합니다.
- `unsupported`: 공개 목표의 일부지만 아직 구현되지 않았습니다.
- `private-extension`: 의도적으로 공개 Ohlryn 밖에서 소유됩니다.

번들된 manifest는 로드될 때 검증됩니다. 알 수 없는 필드·상태·
capability ID는 오류입니다. `capabilities_for_strategy_type`은 필수 시그널 그룹,
선택적 콜백 override, adjustment/ranking 속성, 명시적 `required_capabilities`,
그리고 계약이 **퇴역시킨 이름**을 감지합니다 — `apply_filters`가 그 이유로
예약돼 있으며, 전략이 그것을 선언했든 상속했든 마찬가지입니다. 퇴역한
**선언**은 capability가 아니라 이름으로 거부합니다. `warmup_bars`와 checkpoint hook은 값이 이제 어디에
있는지 알려 주는 `RetiredDeclarationError`(`UnavailableCapabilityError`의 하위
타입)를 냅니다. 이어서
`preflight_strategy`가 클래스 또는 초기화된 인스턴스를 받아 사용 불가능한 그룹을
실행 전에 거부합니다. 엔진은 생성자 주입 이후, 첫 콜백 이전에 인스턴스
preflight를 돌려야 합니다 — 비어 있지 않은 legacy `filters`는 인스턴스만이
노출하기 때문입니다. 이벤트 기반 엔진은 자기가 만드는 모든 전략에 대해 그렇게
하므로, manifest가 supported로 표시하지 않은 capability를 필요로 하는 전략은 그
동작 일부가 빠진 채 실행되는 대신 **런이 캔들 하나를 걷기도 전에** 거부됩니다.
그 엔진은 필수 시그널 그룹, `bot_start`, 그리고 선택적 entry-control·risk-exit·
adjustment·grid·ranking·order 콜백을 실행합니다. filter 그룹은 미지원으로
남습니다.

라이브 전략 driver(`live.strategy_driver`)는 닫힌 캔들 위에서 같은 계약을
실행합니다. 전략이 `live.entry_lead_seconds`를 밝히면 마감까지 그 초 이내로
남은 형성 중 캔들도 닫힌 것처럼 읽어 실행합니다. 위 표의 모든 콜백과 함께 `can_short`·`exit_profit_only`·
`max_open_trades`·`position_adjustment_enable`·선언된 레버리지를 읽습니다. 같은
인스턴스 preflight를 적용합니다. inline `parameter_schedule`과 전략의
`param_schedule`을 모두 지원하며, live는 현재 구간을 적용하고 범위가 끝난 뒤
마지막 구간을 유지합니다. scheduled key는 전략 parameter contract를 만족해야
하며, venue leverage는 첫 판단 전에 설정하므로 live의 `custom_leverage`
schedule은 거부합니다. manifest도 같은 콜백 목록을 진술합니다. 두 runtime은
`ohlryn.strategy.analyze_signals`를 공유합니다. backtest는 전체 실행 frame에서
causal column을 준비하고 live는 닫힌 prefix를 분석하며, 진입 lead 구간에서는
형성 중 캔들까지 포함합니다. backtest는
`bot_start`만 호출하고 `bot_end`는 호출하지 않으며, live는 둘 다 호출합니다.

현재 공개 지원에는 소스 계약, 콜백 값과 service protocol, capability preflight,
일반 module/package로 된 canonical 비심볼릭 전략 트리의 신뢰 workspace 로더,
cash/cross/isolated margin의 다중 전략·종목 backtest, 공개
캘린더 5종, 로컬 RunArtifact 발행, `sqn`·`sortino`·`cagr`·`calmar` fitness를
사용하는 public WFA windows/search가 포함됩니다. event-driven backtest는
난수를 소비하지 않고 seed를 기록하지 않습니다.
neighbor selection·legacy migration adapter·production strategy catalog·Rust
전략 가속은 private extension입니다. 모드별 한계는 [백테스트 엔진](backtest-engine.md),
[Walk-forward search](wfa-search.md), [라이브 거래](guide/live-trading.md)를 참조하세요.

전체 포트폴리오를 리밸런싱하는 전략은 [영속 target 계약](portfolio-rebalance.md)을 사용한다.
