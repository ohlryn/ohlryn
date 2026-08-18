# 설정·계좌·비용

해석된 설정 하나가 진술하는 것: 어느 통화로 정산하는 계좌인지, 무엇을 거래할 수 있는지, 거래에 무엇이 드는지, 시장이 언제 열려 있는지.

`ohlryn.backtest.ledger`가 정산 통화가 하나인 canonical 현금 계좌 원장을
소유합니다 — 가산적 현금 이동, 포지션 생애주기, 실현/미실현 손익, 결정적
체결/거래/자본 이벤트. 엔진은 모든 체결과 자본 관측에서 이것을 소비하며,
캔들별 단계를 `candle_event_order_v1` 실행 정책으로 해석합니다. 여기에는 역사적
gap 의미를 가진 선언형 손절/익절 단계 청산이 포함됩니다. cash와 isolated 마진이
지원되고(isolated는 리스크 커널의 청산 판정을 강제 청산으로 적용합니다),
관측 funding 정산은 isolated와 cross 마진에서 누적됩니다. cross
breach는 자본을 0으로 지우고 종단 zero equity 행을 기록하며 런을 멈춥니다.
cash 마진에서의 funding, 숏, 혼합 정산 통화는 실행 전에 빠르게 실패합니다.

`ohlryn.backtest.spec`이 외부 workspace 백테스트를 위한 공개 run-spec 도메인
계약을 소유합니다. `ohlryn.config`는 JSONC 파서/컴포저 파사드입니다 — 주석과
trailing comma가 있는 quoted-key JSON을 받아, Complete config 하나 또는 Profile
config에 순서 있는 Strategy config 파일 하나 이상을 더한 것을 불변
`BacktestSpec`으로 해석합니다. 기존의 `ohlryn.config` import는 계속 호환되며
`ohlryn.backtest.spec`의 정확한 canonical 타입 객체를 재수출합니다.

현재 스키마는 `schema_version: 1`입니다. Profile config가 account, instrument
registry, cost model, calendar, execution policy, mark policy, liquidation
policy, data, workspace 입력을 소유합니다. Strategy config 파일은 `strategy`
페이로드 하나만 소유하며, strategy config 파일에 있는 profile 소유 필드는 알 수
없는 top-level 필드로 거부됩니다.

account·instrument·cost·calendar 입력은 필수이고 불변 공개 타입으로
해석됩니다. 암묵적인 계좌 통화도, 마진 별칭도, 비용 기본값도, `USD == USDT`
동치도 없습니다. 계좌의 단일 `settlement_currency`는 그 런의 리포트 통화이기도
합니다.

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
  "schema_version": 1,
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
  "instruments": [
    {
      "id": "BTC-USD",
      "currency": "BTC",
      "settlement_currency": "USD",
      "type": "perpetual",
      "multiplier": 1,
    },
  ],
  "cost_model": {
    "commission": {"enabled": true, "model": "proportional", "rate": 0.0004},
    "slippage": {"enabled": true, "model": "proportional", "rate": 0.0002},
    "funding": {"enabled": false},
  },
  "calendar": "always_open",
  "execution_policy": {
    "event_order": "candle_event_order_v1",
  },
  "mark_policy": {
    "policy": "position_worst",
  },
  "liquidation_policy": {
    "maintenance_margin_rate": 0,
  },
  "strategies": [
    {"id": "demo", "instrument_ids": ["BTC-USD"]},
  ],
}
```

전략 페이로드가 `instrument_ids`를 진술하면, 그것은 profile 등록부에 존재하는
유일하고 비어 있지 않은 ID의 배열이어야 합니다. 기존 공개 계약이 거기서 종목
소유를 진술하지 않는 전략과의 호환을 위해 이 필드는 선택으로 남습니다. 실행
가능한 `BacktestSpec`은 전략 하나와 종목 하나를 최소로 요구합니다.

해석된 값은 문자열 객체 키를 가진 JSON 호환 타입을 씁니다. 정수는 JSONC와 직접
생성자 양쪽에서 10진수 512자리로 제한됩니다. 이 자원 한계는 도메인 규모의 금액과
정밀도 입력보다 훨씬 크면서, 적대적인 정수 리터럴에서 파서나 지문이 실패하는
것을 막습니다. 중복된 JSONC 객체 키는 모든 깊이에서 거부되고, 직접 생성자
컨테이너는 비순환이어야 합니다. 컨테이너 중첩은 64로 제한됩니다 — 루트 매핑·
리스트·튜플이 깊이 1이고, 중첩된 컨테이너마다 1이 더해지며, 스칼라 값은 깊이를
더하지 않습니다.

요율은 베이시스 포인트가 아니라 소수입니다. 음의 수수료는 리베이트를 뜻하고
슬리피지는 음수일 수 없습니다. 활성 수수료와 슬리피지는
`model: "proportional"`만 지원합니다. Funding에는 설정된 model이나 rate가
없습니다. `enabled: true`면 perpetual의 관측 8시간 정산 시리즈를 소비하며, 양의
요율은 롱이 지불하고 숏이 수취하고 음의 요율은 그 방향을 뒤집습니다. 비용이 0인
런은 수수료와 슬리피지를 `enabled: false`, `model: "none"`, `rate: 0`으로,
funding을 `enabled: false`로 진술합니다.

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
