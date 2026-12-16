---
title: "백테스트 설정"
section: "전략 연구"
purpose: "실행할 전략과 종목, 계좌 조건을 설정 파일 한 곳에서 선택합니다."
---

# 백테스트 설정하기

설정 파일에는 무엇을 사고팔지, 얼마로 시작할지, 어떤 비용을 계산할지,
데이터와 전략 코드를 어디서 읽을지 적습니다. 설치 장에서 실행한 예제를 열고,
값을 바꾸기 전에 아래 표에서 뜻을 확인하세요.

아래의 작은 예제는 전략 클래스의 기본 설정값과 자본 비중 `1.0`을 사용합니다.
`cross`와 `isolated` 계좌에서는 계좌 전체의 레버리지 상한을 두지 않고 공매도 체결을
허용합니다. 제한이 필요할 때만 추가하세요. 계좌 통화와 비용은 직접 적어야 합니다.
전략의 거래 시간인 `calendar`는 생략하면 `always_open`입니다. 장 시간이 있는 시장이면 바꾸세요.

```jsonc
{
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

  "data": {"exchange": "demo-venue"},
  "workspace": {"source": "external", "path": "workspace"},

  "strategies": [
    {"id": "crossover-spot", "class_name": "CrossoverStrategy",
     "instruments": ["DEMO/USDT"], "timeframe": "1d",
     "calendar": "always_open"}
  ]
}
```

`cost_model.commission`과 `slippage`는 평범한 숫자로 적으면 그 rate의 비용이
활성화되고, `false`로 적으면 비용이 꺼집니다. `funding`은 bare `true`/`false`,
`mark_policy`는 bare policy 이름, `liquidation_policy`는 bare rate로 적습니다. 이
스칼라 형태가 이 필드들을 적는 기본 방식이며, 엔진은 런 산출물에 이를 typed 객체로
기록합니다([설정·계좌·비용](../config-and-account.md) 참고).
각 전략의 `instruments` 항목은 `DEMO/USDT`(spot)나
`BTC/USDT:USDT`(perpetual — 정산 통화 앞에 `:`를 붙임) 같은 bare id로 쓸 수
있으며, Ohlryn이 id 자체에서 currency·settlement_currency·type을 알아냅니다.
이 페이지 아래에 나오는 더 긴 instrument 객체는 id로 표현할 수 없는 경우에만
씁니다.

위 형태가 기본값 중심의 출발점입니다. 실제
`examples/guide-walkthrough/config.jsonc`에는 뒤쪽 가이드에서 설명할 기능을 실제로
보여주기 위해 strategy parameter·parameter schedule·capital weight·계좌 guardrail을
추가했습니다. 필요해지기 전에는 그 옵션을 복사하지 마세요. 각 field의 허용값과 현재
runtime 지원 범위는
[backtest config field reference](../backtest-config-reference.md)를 참고하세요.
[backtest config JSON Schema](../backtest-config-schema.md)는 editor·구조 검증 방식을 소유합니다.

## 무엇을 반드시 써야 하는가

먼저 다음 필드를 확인하세요. 하나라도 빠지면 실행을 거부합니다.

| 필드 | 적을 내용 |
|---|---|
| `account` | 시작 금액, 정산 통화, 마진 방식. 보고서도 정산 통화를 사용함 |
| `strategies[].instruments` | 그 전략이 거래하는 것. 별도 최상위 목록이 아니라 거래하는 자리에서 선언합니다 |
| `cost_model` | 수수료, 슬리피지, 펀딩비 설정 |
| `mark_policy` | 보유 포지션의 가치를 계산할 때 쓸 가격 |
| `liquidation_policy` | 유지증거금률 |
| `strategies` | 하나 이상의 전략 |

`data`와 `workspace`도 확인하세요. 스키마는 생략을 허용하지만, `data`가 없으면
`exchange`가 빠져서 실행이 거부됩니다. `workspace`가 없으면 프로젝트 기본 경로를
사용하고, 그 설정도 없으면 설정 파일 옆의 `strategies/` 폴더를 찾습니다.
해당 폴더가 없으면 실행이 거부됩니다.

## 생략하면 무엇이 되는가

다음 기본값이 내 실행에 맞으면 생략해도 됩니다.

| 필드 | 생략 시 |
|---|---|
| candle data root | 전략 프로젝트에서는 `ohlryn.toml`의 `[paths] data`, 그 외에는 `<OHLRYN_ROOT>/data`; `--data`로 변경 가능 |
| `data.start` · `data.end` | 파일에 있는 날짜 구간 사용 |
| `workspace.source` | 지원하는 유일한 값인 `external` |
| `workspace.path` | 전략 프로젝트에서는 `ohlryn.toml`의 `[paths] strategies`, 그 외에는 설정 파일이 있는 폴더. 이 문서에서 명시한 `workspace.path`가 우선 |
| `workspace.layout` | `ohlryn.toml` 프로젝트는 `direct`, 그 외에는 `nested` |
| `account.margin.max_leverage` | cross·isolated에는 계좌 전체의 상한 없음 |
| `account.margin.short_enabled` | cross·isolated에서는 `true` |
| `strategies[].instruments[].multiplier` (완전한 객체 형태에서만) | 계약 단위를 따로 정하지 않음. 산술에서는 수량 하나를 기초 자산 1단위로 셈 |
| `execution_policy` | 캔들 안에서 일을 처리하는 유일한 순서인 `candle_event_order_v1`. 해석된 spec에는 어느 쪽이든 기록됨 |
| `strategies[].calendar` | 24시간 열려 있는 `always_open` |
| `strategies[].capital_weight` | `1.0` |
| `strategies[].strategy_params` | 전략 클래스의 기본값 사용 |
| `strategies[].pair_params` | 종목별로 덮어쓸 값 없음 |
| `strategies[].parameter_schedule` | 날짜에 따른 설정 변경 없음 |

전략마다 `id`, `class_name`, `timeframe`과 함께 `instruments` 또는
`live.instrument_universe` selector 중 하나는 반드시 적어야 합니다
([필드 설명](../backtest-config-reference.md)의 과거 종목 자동 발견 참고).

레버리지 제한, 공매도 체결 금지, 자본 비중·전략 설정값 변경, 날짜별 변경이
필요하면 [고급 설정](advanced.md)을 보세요. 옵션별 정확한 허용값과 지원 범위는
[필드 설명](../backtest-config-reference.md)에서 확인하세요.

## 읽을 때 걸리기 쉬운 것

**`account.margin.policy`는 `cash`, `cross`, `isolated` 중 하나입니다.** `cash`는
주식 계좌용이며 레버리지 1, 숏 없음, 청산 없음, 펀딩 없음으로 실행합니다.
`settlement_currency`는 정산할 때와 보고서를 표시할 때 모두 사용합니다.
`cross`는 여러 포지션이 담보를 공유하고, `isolated`는 포지션별로 담보를 검사합니다.

**비율은 소수로 적으세요.** 예를 들어 `0.0006`은 6베이시스 포인트(6bp),
즉 `0.06%`입니다. 1bp는 `0.01%`입니다.

**`calendar`는 각 전략 안에 적으세요.** 최상위에 적으면 거부합니다.
등록된 캘린더 ID 하나를 쓰면 Ohlryn이 종류, 버전, 시간대를 찾아 manifest에 기록합니다.

calendar는 전략이 언제 행동하는지를 말하지, 시장에 캔들이 있는지를 말하지 않습니다.
두 전략이 서로 다른 calendar를 진술할 수 있으며, 같은 instrument에 대해서도 그렇습니다
— 한 전략은 장중을, 다른 전략은 같은 날의 나머지를 다룰 수 있습니다. 각 전략은 자기
calendar가 남긴 캔들만 읽습니다.

런은 자료가 있는 시각의 합집합을 걷고, 그 시각에 캔들이 없는 instrument는 그 step에서
건너뜁니다.

**세 가지 비용 설정은 끌 때도 모두 적으세요.** `commission`, `slippage`,
`funding`은 각각 반드시 있어야 합니다 — 하나를 생략하는 것은 끄는 것과 다릅니다.
`false`로 적어 명시적으로 끄세요.

**펀딩비는 실제 정산 기록을 읽습니다.** 설정에 모델이나 비율을 쓰지 않습니다.
활성화하면 무기한 계약의 `{instrument}-8h-funding_rate` 파일을 읽습니다.
파일이 없으면 실행을 멈춥니다. 빈 파일이 있으면 해당 구간에 정산이 없었다는 뜻입니다.

**세 가지 정책 설정은 결과를 바꿉니다.** `execution_policy`는 처리 순서,
`mark_policy`는 보유 포지션을 평가할 가격, `liquidation_policy`는 유지증거금률을
정합니다. 처음에는 예제 값을 쓰고, 바꾸기 전에 [고급 설정](advanced.md)을 보세요.

**전략 안의 `instruments`의 각 항목은 canonical bare id이거나 완전한 instrument
객체입니다.** `BASE/QUOTE`(spot) 또는 `BASE/QUOTE:QUOTE`(perpetual) 형태의 bare
id는 스스로에서 메타데이터를 유도합니다. 그 외 — canonical하지 않은 id, 1이 아닌
`multiplier`, id의 base와 다른 currency — 는 완전한 객체가 필요합니다. 두 전략이
같은 instrument id를 공유하려면 선언이 정확히 일치해야 합니다. 그리고
`timeframe`은 전략이 선언하며, [데이터 준비](data.md)에서 보듯 **데이터 파일
경로의 일부**가 됩니다.

**거래소가 계약 단위를 정했을 때만 `multiplier`를 쓰세요.** 계약 하나가 기초 자산
몇 단위인지 나타냅니다. 수량의 단위가 달라져도 같은 투자금으로 계산한 거래 금액은
같습니다. 계산법은 [설정, 계좌와 비용](../config-and-account.md)에 있습니다.

**`capital_weight`는 전략이 쓸 수 있는 계좌 자본의 비중입니다.** 예제의
`crossover-perp`는 `0.5`를 씁니다. 여러 전략이 계좌를 공유하며, Ohlryn은 비중의
합이 1이 되도록 자동 조정하지 않습니다.

## 입력 위치

명시한 `workspace.path`는 설정 파일이 있는 폴더를 기준으로 읽습니다. 프로젝트
기본값인 `ohlryn.toml`의 `[paths] strategies`는 `ohlryn.toml`이 있는 폴더가 기준입니다.
Candle data는
`<OHLRYN_ROOT>/data`(로컬 기본값 `~/.local/share/ohlryn/data`)에서 읽으므로 서로 다른
checkout도 한 저장소를 재사용합니다. 이번 실행에서 입력 위치만 바꾸려면 다음과 같이 넘기세요.

```bash
ohlryn backtest --config path/to/config.jsonc \
  --data path/to/candles --workspace path/to/strategies
```

명령줄에서 덮어쓸 수 있는 것은 위 두 위치와 `--output`, `--run-id`,
`--created-at`입니다. 그 밖의 실행 설정은 설정 파일에서 바꾸세요.
그래야 파일을 보고 무엇을 실행했는지 알 수 있습니다.

---
