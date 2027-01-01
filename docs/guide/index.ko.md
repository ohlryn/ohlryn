---
title: "사용 가이드"
section: "처음 시작하기"
---

# 사용 가이드 {#가이드}

새 프로젝트를 만들고 공개 시세로 전략을 검증한 뒤 모의 거래를 실행합니다.
계좌와 API 키 없이 아래 다섯 단계를 따라갈 수 있습니다.

1. [올린 설치와 새 프로젝트 만들기](installation.md)
2. [시장 시세 받기](market-data.md)
3. [백테스트 실행하고 결과 읽기](backtesting.md)
4. [전략을 고쳐 다시 실행하기](writing-a-strategy.md)
5. [모의 거래 한 번 실행하기](paper-trading.md)

[합성 예제](installation.md#synthetic-walkthrough)는 저장소에 들어 있는
데이터로 거래 5건을 재현합니다. [손익 읽기](reading-results.md)와
[시세 파일 찾기](data.md)를 연습할 때 사용하세요.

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
