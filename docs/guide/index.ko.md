# 가이드

**시장 데이터 받기 → 전략 백테스트 → 내 계좌에서 실행 → 모니터링·알림.**
아래 네 장을 순서대로 따라갑니다.
`examples/trading-workflow/bot.jsonc` 하나를 계속 사용합니다.

| 장 | 할 일 |
|---|---|
| [1. 시장 데이터 받기](market-data.md) | 검증할 시장을 고르고 가격 데이터 내려받기 |
| [2. 전략 백테스트하기](backtesting.md) | 받은 데이터로 전략을 실행하고 거래·손익·비용 확인하기 |
| [3. 내 계좌에 연결하고 실행하기](account-and-trading.md) | 같은 전략에 계좌를 연결하고 자금과 주문 설정 후 실행하기 |
| [4. 모니터링하고 알림 받기](monitoring-and-notifications.md) | 상태와 결과를 보며 텔레그램 등 알림 채널 연결하기 |

처음 설치한다면 [설치와 첫 실행](installation.md)을 먼저 보세요.
기본 예제는 Binance BTC 선물 시간봉을 사용합니다.
첫 장에서 시장 데이터를 받고, 다음 장부터 같은 설정·검토한 결과·runtime을
이어 사용합니다. 실거래를 시작하기 전에 알림을 미리 설정할 수도 있습니다.

## 필요할 때 찾아보기

- [설정 상세](configuration.md), [전략 작성](writing-a-strategy.md),
  [데이터 준비 상세](data.md), [결과 읽기](reading-results.md)에서 필드와 계산법을
  더 자세히 설명합니다.
- [라이브 실행 상세](live-trading.md)는 계좌 설정, 안전 제어, 재시작 복구를 다룹니다.
  원격 접속은 [operator console runbook](https://github.com/ohlryn/ohlryn/blob/main/apps/console/README.md)도
  참고하세요. [봇 배포하기](deploying.md)는 서버에 올리는 방법을 다룹니다.
- [파라미터 스케줄](parameter-schedule.md), [탐색과 추가 검증](research-to-live.md),
  [canary 관측](mainnet-canary.md)은 필요할 때 선택해서 사용합니다.
- 오류를 조사하거나 기본값을 바꿀 때는 [문제 해결](troubleshooting.md)과
  [고급 설정](advanced.md)을 보세요.

상세 백테스트 장에는 일봉 180개, 종목 2개, 전략 2개로 구성된
`examples/guide-walkthrough` 오프라인 예제도 있습니다.
시장 데이터를 받기 전에 계산 과정을 살펴보고 싶을 때 사용하세요.
정확한 필드 규칙과 지원 동작은 [상세 참고 문서](../index.md)에서 확인합니다.
