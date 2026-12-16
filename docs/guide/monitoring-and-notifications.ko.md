---
title: "모니터링과 알림"
section: "실거래와 운영"
purpose: "봇 상태를 확인하고 알림을 받을 채널을 설정합니다."
hide:
  - footer
---

# 4. 모니터링하고 알림 받기

[내 계좌에 연결하고 실행하기](account-and-trading.md)에서 시작한 봇을 화면으로
확인하고, 텔레그램 등으로 필요한 사건을 전달받습니다.
같은 봇과 runtime 기록을 사용합니다.

## 모니터 화면 열기

모니터는 봇이 실행되는 동안 봇이 직접 제공합니다. `--serve-*` 옵션 네 개와 모니터가
물을 Basic 자격 증명을 함께 주고 봇을 시작합니다.

```bash
export WEB_USERNAME=operator
export WEB_PASSWORD="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
ohlryn live run --config examples/trading-workflow/bot.jsonc --serve-id momentum-btc --serve-host 127.0.0.1 --serve-port 8010 --allow-origin http://127.0.0.1:5173
```

다른 터미널에서 콘솔 화면을 실행합니다. Node.js와 npm이 필요합니다.

```bash
cd apps/console
npm install
npm run dev -- --host 127.0.0.1 --port 5173
```

`http://127.0.0.1:5173`을 열고 서버 주소 `http://127.0.0.1:8010`과
`WEB_USERNAME` / `WEB_PASSWORD` 값으로 연결을 추가합니다. 거래소 키가 아니라 봇 자신의
자격 증명입니다. 생성한 비밀번호는 봇 터미널에서 `printenv WEB_PASSWORD`로 확인합니다.

실행·연결 상태, 주문과 체결, 보유 포지션, 손익, 오류를 확인하세요.
기록이 없거나 오래됐다면 수치를 신뢰하기 전에 원인을 확인합니다.
같은 자격 증명으로 콘솔에서 운영자 명령도 보낼 수 있습니다.
[운영자 명령](operator-controls.md)을 참고하세요. 원격 서버의 봇을 보려면
[콘솔 README](https://github.com/ohlryn/ohlryn/blob/main/apps/console/README.md)의 SSH 터널 설정을 따르세요.

## 텔레그램 연결하기

같은 봇 파일의 기존 `runtime` 객체 안에 다음 `notifier`를 추가합니다.

```json
{
  "notifier": {
    "type": "telegram",
    "token_env": "TELEGRAM_TOKEN",
    "chat_id_env": "TELEGRAM_CHAT_ID",
    "server_name_env": "SERVER_NAME"
  }
}
```

봇 프로세스의 환경 변수에 `TELEGRAM_TOKEN`은 봇 토큰,
`TELEGRAM_CHAT_ID`는 받을 채팅 ID, `SERVER_NAME`은 알아보기 쉬운 봇·서버 이름을
설정합니다. 그다음 봇을 시작하세요. 이미 실행 중이면 정상 종료한 뒤
같은 runtime 폴더로 재시작해야 설정을 읽습니다.

시작·종료, 오류, 접수된 지정가 주문, 진입, 추가 체결, 일부 축소, 최종 청산,
교차 단면 리밸런싱 결과를 알려 줍니다. 메시지가 실제로 도착하는지 확인하세요.
`live doctor`는 제공자만 보여 주며 전송을 시험하지 않습니다.
토큰·채팅 값이 없으면 로그만 남습니다. 전송이 유실되거나 중복될 수 있으므로
모니터와 저장된 기록도 함께 확인하세요.

오류 알림은 로그 한 줄과, 예외가 원인이면 `Cause: <예외 타입>: <메시지>` 한 줄을
함께 보냅니다. traceback은 로그에만 남습니다. 주문 거부는 전략·심볼·방향·수량·태그·
logical risk와 거래소의 거부 코드·문장을 함께 적습니다. 예:
`SubmitOrder PUMP/USDT:USDT BUY 1234 MARKET tag=stop_loss risk=decrease (…) was
refused: DefinitiveOrderRejection (binance code -2019): Margin is insufficient.`
같은 거부(전략·명령 종류·심볼·방향·태그·코드)가 반복되면 첫 건만 보내고, 계속되는 동안
15분마다 건수를 보냅니다. 로그에는 거부마다 그대로 남습니다.

다음 두 계정 상태는 감사 때마다가 아니라 생기거나 바뀔 때만 보냅니다.

- **이 run이 소유하지 않은 거래소 주문.** 기동 시 1건 이상이면, 그리고 이후
  읽기에서 목록이 달라지면 보냅니다. 각 주문의 심볼·종류(조건부 여부)·방향·수량·
  가격을 적습니다. run은 이 주문을 건드리지 않으므로, 이전 엔진이 남긴 손절이
  거래소에서 체결돼 ledger가 아직 들고 있는 포지션을 닫을 수 있습니다. 일반 주문은
  아무것도 막지 않고, 조건부 주문은 완전한 조회에 더 이상 보이지 않을 때까지 해당
  심볼의 노출 증가 주문을 보류하며, 메시지가 그 심볼을 적습니다.
- **ledger와 거래소 불일치.** 심볼의 (ledger 수량, 거래소 수량)이 처음 어긋나거나
  바뀔 때, 그리고 다시 일치할 때 한 번씩 보냅니다. 몇 초 전 체결로 설명되는 차이는
  보내지 않습니다. 어느 쪽도 자동으로 고치지 않습니다. 그 심볼의 노출 증가 주문은
  기다리지만, ledger 포지션을 줄이는 주문은 계속 나갑니다.

체결 알림의 비용 항목: 수수료는 체결 몇 초 뒤 거래소 체결 내역에서 읽은 거래소의
값입니다. 그보다 먼저 나간 알림은 미확인으로 표시하고, 확정되면 후속 메시지로
수수료를 보냅니다. 슬리피지는 체결가를 주문 자신의 가격과, 시장가 주문이면 주문을
결정할 때 전략이 본 가격(현재가 또는 직전 봉 종가)과 비교합니다. 이를 위해
거래소를 따로 조회하지 않습니다.

## 다른 알림 채널 사용하기

사용할 채널의 notifier 플러그인을 연결합니다.
`runtime.plugins.notifier`에 `module:factory`를 적고(그 factory 는 키워드 하나
`runtime_directory` 로 불리므로 그것을 받아야 한다),
플러그인을 선택할 때는 `runtime.notifier`를 제거하세요.
플러그인은 `notify(level, message)`와 `drain(timeout)`을 제공하며,
거래 이벤트별 알림에는 이벤트 연동도 사용할 수 있습니다.
`level`은 `"info"`, `"warning"`(위의 계정 상태 알림), `"error"` 중 하나이고
`message`는 일반 텍스트입니다.
제공자 선택과 전송 동작은 [라이브 실행 상세](live-trading.md)를 보세요.
텔레그램은 내장되어 있으며, 다른 채널은 해당 제공자를 구현해야 합니다.

더 자세한 운영 확인은 [canary 관측](mainnet-canary.md)을 참고하세요.
전략을 바꾸고 싶다면 [백테스트](backtesting.md)로 돌아갑니다.
이 봇을 서버에서 무인으로 돌릴 준비가 됐다면 [봇 배포하기](deploying.md)를 보세요.
