---
title: "계좌와 비용 설정"
section: "설정과 데이터 규격"
purpose: "시작 자금과 계좌 조건, 비용 가정이 실행에 어떻게 반영되는지 확인합니다."
---

# 설정·계좌·비용

해석된 설정 하나가 진술하는 것: 어느 통화로 정산하는 계좌인지, 무엇을 거래할 수 있는지, 거래에 무엇이 드는지, 시장이 언제 열려 있는지.

`ohlryn.backtest.ledger`가 정산 통화가 하나인 canonical 현금 계좌 원장을
소유합니다 — 가산적 현금 이동, 포지션 생애주기, 실현/미실현 손익, 결정적
체결/거래/자본 이벤트. 엔진은 모든 체결과 자본 관측에서 이것을 소비하며,
캔들별 단계를 `candle_event_order_v1` 실행 정책으로 해석합니다. 여기에는 역사적
gap 의미를 가진 선언형 손절/익절 단계 청산이 포함됩니다. isolated와 cross 마진이
지원되고(isolated는 청산 판정을 강제 청산으로 적용합니다),
관측 funding 정산은 isolated와 cross 마진에서 누적됩니다. cross
breach는 자본을 0으로 지우고 종단 zero equity 행을 기록하며 런을 멈춥니다.
cash 마진과 혼합 정산 통화는 실행 전에 빠르게 실패합니다.

`ohlryn.backtest.spec`이 외부 workspace 백테스트를 위한 공개 run-spec 도메인
계약을 소유합니다. `ohlryn.config`는 JSONC 파서/컴포저 파사드입니다 — 주석과
trailing comma가 있는 quoted-key JSON을 받아, Complete config 하나 또는 Profile
config에 순서 있는 Strategy config 파일 하나 이상을 더한 것을 불변
`BacktestSpec`으로 해석합니다. 기존의 `ohlryn.config` import는 계속 호환되며
`ohlryn.backtest.spec`의 정확한 canonical 타입 객체를 재수출합니다.

문서는 형식 버전을 적지 않습니다. `schema_version: 1`을 적은 이전 문서도 그 필드를
무시한 채 똑같이 읽힙니다. Profile config가 account, cost model,
execution policy, mark policy, liquidation policy, data, workspace 입력을
소유합니다. instrument registry와 calendar는 소유하지 않습니다 — 각 전략이 자신이
거래하는 종목과 자기 `calendar`(기본값 `always_open`)를 직접 선언하며, 런 수준의
`calendar`는 거부됩니다. Strategy config 파일은 `strategy` 페이로드
하나만 소유하며, strategy config 파일에 있는 profile 소유 필드는 알 수 없는
top-level 필드로 거부됩니다.

Field별 허용값과 현재 runtime이 실행하는 더 좁은 범위는
[backtest config field reference](backtest-config-reference.md)를 참고하세요.

account·instrument·cost 입력은 필수이고 불변 공개 타입으로 해석됩니다. 각
전략의 calendar는 기본값이 `always_open`입니다. 암묵적인 계좌 통화도, 마진 별칭도, 비용 기본값도, `USD == USDT`
동치도 없습니다. 계좌의 단일 `settlement_currency`는 그 런의 리포트 통화이기도
합니다.

아래 예제는 public spec의 전체 형태를 보여줍니다. `cash` margin과 FX conversion을
모두 선언하므로 현재 event engine에서는 실행할 수 없습니다. 유효한 선언과 실행 가능한
선언의 차이는 [field reference](backtest-config-reference.md)를 참고하세요.

cross·isolated 런에서 `max_leverage`는 모든 포지션에 적용하는 값이 아니라 계좌 권한
상한입니다. 각 전략은 여전히 자체 `custom_leverage`를 요청합니다. 엔진은 entry fill마다
전략 인스턴스의 현재 값을 검사하므로 런타임 재할당으로 계좌 상한을 넘을 수 없습니다.
`short_enabled`도 같은 경계에서 검사합니다. 이것은 전략의 `can_short`와
독립적입니다. 전략 플래그는 전략이 숏을 낼 수 있다는 뜻이고, 계좌 플래그는 그 체결을
허용한다는 뜻입니다. 어느 권한이든 위반하면 ledger 변경 전에 런이 실패하며, 건너뛴
entry나 성공 artifact로 기록되지 않습니다.

`margin`에서는 `policy`만 필수입니다. cross·isolated 계좌는 계좌 수준 leverage
상한이 없고 숏 체결을 허용하는 상태가 기본입니다. 계좌 guardrail이 필요할 때만
`max_leverage`를 추가하거나 `short_enabled`를 `false`로 설정합니다. cash 정책은
그 자체로 1배·롱 전용입니다.

```jsonc
{
  "account": {
    "settlement_currency": "USDT",
    "initial_cash": 10000,
    "margin": {"policy": "cash"}, // cash | cross | isolated
    // Required only when an instrument settles in another currency.
    "fx_conversion": {
      "model": "external_series",
      "rates": [
        {
          "from_currency": "USD",
          "to_currency": "USDT",
          "series": "fx/usd-usdt",
        },
      ],
    },
  },
  "cost_model": {
    "commission": 0.0004,
    "slippage": 0.0002,
    "funding": false,
  },
  "execution_policy": {
    "event_order": "candle_event_order_v1",
  },
  "mark_policy": "position_worst",
  "liquidation_policy": 0,
  "strategies": [
    {
      "id": "demo",
      "calendar": "always_open",
      "instruments": [
        {
          "id": "BTC-USD",
          "currency": "BTC",
          "settlement_currency": "USD",
          "type": "perpetual",
          "multiplier": 1,
        },
      ],
    },
  ],
}
```

전략의 `instruments` 배열 항목은 canonical `BASE/QUOTE`(spot) 또는
`BASE/QUOTE:QUOTE`(linear perpetual) 형태의 bare id 문자열(currency·
settlement_currency·type을 id 자체에서 유도)이거나, 그 문법 밖의 id(여기 `BTC-USD`
처럼)나 1이 아닌 `multiplier`를 위한 위와 같은 완전한 객체입니다. 비어 있지
않은 배열이어야 하고 중복 ID를 가질 수 없습니다. 두 전략이 같은 종목 id를
선언할 수 있지만, 두 선언이 해석하는 메타데이터가 정확히 일치할 때만
허용됩니다. 실행 가능한 `BacktestSpec`은 어느 전략에서든 종목 하나가 선언되어
있기를 최소로 요구합니다.

## 종목 선언이 결정하는 것

종목은 실행이 적어만 두고 무시하는 provenance가 아닙니다. 엔진이
직접 읽으며, 거래하라고 받은 종목의 metadata를 지어내지 않습니다. 거래하는
종목이 선언에 없는 실행은 캔들을 걷기 전에 거부됩니다.

**`multiplier`는 선택값이며, 부재는 1이 아닙니다.** 지원하는 어느 venue도 contract
multiplier를 발행하지 않으므로, 이를 필수로 두면 모든 문서가 들은 적 없는 계약 관례를
주장하게 됩니다. 선언하지 않은 종목은 자기 base asset 단위로 셉니다. 대신 `1`을 적으면
"이 종목의 한 계약이 base 단위 하나"라고 문서가 진술한 것과 구별할 수 없게 되는데, 이는
venue metadata 수집이 지키는 것과 같은 구분입니다.

**선언한 경우 `multiplier`는 한 계약이 나타내는 base 단위 수입니다.** 수량은 체결·포지션·
거래 데이터셋 어디서나 계약 수로 셉니다. 따라서 모든 notional은
`price * quantity * multiplier`이고, 이 하나의 정의가 수수료·슬리피지·실현/미실현
손익·포지션 증거금·유지 증거금·funding까지 그대로 이어집니다.

크기 산정은 stake 기준입니다. 전략이 투입할 quote 통화 증거금을 진술하므로
`quantity = stake * leverage / (price * multiplier)`입니다. 그 귀결은 반대로
기대하기 쉬우니 분명히 적습니다 — **multiplier는 수량을 세는 단위를 바꿀 뿐
금액을 바꾸지 않습니다.** 같은 stake는 2배 계약에서 절반의 계약 수를 같은
notional로 사고, 같은 수수료를 내고, 같은 손익을 실현합니다. 달라지는 것은
이 런타임이 지어낸 단위가 아니라 거래소 자신의 계약 단위로 수량이 표현된다는
점입니다.

**`currency`는 기초자산입니다.** `underlying_netting`에서 어떤 포지션끼리
상계되는지를 종목 ID의 접두사가 아니라 이 값이 결정합니다. 따라서 두 다리의
이름이 다른 헤지도 정상적으로 상계됩니다.

**`settlement_currency`는 계좌의 통화여야 합니다.** 이 런타임은 통화를 전혀
변환하지 않으므로, 다른 통화로 정산하는 종목은 FX route를 요구하고 런타임은
그 실행을 거부합니다. 경계를 넘지 않고 보존합니다.

**`type`은 기록될 뿐 실행에 쓰이지 않습니다.** 실행에서 이 값으로 분기하는 곳은
없습니다. funding 발생 여부는 종목 ID의 정산 통화 접미사가, candle layout은
`data.exchange`에서 유도합니다(`us`는 stock, 그 외은 crypto). vocabulary는 `spot`·`perpetual`·`synthetic`으로
닫혀 있어 기록이 실행 간에 비교 가능합니다 — 열린 문자열이라면 한 문서는
`perpetual`, 다음 문서는 `perp`라 적어도 무엇도 이견을 낼 수 없습니다.

해석된 값은 문자열 객체 키를 가진 JSON 호환 타입을 씁니다. 정수는 JSONC와 직접
생성자 양쪽에서 10진수 512자리로 제한됩니다. 이 자원 한계는 도메인 규모의 금액과
정밀도 입력보다 훨씬 크면서, 적대적인 정수 리터럴에서 파서나 지문이 실패하는
것을 막습니다. 중복된 JSONC 객체 키는 모든 깊이에서 거부되고, 직접 생성자
컨테이너는 비순환이어야 합니다. 컨테이너 중첩은 64로 제한됩니다 — 루트 매핑·
리스트·튜플이 깊이 1이고, 중첩된 컨테이너마다 1이 더해지며, 스칼라 값은 깊이를
더하지 않습니다.

요율은 베이시스 포인트가 아니라 소수입니다. `commission`과 `slippage`는 숫자로
적으면 그 rate의 비례 비용이 활성화되고(`"commission": 0.0004`), `false`로 적으면
비활성화됩니다. 음의 수수료는 리베이트를 뜻하고 슬리피지는 음수일 수 없습니다.
`funding`은 `true` 또는 `false`로 적으며 설정하는 model이나 rate가 없습니다.
`true`면 perpetual의 관측 8시간 정산 시리즈를 소비하며, 양의 요율은 롱이 지불하고
숏이 수취하고 음의 요율은 그 방향을 뒤집습니다. 비용이 0인 런은
`"commission": false`, `"slippage": false`, `"funding": false`로 적습니다.
`mark_policy`는 bare policy 이름(`"position_worst"`), `liquidation_policy`는 bare
maintenance-margin-rate 숫자(`0`)로 적습니다.

**기록되는 객체 형태.** 엔진은 이 값들을 각각 typed 객체로 해석하며, 런 산출물 —
manifest의 `spec`과 spec 지문 — 에 기록하고, 기록된 런을 설정과 대조할 때 다시
읽는 것도 이 객체 형태입니다. 위 예제는 다음으로 해석됩니다.

```jsonc
{
  "cost_model": {
    "commission": {"enabled": true, "model": "proportional", "rate": 0.0004},
    "slippage": {"enabled": true, "model": "proportional", "rate": 0.0002},
    "funding": {"enabled": false},
  },
  "mark_policy": {"policy": "position_worst"},
  "liquidation_policy": {"maintenance_margin_rate": 0},
}
```

비활성 commission이나 slippage는 `{"enabled": false, "model": "none", "rate": 0}`로
기록되며, 활성 model은 `proportional` 하나뿐입니다. 객체 형태도 입력으로 받아들이고
동일한 값과 지문으로 해석되므로 한 문서에서 두 형태를 섞어 쓸 수 있지만, 새 문서는
스칼라 형태로 씁니다.

지원되는 FX 변환 모델은 `external_series` 하나뿐입니다. 혼합 정산 통화마다
`from_currency` → 리포트 `to_currency`의 정확한 방향 경로가 필요합니다. 역방향
경로와 통화 별칭은 추론하지 않습니다.

`TradingCalendarSpec`은 canonical한 주문 가능성 프로필 하나를 식별합니다. 공개
런타임은 `always_open`·`us_rth`·`nyse_rth`·`cme_globex`·`off_us_rth`를
지원하며, DST를 아는 다음 개장과 별도의 캔들 구간 필터링을 포함합니다.
config에는 이 ID 하나만 씁니다. registry가 kind·version·timezone을 해석하고,
run manifest는 해석된 네 필드를 모두 기록합니다. `nyse_rth`는 라이브러리 기반
NYSE 휴장·조기 종료 세션 경계를 더하고, `us_rth`는
평일 기준으로 남습니다. 캔들은 로드 시점에 선언된 프로필로 걸러지며, 구간이
주문 가능한 순간과 겹치는 봉을 전부 남기므로 세션 판단이 실행 루프에 들어가는
일이 없습니다. 커스텀 provider, 커스텀 조기 종료 override, 재집계 동작은
미지원으로 남습니다. [trading calendar 런타임 계약](trading-calendar.md)을
보세요. 공개 spec은 외부 FX 입력을 진술할 수 있지만 어떤 런타임도 그것을 적용하지
않으므로, 그것을 진술한 런은 그것 없이 도는 대신 거부됩니다. 비례 비용 적용은
시장 진입과 청산 체결에서 소유되며, 다음 캔들 시가 외의 실행 타이밍은 미지원으로
남습니다.
