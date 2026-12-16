---
title: "실거래 준비와 복구"
section: "실거래와 운영"
purpose: "오프라인 검증, 읽기 전용 연결, 재시작 복구를 단계별로 확인합니다."
---

# 라이브 거래

Ohlryn은 투자 조언을 제공하지 않습니다. 실계좌 주문은 금전 손실을 일으킬 수
있으며 사용에 따른 위험은 사용자에게 있습니다. 소프트웨어는
[라이선스](https://github.com/ohlryn/ohlryn/blob/main/LICENSE)에 따라 보증 없이 제공됩니다.

라이브 거래는 이 프레임워크에서 틀리면 돈이 나가는 유일한 자리다. 그래서 이
장의 순서 자체가 방어다. 계좌 없이 먼저 증명하고, 계좌를 붙이되 주문 없이
증명하고, 그다음에야 의도적으로 주문을 연다.

기본값은 「건드리지 않기로 기억해 두는 설정」이 아니다. 설정이 주문을 열지
않거나 전략이 자기를 검증한 실행과 더 이상 맞지 않으면, 그 실행이 쥐는 것은
**주문 쓰기 메서드가 아예 없는** 거래소 능력이다. 실수로 주문을 낼 수 없다.
부를 것이 없기 때문이다.

## Ohlryn이 소유하는 것과 당신이 가져오는 것

Ohlryn은 프로세스를 소유한다. 설정 하나를 읽고, venue credential이 가리키는
환경변수를 secret 값으로 묶고, 당신의 전략을 로드하고, 주문 게이트를
판정하고, 거래소를 열고, 마지막 checkpoint를 복구하고, 마지막으로 닫힌 봉을 판단하고, 멈추거나
멈춰질 때 획득한 순서의 역순으로 전부 되돌린다.

당신이 가져오는 것은 전략이다 — 백테스트한 그 `IStrategy` 그대로다. 두 모드
사이에서 달라지는 것은 전부 Ohlryn의 라이브 driver가 소유한다. 전략이 선언한
캔들을 갱신하고, 그중 무엇이 닫혔는지 판정하고, 그 prefix 위에서 당신의 지표·
신호 콜백을 실행하고, owned-fill 원장에서 전략별 포지션을 읽고, 마지막으로 닫힌 캔들의
신호를 재시작이 재현할 수 있는 id를 단 주문으로 옮긴다.

!!! note "전략 계약은 둘이 아니라 하나다"

    백테스트한 전략이 곧 라이브로 돌릴 수 있는 전략이다. 라이브용 버전을 따로
    쓰지 않으며, 전략 안에는 타이머도 커넥터도 credential도 checkpoint도 주문
    id도 등장하지 않는다. 그것들은 driver의 것이고, 전략이 그것을 볼 수
    있다면 잘못된 쪽에 맞춰 쓰일 수도 있다는 뜻이다.

    손을 뻗을 두 번째 계약이 없고, 설정이 가리킬 수 있는 것은 전략뿐이다.
    driver가 구동하지 **않는** 것은 조용히 버리지 않고 시작 자체를 거부한다.
    stop loss, take profit, grid 사다리, 포지션 증감, 돌파 진입 목표가, 랭킹
    가운데 이번 릴리스가 라이브로 돌릴 수 없는 것이 있으면 preflight에서
    콜백 이름을 하나씩 들어 거부한다.
    [driver가 구동하는 것과 거부하는 것](#driver가-구동하는-것과-거부하는-것)을
    보라.

## 설치

라이브 커넥터는 이 패키지에서 인증하고 소켓을 여는 유일한 부분이므로 그
전송 의존성은 optional extra다. [설치와 첫 실행](installation.md)을 먼저 마친
뒤 extra를 더한다.

```bash
uv sync --extra live
```

uv 없이:

```bash
python -m pip install -e '.[live]'
```

## 오프라인 예제 실행

레포지토리에는 네트워크에 전혀 닿지 않는 라이브 실행이 들어 있다. 거래소는
같은 프로세스 안에 사는 plugin이고, 전략은 평범한 `IStrategy` — 백테스트에
넣었을 바로 그런 파일이다. 여기서 거래소에 닿을 수 있는 것은 없다.

venue credential이 환경변수 두 개를 가리키므로 아무 값이나 내보내면 된다 — demo
거래소는 그것으로 아무것도 서명하지 않는다.

```bash
export OHLRYN_DEMO_API_KEY=demo-key
export OHLRYN_DEMO_SECRET_KEY=demo-secret

ohlryn live doctor --config examples/live-walkthrough/bot.jsonc
```

```
Ohlryn <version>
config: examples/live-walkthrough/bot.jsonc
venue: demo futures one-way
  credential api_key_env: $OHLRYN_DEMO_API_KEY resolved
  credential secret_key_env: $OHLRYN_DEMO_SECRET_KEY resolved
  connector demo_venue:make_connector -> demo
  no testnet requested: this run reaches the venue's own default endpoint
  no order stream: fills are polled for, one read per open order on the coordinator's timer
  no price stream: every price a strategy asks for is fetched
account: cross margin, at most 1x
runtime: examples/live-walkthrough/runtime
  no periodic tick: candle closes, lead windows, order deadlines and retries are timers
  account audit every 1s (observation only)
  checkpoint portable file repository
  events portable JSONL event log
  news the log only; this config names no notifier
strategy 'demo-momentum' -> MomentumStrategy
  driven from examples/live-walkthrough/bot.jsonc
  instruments BTC/USDT:USDT
  candles 1h, 200 bars of history, closed-candle-only
  sizes at 1x, which the strategy declares as custom_leverage and the venue is set to when orders are enabled
  capital weight 1x of the account
  calendar always_open
  decides on closed candles only
  stop loss local, take profit local, entry target venue
  effective primary orders follow the strategy OrderSpec (existing driver default)
  driver runs calculate_indicators, calculate_entry_trend, calculate_exit_trend, bot_start, bot_end, confirm_trade_entry, custom_stake_amount, custom_exit, custom_stop_loss, custom_take_profit, after_close_position, adjust_trade_position, long_entry_target, short_entry_target, grid_entries, rank_candidates, portfolio_request, portfolio_weights, portfolio_rebalance_due, get_entry_order, get_exit_order, get_adjust_order
  driver refuses nothing it is asked
strategy 'demo-momentum': no verified run named; cannot open orders
orders: disabled
  closed because config states runtime.orders 'disabled'
  closed because no strategy was held against the run that verified it
status: ok
```

`live doctor`는 실행 전체를 조립한 뒤 멈춘다. 라이브 프로세스가 처음 1초 안에
마주칠 모든 거부 — 읽지 않는 설정 필드, import되지 않는 plugin, 루프가 부를
메서드가 없는 전략, 배포가 빠뜨린 환경변수, 다른 엔진의 verified run — 을
소켓 없이, 운영 시간대 없이 여기서 만날 수 있다.

그다음 실행한다. `--rounds`가 실행을 한정해 스스로 멈추게 한다. 한 round는
마지막으로 닫힌 봉을 판단하고, 그 순간 예정된 나머지 일을 처리한 뒤, 다음 봉
마감을 기다리지 않고 끝난다.

```bash
ohlryn live run --config examples/live-walkthrough/bot.jsonc --rounds 1
```

보고는 동일하고, 마지막 줄이 round가 무엇을 했는지 말한다.

```
stopped after 3 tasks: 0 submitted, 0 cancelled, 1 suppressed, 0 refused, 0 over a stated limit
```

주문 한 건이 요청됐고 나가지 않았다. task는 셋인데 결정은 하나다. 봉 마감
판단, 주문 장부 첫 점검, 그리고 모니터의 계좌 읽기다. 그 주문이 무엇이었을지는
진단 스트림에 남으므로, 리다이렉트하면 shadow 실행을 그대로 읽을 수 있다.

```
orders are disabled: not sending primary BUY BTC/USDT:USDT 1 @ market (client id oh1_
```

stable version prefix 뒤에서 줄을 자른 이유는 나머지가 strategy·instrument·decision·
닫힌 candle을 입력으로 한 opaque digest이기 때문이다. 이 사실들은 시계와 함께
움직이지만, 재시작한 프로세스가 같은 닫힌 candle을 읽으면 같은 ID를 계산하고,
이미 낸 주문을 찾아내며, 두 번째 주문을 내지 않는다.

## 라이브 설정이 서술하는 것

bot 문서 하나가 프로세스와 inline `strategies[]`를 서술한다. 아래는
`examples/live-walkthrough/bot.jsonc`의 형태이며 경로는 그 예제 디렉터리
기준이다. demo connector는 offline이고 주문은 disabled다:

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

| 필드 | 무엇을 서술하는가 |
|---|---|
| `workspace.path` | 전략과 plugin을 푸는 동안 import 경로에 얹히는 디렉터리. 실행이 코드를 설정 옆에 둘 수 있게 한다 |
| `runtime.directory` | 프로세스 관측, checkpoint, trade store, 이벤트 로그, 프로세스 lock이 사는 곳 |
| `runtime.account_audit_interval_seconds` | 계좌를 거래소와 대조하는 관측 주기. 기본값 60. 묶어 둘 주기 tick은 없다. 봉 마감, 선진입 창, 주문 기한, 거절된 진입의 재시도는 각자 타이머이고 가격·체결·운영자 명령은 이벤트로 오므로, 문서가 정하는 주기는 이것 하나다. 거래소가 세는 예산을 쓰는 REST 다. 얼마나 길게 잡을지는 강제청산·ADL 을 얼마나 늦게 알아도 되는가로 정한다. 그 둘이 어떤 체결로도 보고되지 않는 유일한 변화다. 다만 **상한은 고를 수 없다.** 이 감사가 펀딩 수수료가 어느 거래의 것인지 말해 주는 evidence 도 쓰는데, 정산 시각 양쪽 5 분 안에 evidence 가 없으면 그 수수료는 어느 거래에도 붙지 않으므로, 혼잡한 구간을 거치면 그 창을 비우게 되는 값은 거부한다. 주문 스트림이 정상이면 감사는 어떤 주문도 결정하지 않는다. 발견한 불일치는 로그와 알림으로 알릴 뿐이다. 스트림이 끊겼거나 없으면 감사가 다시 run 의 거래소 그림이 되고, 발견한 불일치는 전체 대조와 같이 진입을 보류한다 |
| `runtime.stream_safety_net_seconds` | 주문 스트림이 정상일 때 REST 가 그 내용을 다시 확인하는 주기. 기본값 300. 거래소 주문 스트림이 연결돼 있고 마지막 재연결의 대조가 끝났으면 체결은 스트림으로 알고, 걸어 둔 주문(그리드 단계, 거래소 손절)마다의 조회·전체 미체결 주문·화면 잔고는 이 주기로만 읽는다. 같은 종목에서 함께 점검 시각이 된 걸어 둔 주문은 미체결 주문 목록 한 번으로 확인하고, 목록에 없거나 달라진 주문만 하나씩 조회한다. 주문마다 이 주기의 최대 10분의 1만큼 일찍 점검해, 함께 복구된 주문도 점검 시각이 흩어진다. 포지션은 펀딩 evidence 를 쓰므로 `account_audit_interval_seconds` 를 그대로 따른다. 이 run 이 내지 않은 주문의 이벤트가 오면 미체결 주문을 즉시 읽는다. 스트림이 끊겼거나 대조 전이면 걸어 둔 주문을 10 초마다, 미체결 주문을 감사마다 읽는다 — 스트림이 없을 때와 같다 |
| `runtime.portfolio_limit_orders` | 없어졌다. 포트폴리오 리밸런싱을 시장가로 낼지 지정가 사다리로 낼지는 전략 선언 `execution`이 정하고([주문 방식](../portfolio-rebalance.md)), 백테스트도 같은 값을 읽는다. 이 블록이 남아 있는 문서는 그 위치를 알려 주는 오류로 거부한다. 시장가를 받지 않는 거래소(KIS)는 시장가로 내는 포트폴리오 전략을 거부한다 |
| `account.margin.policy` | `cross`·`isolated`·`cash`. 주문 활성 실행은 첫 판단 전에 connector에 선언한 mode의 보장을 요청하며, 방법은 거래소마다 다르다. `cash`는 마진이 없는 거래소(`MARGIN_SUPPORTED = False`, KIS) 전용이고 그런 거래소는 `cash`만 받는다 — 어긋나면 실행 조립에서 거부한다. 백테스트도 같은 필드를 읽는다 |
| `venue.connector` | custom exchange connector factory. `binance`·`bybit`·`kis`는 이 줄이 필요 없다 |
| `venue.testnet` | 커넥터에 리허설 endpoint를 요청한다. 그 요청을 받을 수 없는 커넥터는 조용히 실계좌 쪽을 쓰지 않고 거부한다 |
| `venue.paper` | `venue.credentials` 대신: 실행이 스스로 두는 paper 계좌와 그 시작 잔고·수수료·슬리피지([모의 거래](#모의-거래paper)). `runtime.orders: "enabled"`가 필요하다 |
| `strategies[]` | 전략 하나씩. 같은 문서 안에 직접 적는다 |
| `runtime.orders` | `disabled`(기본) 또는 `enabled`. `enabled`는 각 전략이 지금도 일치하는 `verified_run`을 가리킬 것을 함께 요구한다. 주문이 가는 곳은 venue의 계좌다. `venue.credentials`가 여는 계좌이거나 `venue.paper`다 |
| `runtime.safety.account_observation_failure_threshold` | 자동 진입 halt까지 허용할 연속 account-observation 실패 횟수. 생략하면 이 trigger는 꺼진다. 거래소가 요청 빈도를 이유로 거부한 **첫** 읽기는 여기 세지 않는다 — 그것은 그 분이 붐볐다는 뜻이지 계좌를 볼 수 없다는 뜻이 아니며, 실행은 세는 대신 그 읽기를 1분 쉰다. 그 다음 window 가 부른 거부는 다른 실패와 똑같이 센다. 거래소가 같은 코드로 보고하는 IP ban 도 그래서 이 threshold 에 닿는다. 단위에 주의하라 — 거부는 stand-down 당 한 번이므로, 이 threshold 는 그 실패 종류에 대해서만 감사 횟수가 아니라 1 분 window 를 센다. 주문 스트림이 없는 런은 변명이 다하면 계좌를 다시 볼 때까지 unreconciled 로 보고하기도 하는데, 이 설정이 없어도 남는 보호는 그쪽이다 |
| `runtime.safety.order_command_refusal_threshold` | 자동 진입 halt까지 허용할 연속 routed order-command 거부 횟수. 생략하면 이 trigger는 꺼진다 |
| `runtime.plugins.repository` | 휴대용 파일 저장소 대신 쓸 당신의 `ExecutionRepository` |
| `runtime.plugins.event_sink` | 휴대용 JSONL 로그 대신 쓸 당신의 `EventSink` |
| `runtime.plugins.notifier` | 로그 대신 쓸 당신의 notifier |

`runtime.plugins.*` 의 값은 `module:factory` 참조이고, 그 factory 는 키워드
하나로 불린다 — `runtime_directory`, 그 실행의 런타임 디렉터리다. 그것을 받지
않는 factory 는 기동에서 거부되며, 거부는 참조와 **무엇으로 불렀는지**를 함께
말한다. 이 패키지가 함께 내놓는 휴대용 어댑터들은 여기에 이름 지을 대상이
아니다 — 실행이 그것들을 경로에 직접 묶으므로 디렉터리가 아니라 경로를 받는다.
휴대용 쪽을 쓰겠다는 요청은 그 필드를 **비워두는 것**이다.

모든 경로는 설정 파일을 기준으로 풀린다. 그래서 어디에 체크아웃하든 같은
설정이 같은 실행이다. 이 런타임이 읽지 않는 필드는 무시되지 않고 거부된다.

### 문서 하나, 또는 둘

봇은 위처럼 한 파일에 전부 적을 수 있다. **라이브 절반** — `venue` 와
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


## venue와 credential

bot의 `venue.credentials`는 실제 값 대신 **환경변수 이름**을 가리킨다.
아래 fragment는 Binance를 설정할 때 demo venue를 대체하며, 별도 account
profile이나 완전한 bot 문서는 아니다:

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

그 변수를 읽는 것은 프로세스를 시작하는 명령뿐이다. `ohlryn.live`는 결코 읽지
않으며, 그것이 커넥터 하나가 여러 배포를 섬길 수 있는 이유다. 해석된 값은
커넥터 생성자까지만 가고 그 밖으로 나가지 않는다. 출력 가능한 형태가 없으므로
보고·거부 메시지·checkpoint·이벤트에 나타날 수 없다. `live doctor`는 변수의
**이름**을 찍고 해석됐다고만 말한다.

설정되지 않았거나 빈 변수는 아무것도 열리기 전에 이름으로 거부된다.

```
  refused: these environment variables are unset or empty: DEMO_VENUE_API_KEY
status: error
```

## 전략 설정: 한 문서, 두 모드

bot 문서의 `strategies[]` 항목마다 전략 하나의 의미를 서술하며 두 모드가
함께 읽는다. 아래는 항목 하나이며 standalone config가 아니다:

```jsonc
{
  "id": "momentum-btc",
  "class_name": "MomentumStrategy",
  "strategy_params": {"lookback": 20, "stake_amount": 100.0},
  "instruments": ["BTC/USDT:USDT"],
  "calendar": "always_open",
  "timeframe": "1h",
  "required_history_bars": 200,
  "informative_timeframes": [],
  "live": {
    "stop_loss": "venue"
  },
  "capital_weight": 1.0
}
```

| 필드 | 무엇을 서술하는가 |
|---|---|
| `id` | 이 전략의 안정적인 정체성. 주문 id와 보고에 쓰인다 |
| `class_name` | `workspace/strategies`에서 선택할 `IStrategy` **클래스 이름** |
| `strategy_params` | 클래스가 선언한 속성에 대입할 값. 선언하지 않은 이름은 거부된다 |
| `instruments` | 무엇을 거래하는가. canonical `BASE/QUOTE`/`BASE/QUOTE:QUOTE` 형태의 bare id이거나 완전한 instrument 객체 |
| `calendar` | 어떤 세션에서 거래할 수 있는가. 기본값 `always_open` |
| `timeframe` | backtest와 live 실행이 함께 결정 근거로 쓰는 캔들 |
| `informative_timeframes` | 라이브·Python/Rust 백테스트·후보 검증·Reference가 함께 읽는 보조 봉. 각 frame의 선언된 history budget으로 갱신된다 |
| `dividends` | 전략이 읽을 현금배당의 종목(거래하지 않아도 됨). `self.dp.load_dividends(symbol)`로 읽으며 판단 시점으로 제한된다. 이력을 봇의 키로 읽는 거래소(KIS)의 레퍼런스 갱신이 `stocks/us/dividends/`에 보관하거나([KIS 봇이 잇는 미국 주식 이력](data.md#kis-봇이-잇는-미국-주식-이력)), `data.sources`가 정한 출처 층에 둔다([출처별 저장](data.md#출처별-저장과-하나로-합친-읽기)) |
| `macro` | 전략이 읽는 발표 매크로 시리즈. `SOURCE:CODE:CADENCE`(`FRED:UNRATE:1mo`)로 적고 `self.dp.load_macro_series(...)`로 읽는다. `ohlryn download --config`와 봇의 레퍼런스 갱신이 최신으로 유지하며, 배포에는 봇 환경 파일에 그 원천의 키(`FRED_API_KEY`)가 있어야 한다 |
| `signal_inputs` | 다른 시장의 저장소에서 읽어 판단에 쓰는 데이터. 예: 펀드를 추종하는 선물의 판단에 쓰는 그 펀드의 일봉 종가. 데이터 디렉터리에서 읽고, 선언한 캘린더의 세션에 정렬하며, 거래하지 않습니다. 기대 세션이 없으면 판단을 보류합니다([신호 입력](data.md#신호-입력-거래소가-시세를-주지-않는-데이터로-판단하기)) |
| `required_history_bars` | 전략이 판단 전에 읽는 마감 캔들 수. live 실행은 시작할 때 이만큼 받아오고, 데이터 시작보다 늦게 시작하는 백테스트는 적어도 이만큼 먼저 읽는다(timeframe 중 가장 깊은 시작점 기준). 0을 포함해 선언값 그대로 쓰며, 설정이 없으면 모든 timeframe이 기본 1000개를 받는다. scalar는 모든 선언 timeframe에 적용되고 map은 primary와 각 informative timeframe을 정확히 한 번 서술한다 |
| `capital_weight` | 계정 지갑 잔고(미실현 손익 제외) 중 이 전략이 진입 크기 기준으로 쓰는 비율. run이 계정을 읽을 때마다(`stream_safety_net_seconds`, 기본 5분) 다시 반영된다 |
| `live.safety_limits.max_notional` | 이 배포 상한을 넘는 노출 증가 주문을 거부한다 |
| `live.safety_limits.max_open_positions` | 이 배포 상한을 넘어 전략 포지션을 하나 더 열 주문을 거부한다 |
| `live.stop_loss` | 이 전략의 stop을 어디서 강제하는가: `local` 또는 `venue`. 기본값 `local`. `both`는 더 이상 받지 않는다. 적힌 문서는 거부되며 `venue`를 안내받는데, `both`가 주던 한 가지는 `venue`가 흡수했다([아래](#stop-loss와-take-profit을-어디서-강제하는가)) |
| `live.take_profit` | target에 대해 같은 것 |
| `live.entry_target` | 돌파 진입(`long_entry_target`·`short_entry_target`)의 목표가에 시장이 아직 닿지 않았을 때 어디서 기다리는가: `venue`(기본)면 거래소 stop-market 주문으로, `local`이면 엔진이 가격 스트림으로 감시하다 닿으면 시장가로 들어간다. 어느 쪽이든 그 봉이 끝나면 거둔다 |

`timeframe`, `informative_timeframes`, `required_history_bars`는 전략 공통 입력이다. 저장소나 다른 전략의 cache에 데이터가 있어도, 이 전략이 선언하지 않은 candle timeframe 요청은 데이터 제공 전에 오류로 거부한다. 이미 제공받은 봉을 전략 내부에서 재집계하는 계산은 저장 시리즈 요청이 아니다. `data_requirements`와 `live.informative_timeframes`는 migration 오류로 거부하며, 같은 값의 중복 선언도 허용하지 않는다. 기존 `primary_timeframe`은 `timeframe`으로, 나머지 데이터 항목은 그 옆으로 옮긴다. 이벤트 시점을 명시하려면 공통 `event_timing: "closed-candle-only"`만 지원한다. 선언한 `required_history_bars`가 그대로 불러오는 이력이다. 설정이 없거나 0을 적어 선언하지 않은 timeframe만 기본 1000개를 받는다. 봉 수는 calendar 필터 뒤에 센다. venue가 공개한 닫힌 봉이 전략 목표보다 적다는 시작 경고도 같은 선언값과 비교한다.

엔진과 설정을 함께 갱신하고, 새 보조 봉을 포함해 백테스트·후보 검증 run을 다시 만든 뒤 배포한다. Rust provider도 새 엔진으로 rebuild한다. 이전 Reference identity와 checkpoint/flat-resume은 재사용하지 않고 full refresh한다. 15m이 최신이어도 1h·4h가 누락되거나 오래됐으면 Reference는 unavailable 또는 stale이다. 코드 검증이 운영 다운로드·배포·실거래 대조를 완료했다는 뜻은 아니다.

### 전략별 거래소 손절의 범위

위 예시의 `"stop_loss": "venue"`는 전략 원장의 남은 수량으로 거래소 조건부 시장가 손절을 접수한다. Binance USD-M은 `CONTRACT_PRICE`, Bybit는 `LastPrice`를 발동 기준으로 쓴다. 두 전략이 같은 종목에서 반대 방향을 보유해도 각 손절은 해당 전략 수량을 대상으로 한다. 따라서 손절 주문에는 계좌 순포지션 기준의 `reduceOnly`를 사용하지 않는다. 예를 들어 A가 long 3, B가 short 2라면 A의 sell 3 체결 뒤 원장에는 B의 short 2가 남는다. 거래소 주문은 발동 시 증거금이나 수량 제한 때문에 거절될 수 있다.

손절 가격이나 수량이 바뀌면 기존 주문의 취소가 확정되고 그 사이 체결이 원장에 반영된 뒤 새 주문을 접수한다. 거래소에 살아 있는 손절이 없는 수량 — 그 취소와 재접수 사이, 접수 거부 뒤, 첫 확인 전, 조건부 주문을 아예 받지 않는 거래소 — 은 엔진이 가격 스트림으로 감시하다 손절선에 닿으면 시장가로 닫는다. 거래소가 살아 있는 손절을 쥔 수량은 거래소에 맡기므로 같은 수량을 양쪽에서 닫는 경로는 없다. 최초 진입 체결부터 첫 손절까지의 공백은 짧게 유지된다. 진입·증량 체결이 원장에 반영되면 봉 조회나 봉 마감을 기다리지 않고 그 포지션의 손절을 바로 등록하고 — 거래소에, 또는 `local`이면 가격 감시에 — 손절이 방금 포지션을 닫은 경우가 아니면 거래소에 두는 `take_profit`도 함께 접수한다. 이어지는 봉 마감은 이미 걸린 두 주문을 확인하고 새 주문을 내지 않는다. 접수 응답은 보호 확인이 아니다. 관측 API의 `positions[].stop_protection`에서 요청 수량, 거래소에서 별도로 관측된 잔량, 미보호 수량, 상태 불명 여부와 마지막 확인 시각을 확인한다. 이 값은 미래 발동·체결 보장이 아니다.

손절 접수 거절이나 상태 불명 알림을 받으면 해당 전략의 원장 잔량, 거래소 조건부 주문, 계좌 순포지션을 대조한 뒤 보호를 복구한다. 외부·수동 주문은 이 런이 소유한 손절로 자동 편입하거나 취소하지 않으며, 순포지션 불일치는 별도 조정 대상으로 기록한다. 실계좌 활성화 전에는 취소 후 재접수 공백을 허용할지와 실패 시 신규 진입 보류·복구 해제 조건을 결정해야 한다.

## 거래소가 두 번 발행하지 않아도 되는 히스토리

라이브 런의 히스토리는 그 리서치가 돌았던 히스토리와 같다. 문서가 `data` 블록을
선언하면 런은 거래소에 묻기 전에 그 저장소를 먼저 읽고, 거래소에는 **파일이
쓰인 뒤 마감된 봉만** 묻는다.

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
생기기 전까지는 1)를 받는다. 계수는 갱신할 때마다 다시 구하므로 실행 중 reference
refresh가 새 배당락이나 분할을 기록하면 이미 들고 있던 봉도 함께 옮겨진다. 콘솔
차트도 이 조정된 계열을 그리므로 분할 지점에 계단이 생기지 않는다. 저장소가 아직
모르는 기업행동이 그 사이에 지나면 다음 refresh 전까지는 그 날짜에 계단이 남는다.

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

### Production parameter·universe·order 계약

Canonical bot document는 production 실행이 adapter에서 재구성하면 안 되는 입력을
직접 담을 수 있다.

```jsonc
{
  "execution_policy": {
    "event_order": "candle_event_order_v1",
    "orders": {
      "order_type": "MARKET",
      "timeout_seconds": 60
    }
  },
  "strategies": [{
    "id": "momentum",
    "class_name": "MomentumStrategy",
    "instruments": ["BTC/USDT:USDT", "ETH/USDT:USDT"],
    "timeframe": "1h",
    "strategy_params": {"lookback": 20, "threshold": 1.5},
    "pair_params": {"ETH/USDT:USDT": {"threshold": 2.5}},
    "parameter_schedule": [{
      "start": "2026-09-01T00:00:00Z",
      "end": "2026-09-02T00:00:00Z",
      "params": {"lookback": 30}
    }],
    "required_history_bars": {"1h": 200, "4h": 100, "1d": 80},
    "informative_timeframes": ["4h", "1d"],
    "live": {
      "instrument_universe": {
        "source": "exchange", "quote": "USDT", "contract": "perpetual",
        "status": "trading", "refresh_interval_seconds": 300
      },
      "execution_policy": {
        "orders": {"order_type": "LIMIT", "time_in_force": "GTC", "timeout_seconds": 60}
      }
    }
  }]
}
```

먼저 `strategy_params`를 적용하고 종목의 `pair_params`가 그 위를 덮는다. 이어서
문서의 `parameter_schedule`을 backtest와 같은 interval 의미로 모든 해석된 종목
instance에 적용한다. 종목별 override는 backtest identity에 포함된다. live 주문·안전 설정은 backtest spec에서
빠집니다. instruments를 생략하면 instrument_universe는 historical selector로 보존하고
그 정책을 해석된 run identity에 포함합니다.

Bot-level order policy는 모든 전략의 기본값이다. 전략 자체의
`live.execution_policy.orders`는 해당 전략에 대해서만 그 기본값을 대체한다. 두 level 모두
선언하지 않으면 live driver는 전략의 기존 `OrderSpec` 동작을 유지한다. `live doctor`,
venue capability validation, driver, live release identity는 모두 이 effective policy를
사용한다.

전략은 재현 가능한 historical snapshot인 고정 `instruments`, `live.instrument_universe`만
(selector-only), 또는 둘 다를 진술한다. 둘 다 없으면 config 오류다.
`live.instrument_universe`는 초기화된 exchange connector가 발행한 catalog에서 해석되고 선언된
주기로 갱신되며, 결정론적인 `sha256:` snapshot identity를 남긴다. Selector에서 빠진
종목은 이 전략이 소유한 포지션이나 pending order가 있을 때만 유지한다. 외부·수동
포지션과 주문은 관찰만 하며 adopt·cancel·flatten하거나 전역 거래 중단 근거로 쓰지
않는다.

명시적 instruments가 있으면 backtest는 고정 snapshot을 실행합니다. selector-only
backtest는 로컬 봉과 보존한 상품 metadata에서 같은 universe 정책을 해석합니다.
Live는 거래소 catalog의 현재 거래 가능 종목을 해석하며 검증한 historical run을
다시 쓰지 않습니다. selector-only 전략은 첫 catalog 조회 전까지 콘솔에 종목이 비어 보입니다.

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

선택한 TradFi 상품도 canonical perpetual InstrumentSpec을 사용하지만 계좌 권한은
별도의 거래소 요건입니다. Binance는 서명된
[TradFi 약정 endpoint](https://developers.binance.info/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/rest-api/trade)를
문서화합니다. 주문 활성화 전 운영자가 거래소 약정과 계좌·상품 거래 자격을 준비해야
합니다. 이 selector는 약정을 서명하거나 계좌를 활성화하지 않습니다. 가격·수량
increment와 거래 상태는 계속 거래소 정보를 사용합니다.

선언형 `LIMIT`에는 `time_in_force`가 필수이고 intent·checkpoint·connector request까지
보존된다. `live doctor`는 venue가 요청된 조합을 선언하지 않으면 초기화나 주문 전에
거부한다. Timeout된 LIMIT는 cancel할 뿐 semantic retry나 MARKET fallback을 만들지
않는다. `MARKET`은 TIF를 진술하면 안 된다.

## 전략: 이미 써 둔 그것

라이브다운 것이 하나도 없다. [전략 작성](writing-a-strategy.md)의 `IStrategy`
그대로다.

```python
from ohlryn.strategy import IStrategy


class MomentumStrategy(IStrategy):
    can_short = False
    lookback: int = 20
    stake_amount: float = 100.0

    async def calculate_indicators(self, pair, dataframe):
        dataframe["average"] = dataframe["close"].rolling(self.lookback).mean()
        dataframe["above"] = dataframe["close"] > dataframe["average"]
        return dataframe

    async def calculate_entry_trend(self, pair, dataframe):
        dataframe["enter_long"] = dataframe["above"].astype(int)
        return dataframe

    async def calculate_exit_trend(self, pair, dataframe):
        dataframe["exit_long"] = (~dataframe["above"]).astype(int)
        return dataframe

    async def custom_stake_amount(self, current_time, pair, current_rate, side):
        return self.stake_amount
```

driver가 봉 마감마다, 종목마다 그것으로 하는 일:

1. 이 실행이 이미 열어 둔 거래소에서 선언된 timeframe을 **갱신한다**.
2. 닫힌 캔들까지 **자른다**. 진행 중인 캔들은 두 모드 어디에서도 결정의
   입력이 아니다.
3. 그 prefix의 끝이 아직 분석하지 않은 캔들이면 **분석한다** — 백테스트가
   하는 것과 같은 단 한 번의 pass다. `calculate_indicators`, 이어서 네 개의
   신호 컬럼을 0으로 놓고, `calculate_entry_trend`와 `calculate_exit_trend`.
4. 마지막으로 닫힌 행을 **읽는다**. 그 행이 결정이다. 백테스트가 직전 캔들의
   신호를 읽어 이번 캔들에 행동하는 것과 정확히 같다.
5. Ohlryn이 소유한 주문의 체결만으로 만든 귀속 원장에서 **이 전략의 포지션을
   읽는다**.
6. 백테스트가 캔들을 푸는 순서로 **결정한다.** 포지션이 있으면
   `custom_stop_loss`로 손절선을 갱신하고, `adjust_trade_position`에 크기를
   조절할 기회를 준 뒤 — 양수 stake는 더하고 음수는 덜어낸다 — 행이 나가고
   싶어 하는지, 그다음 `custom_exit`이 나가고 싶어 하는지 묻는다. 포지션이 없고
   행이 진입이라 말하면 어디서 들어가고 싶은지 묻는다. 시장가보다 위의
   `long_entry_target`은 돌파이며, 지금 들어가는 대신 그 레벨에서 기다린다 —
   백테스트가 캔들에게 묻는 바로 그 트리거다. 시장이 이미 지나친 목표가는
   시장가로 들어간다. 그다음 `confirm_trade_entry`를 묻고 `custom_stake_amount`로
   크기를 정한다. 관리 콜백은 봉마다 한 번, 방금 시작한 봉의 시가로 묻는다 —
   그 답이 실행되는 가격이고, 백테스트의 시점과 가격이다.
7. 그 전부를 넘긴 포지션에 대해 마지막으로 **take profit**. 끝난 왕복은 다음
   봉 마감이 무엇을 결정하기 전에 `after_close_position`으로 알린다.

봉 마감 사이에는 전략에 아무것도 묻지 않는다. 전략이 등록한 손절선·목표가와
`local` 돌파 레벨을 거래소가 미는 가격마다(가격을 밀지 않는 거래소에서는 5초마다
읽은 가격과) 대조하고, 닿으면 백테스트가 체결했을 시장가 주문이 된다.
`entry_lead_seconds`가 있는 전략은 마감 정확히 그만큼 전에, 아직 형성 중인
봉으로 진입만 한 번 더 묻는다. 마감은 나머지를 판단하고 선진입이 이미 낸 진입은
건너뛴다.

주문에는 전략, 종목, 어떤 결정인지, 그리고 그 결정을 만든 캔들에서 파생된
client order id가 붙는다. 세는 것도 시계를 읽는 것도 없으므로 재시작한
프로세스는 같은 id를 계산하고, 두 번째 주문 대신 자기 주문을 찾아낸다. 거래소가
거절한 진입은 예외다. 아무것도 들어가지 않았으므로 같은 캔들이 새 id로 다시
내며, 대기는 1분에서 시작해 두 배씩 최대 30분까지 늘고, 거래소가 받거나 다음
캔들이 닫힐 때까지 계속한다. 재시작해도 같은 대기를 지킨다.

### 공유 계좌와 authoritative 거래소 상태

라이브 계좌가 Ohlryn 전용이라고 가정하지 않는다. startup 전에도, 어느
순간에도 사람이나 다른 시스템이 주문·체결·취소·포지션 변경을 만들 수 있다. 계좌가
실제로 무엇을 보유하고 어떤 주문이 열려 있는지는 거래소 snapshot이 정본이다.
전략 원장은 다른 질문에 답한다. Ohlryn-owned fill을 전략별로 귀속해 그 전략이
판단할 포지션과 PnL을 정한다.

runner는 startup, 주문 스트림이 끊겼다 재연결될 때, 그리고 감사 주기마다 포지션과 미체결 주문을 읽는다. 포지션 차이는
advisory reconciliation event가 된다. expected/observed direction과 quantity가
같으면 다시 발행하지 않고, 수량이나 방향이 바뀌면 새 evidence를 남긴다.
coordinator가 소유하지 않은 미체결 주문은 identity가 새로 관측될 때마다 누적
`unmanaged_orders` evidence를 올린다. 뒤이은 외부 체결·취소로 open snapshot에서
사라져도 그 관측 이력은 남는다. 읽기 전용 실행이 수동적으로 남겨야 하는 복구된
Ohlryn 주문도 이 counter에 포함된다. Ohlryn은 외부 주문을 가져오거나 취소·교체·
flatten하지 않는다.

같은 symbol 충돌은 order gate를 닫거나 전략 판단을 멈추지 않고, 위험을 줄이는
주문은 그대로 나간다. 이 실행이 소유하지 않은 일반 거래소 주문(운영자의 수동 지정가
주문 등)은 아무것도 막지 않는다. 전체 대조 — startup, 그리고 주문 스트림 재연결 뒤 — 는
거래소 포지션이 전략 합과 다른 symbol(이후 조회에서 맞을 때까지)과, 소유하지 않은
조건부 주문(다른 엔진이나 수동으로 건 손절)이 걸린 symbol(완전한 미체결 조회에 더 이상
보이지 않을 때까지)의 노출 증가 주문을 보류한다. 그런 손절은 새 진입이 연 포지션에서
발동해 장부 모르게 닫을 수 있기 때문이다. 주기 감사는 주문 스트림이 정상인 동안 그런
불일치를 알리고 둘이 다시 맞으면 보류를 풀 뿐, 새로 보류하지 않는다. 노출 증가 주문이
나갈 수 있는지는 스트림이 답한다. 소켓이 살아 있고 마지막 전체 대조가 덮은 소켓이면
나가고, 끊긴 순간부터 재연결 대조가 끝날 때까지 보류한다. 주문 스트림이 없는
거래소는 마지막 감사로 답한다. (Bybit의
조건부 **지정가** 주문은 일반 지정가로 조회되므로 진입을 보류하지 않는다.) 그 밖에는 Ohlryn이
verified-run, 명시적 order enable, margin/leverage, safety limit을
그대로 거쳐 전략 주문을 제출한다. 이후 one-way netting, reduce-only 강제, rejection의
실제 결과는 거래소가 판정하고 Ohlryn은 그 결과를 관측한다. 실제 계좌 상태를
감추려고 전략 원장을 바꾸거나 외부 수량을 임의 전략 trade로 채택하지 않는다.

#### 운영자 자신의 보유분

운영자는 같은 계좌에서 자기 몫의 포지션을 예약 owner `manual` 아래에 둘 수 있다
([운영자 제어](operator-controls.md) 참조). 그러면 계좌가 들고 있어야 할
수량은 `Σ strategies + manual`이고, 그 나머지만 진입을 보류하고 불일치 알림을 일으키는
설명되지 않는 차이가 된다. portfolio 전략의 계좌 확인과 펀딩 귀속도 같은 정의를 쓴다. 수동
보유분은 그 owner 이름으로 낸 주문, 계좌 주문 이력이 Ohlryn 밖(거래소 앱이나 API)에서 낸 것으로
보여 주는 체결 -- 거래소가 스스로 낸 강제청산·자동 디레버리징·정산은 제외 -- , 운영자가
명시적으로 등록한 차이로 생긴다. 어떤 전략에게도 넘기지 않는다. 수동 보유분의 청산 단계, 손절
리스크 이력, 레버리지 규칙은 [운영자 제어](operator-controls.md)에 있다.

one-way 계좌에서는 거래소가 수동 보유분과 전략 포지션을 하나로 합친다. 그래서 다음 규칙으로
전략의 감소 주문이 수동 수량을 건드리지 않게 한다.

- 전략 청산은 자기 원장으로 수량을 정하고 reduce-only가 아니므로 정확히 전략 몫만 가져간다.
  수동 보유분이 반대 방향이면 -- 전략 숏 1.028과 운영자 롱 0.002, 계좌로는 숏 1.026 -- 청산은
  1.028을 사고 계좌는 롱 0.002로 넘어가며, 그것이 그대로 남은 수동 보유분이다. 전략과 같은
  방향의 수동 보유분도 같은 방식으로 남는다.
- 거래소 take profit은 reduce-only이고 reduce-only는 계좌 순포지션 기준이므로, 닫는 방향으로
  계좌가 가진 수량 이하로만 건다: 위 예에서는 1.026이다. Binance는 포지션보다 큰 reduce-only
  주문을 거절할 수 있다고 문서화하고, Bybit은 줄이거나 취소한다. 크기가 더 이상 보낼 수량이
  아닌 대기 target(더 크거나, 반대 owner 때문에 줄여 건 뒤 손대지 않았는데 그 owner가 사라진 것)은 먼저 취소한
  뒤에만 다시 걸고, 그 방향으로 남은 수량이 없으면 target을 걸지 않는다. 전략의 나머지는 전략
  몫으로 남아 거래소 손절이 덮고 청산 신호가 닫으며, 둘 다 reduce-only가 아니다.
- 거래소 최소 주문 금액에 못 미치는 감소 주문은 계좌가 그 방향으로 충분히 들고 있을 때만
  reduce-only로 보낸다. 반대 방향 수동 보유분이 이를 막을 수 있으며, 그때는 지금처럼 수동
  청산하라고 보고한다.

같은 종목을 전략과 수동 보유분이 함께 들고 있으면 펀딩을 나눠 배분하지 않는다. 둘 다 들고
있는 동안 그 종목의 펀딩은 미배분으로 남는다. 수동 손익은 보유분 옆에만 보이고 전략 수치에는
들어가지 않는다. hedge mode 계좌는 지원하지 않는다: 포지션은 symbol 단위로 대조하고 주문에는
position side가 없다.

### stop loss와 take profit을 어디서 강제하는가

`custom_stop_loss`와 `custom_take_profit`은 포지션이 열려 있는 동안 봉마다 한 번,
update 컨텍스트와 새 봉의 시가로 묻는다 — 백테스트가 묻는 방식 그대로다. 봉 마감
사이에는 마지막으로 답한 수준을 가격 스트림과 대조할 뿐, 가격 때문에 콜백을 다시
부르지 않는다. 백테스트와 다른 것은 그 답을 **어디서 강제하는가**뿐이다. 백테스트는 자기 거래소 규칙이 없어 어느 쪽이든 해석한 가격에
체결한다. 다만 각각이 **언제** 발동할 수 있는지는 따르며, 표 아래에 적었다. 각각
자기 `placement`를 갖는다. 프로세스보다 오래 살아야 하는 stop과
그럴 필요 없는 target은 다른 결정이기 때문이다.

| `placement` | 무엇을 하는가 | 무엇을 치르는가 |
|---|---|---|
| `local` (기본) | 엔진이 거래소가 미는 가격마다 수준과 대조해 닿으면 시장가로 닫는다. 백테스트의 stop을 해석하는 바로 그 함수가 판정한다 | 프로세스가 죽어 있는 동안 아무것도 보호하지 않는다 |
| `venue` | stop 주문이 거래소에 남고 stop이 움직이면 교체한다. 거래소에 살아 있는 손절이 없는 수량 — 옮기는 중, 거부 뒤, 조건부 주문을 받지 않는 거래소 — 은 엔진이 `local`처럼 감시한다 | 엔진이 읽은 가격이 아니라 거래소 자신의 규칙으로 발동하므로 백테스트가 발동하지 않을 자리에서 터질 수 있다 |

`both` — 거래소 주문과 로컬 감시가 같은 수량을 두고 경쟁하는 것 — 는 더 이상
배치가 아니며 적힌 문서는 거부된다. 조건부 주문을 받지 않는 거래소의 `venue`
target은 엔진이 `local`처럼 감시한다. 전략마다 어느 쪽인지는 `live doctor`와 시작
로그에 보인다.

전략의 `calendar` 밖에서는 보유 포지션에 대해 아무것도 판정하지 않는다. 로컬로
감시하는 stop·target, 청산 신호, 증감, 그리드 사다리 모두 멈춘다. session이
닫힌 동안 뚫린 stop은 session이 열릴 때 처리한다. 거래소에 걸어 둔
주문은 거래소가 그대로 체결하므로, `venue` stop은 닫힌 session 동안에도
포지션을 보호한다. 대신 전략이 거래하지 않는 시간의 움직임에 발동할 수 있다.
백테스트도 같은 규칙을 따른다. 로컬로만 감시하는 전략은 calendar 밖의 candle을
로드하지 않고, 거래소 주문이 있는 전략은 시장의 candle을 로드해 그 주문만
체결한다.

랭킹하는 전략은 봉마다 한 번, 그 봉이 만든 후보 전부와 함께 묻는다. 돌려준
순서가 취해지는 순서이며, 스스로 선언한 보유 상한에 닿을 때까지다. 그 상한은
전략이 **모든 종목에 걸쳐** 들고 있는 것을 세는데, 그건 거래소가 답할 수 없는
유일한 질문이다 — 계좌의 포지션은 알아도 그것이 누구 것인지는 모른다. 아직
도달하지 않은 돌파는 아예 후보가 되지 않는다. 후보란 지금 일어날 진입이고,
그래야 서로 비교된다.

grid 사다리는 또 다르다. 결정 하나가 아니라 서 있는 선언이므로, driver는 거래소의
장부를 그것과 같게 유지한다 — 빠진 레벨을 걸고 떠난 레벨을 거둔다. 백테스트는
캔들이 레벨에 닿으면 채우고, 거래소는 그 자리에 지정가 주문이 있으면 스스로
그렇게 한다. 레벨은 그것이 몇 번이고 어디에 앉아 있는지로 이름 붙으므로, 하나를
옮기는 것은 주문 하나를 거두고 다른 하나를 거는 일이다.

상주하는 진입 주문은 그것을 요청한 캔들의 것이고, 캔들은 끝난다. 그 주문에는
timeframe이 인내로 주어져서, 끝내 발동하지 않은 것은 그 캔들이 끝나는 바로 그때
거두어진다. 백테스트가 주는 것도 그게 전부다 — 목표가는 캔들 하나의 고저에
대해 해석되고 잊힌다.

target은 포지션을 통째로도, 일부만도 가져간다. `TakeProfitRequest`의 `percent`가
1 미만이거나 `amount`가 보유량보다 작으면 줄이고 나머지를 남긴다. 다음 봉 마감이 더
작아진 포지션을 보고 그다음 레벨을 묻는다 — 백테스트는 사다리 전체를 캔들 하나
안에서 걷는데, 그쪽 체결은 즉시이고 이쪽은 아직 체결되지 않은 주문이기 때문이다.

stop과 target은 나란히 상주하며, 하나가 움직여도 다른 하나를 거두지 않는다.
닫힌 포지션 뒤에 남은 stop은 다음 포지션을 여는 주문이다. 그래서 포지션을 닫은
주문은 정산되는 순간 그 포지션을 보호하던 것을 거두고, 봉 마감은 발견한 것을
취소한다. 주문은 reduce-only이며 그것이 같은 문제에 대한 두 번째 가드다.

잠깐이라도 없는 stop은 없던 stop이므로, 두 가지를 따로 둔다:

- **옮기는 중인 stop의 수량은 옮기는 동안 엔진이 감시한다.** 기존 주문을 거두고
  사라진 것이 확인된 뒤 새 주문을 걸며, 그 사이에는 엔진이 수준을 직접 들고 가격이
  닿으면 시장가로 닫는다.
- **상주하는 stop은 만료시키지 않는다.** 마감을 넘긴 보통 주문은 취소한다.
  체결을 무한히 기다리는 것은 계획이 아니기 때문이다. 보호 주문은 정반대다 —
  상주가 계획이고, 그 마감은 인내의 한계가 아니라 폴링 주기다.

실행이 하지 **않는** 것: 자기가 걸지 않은 조건부 주문은 취소하지 않는다.
checkpoint를 잃은 프로세스가 남겼거나 손으로 건 것은 startup과 이후 감사에서
관측하고 그대로 둔다 — 원장이 설명 못 하는 포지션에 취하는 것과 같은 태도다.

### driver가 구동하는 것과 거부하는 것

이 driver가 구동하지 않는 콜백은 전부 **실행이 시작되기 전에** 이름으로
거부된다. 전략의 stop loss가 한 번도 실행되지 않았는데 성공을 보고하는 실행은
다른 전략에 대한 보고를 하고 있는 것이다.

| 구동한다 | preflight에서 거부한다 |
|---|---|
| `calculate_indicators`, `calculate_entry_trend`, `calculate_exit_trend` | |
| `bot_start`, `bot_end`, `grid_entries` | |
| `custom_stop_loss`, `custom_take_profit` | |
| `adjust_trade_position`, `position_adjustment_enable` | |
| `confirm_trade_entry`, `long_entry_target`, `short_entry_target` | |
| `rank_candidates`, `max_open_trades` | |
| `custom_stake_amount`·`param_schedule` | |
| `get_entry_order`·`get_exit_order`·`get_adjust_order` | |
| `custom_exit`, `after_close_position` | |
| `can_short`, `exit_profit_only`, 선언된 레버리지 | |

**오른쪽 열은 현재 비어 있다.** 열을 지우지 않고 그렇게 두는 이유가 있다. 왼쪽
열을 믿을 수 있게 만드는 것은, 이 driver가 존중할 수 없는 선언이 있었다면
오른쪽에 나타나고 실행을 멈췄으리라는 사실이다. 그래서 빈 열을 읽는 운영자는
누락이 아니라 보장을 읽는 것이다. `live doctor`는 둘 다 출력하고, 나열할 것이
없으면 "refuses nothing it is asked"라고 말한다.

**backtest는 `bot_start`만 호출하고 `bot_end`는 호출하지 않으며, live는 둘 다
호출한다.** 주문 선택을 포함한 거래 콜백 그룹은 두 모드 모두 실행하지만 체결
시점은 다르다. live 거부 열이 비었다고 두 모드의 시계나 리소스 정리 동작까지
같은 것은 아니다. 일반 capability preflight는 legacy filter 같은 미지원 요청을
여전히 거부한다.

parameter schedule은 백테스트와 같은 builder로 해석한다. 봉 마감마다 그 시점을
덮는 구간을 적용하며, 선언 구간이 끝난 뒤에는 base 값으로 돌아가지 않고 마지막으로
시작한 구간 값을 유지한다. scheduled key는 전략이 runtime-only라고 선언하지
않으면 분석을 다시 수행한다. `custom_leverage`는 schedule할 수 없다. 주문 활성
실행은 첫 판단 전에 계좌 leverage를 한 번 적용하므로 이후 sizing leverage가
움직이면 계좌 상태와 전략 산술이 갈리기 때문이다.

## 상태, 종료, 재시작

`runtime.directory`에는 공개 runtime artifact 다섯 가지가 있다.

| 파일 | 무엇인가 | 언제 생기는가 |
|---|---|---|
| `live.lock` | 배타적 소유권. 같은 디렉터리를 쓰는 두 번째 프로세스는 거부된다. coordinator 둘이 각자 주문 장부를 소유한다고 믿게 되기 때문이다 | 모든 실행 |
| `safety.lock` | safety 래치 전이를 줄 세우는 process lock. 0 바이트이며 래치 자체는 `trades.db` 의 한 행이다 | 래치를 처음 arm 하거나 halt 한 뒤 |
| `checkpoint.json` | aggregate 하나. 변경마다 원자적으로 교체된다. 어떤 crash 뒤에도 이전 상태 아니면 새 상태이며 그 중간은 없다 | 저장할 주문 상태나 position-reconciliation evidence가 생긴 뒤 |
| `trades.db` | 실행의 trade, capital 시계열과 인증된 baseline, 운영자 인박스, 그리고 전략이 `Repository`로 저장한 상태. 변경마다 한 행씩 쓰는 SQLite | 모든 실행 |
| `events.jsonl` | 배달된 실행·reconciliation 이벤트 한 줄씩 | 둘 중 하나가 이벤트를 만든 뒤 |
| `bot.log` | 실행이 남기는 자기 로그. 자정마다 회전하고 30 일 보관. 같은 줄이 stderr 로도 나가며, 이 실행이 받은 자격 증명은 양쪽에서 지워진다 | 매 실행 |

기본 읽기 전용 실행에는 주문 상태가 없으므로 보통 lock과 `trades.db`만 남고
checkpoint와 이벤트 로그는 없다. 주문 artifact 부재는 「기록되지 않음」이지 빈
healthy 주문 장부가 아니다.

process lifecycle과 시장 상태는 여기 없다. 예전에는 `observation.json`과
`monitor.json`으로 썼고, 그것은 자기 것이 아닌 runtime을 다른 프로세스가 지켜보라고
있었다. 이제 그런 프로세스는 없고 — 관측 API는 run 안에서 서빙된다 — 멀리서 읽는
리더는 그 거리를 두 번 치렀다. 한 번은 쓰는 쪽에서, 또 한 번은 run이 밑에서
움직이지 않았음을 증명할 수 없을 때 거절하는 쪽에서. API는 대신 run 자신의 상태를
받는다 — recorder가 쥐고 있는 문서와 coordinator 자신의 주문 snapshot이다. 둘 다
마지막 task만큼 신선하고 따라잡힐 대상이 아니므로, `runtime-updating`이라는 답은 이제
존재하지 않는다. 프로세스보다 오래 살아야 하는 것 — 수익률을 재는 계좌 baseline은
`trades.db`에 있다.

각 거래는 진입할 때의 계정도 함께 기록한다. 전략 weight를 곱하기 전 계정의 실현 자본
(`entry_account_capital`, 지갑 잔고), 그때 계정 전체의 미실현 손익, 그 전략의
`capital_weight`다. 콘솔은 비율을 저장하지 않고, 물을 때 이 값으로 거래의 리스크를
계산한다. 초기 손절이 그 실현 자본(`risk_pct`) 또는 equity(`risk_pct_equity`)에서
차지했을 비율이다. 백테스트도 거래에 같은 세 값을 기록한다. 미실현 값은 run이 이미 하는
계정 읽기에서 가져오므로 최대 한 번의 읽기만큼 지난 값일 수 있다. `trades.db`는 run이
열 때 스키마에 추가된 컬럼을 덧붙이므로, 오래된 장부도 따로 마이그레이션할 필요가 없다.

배달은 설계상 **at-least-once**다. 이벤트는 sink 호출이 성공할 때까지 checkpoint에
남으므로, 그 사이의 crash는 같은 `event_id`를 잃는 대신 다시 배달한다. 이벤트당
정확히 한 번 움직여야 하는 소비자는 줄 수가 아니라 `event_id`를 기준으로 삼는다.

`SIGINT`와 `SIGTERM`은 정상 종료다. 진행 중인 task가 끝나고 모든 자원이 획득한
순서의 역순으로 반납된다. startup이 도중에 실패해도 같은 되감기가 일어난다 —
열린 거래소 세션은 닫히고 lock은 풀린다 — 그래서 거부된 시작이 다음 실행을
막아 두는 일이 없다.

재시작하면 프로세스는 checkpoint를 읽고 거래소가 보고하는 것과 대조한다.
**거래소의 미체결 목록에 없다는 것은 종료의 증거가 아니다.** 알고 있던 주문은
관측이 종료 상태를 이름 붙일 때까지 계속 소유된다. 재시작이 불확실성을 조용히
취소로 바꾸지 않는다.

### 매니페스트 하나, 봇 여러 대

배포 manifest는 봇마다 전략 문서 목록, environment 파일, monitor port, 명시적인
실행 위치를 이름 붙인다. 형식은 TOML이며, 옛 JSONC
`config`/`live` manifest는 받지 않는다.

```bash
ohlryn live run    --deploy deploy.toml --bot paper
ohlryn live doctor --deploy deploy.toml --bot paper
```

```toml
repository = "."

[monitor]
host = "0.0.0.0"
allow_origin = "http://127.0.0.1:5173"

[servers.server1]
host = "ops@10.0.1.20"
root = "/var/lib/ohlryn"

[bots.bot_a]
server = "server1"
strategies = ["configs/strategy-a.json", "configs/strategy-b.json"]
environment_file = "env/bot-a.env"
monitor_port = 8014

[bots.paper]
server = "local"
strategies = ["configs/strategy-a.json"]
environment_file = "env/paper.env"
monitor_port = 8114
notifications = "none"
```

전략 경로는 `repository`를, environment 경로는 manifest를 기준으로 해석한다.
Environment 파일은 `EXCHANGE`(`binance` 또는 `bybit`)로 거래소를 선언하며, 이
값이 자격증명 환경변수 이름, 거래소, candidate 검증 데이터를 정한다. 로컬 봇은 `server = "local"`을 반드시 쓰고, 원격 봇은 선언한 서버를
이름 붙인다. Monitor host와 허용 browser origin은 공통이다. 각 봇은 port를
정하며 Basic 인증은 environment 파일의 `WEB_USERNAME`과 `WEB_PASSWORD`를
항상 읽는다.

조립할 때 Ohlryn은 나열한 전략 문서를 `OHLRYN_ROOT` 아래의 bot 문서 하나로
합친다. 공통 account와 위험 설정은 같아야 한다. 봇의 레버리지는 전략에서 오며,
전략 문서는 계좌 전체 상한으로 `account.margin.max_leverage`를 쓸 수 있고 배포가
따로 넣는 값은 없다. 각 원본 문서의 `cost_model`은
해당 전략으로 복사되어 그 전략의 체결 비용에 쓰인다.

**`live doctor --deploy`는 한 봇에게 물을 수 없는 질문에 답한다.** 조립 입력을
검사하고 활성 봇끼리 서버 port가 겹치거나 같은 거래소 API 키를 쓰면 거절한다.
키는 비교할 때만 해시하며 출력하지 않는다.

### 봇을 기계에 올리기

`ohlryn build-candidate`는 검증한 후보를 봉인한다. `deploy plan`은 기록 없이
배포 단계를 읽는다. `deploy apply --candidate DIGEST`는 대상 상태를 다시 확인하고
비교와 rollout 계획을 보여 준 뒤 터미널에서 실행을 확인한다. 비대화형 실행은
`--yes`가 필요하다.

```bash
ohlryn build-candidate --deploy deploy.toml --bot bot_a
ohlryn deploy plan --deploy deploy.toml --bot bot_a --candidate <digest>
ohlryn deploy apply --deploy deploy.toml --bot bot_a --candidate <digest> --yes
```

Candidate 빌드는 bot 문서를 조립하고 source를 snapshot하고 설치된 CLI의
정확한 Ohlryn Git commit을 빌드한 뒤 검증 백테스트를
실행한다. 전략 코드의 정본은 Ohlryn이 아니라 전략 프로젝트가 계속 소유하고,
candidate에는 배포용 불변 snapshot만 담긴다. Candidate 선택은 manifest 필드가 아니다. 이전 candidate를 명시하려면
`--candidate <digest>`를 쓴다.

원격 순서는 **싣고, 확인하고, 재시작**이다.

1. 불변 capsule과 candidate를 전송하고 byte를 검증한다.
2. release를 materialize하고 등록한다.
3. 옛 프로세스가 도는 동안 `live doctor`를 실행한다.
4. candidate를 활성화하고 systemd unit을 설치한다.
5. needrestart 제외 규칙을 설치하고 검증한다.
6. 재시작한 뒤 같은 unit 프로세스가 active를 유지한 채 run이 시작 완료(복구 통과, 모든 전략
   시작)를 출력할 때까지 기다린다.

이미 활성인 candidate를 다시 적용하면 1·2단계를 건너뛰고, 4단계에서 활성화 대신 그
candidate가 아직 활성인지 확인한다. 환경 파일과 unit만 다시 설치하고 재시작하며 registry는
바꾸지 않는다.

로컬 봇은 `ohlryn live run --deploy ...`로 실행하며 원격 deploy 대상이 아니다.
다른 writer에서 계좌를 옮기는 것은 여전히 별도의 운영 전환이다.

### 실행이 남기는 자기 로그

`ohlryn live run` 은 `runtime.directory` 에 `bot.log` 를 쓰고 같은 줄을 stderr
로도 보낸다. 둘 다인 것은 의도다 — 파일은 운영자 화면의 `/logs` 가 읽고
재시작을 넘어 남는 것이고, stderr 는 서비스 매니저가 수집하는 것이다. stdout
은 호출자가 읽을 것을 위해 비워 둔다.

여덟 글자보다 짧은 값은 맞추지 않고 모양 규칙에 맡긴다. 그 길이에서는
"자격 증명"이 보통 글자와 구분되지 않아서, `s` 를 맞추면 그 글자가 든 모든 줄이
잡음이 된다. 어느 변수가 그런지는 실행이 기동할 때 한 번 말한다 — 조용히 사라진
보호는 애초에 주장하지 않은 것보다 나쁘다.

**자격 증명은 어느 쪽에도 닿지 않는다.** `venue.credentials.*_env` 와
`runtime.notifier.token_env` 뒤의 값은 포맷 시점에 지워지므로, 같은 줄이 두
목적지로 가는 길에 똑같이 깨끗해진다 — traceback 도 그렇다. 그 텍스트는 포맷된
뒤에야 존재하기 때문이다. 비밀처럼 *보이는* 값도 지운다: `Authorization` 헤더,
키처럼 이름 붙은 필드, 비밀번호가 들어간 URL. 남의 라이브러리가 자기 요청을
찍을 때 어느 값이 비밀인지 알려줄 의무는 없다.

`--log-level` 이 한 실행의 레벨을 정하고 기본값은 `INFO` 다. 배포 설정이 아니라
진단 플래그다.

이것을 프로세스를 띄우는 쪽에 맡기지 않고 엔진이 소유하는 이유는, 로그에
필요한 두 사실이 엔진만 가진 것이기 때문이다 — 어느 디렉터리가 릴리스를 넘어
사는지, 그리고 어느 값이 이 실행의 자격 증명인지. 그러지 않으면 호스트 없이
띄운 봇은 로그를 남기지 않고 자기 키를 저널에 찍는다.

## 주문 열기

서로 독립인 두 가지가 동의해야 하고, 둘 중 어느 쪽도 다른 쪽의 사본이 아니다.
하나는 당신이 요청한 것이고, 다른 하나는 전략에 관한 사실이다.

**1. 문서가 요청한다.**

```jsonc
{
  "runtime": {
    "orders": "enabled"
  }
}
```

명령줄에 두 번째 opt-in은 없다. 배포된 프로세스는 한 번 쓰인 유닛 파일이
띄우므로, 매번 타이핑해야 하는 플래그는 어차피 그 파일에 살았다 — 관문이
아니라 의례다.

**2. 모든 전략이 자기를 검증한 실행과 여전히 맞는다.**

```jsonc
{
  "strategies": [
    {"id": "momentum", "live": {"verified_run": "runs/run-1b982bb3"}}
  ]
}
```

이미 만든 백테스트 실행 디렉터리다. 조립 시 manifest의 엔진 version 문자열과
전략 source digest를 대조한다. resolved `spec` object가 있으면 strategy params,
종목별 params, inline schedule, 고정 historical instruments, timeframe, 보조 봉·이력 예산·event timing, calendar도
비교한다. 이 검사 항목이 다르면 시작을 거부한다. selector-only 전략은 비교할 고정 목록이
없으므로 selector의 membership 정책(historical 종목을 정하지 않는 `refresh_interval_seconds`를
뺀 모든 필드)을 대신 비교한다. 따라서 고정 목록 run은 selector-only 문서를 검증하지 못하고,
그 반대도 마찬가지다.

계산한 fingerprint component를 **전부 대조하는 것은 아니다.** margin과
live 갱신 주기·order-policy 선언은 저장된 run과 비교하지 않으며, 계산한 semantic
aggregate도 저장 aggregate와 대조하지 않는다. resolved `spec` object가 없는
manifest는 거부하므로 봇 문서를 다시 backtest해야 한다. 현재 backtest artifact를
사용하고 나머지 입력은 명시적으로 검토해야 한다. `live doctor`가 fingerprint를
계산했다는 사실은 모든 component를 대조했다는 증거가 아니다.

**모든** 전략이다. 하나가 검증됐다는 이유로 셋을 거래하는 프로세스는 검증되지
않은 둘을 거래하는 것이다.

여전히 증명하지 못하는 것은 그 실행이 좋았다고 누가 말했는가다.
완전한 preflight라면 입력 셋을 묶을 것이다 —
run artifact, 엔진 build receipt, verification receipt. 배포된 candidate는 그
체인의 일부를 갖는다. 원래 run manifest 옆에 봉인된 `candidate.json`이 같은 엔진·
전략 소스·문서·의존성 lock과 대상의 설치·import receipt로 그 실행을 이 대상에
묶는다. 대상의 의존성 조합에서 전체 백테스트를 했다고 증명하지는 않는다. 그 증거가
없는 legacy 실행에는 이것도 없으므로, 거기서 `verified_run`은 「운영자가 자기가
검증한 실행을 가리켰다」는 뜻이고 receipt 체인이 말해 주는 것이 아니다. 실행을
계좌에 묶는 것도 없다. `live doctor`가 두 목록을 모두 찍으므로, 무엇이
확인됐는지 가정하지 말고 읽어라.

!!! warning "거래소가 제공한다면 testnet에서 리허설하라"

    `venue.testnet`은 실행이 리허설 endpoint를 원한다고 말하는 방법이다.

    ```jsonc
    {"venue": {"testnet": true}}
    ```

    이 패키지가 제공하는 커넥터 중 Binance USDⓈ-M은 리허설 endpoint를
    발행하고 Bybit V5는 발행하지 않는다. 그래서 Bybit 리허설에는 직접 만든
    `connector` plugin이 필요하다.

    `live doctor`는 셋 중 무엇이 일어났는지 별도 줄로 말한다. testnet을
    요구하지 않았거나, 요구했고 커넥터가 그 위에 있다고 **확인**했거나,
    요구했지만 커넥터가 어느 endpoint를 썼는지 말하지 않는다. 세 번째는
    믿고 쓸 리허설이 아니다 — 임의 키워드를 받는 커넥터는 `testnet`을 받아
    무시할 수 있다. 인자 자체를 받을 수 없는 커넥터와, 받고서 testnet이
    아니라고 보고하는 커넥터는 둘 다 그 자리에서 거부된다.

먼저 `ohlryn live doctor --config bot.jsonc`를 실행하라. 아무것도 열지 않고 두
게이트를 모두 수행한 뒤 무엇을 증명했는지 보고한다. `ohlryn live run`에는
두 번째 주문 활성 flag가 없다. `runtime.orders`가 배포의 지속 의도이고,
verified-run 대조가 수정된 전략 의미를 거래하지 못하게 하는 독립 증거다.

!!! danger "이 지점을 넘으면 주문이 실계좌에 닿는다"

    두 관문을 모두 통과하면 `ohlryn live run`은 bot이 해석한 credential의 계좌에
    주문을 내고 취소한다. 첫 실행 전에 확인하라. 계좌가 의도한 그 계좌인지,
    설정이 서술하는 종목과 수량이 맞는지, `live doctor`를 돌려
    모든 줄을 읽었는지, 그리고 다른 전략의 checkpoint가 남지 않은 runtime
    디렉터리에서 시작하는지. 아래 절차로 그 runtime의 safety state도 명시적으로
    초기화하라. `runtime.orders: "enabled"`가 대신 초기화해 주지 않는다.

## 모의 거래(paper)

venue가 `credentials` 대신 `paper`를 적으면 검증된 전략을 계좌 없이 거래소의
실제 시장에서 돌린다. `runtime.orders: "enabled"`가 주문을 보내고, 주문은 paper
계좌로 간다. 봉·가격·종목 규칙·정산된 펀딩비는 모두 거래소 공개 엔드포인트에서 읽은
거래소 자신의 값이고, 주문은 프로세스가 다른 상태 옆에 두는 장부에서 체결된다.
그 사이의 driver·runner·coordinator·`trades.db` 전략별 원장·거래소 SL/TP·안전
래치·모니터 API·콘솔·텔레그램은 자금이 걸린 실행과 같은 코드를 탄다. 차이는 실행이
건네받는 venue 객체 하나에 갇혀 있기 때문이다.

```jsonc
{
  "venue": {
    "exchange": "binance",
    "market": "futures",
    "position_mode": "one-way",
    "paper": {"starting_balance": 10000, "slippage_bps": 2}
  },
  "runtime": {"directory": "runtime", "orders": "enabled"}
}
```

| 필드 | 뜻 |
|---|---|
| `venue.paper.starting_balance` | **새** 장부가 시작하는 정산 통화 잔고. 기본값은 검증한 백테스트의 시작 현금인 `account.initial_cash`. 이미 있는 장부는 자기 잔고를 유지한다 |
| `venue.paper.maker_fee` / `taker_fee` | notional 대비 비율(`0.0005`는 0.05%). 기본값은 백테스트가 매긴 수수료(`cost_model.commission`, 전략에 따로 있으면 그것)이고 둘에 똑같이 쓴다. 백테스트는 maker와 taker를 나누지 않기 때문이다. 전략마다 다르면 가장 높은 값이다 |
| `venue.paper.slippage_bps` | taker 체결이 본 가격보다 불리하게 치르는 폭(basis point). 기본값은 백테스트의 `cost_model.slippage`(`0.0002`는 2), 전략마다 다르면 가장 높은 값이다 |

paper 문서가 적으면 안 되는 것은 무시하지 않고 거부한다. `venue.testnet`(리허설
시장은 다른 시장이다)과 `runtime.orders: "disabled"`(paper 계좌는 주문을 보내는
실행이 거래한다)다. 함께 적는 `venue.credentials`에는 커넥터가 선언한
`MARKET_DATA_CREDENTIALS`, 즉 그 거래소 시세를 읽는 데 필요한 키만 적는다. 시세가
공개인 Binance·Bybit는 없고, 모든 시세에 서명하는 KIS는 앱 키와 앱 시크릿이다.
계좌번호나 주문에 서명하는 키처럼 그 밖의 키는 조립 단계에서 거부한다. 자금 계좌
문서로 오인되면 안 되는 문서가 바로 그것과 가장 닮은 문서이기 때문이다. `{}`는 모든
기본값을 쓰는 paper 계좌다.

**같은 관문을 통과한다.** paper도 모든 전략이 `verified_run`과 일치해야 한다.
받는 것은 계좌를 여는 권한과 다른 타입의 paper 권한이고, 그것으로 바꿀 수 있는
것은 paper 장부뿐이다. `live doctor`는 거래소 시세를 읽는 키 외에는 내보내지 않아도 통과하며
`orders: paper`, 장부 경로, 체결에 쓰는 수수료와 슬리피지를 출력한다. runtime의
safety state는 다른 실행처럼 초기화하라(아래 절). 새 `trades.db`는 paper에서도
`entry-halted`로 시작한다.

**장부가 체결하는 방식.**

- 시장가는 실행이 본 가격에서 `slippage_bps`만큼 불리하게 즉시 체결되고 taker
  수수료를 낸다. 백테스트와 같은 부호 규칙이다.
- 교차하는 지정가는 즉시 taker로 체결되되 지정가보다 나쁘지 않다. 교차하지 않으면
  대기하다가 가격이 닿을 때 자기 가격에 maker로 체결된다. 교차할 post-only는
  만료되고, 대기하게 될 IOC·FOK도 만료된다.
- `STOP_MARKET`·`TAKE_PROFIT_MARKET`은 가격이 트리거를 넘을 때까지 대기하다가
  트리거됐음을 보고하고 시장가로 체결된다. 놓자마자 트리거될 주문은 거래소처럼
  거부한다.
- `reduce_only`는 포지션 기준으로 지키고, 장부가 증거금을 댈 수 없는 노출 증가
  주문은 거부한다. 레버리지는 실행이 설정한 값이다.
- 펀딩은 포지션을 들고 있던 동안 거래소가 공표한 모든 정산 시각에, 그 순간의
  포지션에 대해, 정산된 비율과 가격으로 매긴다. 자금 실행의 거래소 원장과 같은
  비용 원장을 거쳐 `trades.db`에 들어간다.
- 거래소가 받지 않는 주문은 장부도 받지 않는다. 시장가·조건부 주문·클라이언트 주문
  ID가 없다고 선언한 거래소에서는 그 주문을 거래소처럼 거부한다.

**현금 주식 거래소에서는**(KIS처럼 마진이 없다고 선언한 거래소):

- 장부는 현금 계좌다. 매수는 현금, 즉 잔고에서 보유 주식 원가와 대기 매수가 묶어 둔
  금액을 뺀 값으로 치르고 평가익은 쓰지 않으며 레버리지는 1이다. 매도는 보유 주식 중
  대기 매도가 이미 내놓지 않은 만큼만 가능해서 어떤 주문도 숏을 열지 않는다.
- 거래소 시간(`nyse_rth`, 백테스트가 주식을 체결하는 달력)을 지킨다. 거래소가 닫힌
  동안은 아무것도 체결하지 않고 시장가는 거부하며, 교차할 지정가는 다음 세션 안의
  가격이 닿을 때까지 대기한다. 주문은 브로커가 취소하듯 낸 세션의 마감에 만료된다.
- 배당락일을 들고 넘긴 주식(배당락일 전에 산 주식)의 현금 배당은 거래소가 금액을 처음
  밝힐 때(KIS는 지급 무렵) 세전 금액으로 한 번 현금에 들어온다. 입금이 아니므로 현금
  흐름으로 보고하지 않고, 자금 계좌의 배당처럼 현금으로 보인다.

대기 주문은 실행의 가격 스트림이 밀어 주는 가격마다, 주문을 내거나 조회하기
직전마다, 그리고 최근에 밀려온 가격이 없으면 REST로 읽은 가격에 대해 1초마다
검사한다. 그 사이에 넘었다가 되돌아온 가격은 보지 못한다. 계좌 조회는 아무것도
체결하지 않고 장부를 그대로 보고한다. 장부가 스스로 체결한 것은 그 순간 프로세스
내부 주문 스트림으로 실행에 전달된다. 자금 실행이 거래소 스트림이 연결된 동안
체결을 듣는 방식과 같다.

**남기는 것.** `runtime/paper_venue.db`가 모든 주문·체결·포지션·레버리지 설정·펀딩
정산·받은 배당과 잔고를 가진다. 재시작하면 이것을 다시 읽고, 원장 대 거래소 대조까지 자금
실행이 거래소에서 복구하는 것과 똑같이 복구한다. 지우면 새 계좌로 시작한다.
`trades.db`와 서로를 설명하므로 둘을 함께 보관하라.

paper 실행과 계좌 실행은 `runtime.directory`를 함께 쓰지 않는다. `trades.db` 원장은
자기가 어느 계좌를 설명하는지 모르므로, 조립 단계에서 paper 장부가 있는 디렉터리는
계좌 실행(`disabled` 포함)에 대해 거부하고, 계좌 실행이 주문이나 거래를 기록한
디렉터리는 paper 실행에 대해 거부한다. 전략을 paper에서 계좌로 옮기는 것은 새
디렉터리이고, safety state도 다시 초기화한다.

**드러나는 곳.** 모니터 API의 process 절은 `orders_enabled: true` 옆에
`order_mode: "paper"`를 싣고, 콘솔은 봇에 Paper 배지를 붙이며, 텔레그램은 이
실행의 모든 메시지에서 서버 이름을 `<이름> · PAPER`로 적는다.

| | `disabled` | `paper` | testnet | `enabled` |
|---|---|---|---|---|
| 판단하는 시장 | 실제 | 실제 | 리허설 거래소의 시장 | 실제 |
| 주문 | 없음 | 실행 자신의 장부에서 체결 | 리허설 거래소 | 실계좌 |
| 원장·보호 주문·복구 경로 | 타지 않음 | 탄다 | 탄다 | 탄다 |
| 키 | 필요 | 없음, 또는 시세를 읽는 키 | 리허설 키 | 필요 |
| verified run 요구 | 아니오 | 예 | 예 | 예 |

paper가 모델링하지 않는 것: 호가 깊이, 대기열 순번, 부분 체결, 청산, 자동
디레버리징(ADL). paper 체결은 실제 주문이 받을 수도 있었던 체결이지 받았을 체결이
아니다. 그러니 paper 결과는 실제 시장에서의 전략과 엔진의 처리로 읽고, 계좌가 벌었을
금액으로 읽지 않는다.

paper 계좌 하나는 실행의 모든 전략에 같은 수수료와 슬리피지를 매긴다. 주문은 전략
정보가 없는 거래소 인터페이스로 장부에 오기 때문이다. 그래서 전략마다 백테스트
`cost_model` 요율이 다르고 `venue.paper`가 값을 적지 않으면, 그중 가장 높은 값을 모두에
매긴다. 어느 전략의 paper 결과도 제 백테스트 가정보다 유리하지 않지만, 낮게 가정한
전략은 백테스트보다 더 낸다. 백테스트와 정확히 비교하려면 `venue.paper`에 비용을 적거나
그런 전략을 각자의 paper 봇으로 나눈다.

## Runtime safety-control

Safety-control은 노출을 늘릴 수 있는 운영 권한이다. 경제적 리스크 정책과는
별개다. 정상 시장에서 진입 크기나 포지션 청산을 정하는 그 정책은 엔진이 실행하지
않는다. Safety-control은 운영 incident에 반응하며 `runtime.orders`와
verified-run이 만든 구조적 capability를 좁힐 수만 있다. 닫힌 capability를 열지는
못한다.

래치는 runtime 원장 안의 한 행이다. 운영자 인박스와, 래치가 막는 주문이 같은
파일에 있다. 유효한 상태는 schema version, 단조 증가 revision, `running` 또는
`entry-halted`, current incident id, 발생 시각, trigger, source, public-safe
reason을 담는다. `entry-halted`는 restart 뒤에도 남고 첫 strategy decision 전에
적용된다. missing·unreadable·corrupt 상태는 모두 효과상
`entry-halted`이며, 어느 것도 조용히 `running`으로 복구하지 않는다.

파일로 남는 것은 `safety.lock` 하나이고, 의도적이다. 노출 admission 은 그것이
허가한 거래소 제출 전구간에 걸쳐 열려 있다. halt 가 이미 허가된 주문이 아직
날아가는 중에 성공을 보고하지 않게 하려는 것이다. SQLite 쓰기 트랜잭션을 그만큼
오래 잡으면 같은 런이 기다리고 있는 체결을 원장에 쓰지 못한다 — 래치가 자기가
멈추려던 거래를 멈춰 세우게 된다. 이 락은 0 바이트이고 자라지 않으며
owner-only(`0600`)로 유지된다.

그래서 새 디렉터리는 synthetic incident id `uninitialized`로 시작한다. 상태를
확인한 뒤 첫 `running` revision을 의도적으로 만든다.

```bash
ohlryn live safety status --config bot.jsonc
ohlryn live safety re-arm --config bot.jsonc --incident-id uninitialized
```

`ohlryn deploy apply`로 배포한 봇은 둘 다 필요 없다. 봇을 시작하는 apply가 한 번도 켜진
적 없는 runtime 디렉터리를 켜고, 그것만 켠다([배포](deploying.md#candidate-빌드와-배포)).

관측 화면에 공개해도 되는 reason으로 로컬 halt를 건다.

```bash
ohlryn live safety halt --config bot.jsonc --reason "account observation degraded"
ohlryn live safety status --config bot.jsonc
ohlryn live safety re-arm --config bot.jsonc --incident-id <current-incident-id>
```

`re-arm`은 `status`가 지금 보여 주는 정확한 incident를 지정해야 한다. 새 halt마다
새 incident와 revision이 생기므로 오래된 복구 명령은 더 최근 incident를 지우지
못한다. corrupt·unreadable 문서는 이 CLI가 re-arm하거나 덮어쓰지
않는다. 손상 artifact를 보존·진단한 뒤 의도적으로 격리하면 `status`가 다시
`uninitialized`를 보고하고 위 초기화 명령을 쓸 수 있다.

entry-halted 중에도 process, 전략 판단, account/order/fill reconciliation과
observation은 계속된다. `CancelOrder`, 전략의 logical `DECREASE`, protective submit도
계속된다. strategy-risk `INCREASE`인 `SubmitOrder`만 억제된다. latch가 닫히는 순간 —
run 안의 자동 trip이든, 실행 중인 봇의 API를 거친 운영자의 `safety halt`든 — 과 매
시작 시 한 번, runner는 Ohlryn coordinator가 소유한 non-terminal·logical-increase
주문만 취소하는 방향으로
수렴한다. venue `reduceOnly`는 safety 분류가 아니다. primary strategy decrease는
one-way 일반 signed order로 남고, 명시적인 account-level protector만 그 wire flag를
설정한다. external/manual 주문이나 position은 adopt·cancel·
flatten하지 않는다. 노출 admission과 halt/re-arm은 같은 process-safe lock으로
직렬화한다. halt가 lock을 먼저 얻으면 뒤의 venue submit은 시작하지 않는다. submit이
먼저 얻으면 해당 venue call이 반환될 때까지 halt는 성공을 보고하지 않는다. 이 주문은
이미 in-flight였으므로 막았다고 주장할 수 없다. ACK 뒤 Ohlryn-owned로 관측되면 다음
safety refresh에서 취소하며, 그 전에 venue가 체결할 수 있는 race는 남는다.

`ohlryn live safety halt`와 `re-arm`은 실행 중인 봇이 있으면 그 봇을 거친다. 봇은 자기 API가
어디서 답하는지를 runtime 상태 옆 `api.json`에 적어 두고, 이 명령에는 API와 같은 운영자
자격증명(`WEB_USERNAME`, `WEB_PASSWORD`가 기본)이 필요하다. 봇이 없으면 전처럼 ledger를 직접
쓰고 다음 시작이 수렴한다. `halt`는 봇에 닿지 못해도(자격증명 없음, API 응답 없음·거절) ledger를
직접 쓰고 그 사실을 알리며, 실행 중인 봇은 다음 내부 점검(30초 안)에서 수렴한다. `re-arm`은
노출을 다시 여는 명령이라 그렇게 대체하지 않고 실패로 끝난다.

자동 trip은 양의 threshold를 명시했을 때만 존재한다.

```jsonc
{
  "runtime": {
    "safety": {
      "account_observation_failure_threshold": 3,
      "order_command_refusal_threshold": 2
    }
  }
}
```

account-observation 성공은 account streak만 reset한다. 성공적으로 route된 order
command는 command-refusal streak만 reset한다. threshold trip은 latch되고 자동
re-arm되지 않는다. threshold를 생략하면 그 trigger는 꺼지며 숨은 기본값은 없다.
external/unmanaged 주문, external/manual position, ledger와 venue의 reconciliation
mismatch는 advisory evidence일 뿐이다. safety-control을 trip하거나 판단을 멈추거나
거래를 막거나 shared-account state 변경 권한을 만들지 않는다.

읽기 전용 observation v1 snapshot은 public safety state, artifact status, revision,
incident와 reason을 bot별 server URL의 `/api/v1/snapshot`에 노출한다. combined
revision에도 safety 변경이 반영된다. server에는 halt·re-arm
route가 없다. config와 runtime 디렉터리에 접근하는 로컬 CLI만 mutation authority다.

이 pre-release contract는 required top-level `safety` projection과 `revision`의 safety
component를 추가하면서 의도적으로 `api_version: "v1"`을 유지한다. strict v1
consumer는 이 release와 함께 갱신해야 하며 검증된 example이 compatibility fixture다.
이후 incompatible shape는 새 API version을 요구한다.

## 뭔가 잘못됐을 때

| 보이는 것 | 무슨 뜻인가 |
|---|---|
| `another process already owns this runtime directory` | 다른 프로세스가 runtime lock을 보유하고 있다. 소유 프로세스를 확인하고 정상 종료한 뒤 같은 runtime 디렉터리와 원장으로 재시작하라. 같은 봇/계좌에서 `--runtime-dir`로 우회하면 기존 checkpoint 없이 두 번째 writer를 띄울 수 있다. POSIX에서는 프로세스 종료 시 lock이 해제되므로 lock 파일이 남았다는 사실만으로 잠금 상태를 판정하지 않는다 |
| `these environment variables are unset or empty` | venue credential이 가리키는 것을 배포가 내보내지 않았다. 메시지는 변수 이름만 말하고 값은 말하지 않는다 |
| `declares behaviour the live driver does not run` | 전략이 이번 릴리스가 라이브로 구동할 수 없는 콜백을 쓴다. 메시지가 각각의 이름과 이유를 든다 |
| `bot config strategy id must be a non-empty string` | inline 전략마다 stable `id`와 workspace에서 선택할 `class_name`이 필요하다 |
| `unknown strategy ... field: config` | 외부 strategy-config 참조는 철회됐다. `strategies[]` 안에 항목을 직접 서술하라 |
| `must be spelled 'module.path:attribute'` | plugin 참조에 attribute 쪽이 없다 |
| `was verified by Ohlryn <version> and this is Ohlryn <version>` | 가리킨 run이 다른 엔진에서 나왔다. 이 엔진으로 다시 검증하거나 그 run의 엔진을 사용하라 |
| `orders a read-only run cannot manage` | checkpoint에 살아 있는 주문이 있는데 이 실행은 취소할 수 없다. 주문이 활성화된 실행이 그 디렉터리를 넘겨받기 전까지 타임아웃이 구동되지 않는다 |
| `state: entry-halted` | 신규 노출이 차단됐다. artifact status, reason, current incident id를 읽고 원인을 해결한 뒤 그 incident를 정확히 지정해 re-arm하라 |
| `artifact: corrupt`, `unreadable` | 신규 노출은 fail-closed이고 CLI는 문서를 `running`으로 고치지 않는다. 보존·진단 뒤 의도적으로 격리하라 |
| `strategy <id> failed to decide (candle)` | 당신의 전략이 예외를 냈다. 그 전략의 이번 봉 판단은 잃었고 봉 안에서 다시 묻는다. 같은 round의 다른 전략 판단과 주문은 계속됐으며 traceback은 진단 스트림에 있다 |
| `internal sweep: ... was due and had no timer` | 30초 내부 점검이 타이머가 있어야 했는데 없던 항목을 찾아 실행했다. 잃은 것은 없지만 스케줄 결함이므로 그 로그 줄과 함께 보고할 가치가 있다 |
| `<command> was refused` | coordinator나 거래소가 주문 명령을 거절했다 — 만료된 키, IP 차단, 부족한 증거금, 중복 id. 실행은 계속되고 **종료 코드는 0이 아니다.** 모든 명령이 거부된 실행이 조용한 실행과 똑같이 보이면 안 되기 때문이다 |
| `publishes no testnet endpoint to ask for` | 그 인자를 받을 수 없는 커넥터에 `venue.testnet`을 요구했다. 리허설 endpoint가 있는 커넥터를 가져와라 — 그 줄을 빼면 실행이 실계좌 endpoint로 간다 |
| `accepted venue.testnet and reports it is not on a testnet endpoint` | 커넥터가 인자를 받고 반영하지 않았다. 당신이 우회할 것이 아니라 그 커넥터가 고칠 결함이다 |

진단은 stderr로, 결과는 stdout으로 나간다. 서비스가 둘을 따로 담을 수 있다.

## 거래소 원장 기준 라이브 비용

runtime SQLite는 이제 idempotent `cost_ledger`, durable commission job,
funding cursor/status를 보관한다. terminal managed fill과 commission intent는 같은
transaction에 commit되며 주문·전략 경로는 뒤따르는 REST 조회를 기다리지 않는다.
stream fee는 비교용 provisional evidence다. 확정 0 commission을 포함해
`Trade.fees`, `funding_fee`, order별 fee를 다시 만드는 정본은 거래소
execution/income ledger뿐이다.
정산 자산이 아닌 asset으로 부과된 commission은 durable evidence로 보존하지만 다른
단위의 scalar에 더하지 않고 unavailable로 표시한다.

Commission은 이 runtime의 Ohlryn order가 소유한 venue order id와 일치할 때만
귀속한다. Funding은 window마다 account-wide로 한 번 수집하고, settlement를 포함하는
Ohlryn trade가 정확히 하나이며 settlement 전후 durable account snapshot의 external
residual이 모두 0이고 각각 settlement에서 5분 이내일 때만 투영한다. 나머지는
`unmatched` 또는 `orphan`으로 남기며
비례·모델 배분하지 않는다. runtime directory는 배포 정책상 한 계좌에 묶이므로 다른
계좌에 그 DB를 재사용하지 않는다.

비용 수집은 low priority다. 이미 wire에 올라간 비용 요청도 주문·계좌 복구의
admission을 막지 않는다. Commission은 bounded concurrency·timeout·exponential
backoff·jitter를 쓴다. Funding은 account-wide 요청 하나를 우선하고 interval당 한
번만 실행하며 rate-limit 거부 뒤 최소 15분 defer한다. per-pair fan-out은
account-wide method가 없는 connector에서만 쓴다. observation의 `evidence.costs`는
`pending`, `failed`, `unavailable`, `unmatched`, `orphan`, `last_success_at`을
보여 준다. trade의 `actual_fee`는 모든 known owned order가 성공한 뒤에만
available이고 pending·failed·history-unavailable은 reason이 있는 unknown이다.

과거 보정은 offline이며 기본이 dry-run이다.

```bash
.venv/bin/python scripts/backfill_live_costs.py \
  --config bot.jsonc --start 2026-08-01T00:00:00Z --end 2026-08-29T00:00:00Z

.venv/bin/python scripts/backfill_live_costs.py \
  --config bot.jsonc --start 2026-08-01T00:00:00Z --end 2026-08-29T00:00:00Z --apply
```

script는 같은 `live.lock`을 잡으므로 live runtime과 경쟁하면 거부된다. 기본 1.5초
request pacing으로 window pagination한다. `--apply`는 writable store를 열기 전에
timestamp SQLite backup을 만들고 같은 ledger/projection 경로를 쓴다. 현재 공식
retention은 Binance USD-M income/user trade 최근 3개월, Bybit V5 execution/transaction
log 2년으로 다루며, 그보다 오래된 range는 추정하지 않고 unavailable로 보고한다.

## 이것이 말해 주지 못하는 것

증거의 가장자리를 솔직하게 말하는 것도 계약의 일부다.

- **`verified_run` 대조는 완전한 projection preflight가 아니다.** 엔진 version
  문자열(있으면 build attestation 또는 sealed `candidate.json` evidence 포함)과 전략
  source digest를 확인하고, resolved `spec`을 요구해 params·종목별 params·schedule·
  고정 historical 종목(selector-only 전략은 membership 정책)·data requirements·calendar를
  대조한다. margin·live 갱신 주기·order policy·semantic aggregate는 대조하지 않는다. `spec`이 없는
  manifest는 거부한다.
- **어떤 필드도 계좌를 이름 붙이지 않는다.** 따라서 이 gate는 실행을 의도한
  계좌에 묶지 않는다. `verified_run`은 기존 backtest 디렉터리를 가리키며 별도로
  생성할 lock 문서는 없다. 검증 verdict와 비교하지 않는 입력의 확인은 운영자
  책임이다.
- **읽기 전용 실행은 체결을 관측하지만 아무것도 구동하지 않는다.** 복구한
  주문에 대해 거래소가 보고하는 것을 반영하므로 checkpoint와 이벤트 로그는
  정직하게 유지된다. 하지만 주문이 활성화된 실행이 runtime 디렉터리를
  넘겨받기 전까지 타임아웃도 만료되지 않고 취소도 요청되지 않는다. 그
  정직함의 대가는 점검 시각이 올 때마다 열린 주문 하나당 거래소 읽기 한 번이고
  backoff는 없다. 붐비는 주문 장부 위에 오래 띄워 두면 실제 요청 예산을 쓴다.
- **계좌 evidence는 자기 시계로 돈다.** runtime 외부 활동을 정적인
  계좌로 오해하지 않도록 모든 실행은 startup에 한 번, 그 뒤로는
  `account_audit_interval_seconds`마다 connector의 `get_positions`를 부른다.
  `get_open_orders`는 정상 주문 스트림이 없을 때 같은 주기로, 있으면
  `stream_safety_net_seconds`마다 부른다. connector는 `get_open_orders`를 일반·조건부 주문
  endpoint로 나눠 호출할 수 있다. 주문 스트림이 재연결되면 주기를 기다리지 않고
  즉시 감사한다 — 끊긴 소켓이 남긴 구간이 정확히 폴링이 존재하는 이유다. 이
  read들은 transport의 rate-limit 재시도 없이 나간다. 그래서 거래소가 붐비면
  일정이 아니라 감사 한 번을 잃는다. 요청 빈도를 이유로 한 첫 거부는 1 분 쉬게 하고
  account-observation threshold 에 세는 대신 로그로 남지만, 그 다음 window 가 부른
  거부는 센다.
- **요구한 testnet이 언제나 받은 testnet은 아니다.** 임의 키워드를 받는
  커넥터는 그 요구를 삼킬 수 있다. `live doctor`가 확인된 것과 확인되지 않은
  것을 구분하니, 확인되지 않은 것은 모르는 것으로 다뤄라.
- **암묵적인 circuit-breaker 정책은 없다.** 위 두 연속 실패 threshold를 명시한
  경우에만 safety-control이 trip한다. threshold 설정 여부와 무관하게 거부는
  계속 세어지고 기록되고 종료 코드에 반영된다.
- **오프라인 예제는 교육용 fixture이지 paper 거래소가 아니다.** 시장도, 지연도,
  거부도 없다. 그것을 상대로 한 실행은 이 패키지에 대한 증거이지 전략에 대한
  증거가 아니다.
- **오프라인 테스트는 production readiness를 증명하지 않는다.** 제한된 mainnet
  canary는 기록된 revision·venue·실행 경로만 뒷받침한다. 장시간 websocket 복구,
  rate-limit 동작, 모든 체결·취소 경합을 증명하지 않으므로 배포별 운영 evidence를
  별도로 보존해야 한다.
- **주문 없는 실행은 사이징을 증명하지 않는다.** 무엇을 요청했을지를 증명할
  뿐, 거래소가 그것을 받아들였을지는 증명하지 않는다. driver는 계약 승수 1로
  수량을 계산한다. USDⓈ 마진 무기한 계약에는 맞는 값이지만 종목 registry에서
  읽어 온 값은 아니다.
- **읽기 전용 실행은 거래소 leverage나 margin mode를 설정하지 않는다.** 주문
  활성 실행은 복구와 첫 판단 전에 margin mode를 보장한 뒤 leverage를 설정한다.
  Bybit은 계정 mode를 확인만 하며, 불일치하거나 확인할 수 없으면 startup을
  거부한다. 계정 mode를 자동으로 바꾸지는 않는다.
- **시뮬레이션 체결은 즉시이고 실제 체결은 그렇지 않다.** 백테스트 캔들 하나
  안에서 열고 닫혔을 결정은 여기서는 열리고, 닫을 포지션이 생긴 뒤의 다음
  봉에서 닫힌다.
- **`live.safety_limits`는 주문 상한이지 circuit breaker가 아니다.**
  `max_notional`·`max_open_positions`는 노출 증가 주문을 거부하고 durable limit
  evidence를 올린다. 프로세스를 멈추거나 거부 임계값을 정하거나 별도
  safety-control mechanism을 대신하지는 않는다.
- **거래소가 거부한 주문은 그 캔들에서 다시 시도되지 않는다.** coordinator는
  거래소를 부르기 전에 주문을 등록하므로, 증거금 부족·수량 단위 오류·rate
  limit 같은 거부는 등록된 id를 남기고 driver는 그것을 알아보고 넘어간다.
  실행은 거부를 세어 non-zero로 끝내며, 다음 캔들이 닫히기 전에는 다시
  결정하지 않는다.
- **실행이 열지 않은 포지션은 채택하지도, 교정하지도 않는다.** 각 전략의 포지션은
  자기 체결이 만든 것이므로, 어느 전략도 설명하지 못하는 거래소 보유분은 합과
  거래소 사이의 불일치로 드러난다. 실행은 startup과 runtime 변경 때 그것을
  보고한다. 불일치는 판단이나 위험을 줄이는 주문을 막지 않고, 전체 대조가 건 보류는 이후 조회에서 맞을
  때까지 그 symbol의 노출 증가 주문만 보류한다 — 거래소 숫자를 채택하면
  남의 포지션을 다음에 건드린 전략에 귀속시키게 되고, 덮어쓰면 존재하지 않는
  장부로 거래하게 된다. 계좌 주문 이력이 Ohlryn 밖에서 낸 것으로 보여 주는 체결은
  운영자 자신의 수동 보유분이 되며, 그것은 어떤 전략의 것도 아니다. 그런 체결이 없는
  차이는 운영자가 직접 등록할 수 있다.
- **거래소 비용 history에는 단단한 경계가 있다.** worker나 backfill은 거래소가 더
  이상 제공하지 않는 row를 복원할 수 없다. 그 범위는 simulation rate로 채우지 않고
  unavailable로 남긴다.
- **`required_history_bars`는 두 모드가 함께 읽는 전략 설정이다.** scalar는 선언된 모든
  timeframe의 같은 budget map으로 normalize된다. map은 primary와 모든 informative
  timeframe을 정확히 한 번씩 가져야 하며, 빠진 key와 무관한 key는 connector를 열기
  전에 loader가 거부한다. JSON Schema는 map의 key/value shape를 검증하고, 표준 JSON
  Schema가 sibling value를 참조할 수 없어 이 cross-field equality는 loader가 소유한다.
  driver는 각 series를 독립적으로 fetch·retain하고 한 요청보다 큰 budget은 venue-safe
  page로 나눠 읽어 선언된 closed candle
  수를 유지하고, 거래소 경계의 진행 중 candle
  하나만 추가로 허용한다. 이 budget은 series의 **첫** 읽기가 치르는 값이다.
  그 뒤의 모든 읽기는 마감된 구간만 요청하므로, 오래 사는 실행은 선언한 창을
  series마다 한 번 치르지 판단마다 치르지 않는다.
  첫 캔들부터 시작하는 백테스트는 그와 무관하게 실행 창 전체를 걷는다. 그래서
  전략의 실제 lookback보다 작게 선언된 깊이는 라이브에서만, 또는 무포지션 시점에서
  재시작한 reference처럼 늦게 시작하는 백테스트에서만 지표를 비워 둘 수 있다.
  `live doctor`가 해석된 모든 budget을 찍으므로 series별 가장 긴 창과 대조하라.
  `live` 안에 쓰면 옮겨 간 위치를 알려 주며 거부한다.
- **calendar를 적용하며, 전략 설정 자신의 것이다.** 백테스트가 쓰는 것과 같은
  함수로 선언된 세션 안으로 캔들을 거르고, 그 calendar가 닫혀 있는 동안에는
  주문을 보내지 않는다. 두 선언을 대조할 필요는 **없다** — calendar는 두 모드가 함께
  읽는 단일 전략 문서에 있고, 주문 활성 실행은 verified run의 resolved spec과 다르면
  거부한다(읽기 전용 실행은 이 비교를 하지 않는다).

배포는 `live run`이 아니라 `ohlryn deploy plan|apply|history`와 `ohlryn rollback`이
실행한다.

## Telegram 알림

`ohlryn[live]`를 설치하고 `runtime.notifier`에 아래 설정을 추가하면
`ohlryn live run`이 provider와 이벤트 연결·종료 처리를 직접 소유한다.
네 필드에는 모두 환경변수 이름을 지정한다.

```json
{
  "runtime": {
    "directory": "runtime",
    "notifier": {
      "type": "telegram",
      "token_env": "TELEGRAM_TOKEN",
      "chat_id_env": "TELEGRAM_CHAT_ID",
      "server_name_env": "SERVER_NAME"
    }
  }
}
```

기동 성공·실패, ERROR 로그, 종료, LIMIT 배치, 첫 진입, 추가/부분 축소 체결,
최종 청산을 알림으로 보낸다. cross-sectional 리밸런싱 결과는 목표마다 요약 하나로
보내고, 수수료가 확인되면 후속 메시지를 보낸다.
설정을 생략하면 log-only이며 기존 `runtime.plugins.notifier`도 유지한다.
두 방식을 동시에 지정하면 거부한다. token/chat 환경값이 없으면 log-only다.
`live doctor`는 외부 연결이나 비밀값 노출 없이 provider 이름만 보여 준다.

원장 반영 후 기본 `events.jsonl` 또는 지정한 event sink에 fan-out한다.
custom repository도 사용하며, 이미 사라진 LIMIT 주문의 재전달은 상세정보
부재 경고 한 건으로 처리해 이후 fill을 막지 않는다. terminal 이벤트는
체결 알림을 만들지 않는다.

전송은 메모리 FIFO·최대 3회 시도·요청별 10초·연결 오류 1/2초 backoff다.
429는 Telegram JSON `parameters.retry_after`를 읽으며 proxy header도 허용한다.
기동 실패 drain은 40초, 정상 drain과 마지막 worker stop은 각각 10초다.
venue/strategy 정리 중 ERROR까지 전달한 뒤 HTTP session과 handler를 닫는다.
provider 생성 이전의 config/composition/lock 오류는 로그로만 확인한다.

`telegram-receipts.sqlite3`는 event ID별 **로컬 전송 접수** 중복을 막는다.
실제 수신이나 exactly-once를 보장하지 않으므로 접수 직후 crash, 재시도
소진·drain timeout에서는 유실될 수 있고 모호한 HTTP retry는 중복될 수 있다.
JSONL에는 재전달도 남는다. HTTP fake 검증과 운영 실제 수신 확인은 별도다.

공식 [sendMessage](https://core.telegram.org/bots/api#sendmessage) 및
[ResponseParameters](https://core.telegram.org/bots/api#responseparameters)를
2026-09-13 Bot API 10.3 기준으로 대조했다.
