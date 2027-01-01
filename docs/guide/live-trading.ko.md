---
title: "실거래 준비하기"
section: "실거래와 운영"
purpose: "계좌 없이 예제를 실행한 뒤 거래할 시장과 주문 방식을 선택합니다."
---

# 실거래 준비하기

Ohlryn은 투자 조언을 제공하지 않습니다. 실계좌 주문은 금전 손실을 일으킬 수
있으며 사용에 따른 위험은 사용자에게 있습니다. 소프트웨어는
[라이선스](https://github.com/ohlryn/ohlryn/blob/main/LICENSE)에 따라 보증 없이 제공됩니다.

1. 계좌 없이 [오프라인 예제](#오프라인-예제-실행)를 실행합니다.
2. 주문을 끈 상태에서 [계좌 연결](account-and-trading.md)을 확인합니다.
3. [모의 거래](paper-trading.md)를 해 본 뒤 [실계좌 주문 조건](live-safety.md)을 확인합니다.

## 작업별 안내

- [봇과 거래소 설정](live-configuration.md) — 계좌와 정산 통화를 정하고 인증 정보와 과거 시세를 연결합니다.
- [전략과 주문 설정](live-orders.md) — 주문 방식과 수량을 결정하는 설정, 실거래에서 지원하는 콜백을 확인합니다.
- [손절·익절과 공유 계좌](live-protection.md) — 손절과 익절을 어디서 실행할지 정하고 봇이 관리하는 보유 수량을 확인합니다.
- [모의 거래](paper-trading.md){#모의-거래paper} — 거래소 시세를 사용해 별도 모의 계좌에서 체결과 수수료, 펀딩비를 확인합니다.
- [주문 권한과 안전 제어](live-safety.md){#runtime-safety-control} — 실계좌 주문을 허용하는 조건과 신규 진입이 중단되는 원인, 재개 절차를 확인합니다.
- [재시작과 상태 복구](live-recovery.md){#상태-종료-재시작} — 체결 기록의 위치와 재시작 절차를 확인하고 로그와 알림으로 상태를 점검합니다.
- [거래 비용과 검증 범위](live-costs.md) — 수수료와 펀딩비를 거래소 기록과 대조하고 검증 결과가 보장하는 범위를 확인합니다.

주문을 비활성화했거나 전략이 검증한 실행과 다르면 봇은 주문을 보낼 수 없습니다.

## 엔진과 전략의 역할

백테스트에 쓴 `IStrategy`를 그대로 사용합니다. [실거래에서 지원하지 않는 콜백](live-orders.md#지원하는-콜백)이 있으면 시작 전에 이름을 표시하고 실행을 거부합니다.

| 단계 | Ohlryn이 하는 일 |
| --- | --- |
| 시작 | 설정·인증 정보·전략·주문 권한 확인 후 거래소 연결과 체크포인트 복구 |
| 신호 계산 | 캔들을 갱신하고 마감된 봉까지만 지표와 신호 계산 |
| 주문 | 체결 원장에서 전략별 포지션 확인 후 마지막 마감 봉의 신호를 재시작해도 같은 ID로 주문 |
| 종료 | 자원을 연 순서의 역순으로 해제 |

## 설치

[올린 설치와 새 프로젝트 만들기](installation.md)와 같은 방식으로 PyPI에서 설치하세요.
`live` 추가 패키지에는 거래소 연결 기능이 들어 있습니다. 첫 안내를 따라 설치했다면
이미 사용할 수 있습니다.

```bash
uv tool install --python 3.13 'ohlryn[live]'
```

아래 오프라인 예제에 필요한 `examples/live-walkthrough/` 파일은 저장소에 있습니다.
`ohlryn`을 PATH에서 찾을 수 있는 상태로 저장소 폴더에서 예제를 실행하세요.

## 오프라인 예제 실행

예제는 모의 거래소와 `IStrategy` 전략을 한 프로세스에서 실행합니다.
네트워크 연결은 필요 없습니다. 아래 환경 변수에는 예제 값을 그대로 사용하세요.
예제 거래소는 이 값을 읽기만 하고 요청에 서명하지 않습니다.

### 설정 점검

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

`live doctor`는 실행에 필요한 구성 요소를 불러와 확인한 뒤 종료합니다.
알 수 없는 설정, 누락된 환경 변수, 플러그인 로딩 오류, 지원하지 않는 전략 콜백,
다른 엔진으로 만든 검증 결과가 있는지 보고서에서 확인하세요.

### 한 번 실행하기

`--rounds 1`을 지정하면 가장 최근에 마감한 봉을 평가하고 그 시점에 예정된 작업을
처리한 뒤 종료합니다. 다음 봉이 끝날 때까지 기다리지 않습니다.

```bash
ohlryn live run --config examples/live-walkthrough/bot.jsonc --rounds 1
```

### 실행 결과 확인

보고서의 마지막 줄을 확인하세요.

```
stopped after 3 tasks: 0 submitted, 0 cancelled, 1 suppressed, 0 refused, 0 over a stated limit
```

**0 submitted, 1 suppressed**는 전략이 주문 한 건을 요청했지만 봇이 전송하지 않았다는 뜻입니다.
실행한 작업 세 가지는 봉 마감 판단, 첫 주문 장부 점검, 모니터링용 계좌 조회입니다.
어떤 주문을 보내려 했는지는 진단 출력에서 확인할 수 있습니다.

```
orders are disabled: not sending primary BUY BTC/USDT:USDT 1 @ market (client id oh1_
```

예제에는 주문 ID의 앞부분인 `oh1_`만 표시했습니다. 나머지는 전략, 종목, 판단 내용,
마감한 봉을 기준으로 계산합니다. 재시작 후 같은 봉에서 같은 판단을 내리면 기존 주문을
찾아 중복 전송을 방지합니다.
