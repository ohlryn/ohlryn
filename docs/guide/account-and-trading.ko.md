---
title: "계좌 연결 전 확인"
section: "실거래와 운영"
purpose: "실계좌 주문은 손실을 일으킬 수 있습니다. 연결 전에 검증한 설정과 주문 가능 여부를 확인하세요."
---

# 3. 내 계좌에 연결하고 실행하기

[전략 백테스트하기](backtesting.md)에서 사용한
`examples/trading-workflow/bot.jsonc`를 계속 씁니다.
검토한 결과를 만든 전략과 데이터 요구사항을 유지하세요.

## 계좌 연결하기

내장 실거래는 **Binance USDⓈ-M·Bybit V5 선물**, 그리고 **미국 주식 KIS**(지정가
주문만 지원 — 이 커넥터가 무엇을 다루고 무엇을 다루지 않는지는
[라이브 거래소 계약](../live-exchange.md)을 보세요)를 지원합니다.
시작 설정은 Binance를 선택합니다. Bybit 계좌를 쓰려면
`venue.exchange`를 `bybit`으로 바꾸고 `venue.credentials`에 Bybit 키를 담은
환경 변수 이름을 지정하세요. 데이터를 받는 `data.exchange`만 바꾸어서는
실거래 거래소가 바뀌지 않습니다.

Binance 예제를 계속한다면
봇을 실행할 환경에 `BINANCE_API_KEY`와 `BINANCE_SECRET_KEY`를 설정하세요.
사용할 계좌의 키여야 합니다. 설정 파일에는 비밀 값 대신 환경 변수 이름이 들어갑니다.

계좌 마진, 레버리지 상한, 전략의 `stake_amount`와 `capital_weight`를 확인합니다.
실거래는 실제 계좌 잔고를 사용합니다. `initial_cash`는 백테스트의 시작 자금입니다.
시작 설정은 주문을 꺼 둡니다.

`strategies`의 전략 항목에 검토한 백테스트 경로를 추가합니다.

```json
{"live": {"verified_run": "../../reports/runs/first-backtest"}}
```

경로는 봇 파일이 있는 폴더를 기준으로 해석합니다.
따라서 이 경로는 앞 장에서 저장한 결과를 가리킵니다.
다른 실행 이름을 썼다면 그에 맞는 경로를 적으세요.

## 계좌를 확인하고 거래 시작하기

`runtime.orders`가 `disabled`인 상태에서 실행합니다.

```bash
ohlryn live doctor --config examples/trading-workflow/bot.jsonc
ohlryn live run --config examples/trading-workflow/bot.jsonc --rounds 1
```

`doctor`는 연결 없이 설정을 검사합니다. 짧은 실행은 실제 계좌에 접속하되
주문을 보내지 않습니다. 출력과 오류를 확인하세요.

거래를 시작할 준비가 되면 `runtime.orders`를 `enabled`로 바꿉니다.
시작부터 텔레그램 등으로 알림을 받으려면 같은 봇 파일에
[알림 설정](monitoring-and-notifications.md)을 먼저 추가하세요.
다시 검사하고 새 runtime의 안전 상태를 초기화한 뒤 실행합니다.

```bash
ohlryn live doctor --config examples/trading-workflow/bot.jsonc
ohlryn live safety re-arm --config examples/trading-workflow/bot.jsonc --incident-id uninitialized
ohlryn live run --config examples/trading-workflow/bot.jsonc
```

마지막 명령부터 실제 주문이 나갈 수 있습니다.
검사 대상인 전략 설정은 `verified_run`과 같아야 하며, 바꿨다면 백테스트를 다시 해야 합니다.
기존 중단 사건이 있는 runtime은 상태를 확인하고 `uninitialized` 대신 해당 사건 ID를 씁니다.
프로세스를 멈출 때는 Ctrl+C를 누르고, 종료를 확인한 뒤 같은 runtime 폴더로
재시작하세요. 프로세스를 멈춰도 포지션이 자동으로 청산되지는 않습니다.

안전 제어, 복구, 지원 거래소, 선택적인 testnet 연습은 [라이브 실행 상세](live-trading.md)를
보세요. 계좌 마진과 자금 규모처럼 별도로 검토할 설정도 설명합니다.

**다음:** [모니터링하고 알림 받기](monitoring-and-notifications.md)로 이어갑니다.
