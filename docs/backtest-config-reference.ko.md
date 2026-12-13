# 백테스트 설정 field 레퍼런스

이 문서는 v1 설정의 각 field에 대해 서로 다른 두 질문에 답합니다.

1. 설정 계약은 어떤 값을 허용하는가?
2. 현재 `ohlryn backtest` runtime이 그 값을 실제로 사용하는가?

두 경계는 같지 않습니다. JSON Schema 검증은 구조가 유효하다는 것만 증명합니다.
열린 object에도 현재 runtime이 거부하는 field가 들어갈 수 있고, 유효한 public spec이
현재 engine이 실행하지 않는 capability를 서술할 수도 있습니다. 작성·검증 방식은
[Backtest Config JSON Schema v1](backtest-config-schema.md), 회계 모델은
[설정, 계좌와 비용](config-and-account.md)을 참고하세요.

이 페이지는 첫 run을 위한 체크리스트가 아니라 조회용 문서입니다. 먼저
[config 가이드](guide/configuration.md)의 기본값으로 실행하고,
[고급 설정](guide/advanced.md)에서 필요한 제어를 고른 뒤 정확한 허용값을 확인할 때
이 문서로 돌아오세요.

## 지원 상태 표기

| 표기 | 의미 |
|---|---|
| **실행 반영** | 현재 event-driven engine이 값을 읽으며 run 결과에 영향을 줄 수 있음 |
| **검증·기록만** | resolved spec 또는 artifact에 검증·보존되지만 현재 engine이 완전히 적용하지 않음 |
| **현재 거부** | public v1 spec으로 표현할 수 있지만 `ohlryn backtest`가 engine 조립 중 중단함 |
| **전략 소유** | engine은 field 형태를 지원하고, 허용 이름이나 동작은 선택한 strategy class가 정의함 |

이 레퍼런스는 현재 계약을 설명할 뿐 schema를 바꾸지 않습니다.

## 작성 표면과 root field

Complete config는 Profile field와 `strategies`를 함께 가집니다. 조합형 run은 Profile
config 하나와 Strategy config 하나 이상을 사용합니다. Strategy config에는
단일 `strategy` payload만 있습니다.

| Field | 필수 | 허용값 | Runtime 지원과 의미 |
|---|---:|---|---|
| `schema_version` | 아니오 | 아무 값 | **무시.** 이전 문서는 `1`을 적었습니다. 읽을 때 받아들이고 새 문서에는 적지 않습니다 |
| `account` | Profile/Complete에서 예 | 닫힌 object | 계좌와 보고 가정. 하위 field는 아래에서 설명합니다 |
| `cost_model` | Profile/Complete에서 예 | 세 component의 object, 각각 스칼라(typed object도 허용) | Commission·slippage·observed funding switch |
| `calendar` | Profile/Complete에서 예 | 5개 ID 중 하나 | session profile 선택 |
| `execution_policy` | Profile/Complete에서 예 | 닫힌 object | candle 내부 event 순서 선택 |
| `mark_policy` | Profile/Complete에서 예 | bare policy 이름 문자열(typed object도 허용) | risk 계산에서 open position을 평가하는 방식 선택 |
| `liquidation_policy` | Profile/Complete에서 예 | bare rate 숫자(typed object도 허용) | maintenance-margin rate 제공 |
| `data` | 아니요 | object; schema에서는 열림 | Runtime은 [Data](#data)에 적힌 field만 허용합니다 |
| `workspace` | 아니요 | object; schema에서는 열림 | Runtime은 [Workspace](#workspace)에 적힌 field만 허용합니다 |
| `strategies` | Complete에서만 예 | strategy payload의 비어 있지 않은 array | 하나의 shared-account run으로 조립되는 전략들 |
| `strategy` | Strategy config에서만 예 | strategy payload 하나 | 호출자가 전달한 문서 순서대로 composed run에 추가됨 |

고정 전략은 `strategies[].instruments`를 선언합니다. 이 배열을 생략한 전략은
`live.instrument_universe`로 로컬 과거 perpetual 봉을 찾습니다. 최상위
`instruments`는 selector가 사용할 registry를 고정하는 선택 항목입니다.
[과거 종목 자동 발견](#historical-instrument-discovery)을 참고하세요.

## 여러 완전한 candle 문서

`ohlryn backtest --config a.json b.json` 또는 반복 `--config`는 공유 계좌 포트폴리오
하나로 합칩니다. 파일별 project/schedule 경로를 먼저 해석하고 전략 순서·ID·weight·
파라미터를 보존합니다. 계좌·기간·정책·workspace 충돌은 거부하며 비용/exchange
차이는 기존 전략별 override로 옮깁니다. `--strategy`는 전체 입력 ID에 적용합니다.
단일 allocation 경로는 유지합니다. [브라우저 흐름과 입력 의미](guide/backtesting.md#여러-설정과-로컬-브라우저-보고서)를 참고하세요.

## Account와 margin

| Field | 필수 | 허용값 | Runtime 지원과 의미 |
|---|---:|---|---|
| `account.settlement_currency` | 예 | 공백이 아닌 문자열 | **실행 반영.** Account·ledger·증거금·equity·손익·비용·report의 기준 통화입니다. 정산 통화가 다른 상품에는 명시적인 방향성 FX route가 필요합니다 |
| `account.initial_cash` | 예 | 유한한 수 `>= 0` | **실행 반영.** 시작 계좌 자본 |
| `account.margin.policy` | 예 | `cash`, `cross`, `isolated` | **실행 반영.** `cash`는 레버리지 1·숏 없음·청산 없음·펀딩 없음으로 실행합니다. 레버리지 1의 롱 전용 전략은 `cash`와 레버리지 1의 `cross`에서 같은 거래를 냅니다 |
| `account.margin.max_leverage` | 아니요 | 유한한 수 `> 0` 또는 `null`; cash는 생략하거나 `1`만 허용 | **선택적 허용 상한으로 실행 반영.** 생략/`null`이면 cross·isolated에는 상한이 없습니다. 유한한 값은 assembly에서 설정/default `custom_leverage`와 비교하고 각 fill에서도 다시 검사하며, strategy leverage를 자동 설정하지 않습니다 |
| `account.margin.short_enabled` | 아니요 | boolean; cash는 생략하거나 `false`만 허용 | **계좌 권한으로 실행 반영.** Cross·isolated에서는 기본 `true`, cash에서는 기본 `false`입니다. Strategy `can_short`는 short candidate 생성을 제한하고 이 계좌 권한은 각 short fill에서 검사하며, 위반하면 ledger 변경 전에 run이 실패합니다 |
| `account.fx_conversion` | 아니요 | `null` 또는 FX object | Python 백테스트 엔진에서 **실행 반영**됩니다. 모든 상품의 정산 통화가 계좌와 같으면 생략할 수 있습니다 |
| `account.fx_conversion.model` | FX object에서 예 | `fixed_rate` 또는 `external_series` | **실행 반영.** 선언한 route에 같은 모드를 적용합니다. 다른 backend는 FX 실행 전 거부합니다 |
| `account.fx_conversion.rates` | FX object에서 예 | 완전한 rate object의 unique array | Account 통화와 다른 모든 instrument settlement currency에 대한 방향성 route가 필요합니다. Runtime은 `series`가 달라도 각 `from_currency` → `to_currency` route가 고유할 것을 추가로 요구합니다 |
| `account.fx_conversion.rates[].from_currency` | rate마다 예 | 공백이 아닌 문자열 | 원천 settlement currency이며 `to_currency`와 달라야 합니다 |
| `account.fx_conversion.rates[].to_currency` | rate마다 예 | 공백이 아닌 문자열 | 목적지/보고 통화 |
| `account.fx_conversion.rates[].rate` | 고정 환율에서 예 | 유한한 양수 | 원통화→기준 통화 배율입니다. 예제는 USD→USDT를 `1.0`으로 선언합니다 |
| `account.fx_conversion.rates[].series` | 시계열에서 예 | 상대 경로 식별자 | `<데이터 디렉터리>/<series>.csv`를 읽습니다. 역방향 route 탐색이나 자동 수집은 하지 않습니다 |
| `account.fx_conversion.rates[].max_age_seconds` | 시계열에서 아니요 | 양의 정수, 기본 `604800` | 발표 시점부터 이 시간을 넘긴 관측치는 stale로 거부합니다 |

시계열 FX CSV는 정확히 `observed_at,available_at,rate` 열을 사용합니다.
시각에는 UTC offset이 있어야 하고, `available_at`은 엄격히 증가하며 관측보다
빠를 수 없습니다. 환율은 유한한 양수여야 합니다. 조회 시점까지 발표된 최신
환율만 사용하고 결측·stale 값은 거부합니다. Candle·FX 파일 바이트는 artifact에
fingerprint로 남깁니다. 상세 기록에는 원통화·기준 통화 금액과 적용 환율·발표
시각을 남깁니다. 고정 환율에는 관측 시각이 없습니다.

정확한 liquidation 동작은 [engine capability 목록](backtest-engine.md)을 참고하세요.

## Instruments

각 전략의 `instruments` 배열은 두 형태를 섞어 쓸 수 있습니다. canonical
`BASE/QUOTE`(spot) 또는 `BASE/QUOTE:QUOTE`(linear perpetual, settlement 접미사는
quote를 반복해야 함) 형태의 **bare id** 문자열은 `currency`·`settlement_currency`·
`type`을 스스로에서 유도하며 `multiplier`는 선언하지 않은 채로 남습니다. 그 문법
밖의 id, 1이 아닌 `multiplier`, id의 base와 다른 `currency`에는 **완전한 객체**가
필요합니다 — 닫혀 있고 `id`·`currency`·`settlement_currency`·`type`이 필수이며
`multiplier`는 선택입니다. Instrument ID는 config·candle 저장소·strategy 배정·run
provenance를 잇는 join key입니다. Engine은 각 전략이 선언한 instrument를 직접
읽으며 그 안에 없는 ID를 거래하려는 run을 거부합니다. 두 전략이 같은 id를
선언하려면 두 선언이 해석하는 메타데이터가 정확히 일치해야 합니다.

| Field | 필수 | 허용값 | Runtime 지원과 의미 |
|---|---:|---|---|
| `instruments[]` (bare 형태) | - | `BASE/QUOTE` 또는 `BASE/QUOTE:QUOTE`와 일치하는 문자열 | **실행 반영.** 아래 완전한 객체를 id 자체에서 유도합니다 |
| `instruments[].id` | 예 (완전한 형태) | 공백이 아닌 문자열; runtime에서 ID가 고유해야 함 | **실행 반영.** Strategy membership과 candle 조회 key |
| `instruments[].currency` | 예 (완전한 형태) | 공백이 아닌 문자열 | **실행 반영.** `mark_policy.policy`가 `underlying_netting`일 때 position을 묶는 선언된 underlying이며 ID에서 추론하지 않습니다 |
| `instruments[].settlement_currency` | 예 (완전한 형태) | 공백이 아닌 문자열 | **실행 반영.** Account 통화와 같거나 명시된 방향성 FX route가 있어야 합니다 |
| `instruments[].type` | 예 (완전한 형태) | `spot`, `perpetual`, `synthetic` | **FX 회계에서 실행 반영.** Spot은 현금으로 보유자산을 매수하고 perpetual은 증거금을 예약하며 손익·funding을 정산합니다. Funding 입력은 여전히 ID의 `:` suffix를 따릅니다 |
| `instruments[].multiplier` | 아니요 | 유한한 수 `> 0` 또는 `null` | **선언 시 실행 반영.** 계약 하나가 나타내는 base 단위 수입니다. Quantity는 계약 수이고 notional은 `price × quantity × multiplier`이며 stake sizing은 quantity를 multiplier로 나눕니다. 생략/`null`이면 선언된 contract convention이 없으며 산술에는 contract size `1`을 사용합니다 |

Tick size, quantity step, minimum quantity, minimum notional은 v1 backtest-config field가
아닙니다. Acquisition metadata 표면과 venue별 범위는
[Market data acquisition](market-data-acquisition.md)에 별도로 설명합니다.

## Costs

Rate는 소수 비율입니다. `0.0006`은 6 bp입니다. 비활성 component도 포함해 세 component를
모두 적어야 합니다. 문서에는 각각 스칼라로 적습니다. `commission`과 `slippage`는 숫자(그
rate의 비례 비용 활성화) 또는 `false`, `funding`은 `true`/`false`입니다. 아래 행은 각
스칼라가 해석되는 typed 객체를 설명하며, 이 객체 형태가 런 산출물에 기록되고 입력으로도
받아들여집니다. [설정·계좌·비용](config-and-account.md)을 참고하세요.

| Field | 필수 | 허용값 | Runtime 지원과 의미 |
|---|---:|---|---|
| `cost_model.commission.enabled` | 예 | boolean | **실행 반영.** 실행된 fill의 commission 활성화 |
| `cost_model.commission.model` | 예 | 활성 시 `proportional`, 비활성 시 `none` | 다른 commission model은 지원하지 않습니다 |
| `cost_model.commission.rate` | 예 | 유한한 signed number; 비활성 시 정확히 `0` | Fill notional의 비율이며 음수는 rebate입니다 |
| `cost_model.slippage.enabled` | 예 | boolean | **실행 반영.** 불리한 execution-price 조정 활성화 |
| `cost_model.slippage.model` | 예 | 활성 시 `proportional`, 비활성 시 `none` | 다른 slippage model은 지원하지 않습니다 |
| `cost_model.slippage.rate` | 예 | 유한한 수 `>= 0`; 비활성 시 정확히 `0` | Execution price에 적용되는 비율이며 음수 slippage는 거부합니다 |
| `cost_model.funding.enabled` | 예 | boolean | **실행 반영.** 참이면 `:`를 포함한 거래 ID의 observed 8-hour funding settlement를 소비합니다. 설정하는 funding model이나 rate는 없습니다 |

계산식은 [Cost kernel](cost-kernel.md), report 부호는
[Report metric meanings](report-metrics.md)을 참고하세요.

## Calendar와 policy

문서에는 `"mark_policy": "position_worst"`, `"liquidation_policy": 0.005`처럼
적습니다. `mark_policy.policy`와 `liquidation_policy.maintenance_margin_rate` 행은 이
스칼라가 해석되어 기록되는 객체 필드를 가리킵니다.

| Field | 필수 | 허용값 | Runtime 지원과 의미 |
|---|---:|---|---|
| `calendar` | 예 | `always_open`, `us_rth`, `nyse_rth`, `cme_globex`, `off_us_rth` | **실행 반영.** 전략의 거래 session입니다. 전략은 이 session과 겹치는 candle만 읽고, 판단과 직접 감시하는 손절·익절은 이 session이 주문을 받을 때만 합니다. 24시간 상품은 그래도 모든 candle에서 평가·펀딩·청산되고, 거래소에 걸어 둔 손절·익절(`live.stop_loss`/`live.take_profit`이 `venue`)은 어느 candle에서나 체결됩니다. 주식은 항상 거래소의 session을 따릅니다. [설정 읽기](trading-calendar.md#설정-읽기) 참고 |
| `session_bars_from` | 아니요 | `timeframe`보다 짧고 뉴욕 시각 09:30·13:00·16:00을 나누는 timeframe(예: `30m`) | **실행 반영.** `nyse_rth`·`1d`인 24시간 상품 전략이 이 봉으로 NYSE 세션마다 일봉을 만들고, 이 봉이 상품을 평가합니다. 원천 봉이 빠진 세션은 봉이 없고 manifest `missing_sessions`에 남습니다. [세션 일봉](trading-calendar.md#세션-일봉과-마감-뒤-체결) 참고. 주식, 다른 timeframe·캘린더는 거부합니다. 라이브도 같은 방식으로 세션 봉을 만듭니다 |
| `after_close_fill` | 아니요 | `next_session_open`(기본값) 또는 `immediate` | **실행 반영.** 세션 마지막 봉의 판단을 다음 세션 개장에 체결할지, 마감 뒤 첫 시장 봉에 체결할지 정합니다. `immediate`는 주식·포트폴리오 목표에서 거부합니다. 라이브도 같은 시각에 판단합니다 |
| `execution_policy.event_order` | 예 | `candle_event_order_v1` | **실행 반영.** 유일하게 지원하는 candle 내부 event 순서 |
| `mark_policy.policy` | 예 | `position_worst` 또는 `underlying_netting` | **실행 반영.** `isolated` margin은 `position_worst`를 요구하며, `cash`도 구조적으로 `position_worst`만 허용합니다 |
| `liquidation_policy.maintenance_margin_rate` | 예 | 유한한 수 `>= 0`, `< 1` | **실행 반영.** `cross`/`isolated`에서는 `> 0`, `cash`에서는 `0`이어야 합니다 |

동작 차이는 [Advanced — policy fields](guide/advanced.md), 정확한 session 정의는
[Trading calendar](trading-calendar.md)을 참고하세요.

## Data

최상위 `data` 블록은 기본 source와 선택적 window를 이름 붙입니다. 전략별로 exchange를 재정의할 수 있습니다. 저장 위치와 market type은 Ohlryn이 유도합니다.

| Field | 필수 | 허용값 | Runtime 지원과 의미 |
|---|---:|---|---|
| `data.exchange` | 실제 실행에서는 예 | 공백이 아닌 문자열 | **실행 반영.** Candle file을 찾는 venue 경로 조각 |
| `data.start` | 아니요 | `Z`로 끝나는 ISO-8601 UTC 문자열 | **실행 반영.** Inclusive run 시작점. 생략하면 런이 읽는 종목 중 가장 이른 첫 캔들입니다. 종목은 자기 첫 캔들부터만 거래합니다 |
| `data.end` | 아니요 | `Z`로 끝나는 ISO-8601 UTC 문자열 | **실행 반영.** Inclusive run 종료점. 생략하면 런의 묶음별 끝 중 가장 늦은 시각입니다. 묶음은 같은 venue·market type·timeframe으로 읽는 종목들이고, 묶음의 끝은 그 안의 상장 중인 종목이 모두 가진 마지막 캔들이라 갱신된 저장소는 최신 캔들까지 돕니다. 묶음의 최신 캔들보다 하루 넘게 먼저 끝난 종목은 상장폐지로 보고 묶음을 줄이지 않습니다. 런이 끝나기 전에 캔들이 끝난 종목은 다시 진입하지 않습니다. 주식과 FX 환산이 없고 모든 전략이 종목의 캘린더를 쓰는 런에서는 열린 포지션도 마지막 가격으로 청산합니다. `start`보다 뒤여야 합니다 |
| `data.sources` | 아니요 | `bars`·`splits`·`dividends`별 소문자 원천 이름, 종목별 재지정은 `symbols` | **실행 반영.** 주식의 main 출처. 있으면 출처별 층을 합친 view를 읽고 manifest `input_sources`에 기록합니다. [출처별 저장](guide/data.md#출처별-저장과-하나로-합친-읽기) |

`strategies[].data.exchange`가 있으면 해당 전략의 candle venue로 사용하고,
없으면 최상위 `data.exchange`를 상속합니다. 같은 run의 동일 instrument ID가
서로 다른 source를 가리키면 거부합니다. `us`는 stock 파일 구조, 다른 값은
crypto 파일 구조를 사용합니다. 혼합 source run에서 primary candle 파일이 없으면
실제 해석한 경로와 함께 거부합니다. source가 하나든 여럿이든 기간을 적지 않은
런은 그 전체를 돌므로, 늦게 상장된 종목을 읽는 전략이 다른 전략의 이력을
자르지 않습니다.

Live loader와 오프라인 `live doctor`도 같은 전략 override를 검증하고 수용하며,
resolved run manifest의 전략 항목에도 동일한 검증을 적용합니다. `data`는 공백이
아닌 `exchange` 문자열 하나만 담아야 합니다. 빈 object, null, 잘못된 타입이나
추가 필드는 거부하고 문자열 양끝 공백은 제거합니다. Live에서는 historical
metadata로 보존하며 모든 전략이 root candle store와 단일 `venue` feed/order
connector를 공유합니다. 예를 들어 root `data.exchange: binance`에 WFA만
`data.exchange: bybit`를 선언하면 Grid의 historical source는 Binance이고 WFA
backtest는 Bybit candle을 읽습니다. 별도 live feed나 store를 만들지는 않습니다.
Historical exchange metadata는 live release fingerprint와 verified-run 설정 비교
대상에 포함되지 않습니다. Manifest 선언을 검증하지만 live feed의 원천을 입증하는
것은 아닙니다.

CLI 런은 `<OHLRYN_ROOT>/data`에서 Candle을 읽습니다. 로컬 기본값은
`~/.local/share/ohlryn/data`이고 한 번의 실행은 `--data`로 덮어쓸 수 있습니다.
`exchange`가 `us`이면 `stock`, 그 외에는 `crypto` market type을 유도합니다.
작성된 `dir`와 `market_type` field는 거절합니다.

설정 timeframe은 resample하지 않습니다. 일치하는 저장 frame이 있어야 합니다.
[데이터 준비](guide/data.md)를 참고하세요.

주식 일봉의 원본 date는 거래 세션을 가리킵니다. 실제 장 시작은 체결 가능한
timestamp이며 종가는 NYSE의 실제 종료 시점(조기 폐장·DST 포함)에 available-at이
됩니다. 종가 신호는 다음 거래 가능 세션 시가에 체결됩니다. 장 종료 시 확정된
종가는 마지막 평가 가격을 갱신하지만 그 시점에 새 체결을 만들지 않습니다.
이미 제출된 보호 주문은 전략의 거래 달력이 닫혀도 상품 시장 달력을 따릅니다.
일봉의 하루 범위에서만 보호 주문 발동을 확인할 수 있다면 다음 거래 가능
세션 시가에 시장가로 청산합니다. 일봉만으로 장중 실제 체결 시점은 복원하지
않습니다.

[혼합 source 예제](https://github.com/ohlryn/ohlryn/blob/main/examples/mixed-source-backtest/README.md)는 Binance+US와
Bybit+US 설정, 합성 candle, 명시적인 USD→USDT 1:1 환율을 포함합니다. 주식
휴장 중에도 crypto 레그가 진행됩니다. `ohlryn doctor --config ... --data ...`로
실행 전 유효 source와 FX route를 확인할 수 있습니다.

## Workspace

Schema는 `workspace`도 열어 두지만 runtime은 아래 두 field만 허용합니다.

| Field | 필수 | 허용값 | Runtime 지원과 의미 |
|---|---:|---|---|
| `workspace.source` | 아니요 | `external`만 | **실행 반영.** 기본값은 유일하게 지원하는 strategy source인 `external`입니다 |
| `workspace.path` | 아니요 | 공백이 아닌 path 문자열 | **실행 반영.** Workspace root이며 기본값은 가까운 `ohlryn.toml`의 `[paths] strategies`, 없으면 config 디렉터리입니다. `--workspace`가 덮어씁니다 |

선택한 class는 `workspace/strategies/` 아래 physical Python module 또는 regular package에서
import할 수 있어야 합니다. [Strategy loader contract](strategy-loader.md)를 참고하세요.

## Strategy payload

JSON Schema는 조합 호환성을 위해 strategy payload를 열어 둡니다. 현재 runtime은 그렇지
않습니다. 아래 field만 허용하며 알 수 없는 field를 조용히 무시하지 않고 거부합니다.

| Field | 필수 | 허용값 | Runtime 지원과 의미 |
|---|---:|---|---|
| `id` | 예 | 공백이 아닌 문자열; resolved run에서 ID가 고유해야 함 | **실행 반영.** Allocation·position·cache·artifact·schedule에 쓰는 안정적인 strategy instance 식별자입니다. Resolved-spec preflight가 strategy loading이나 candle I/O 전에 중복을 거부하며 artifact 검증도 방어 검사를 유지합니다 |
| `class_name` | 예 | 공백이 아닌 문자열 | **실행 반영.** Workspace에서 선택할 정확한 `IStrategy` subclass |
| `instruments` | 고정 cohort | 비어 있지 않은 array. 각 항목은 canonical bare id 문자열이거나 완전한 instrument 객체([Instruments](#instruments) 참고); 중복 id 불가 | **실행 반영.** 이 strategy instance가 거래하는 instrument |
| `data` | 아니요 | 공백이 아닌 `exchange` 문자열 하나만 담은 object | **실행 반영.** 이 전략의 candle source를 재정의하며 생략 시 최상위 `data.exchange`를 상속합니다 |
| `signal_inputs` | 아니요 | `{kind: "candles", exchange, source, delivery: "closed", timeframe: "1d", calendar: "nyse_rth", symbols}` 배열 또는  `{id, exchange, market_type, symbol, timeframe, required_history_bars}` | **실행 반영.** 다른 시장 저장소에서 읽고 거래하지 않는 종목의 마감 봉. `series`와 `live` 전달은 거부합니다. [신호 입력](guide/data.md#신호-입력-거래소가-시세를-주지-않는-데이터로-판단하기) |
| `timeframe` | 예 | 양의 정수와 `m`, `h`, `d` 중 하나의 조합, 최대 `7d` | **실행 반영.** 배정된 각 instrument에서 요청할 candle frame |
| `strategy_params` | 아니요 | object 또는 `null`; 생략/`null`이면 class default 사용 | **전략 소유.** 이름은 callable이 아닌 public class attribute여야 하고 값은 default의 넓은 타입과 맞아야 합니다 |
| `pair_params` | 아니요 | 이 strategy의 instrument ID를 key로 하고 각 값이 object인 object 또는 `null` | **전략 소유.** `strategy_params`와 같은 규칙으로 검사하는 instrument별 override이며 생략/`null`이면 없습니다 |
| `capital_weight` | 아니요 | 유한한 수 `> 0`; 기본값 `1.0` | **실행 반영.** Shared account capital 중 이 strategy가 쓸 수 있는 몫. Weight는 normalize하지 않습니다 |
| `parameter_schedule` | 아니요 | 정확한 window object의 array 또는 `null` | **실행 반영.** 정렬되고 겹치지 않는 interval에 선언된 parameter 변경을 적용하며 생략/`null`이면 없습니다 |
| `parameter_schedule[].start` | window마다 예 | ISO-8601 instant | Start-inclusive bound |
| `parameter_schedule[].end` | window마다 예 | `start`보다 뒤인 ISO-8601 instant | End-exclusive bound |
| `parameter_schedule[].params` | window마다 예 | object | **전략 소유.** 이름이 선언되어야 하며 contract가 있으면 schedulable이고 선언된 kind와 맞아야 합니다 |

Parameter 타입 추론, gap 동작, indicator 재계산은
[Parameter schedules](guide/parameter-schedule.md)을 참고하세요. `can_short`,
`custom_leverage` 같은 strategy class attribute는 code-level strategy 계약입니다.
Class가 `strategy_params`로 노출하지 않는 한 추가 root config field가 아닙니다. 실행
전에 읽는 이력은 여기에 속하지 않습니다. 그것은 `required_history_bars`이며, 퇴역한
`warmup_bars` 속성을 아직 선언한 class는 거부됩니다.

## Historical instrument discovery

기존 selector 문법을 그대로 사용합니다:

```json
"live": {
  "instrument_universe": {
    "source": "exchange", "quote": "USDT", "contract": "perpetual",
    "status": "trading", "refresh_interval_seconds": 300
  }
}
```

전략과 최상위 `instruments` 배열을 생략하면 후보를 자동 구성합니다.
`live.instrument_universe.asset_classes`는 선택 항목이며 기본값은 `["crypto"]`입니다.
허용값은 `crypto`, `equity`, `commodity`이며 비어 있지 않은 모든 조합을 지원합니다.
equity만 또는 commodity만 선택할 수도 있습니다. 배열은 중복 없는 정확한 문자열로
구성해야 합니다. 빈 배열·null·문자열·bool·중복·unknown 값은 config 오류입니다.
배열 순서는 선정 결과를 바꾸지 않습니다. 별도 자산군 CLI flag는 없습니다.
예를 들어 selector 값은 다음과 같습니다.

```json
{
  "source": "exchange", "quote": "USDT", "contract": "perpetual",
  "status": "trading", "refresh_interval_seconds": 300,
  "asset_classes": ["crypto", "equity", "commodity"]
}
```

Binance의 `contract: perpetual`은 perpetual family를 뜻합니다. `PERPETUAL`의
COIN/INDEX 상품은 crypto, `TRADIFI_PERPETUAL`의 EQUITY·HK_EQUITY·KR_EQUITY·CN_EQUITY·
PREMARKET(ETF/pre-IPO 포함)은 equity, COMMODITY는 commodity입니다. FX·지원되지 않는
TradFi subtype·만기 계약은 지원하는 모든 조합에서 제외합니다. 불명확한 crypto
metadata는 미분류로 남깁니다. PAXG/XAUT 계열 token은 거래소의 crypto 분류를 유지하며
commodity opt-in이 이 token을 재분류하지 않습니다. Historical은 보존한 상품 증거를
사용하며 현재 TRADING 목록과 교집합을 취하지 않습니다. Live는 여전히 TRADING을
요구합니다. 명시적 historical instruments는 고정 cohort를 유지합니다.

source는 전략의 `data.exchange` 또는 최상위 `data.exchange`입니다.
실제 data root의 `<exchange>/futures/`에서
`BASE_QUOTE_QUOTE-<주 timeframe>-futures.feather` 형태의 candle 파일을
결정적으로 찾습니다. funding·spot·다른 source/timeframe·봉이 아닌 파일은
제외합니다. [보존한 종목 분류](guide/data.md#과거-종목-분류-준비)가 필요하며
미분류 후보는 실행을 멈춥니다. 정책에 포함하지 않은 자산군은 timeframe 검사 전에 제외하고 선택한 후보에는
선언한 informative timeframe의 봉도 있어야 하며, 필요한 입력이
없거나 settlement metadata가 모호하면 selector 필드와 경로를 포함한 오류로
거부합니다. 다운로드나 거래소 API 호출은 하지 않습니다.

`status: trading`은 라이브 selector의 기존 문법이며 백테스트에서는 과거
상장폐지 종목도 남깁니다. 파일 존재는 후보 identity일 뿐 미래 가격·거래량
필터가 아닙니다. 실제 거래 가능 시점은 기존 봉 가시성·listing/history 규칙이
정합니다. `--data`는 발견 전에 적용하고 생략 시 기존 project/Ohlryn local root를
씁니다. 여러 config의 root 충돌 검사와 파일별 workspace·schedule 상대 경로를
보존합니다. 각 전략의 source와 timeframe을 따로 해석하므로 후보가 섞이지
않습니다. 최상위 registry를 명시하면 selector cohort를 고정하며, 전략의 고정
배열은 live selector가 함께 있어도 자동 확장하지 않습니다.

manifest의 `spec.instruments`에 실제 registry가 남고 `spec.universe_membership`에
파일별 selector membership을 고정합니다. `spec.universe_sources`에는
전략별 membership과 발견한 파일 경로, 분류 snapshot hash와 제외 후보가 남습니다. receipt는 effective spec
fingerprint에 포함되고 기존 candle·보조 series fingerprint가 실제 사용 데이터를
증명합니다. 저장된 후보가 window와 warmup 안에 봉이 없으면 기간·종목·timeframe을
포함한 빈 입력 fingerprint로 증명하고 registry에는 유지합니다. 누락 파일과는
구별하며 가격 봉을 만들어 넣지 않습니다. 캐시에 새 파일이 늘어나면 다음 실행의 cohort·receipt·결과가 바뀔
수 있습니다. 재현하려면 manifest와 데이터를 보관하거나 같은 종목을 명시합니다.
loader와 실행에는 같은 `data_dir`를 전달해야 하며 다른 root는 실행 전에
거부합니다. 파일명으로 base·quote settlement·perpetual type을 유도하고 non-unit
multiplier는 추정하지 않습니다. 특수 metadata는 명시적 객체/registry로 고정합니다.

checkout에서 실행 가능한 작은 예시:

```sh
ohlryn backtest --config examples/guide-walkthrough/dynamic-universe.jsonc \
  --data examples/guide-walkthrough/data --output /tmp/ohlryn-dynamic --no-report
# Add --engine rust after building/installing examples/rust-provider/strategies.
```

횡단면 전략 설정도 긴 종목 배열을 위 selector로 바꾸고 class·parameters·이력·
비용을 유지하면 됩니다. Python에서는 `load_backtest_spec`, `load_backtest_spec_file`,
`load_backtest_spec_files`와 `run_backtest`/`build_engine`에 같은 `data_dir`를 전달합니다.

구현 기준은 Ohlryn `0cb314afc6723a957d596211b6ec07219458e163`(2026-10-07)입니다.
백테스트 발견은 candle 파일과 보존한 종목 분류를 사용합니다. 배포된 reference는 다시 발견하지
않고 후보가 해석한 membership을 읽습니다(`application/reference/producer.py::candidate_cohort`). 엔진 계약 검증은
`tests/test_historical_universe.py`, 컴파일한 Python/Rust CLI parity는
`tests/test_rust_provider_example.py`의 selector-only 항목이 소유합니다. 두 backend
모두 같은 명시 cohort의 거래·equity·비용과 일치합니다. 매매 규칙 tests와 consumer
pin은 변경하지 않습니다.
