---
title: "사용 가이드"
section: "처음 시작하기"
---

# 사용 가이드 {#가이드}

**저장소 예제**는 시세 다운로드나 계좌 연결 없이 실행할 수 있습니다.

## 예제로 익히기

1. [설치와 첫 실행](installation.md) · 합성 데이터로 두 전략을 실행합니다.
2. [결과 읽기](reading-results.md) · 거래 5건 중 첫 거래의 손익과 비용을 확인합니다.
3. [예제 시세 파일 찾기](data.md) · 첫 거래에 쓴 일봉을 엽니다.

[올린의 설계](../design.md) · 여러 전략이 한 계좌의 자금을 나누는 방식

## 내 데이터로 검증하기

[시세 받기](market-data.md) → [전략 실행하기](backtesting.md) → [전략 바꾸기](writing-a-strategy.md)

시장 데이터 예제는 `examples/trading-workflow/bot.jsonc`를 사용합니다. 첫 실행의 합성 데이터 예제와 다른 설정입니다.

## 실거래를 준비한다면

실계좌 주문은 손실을 일으킬 수 있습니다. 먼저 [실거래 지원 범위](live-trading.md)와 [계좌 연결 전 확인 사항](account-and-trading.md)을 읽으세요. 운영 중에는 [모니터링과 알림](monitoring-and-notifications.md)을 참고하세요.

- [봇과 거래소 설정](live-configuration.md) · [전략과 주문 설정](live-orders.md) · [손절·익절과 공유 계좌](live-protection.md)
- [모의 거래](paper-trading.md) · [주문 권한과 안전 제어](live-safety.md) · [재시작과 상태 복구](live-recovery.md)
- [거래 비용과 검증 범위](live-costs.md)

[설정 항목 찾기](../backtest-config-reference.md) · [문제 해결](troubleshooting.md)

## 필요할 때 찾아보기

- [런 설정](configuration.md) · [데이터 준비](data.md) · [고급 설정](advanced.md)
- [운영자 콘솔 안내](https://github.com/ohlryn/ohlryn/blob/main/apps/console/README.md) · [봇 배포하기](deploying.md) · [메인넷 canary 관측](mainnet-canary.md)
- [파라미터 스케줄](parameter-schedule.md) · [탐색과 추가 검증](research-to-live.md) · [상세 참고 문서](../index.md)
