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

앙상블 중 일부 전략만 실행하려면 `--strategy` 뒤에 전략 ID를 지정합니다.

```bash
ohlryn backtest --config configs/ensemble.json --strategy redacted_cc879578b623a5ff sample-ladder
```

`--strategy`가 없으면 설정 파일의 모든 전략을 실행합니다. 선택한 전략은
설정 파일의 순서·자본 비중·위험 설정·스케줄을 그대로 사용하며, 단독 실행한다고
계좌 비중을 100%로 다시 맞추지 않습니다. 없는 ID를 지정하면 결과를 저장하기 전에
오류가 납니다.

터미널에서 실행하면 진행 막대와 경과 시간·예상 남은 시간이 표시됩니다.
기본 Python 엔진은 데이터 준비와 시뮬레이션 진행률을 전달합니다. 외부 백엔드는
실행·결과 저장 단계만 표시합니다. 출력을 파일이나 파이프로 보낼 때는
진행 막대를 표시하지 않습니다.

`ohlryn.toml` 프로젝트에 `[paths].root`가 있으면 `--output`을 생략해도
일반 봉 백테스트 결과가 `<root>/runs`에 저장됩니다. `--output`을 명시하면
그 경로가 우선합니다. 저장 루트가 없는 프로젝트의 기본값은 현재 실행 위치의
`./runs`입니다. 전략 코드와 시장 데이터의 별도 경로는
[프로젝트 경로 구조](project-layout.md#프로젝트-경로)를 참고하세요.

## Rust 포트로 더 빠르게 실행하기

전략은 같은 Python 클래스를 옮긴 Rust 포트로도 실행할 수 있습니다. 보통 몇 배
빠르고, 특히 파라미터 탐색과 walk-forward 분석에서 차이가 큽니다. 기준은 계속 Python
전략입니다. 포트는 같은 데이터에서 Python 전략과 같은 거래를 내야 합니다.
`ohlryn init`으로 만든 프로젝트에는 데모 전략의 Rust 포트가 `crates/strategies`에 이미
들어 있고, 프로젝트를 설치하면 `rust` 엔진으로 빌드됩니다.

```bash
uv sync
uv run ohlryn backtest --engine rust --config configs/crossover-spot.json --no-report
```

Rust toolchain이 필요합니다. Rust 전략을 고치거나 프로젝트의 Ohlryn 고정을 옮기면
`uv run`이 실행 전에 포트를 다시 빌드하고, 다시 빌드되지 않은 provider는 옛 코드나 옛
엔진으로 돌지 않고 실행을 거부합니다. 계좌 레버리지
한도처럼 포트가 지킬 수 없는 설정은 근사하지 않고 거부합니다. 전략을 옮기는 방법과
`rust` 엔진이 지원하는 범위는 [Rust provider](../rust-providers.md)에 있습니다.

검토한 결과는 보관하세요. 전략이나 설정을 바꿨다면 새 `--run-id`로 백테스트를
다시 실행합니다. 이전 결과를 덮어쓰지 마세요.
파라미터 탐색과 [추가 검증](research-to-live.md)은 전략을 더 살펴보고 싶을 때
선택해서 사용하는 도구입니다.

**다음:** 같은 전략을 [내 계좌에 연결하고 실행하기](account-and-trading.md)로 이어갑니다.
