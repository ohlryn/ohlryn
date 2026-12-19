---
title: "봇과 거래소 설정"
section: "실거래와 운영"
purpose: "계좌와 정산 통화를 정하고 인증 정보와 과거 시세를 연결합니다."
---

# 봇과 거래소 설정

## 봇 설정 파일

봇 설정 파일 하나에 실행 환경과 전략 목록(`strategies[]`)을 적습니다.
아래 경로는 `examples/live-walkthrough/bot.jsonc`가 있는 폴더를 기준으로 합니다.
예제는 주문을 끈 상태로 오프라인에서 실행됩니다.

```jsonc
{
  "workspace": {"source": "external", "path": "workspace"},
  "account": {
    "settlement_currency": "USDT", "initial_cash": 10000,
    "margin": {"policy": "cross", "max_leverage": 1, "short_enabled": false}
  },
  "venue": {
    "exchange": "demo", "market": "futures", "position_mode": "one-way",
    "connector": "demo_venue:make_connector",
    "credentials": {
      "api_key_env": "OHLRYN_DEMO_API_KEY",
      "secret_key_env": "OHLRYN_DEMO_SECRET_KEY"
    }
  },
  "execution_policy": {"event_order": "candle_event_order_v1"},
  "cost_model": {
    "commission": 0.0005,
    "slippage": false,
    "funding": false
  },
  "mark_policy": "position_worst",
  "liquidation_policy": 0.005,
  "data": {"exchange": "demo"},
  "runtime": {"directory": "runtime", "account_audit_interval_seconds": 1, "orders": "disabled", "safety": {}},
  "strategies": [{
    "id": "demo-momentum", "class_name": "MomentumStrategy",
    "instruments": ["BTC/USDT:USDT"], "calendar": "always_open",
    "timeframe": "1h",
    "required_history_bars": 200,
    "informative_timeframes": [],
    "strategy_params": {"lookback": 20, "stake_amount": 100.0},
    "capital_weight": 1.0
  }]
}
```

## 정산 통화 선택

봇 하나의 정산 통화는 `account.settlement_currency`로 정합니다. Binance와
Bybit 무기한 선물에서 USDC로 운용하려면 이 값을 `"USDC"`로 두고
`instruments`에 `"BTC/USDC:USDC"`처럼 같은 통화의 종목을 적습니다.
거래소에서 종목을 자동으로 고르는 전략은 `live.instrument_universe.quote`도
`"USDC"`로 맞춥니다. 주문 크기는 선택한 통화의 지갑 잔고에 전략별
`capital_weight`를 적용해 계산합니다. 다른 통화의 잔고를 합산하지 않습니다.

같은 전략을 USDT와 USDC로 동시에 실행하려면 정산 통화별로 봇을 하나씩
만들고 별도 계좌나 서브계좌의 인증 정보와 서로 다른 `runtime.directory`를
사용하세요. 모의 거래도 통화별로 별도 디렉터리에서 시작하세요.
설정값을 바꿔도 기존 모의 잔고가 환전되거나 거래소의 담보 설정이 바뀌지 않습니다.

## 설정 항목

<div class="field-list" markdown="1">

| 설정 | 의미 |
|---|---|
| `workspace.path` | 전략과 플러그인을 불러올 때 모듈 검색 경로에 추가하는 폴더 |
| `runtime.directory` | 봇 상태, 체크포인트, 체결 장부, 이벤트 로그와 프로세스 잠금 파일을 저장하는 폴더 |
| `runtime.account_audit_interval_seconds` | 거래소 계좌와 장부를 대조하는 주기. 기본값 **60초**. [계좌 대조 방식](#계좌-대조-방식) |
| `runtime.stream_safety_net_seconds` | 주문 스트림이 정상일 때 REST로 주문 상태를 재확인하는 주기. 기본값 **300초**. |
| `runtime.portfolio_limit_orders` | 없어졌다. 포트폴리오 리밸런싱을 시장가로 낼지 지정가 사다리로 낼지는 전략 선언 `execution`이 정하고([주문 방식](../portfolio-rebalance.md)), 백테스트도 같은 값을 읽는다. 이 블록이 남아 있는 문서는 그 위치를 알려 주는 오류로 거부한다. 시장가를 받지 않는 거래소(KIS)는 시장가로 내는 포트폴리오 전략을 거부한다 |
| `account.margin.policy` | `cross`·`isolated`·`cash`. 주문 활성 실행은 첫 판단 전에 connector에 선언한 mode의 보장을 요청하며, 방법은 거래소마다 다르다. `cash`는 마진이 없는 거래소(`MARGIN_SUPPORTED = False`, KIS) 전용이고 그런 거래소는 `cash`만 받는다 — 어긋나면 실행 조립에서 거부한다. 백테스트도 같은 필드를 읽는다 |
| `venue.connector` | custom exchange connector factory. `binance`·`bybit`·`kis`는 이 줄이 필요 없다 |
| `venue.testnet` | 커넥터에 리허설 endpoint를 요청한다. 그 요청을 받을 수 없는 커넥터는 조용히 실계좌 쪽을 쓰지 않고 거부한다 |
| `venue.paper` | `venue.credentials` 대신: 실행이 스스로 두는 paper 계좌와 그 시작 잔고·수수료·슬리피지([모의 거래](paper-trading.md)). `runtime.orders: "enabled"`가 필요하다 |
| `strategies[]` | 이 봇에서 실행할 전략 목록 |
| `runtime.orders` | 기본값은 `disabled`입니다. `enabled`로 설정하면 모든 전략의 `verified_run`을 확인합니다. 주문은 `venue.credentials`로 연결된 계좌 또는 `venue.paper`의 모의 계좌에 전달됩니다. |
| `runtime.safety.account_observation_failure_threshold` | 계좌 조회가 연속으로 이 횟수만큼 실패하면 진입을 중단합니다. 생략하면 이 조건은 적용하지 않습니다. |
| `runtime.safety.order_command_refusal_threshold` | 전송한 주문이 연속으로 이 횟수만큼 거부되면 진입을 중단합니다. 생략하면 이 조건은 적용하지 않습니다. |
| `runtime.plugins.repository` | 기본 파일 저장소를 대체할 `ExecutionRepository` |
| `runtime.plugins.event_sink` | 기본 JSONL 로그를 대체할 `EventSink` |
| `runtime.plugins.notifier` | 기본 로그 알림을 대체할 알림 모듈 |

</div>

`runtime.plugins.*` 의 값은 `module:factory` 참조이고, 그 factory 는 키워드
하나로 불린다 — `runtime_directory`, 그 실행의 런타임 디렉터리다. 그것을 받지
않는 factory 는 기동에서 거부되며, 거부는 참조와 **무엇으로 불렀는지**를 함께
말한다. 이 패키지가 함께 내놓는 휴대용 어댑터들은 여기에 이름 지을 대상이
아니다 — 실행이 그것들을 경로에 직접 묶으므로 디렉터리가 아니라 경로를 받는다.
휴대용 쪽을 쓰겠다는 요청은 그 필드를 **비워두는 것**이다.

모든 경로는 설정 파일을 기준으로 풀린다. 그래서 어디에 체크아웃하든 같은
설정이 같은 실행이다. 이 런타임이 읽지 않는 필드는 무시되지 않고 거부된다.

## 계좌 대조 방식

**주문 스트림이 정상일 때** 체결은 이벤트로 반영합니다. 연결 후 대조를 마치면
`stream_safety_net_seconds`마다 REST로 미체결 목록, 대기 주문, 화면 잔고를 확인합니다.
요청이 몰리지 않도록 주기의 최대 10%만큼 일찍 점검할 수 있습니다. 같은 종목의 주문은
목록을 한 번만 읽고 누락되거나 바뀐 주문만 따로 조회합니다. 외부 주문 이벤트가 오면 즉시 목록을 확인합니다.

**스트림이 끊기거나 대조가 끝나지 않았을 때** 대기 주문은 10초마다, 미체결 목록은
계좌를 대조할 때마다 조회합니다. 불일치가 있으면 진입을 보류합니다.
스트림이 정상일 때 정기 대조에서 발견한 차이는 로그와 알림으로만 전달합니다.

**포지션 확인**에는 항상 `account_audit_interval_seconds`를 사용합니다. 주기가 짧으면
REST 요청이 늘지만 강제 청산이나 자동 디레버리징(ADL)을 더 빨리 감지합니다.
펀딩비를 개별 거래에 연결하려면 정산 전후 5분 안에 각각 보유 기록이 필요합니다.
요청이 몰릴 때 이 범위를 벗어날 수 있는 주기는 거부합니다. 봉 마감, 조기 진입,
주문 만료, 재시도는 별도 타이머로 처리합니다. 가격, 체결, 운영자 명령은 이벤트로 들어옵니다.

**요청 횟수 제한**으로 첫 조회가 거부되면 실패 횟수에 포함하지 않고 1분간 조회를 쉽니다.
다음 1분 구간부터는 거부도 실패로 셉니다. IP 차단처럼 거부가 이어지면 1분 구간별로,
다른 실패는 대조 횟수별로 셉니다. 스트림이 없고 유예 기간이 지났다면
[안전 기준](live-safety.md#실행-중-안전-제어)을 설정하지 않아도 조회가 성공할 때까지
계좌를 대조 미완료 상태로 표시합니다.

## 전략과 실행 설정 분리

봇 설정은 위 예시처럼 한 파일로 관리할 수 있습니다. **라이브 절반** — `venue` 와
`runtime` — 을 라이브 설정으로 떼어내고, 전략 문서에는 백테스트가 읽는 것만
남길 수도 있다:

```bash
ohlryn backtest  --config strategy-run.jsonc
ohlryn live run  --config strategy-run.jsonc --live live-a.jsonc
ohlryn live run  --config strategy-run.jsonc --live live-b.jsonc
```

```jsonc
// live-a.jsonc
{
  "venue": {
    "exchange": "binance", "market": "linear", "position_mode": "one-way",
    "credentials": {
      "api_key_env": "BOT_A_API_KEY",
      "secret_key_env": "BOT_A_SECRET_KEY"
    }
  },
  "runtime": {"directory": "/srv/ohlryn/bot-a", "orders": "disabled"}
}
```

왜 나누나: 같은 전략을 여러 계좌에 배포하는 일이 흔하다. 한 파일에 적으면
계좌마다 전략 사본이 필요하고, 사본은 검증한 실행과 달라질 수 있는 것이다.
나누면 모든 계좌가 **백테스트에 준 그 전략 문서**를 그대로 받는다.

둘은 덮어쓰기가 아니라 합집합으로 읽힌다. 필드가 겹치지 않으므로 주인이 둘인
필드가 없고, 어느 파일이 이기는지의 규칙도 없다 — 양쪽에 적힌 라이브 블록은
해석되지 않고 거절된다. 각 파일이 담을 수 있는 것은 양방향으로 닫혀 있다:
라이브 설정은 `strategies` 나 `account` 를 적을 수 없고, 라이브 설정을 함께
받은 전략 문서는 `venue` 나 `runtime` 을 적을 수 없다.

각 파일은 자기 상대 경로를 자기 자신에 대해 해석한다. 배포 옆에 둔 라이브
설정의 `runtime.directory` 는 전략 문서가 체크아웃된 곳이 아니라 그 디렉터리를
기준으로 잡힌다.

`--live` 는 받는 모든 곳에서 선택이다. 없으면 한 문서를 지금까지와 똑같이
읽는다. `live doctor` 와 `live safety` 도 받는다 — `safety` 가 받아야 하는
이유는 그것이 래치를 내리는 런타임 디렉터리를 라이브 설정이 말하기 때문이다.

| 작성 표면 | 스키마 |
|---|---|
| 완전한 봇 문서 하나 | `live/v1/bot-config.schema.json` |
| 전략 절반 | `live/v1/strategy-config.schema.json` |
| 라이브 절반 | 별도 schema 없음. 로더가 `venue`·`runtime`만 허용하며, 각 블록 형태는 `bot-config.schema.json`과 같다 |

## 거래소 인증 정보

`venue.credentials`에는 **환경 변수 이름**을 적습니다. 실제 인증 정보는 환경 변수에 저장하세요.
아래는 예제의 거래소를 Binance로 바꿀 때 사용하는 설정의 일부입니다.

```jsonc
{
  "venue": {
    "exchange": "binance", "market": "futures", "position_mode": "one-way",
    "credentials": {
      "api_key_env": "DEMO_VENUE_API_KEY",
      "secret_key_env": "DEMO_VENUE_SECRET_KEY"
    }
  }
}
```

프로세스를 시작하는 명령이 환경 변수를 읽어 커넥터에 전달합니다.
`ohlryn.live`는 환경 변수를 직접 읽지 않습니다. 인증 정보는 보고서, 오류 메시지,
체크포인트, 이벤트에 남지 않습니다. `live doctor`에는 변수 이름과 확인 결과만 표시됩니다.

필요한 환경 변수가 없거나 비어 있으면 거래소에 연결하기 전에 해당 이름을 알려 줍니다.

```
  refused: these environment variables are unset or empty: DEMO_VENUE_API_KEY
status: error
```

## 저장한 시세 재사용

봇에 `data`를 지정하면 백테스트에 사용한 저장소에서 과거 봉을 먼저 읽습니다.
이후에 마감된 봉만 거래소에 요청합니다.

```json
  "data": {"exchange": "binance"}
```

저장 위치는 `<OHLRYN_ROOT>/data`다(로컬 기본값
`~/.local/share/ohlryn/data`, 서버 기본값 `/var/lib/ohlryn/data`). 배포된 systemd
유닛과 그 사전 검사에도 같은 루트가 전달된다. 백테스트와 acquisition 명령도 같은
레이아웃을 쓰므로, 서로 다른 봇이나 worktree가 같은 공개 캔들을 중복 다운로드하거나
복사본으로 따로 보관하지 않는다.

이것이 가장 중요한 곳은 가장 눈에 안 띄는 곳이다. 큰 동적 유니버스를 해석하는
전략은 기동 시 전 종목의 선언된 창을 요청하고, 한 주소를 공유하는 여러 봇은
거래소의 주소당 예산을 함께 쓴다 — 이미 다 갖고 있는 히스토리를 다시 받는
기동이 그 예산을 넘기고, 거래소는 fleet 의 나머지에게 거절로 답한다. 저장소에서
시드를 받으면 그 읽기가 "파일이 쓰인 뒤 마감된 봉" 으로 줄어든다.

저장소는 요구사항이 아니라 출발점이다. 저장소가 본 적 없는 종목 — 파일이 쓰인
뒤 상장된 종목 — 은 저장소가 없을 때와 똑같이 거래소가 답하고, `data` 블록을
선언하지 않은 문서는 이전과 똑같이 동작한다. 자동 reference refresh는 승인된
공개 소스(`binance`, `bybit`)만 수집한다. 유료 또는 자격 증명이 필요한 소스는
운영자가 별도 승인 절차를 수행하기 전까지 거부한다.

주식 저장소는 봉을 체결된 가격 그대로 두고, 전략이 읽는 계열은 백테스트와 같은
분할·배당 조정을 거친다. 각 봉에 저장소 일봉의 그날 계수를 백테스트 로더와 같은
함수로 곱하고, 저장소의 최신 봉 뒤에 거래소가 덧붙인 봉은 최신 계수(배당락이 새로
생기기 전까지는 1)를 받는다.

계수는 갱신할 때마다 다시 구하므로 실행 중 reference
refresh가 새 배당락이나 분할을 기록하면 이미 들고 있던 봉도 함께 옮겨진다. 콘솔
차트도 이 조정된 계열을 그리므로 분할 지점에 계단이 생기지 않는다. 저장소가 아직
모르는 기업행동이 그 사이에 지나면 다음 refresh 전까지는 그 날짜에 계단이 남는다.

## 마진과 레버리지 확인

!!! warning "계좌 쓰기는 주문 게이트가 열린 뒤에만 일어난다"

    읽기 전용 실행은 선언으로 진단 수량을 계산하지만 계좌를 바꾸지 않는다. 두
    주문 게이트가 모두 열리면 runner가 connector에 선언한 margin mode의 보장을
    요청하고, 성공한 뒤 복구와 첫 판단 전에 종목별 leverage를 설정한다. Binance는
    종목별 mode를 적용한다. Bybit은 UTA 계정 mode를 조회해 설정과 다르거나 확인할
    수 없으면 startup을 거부하며, 계정 전체의 mode를 변경하지 않는다. 필요한
    Bybit mode 변경은 별도 운영자 작업이다. 지원 mode와 거부 조건은
    [거래소 계약](../live-exchange.md)을 참고하라.
    같은 canonical symbol을 공유하는 전략은 같은 leverage를 선언해야 한다. 충돌은
    venue write 전에 거부하고, 같으면 symbol당 한 번만 binding한다.

    전략의 `custom_leverage`는 전략별 sizing·risk 설정으로 남는다.
    `account.margin.max_leverage`는 그 값을 대신하거나 기본값을 주는 설정이 아니라
    봇 전체의 hard ceiling이다. Composition은 각 전략의 기본값과 `pair_params`에
    명시된 모든 종목 override를 resolve한다. 하나라도 ceiling을 넘으면 주문이
    비활성화된 실행도 포함해 `live doctor`와 `live run`이 봇 전체를 거부한다.
    ceiling과 같거나 낮으면 통과하고, ceiling을 생략하면 기존처럼 전략 sizing을
    제한하지 않는다.

    safety limit도 전략이 아니라 runner가 소유한다. logical strategy-risk
    `INCREASE`에만 적용되므로 account-level `reduceOnly` wire flag와 관계없이 전략
    `DECREASE`는 이미 넘은 상한 때문에 갇히지 않는다. 시장가
    주문을 `max_notional`과 대조할 가격을 읽지 못하면 통과로 보지 않고 다음
    봉 마감까지 보류한다.
