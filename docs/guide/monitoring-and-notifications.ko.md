---
hide:
  - footer
---

# 4. 모니터링하고 알림 받기

[내 계좌에 연결하고 실행하기](account-and-trading.md)에서 시작한 봇을 화면으로
확인하고, 텔레그램 등으로 필요한 사건을 전달받습니다.
같은 봇과 runtime 기록을 사용합니다.

## 모니터 화면 열기

저장소 루트의 다른 터미널에서 읽기 전용 관측 서버를 실행합니다.
runtime 경로는 봇의 `runtime.directory`와 같아야 합니다.

```bash
export OHLRYN_MONITOR_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
python -m ohlryn.server --runtime momentum-btc=examples/trading-workflow/runtime --host 127.0.0.1 --port 8010 --auth-token-env OHLRYN_MONITOR_TOKEN --allow-origin http://127.0.0.1:5173
```

세 번째 터미널에서 모니터 화면을 실행합니다. Node.js와 npm이 필요합니다.

```bash
cd apps/monitor
npm install
npm run dev -- --host 127.0.0.1 --port 5173
```

`http://127.0.0.1:5173`을 열고 서버 주소 `http://127.0.0.1:8010`과
`OHLRYN_MONITOR_TOKEN`의 값으로 연결을 추가합니다. 거래소 키가 아닌 모니터용
토큰을 사용하세요. 생성한 값을 확인하려면 서버를 실행하기 전에 같은 터미널에서
`printenv OHLRYN_MONITOR_TOKEN`을 실행합니다.

실행·연결 상태, 주문과 체결, 보유 포지션, 손익, 오류를 확인하세요.
기록이 없거나 오래됐다면 수치를 신뢰하기 전에 원인을 확인합니다.
화면은 읽기 전용입니다. 원격 서버의 봇을 보려면
[모니터 운영 안내](https://github.com/ohlryn/ohlryn/blob/main/apps/monitor/README.md)의 SSH 터널 설정을 따르세요.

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

시작·종료, 오류, 접수된 지정가 주문, 진입, 추가 체결, 일부 축소, 최종 청산을
알려 줍니다. 메시지가 실제로 도착하는지 확인하세요.
`live doctor`는 제공자만 보여 주며 전송을 시험하지 않습니다.
토큰·채팅 값이 없으면 로그만 남습니다. 전송이 유실되거나 중복될 수 있으므로
모니터와 저장된 기록도 함께 확인하세요.

## 다른 알림 채널 사용하기

사용할 채널의 notifier 플러그인을 연결합니다.
`runtime.plugins.notifier`에 `module:factory`를 적고(그 factory 는 키워드 하나
`runtime_directory` 로 불리므로 그것을 받아야 한다),
플러그인을 선택할 때는 `runtime.notifier`를 제거하세요.
플러그인은 `notify(level, message)`와 `drain(timeout)`을 제공하며,
거래 이벤트별 알림에는 이벤트 연동도 사용할 수 있습니다.
제공자 선택과 전송 동작은 [라이브 실행 상세](live-trading.md)를 보세요.
텔레그램은 내장되어 있으며, 다른 채널은 해당 제공자를 구현해야 합니다.

더 자세한 운영 확인은 [canary 관측](mainnet-canary.md)을 참고하세요.
전략을 바꾸고 싶다면 [백테스트](backtesting.md)로 돌아갑니다.
이 봇을 서버에서 무인으로 돌릴 준비가 됐다면 [봇 배포하기](deploying.md)를 보세요.
