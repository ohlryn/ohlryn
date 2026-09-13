# config가 진술하는 것

config 하나가 런 전체입니다. 계좌, 거래 대상, 비용, 개장 시간, 입력 위치,
그리고 어떤 전략이 무엇을 거래하는지.

아래 실행 가능한 형태에서 시작하세요. 재현에 필요한 사실만 명시하고 선택적인 tuning은
기본값에 맡깁니다. Strategy parameter는 class default를 사용하고, strategy capital
weight는 `1.0`이며, cross·isolated 계좌에는 계좌 수준 leverage 상한이 없고 short fill을
허용합니다. Run에 필요할 때만 제약이나 override를 추가하세요.

안전하게 추론할 수 없는 사실은 명시해야 합니다. 기본 계좌 통화·cost model·calendar·
execution policy는 없습니다.

```jsonc
{
  "schema_version": 1,

  "account": {
    "settlement_currency": "USDT",
    "initial_cash": 20000,
    "margin": {"policy": "cross"}
  },

  "cost_model": {
    "commission": 0.0006,
    "slippage": 0.0002,
    "funding": true
  },

  "execution_policy": {"event_order": "candle_event_order_v1"},
  "mark_policy": "position_worst",
  "liquidation_policy": 0.005,

  "data": {"dir": "data", "exchange": "demo-venue", "market_type": "crypto"},
  "workspace": {"source": "external", "path": "workspace"},

  "strategies": [
    {"id": "crossover-spot", "class_name": "CrossoverStrategy",
     "instruments": ["DEMO/USDT"], "timeframe": "1d",
     "calendar": "always_open"}
  ]
}
```

`cost_model.commission`/`slippage`는 숫자를 그 rate의 활성화된 proportional
비용으로 받는 축약형이거나 비활성화의 `false`를, `funding`은 bare `true`/`false`를,
`mark_policy`는 bare policy 이름을, `liquidation_policy`는 bare rate를 받습니다.
`strategies[].instruments`는 canonical `BASE/QUOTE`(spot) 또는
`BASE/QUOTE:QUOTE`(perpetual) 형태의 bare id를 받으며, currency·
settlement_currency·type을 스스로에서 유도합니다 — 위 `DEMO/USDT`는 `:` 접미사가
없으므로 spot으로 유도됩니다. 이 페이지 아래에 나오는 명시적 객체 형태도 이
필드들 모두에서 계속 완전히 지원됩니다.

위 형태가 기본값 중심의 출발점입니다. 실제
`examples/guide-walkthrough/config.jsonc`에는 뒤쪽 가이드에서 설명할 기능을 실제로
보여주기 위해 strategy parameter·parameter schedule·capital weight·계좌 guardrail을
추가했습니다. 필요해지기 전에는 그 옵션을 복사하지 마세요. 각 field의 허용값과 현재
runtime 지원 범위는
[backtest config field reference](../backtest-config-reference.md)를 참고하세요.
[backtest config JSON Schema](../backtest-config-schema.md)는 editor·구조 검증 방식을 소유합니다.

## 무엇을 반드시 써야 하는가

빠지면 **거부됩니다.** 대신할 기본값이 없습니다.

| 필드 | 무엇을 정하는가 |
|---|---|
| `schema_version` | 해석 규칙 식별자. 현재 `1` |
| `account` | 초기 자본·정산 통화·마진 정책. 정산 통화가 곧 리포트 통화입니다 |
| `strategies[].instruments` | 그 전략이 거래하는 것. run 전체의 등록부가 아니라 거래하는 자리에서 선언합니다 |
| `cost_model` | 수수료·슬리피지·funding |
| `execution_policy` | 한 캔들 안에서 단계가 풀리는 순서 |
| `mark_policy` | 열린 포지션을 **어느 가격으로 평가**하는가 |
| `liquidation_policy` | 유지증거금률 |
| `strategies` | 최소 하나 |

`data`와 `workspace`는 스키마상 선택이지만 **사실상 필수**입니다. `data`가 없으면
`market_type`이 없다고 거부되고, `workspace`가 없으면 config 옆의 `strategies/`를
찾다가 없다고 거부됩니다.

## 생략하면 무엇이 되는가

| 필드 | 생략 시 |
|---|---|
| `data.dir` | config 파일이 있는 디렉터리 |
| `data.start` · `data.end` | 파일이 가진 구간 전체 |
| `workspace.source` | `external` — 이 런타임이 아는 유일한 값 |
| `workspace.path` | config 파일이 있는 디렉터리 |
| `account.margin.max_leverage` | cross·isolated에는 계좌 수준 상한 없음 |
| `account.margin.short_enabled` | cross·isolated에서는 `true` |
| `strategies[].instruments[].multiplier` (완전한 객체 형태에서만) | 선언된 contract convention 없음. 산술에서는 수량 하나를 base 단위 하나로 셈 |
| `strategies[].calendar` | `always_open` — 24시간 개장 |
| `strategies[].capital_weight` | `1.0` |
| `strategies[].strategy_params` | 전략 클래스의 기본값 |
| `strategies[].pair_params` | 없음 |
| `strategies[].parameter_schedule` | 없음 |

전략 하나는 `id` · `class_name` · `instruments` · `timeframe` 넷을 반드시
가집니다.

첫 run에는 이 기본값이면 충분합니다. Leverage를 제한하거나, short fill을 금지하거나,
자본 배분을 바꾸거나, strategy parameter를 덮어쓰거나, parameter 변경을 예약해야 할 때
[고급 설정](advanced.md)으로 이어가세요. 각 옵션의 정확한 허용값과 runtime 경계는
[field reference](../backtest-config-reference.md)에 있습니다.

## 읽을 때 걸리기 쉬운 것

**`account.margin.policy`는 `cross` 또는 `isolated`입니다.** `cash`는 스키마상
유효하지만 이 실행 경로가 현금 계좌 청산을 해석하지 않으므로 거부됩니다.
`settlement_currency`는 계좌의 정산 통화이자 **리포트 통화**입니다.

**비율은 소수이지 베이시스 포인트가 아닙니다.** `0.0006`은 6bp입니다.

**`calendar`는 전략마다 씁니다.** 무엇을 거래할지 고르는 것이 전략의 일이므로 개장
구간도 전략이 진술합니다. run 최상위에 적으면 거부됩니다 — 한 값을 두 곳에 적을 수
있으면 결국 어긋납니다. 값은 registry ID 하나이고, registry가 kind·version·timezone을
해석하며 manifest에는 해석된 전체 정체성이 계속 기록됩니다.

calendar는 전략이 언제 행동하는지를 말하지, 시장에 캔들이 있는지를 말하지 않습니다.
두 전략이 서로 다른 calendar를 진술할 수 있으며, 같은 instrument에 대해서도 그렇습니다
— 한 전략은 장중을, 다른 전략은 같은 날의 나머지를 다룰 수 있습니다. 각 전략은 자기
calendar가 남긴 캔들만 읽습니다.

런은 자료가 있는 시각의 합집합을 걷고, 그 시각에 캔들이 없는 instrument는 그 step에서
건너뜁니다.

**세 비용 성분을 모두 진술합니다.** 수수료와 슬리피지는 `enabled: false`,
`model: "none"`, `rate: 0`을 쓰고 funding은 `enabled: false`를 씁니다. 그래서
"적지 않았다"와 "비활성화했다"를 구분합니다.

**`funding`에는 설정된 model이나 rate가 없습니다.** 활성화하면 perpetual의 관측
`{instrument}-8h-funding_rate` 정산 파일을 계좌가 사용합니다. 파일이 없으면 런을
거부하고, 존재하는 빈 파일은 그 구간에 정산이 없다는 뜻입니다.

**세 정책 필드는 결과를 바꿉니다.** `execution_policy`는 한 캔들 안에서 단계가
풀리는 순서를, `mark_policy`는 열린 포지션을 어느 가격으로 평가할지를,
`liquidation_policy`는 유지증거금률을 정합니다. 처음에는 예제 값을 그대로
쓰셔도 됩니다 — 무엇을 고르면 무엇이 달라지는지는
[고급 설정](advanced.md)에 모아두었습니다.

**`instruments`의 각 항목은 canonical bare id이거나 완전한 instrument 객체입니다.**
`BASE/QUOTE`(spot) 또는 `BASE/QUOTE:QUOTE`(perpetual) 형태의 bare id는 스스로에서
메타데이터를 유도합니다. 그 외 — canonical하지 않은 id, 1이 아닌 `multiplier`,
id의 base와 다른 currency — 는 완전한 객체가 필요합니다. 두 전략이 같은 instrument
id를 공유하려면 선언이 정확히 일치해야 합니다. 그리고 `timeframe`은 전략이
선언하며, [데이터 준비](data.md)에서 보듯 **데이터 파일 경로의 일부**가 됩니다.

**한 계약이 몇 base 단위를 나타내는지 venue가 정의할 때만 `multiplier`를 추가하세요.**
선언하면 quantity를 세는 단위가 바뀌지만 engine은 같은 stake를 같은 notional로
sizing합니다. 산술은 [설정, 계좌와 비용](../config-and-account.md)을 참고하세요.

**`capital_weight`** (walkthrough의 `crossover-perp`가 `0.5`)는 그 전략이 쓸 수
있는 계좌 지분입니다. 계좌는 공유되고 가중치는 정규화되지 않습니다.

## 입력 위치

`data.dir`와 `workspace.path`는 **config 파일이 있는 디렉터리 기준**으로
풀립니다. 그래서 예제가 어디서든 돕니다. 위치만 바꾸고 싶으면:

```bash
ohlryn backtest --config path/to/config.jsonc \
  --data path/to/candles --workspace path/to/strategies
```

**이 두 개와 `--output`·`--run-id`·`--created-at` 외에는 명령줄로 덮어쓸 수
없습니다.** 나머지를 덮어쓰면 config가 실제로 돈 것과 다른 것을 서술하게 되기
때문입니다.

---
