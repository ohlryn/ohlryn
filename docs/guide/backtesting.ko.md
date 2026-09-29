# 2. 전략 백테스트하기

[시장 데이터 받기](market-data.md)에서 준비한 가격으로 전략을 실행하고,
거래 내역과 결과를 확인합니다.

## 전략과 설정 고르기

`examples/trading-workflow/bot.jsonc`를 엽니다. 제공된 `MomentumStrategy`는
종가가 이동평균보다 높으면 매수하고, 더 이상 높지 않으면 청산합니다.
예제는 20개 봉의 평균, 백테스트 초기 자금 10,000 USDT,
진입당 100 USDT를 사용합니다. 설정 방법을 보여 주는 값이므로
실제로 사용할 자금과 주문 크기는 직접 정하세요.

전략 코드는 `examples/live-walkthrough/workspace/strategies/momentum.py`에 있습니다.
자신의 전략을 쓰려면 같은 봇 파일의 workspace와 클래스를 바꿉니다.
필요할 때 [전략 작성](writing-a-strategy.md)과 [설정 상세](configuration.md)를 보세요.
결과를 해석하기 전에 수수료, 슬리피지, 펀딩 가정을 확인하세요.
시작 설정은 수수료를 반영하고 슬리피지와 펀딩은 꺼 둡니다.

## 실행하고 결과 읽기

```bash
ohlryn doctor --config examples/trading-workflow/bot.jsonc
ohlryn backtest --config examples/trading-workflow/bot.jsonc --output reports/runs --run-id first-backtest
ohlryn report reports/runs/first-backtest
```

`doctor`는 설정, 전략, 데이터 경로를 확인합니다. 백테스트 결과와 manifest는
`reports/runs/first-backtest`에 저장됩니다.
손익, 최대 낙폭, 거래 수, 비용과 개별 거래를 살펴보세요.
각 수치의 의미와 수치가 없는 이유는 [결과 읽기](reading-results.md)에서 설명합니다.

`ohlryn.toml` 프로젝트에 `[paths].root`가 있으면 `--output`을 생략해도
일반 봉 백테스트 결과가 `<root>/runs`에 저장됩니다. `--output`을 명시하면
그 경로가 우선합니다. 저장 루트가 없는 프로젝트의 기본값은 현재 실행 위치의
`./runs`입니다. 전략 코드와 시장 데이터의 별도 경로는
[프로젝트 경로 구조](project-layout.ko.md#프로젝트-경로)를 참고하세요.

검토한 결과는 보관하세요. 전략이나 설정을 바꿨다면 새 `--run-id`로 백테스트를
다시 실행합니다. 이전 결과를 덮어쓰지 마세요.
파라미터 탐색과 [추가 검증](research-to-live.md)은 전략을 더 살펴보고 싶을 때
선택해서 사용하는 도구입니다.

**다음:** 같은 전략을 [내 계좌에 연결하고 실행하기](account-and-trading.md)로 이어갑니다.
