---
title: "자산배분 백테스트"
section: "엔진 동작 원리"
purpose: "목표 비중을 과거 시점마다 적용하는 순서를 확인합니다."
---

# 자산배분 백테스트 루프

`ohlryn.backtest.allocation`은 달력에 맞춰 리밸런싱하는 포트폴리오를
백테스트합니다. [읽기 전용 자산배분 커널](allocation-kernel.md)의 상태 있는
반쪽입니다. 커널이 목표 하나를 검증하고 계좌 하나를 계획한다면, 이 루프는 가격
이력을 걸으며 주기가 지정한 세션마다 전략에게 목표를 묻고, 포트폴리오 전체를 그
목표로 옮기고, 그 비용을 청구합니다.

연구와 실거래에서 같은 Python 전략 메서드 `compute_weights(context)`에 `AllocationContext`를 넘깁니다.

```python
from ohlryn.backtest.allocation import (
    AllocationBacktester,
    ExecutionMode,
    RebalanceFrequency,
)

run = AllocationBacktester(
    strategy=BalancedRotation(),
    price_data=price_frames,
    initial_capital=10_000.0,
    commission_rate=0.003,
    slippage_rate=0.001,
    frequency=RebalanceFrequency.MONTHLY,
    execution_mode=ExecutionMode.NEXT_OPEN,
).run()

for record in run.rebalances:
    print(record.signal_as_of, record.execution_at, dict(record.target_weights))
```

`price_data`는 심볼을 `date` 열과 `close` 열, 그리고 선택적으로 `open`·`low`를
가진 프레임에 매핑합니다. `open`이나 `low`가 없는 프레임은 둘 다 종가와 같다고
읽습니다. 런은 어떤 심볼이든 관측된 모든 세션을 걷고, 세션 시각은
[트레이딩 달력](trading-calendar.md)에서 옵니다 — 기본값은 NYSE이고
`calendar_id`로 다른 달력을 고릅니다.

## 어느 세션에서 리밸런싱하는가

첫 세션은 언제나 리밸런싱입니다. 어떤 기간도 완료되기 전에 초기 자본을 굴려야
하기 때문입니다. 그다음은 이렇습니다.

- **`RebalanceFrequency.MONTHLY`** — 각 달의 마지막 세션. 단 그 세션이 달력이
  그 달에 대해 가진 마지막 세션이기도 할 때만입니다. 꼬리가 데이터에서 빠진
  달은 부분 월로 내린 판단 대신 아무 판단도 내놓지 않습니다.
- **`RebalanceFrequency.WEEKLY`와 `BIWEEKLY`** — 달력 연도 안에서 각 ISO 주,
  또는 ISO 주 두 개 묶음의 마지막 세션. 해가 바뀌면 언제나 새 그룹이
  시작됩니다.
- **`RebalanceFrequency.DAILY`** — 모든 세션.
- **`rebalance_dates`** — 주기를 통째로 대신하는 명시적 목록. 세션이 아닌
  날짜는 다음 세션으로 앞으로 스냅합니다. 월초에 리밸런싱하겠다는 포트폴리오는
  그 달의 시작을 뜻하기 때문입니다. 데이터 끝을 지난 날짜만 마지막 세션으로
  물러납니다.
- **`start_date`** — 목표 계산에 쓰는 이력을 줄이지 않은 채 런이 걷는 세션만
  거릅니다. 그래서 모멘텀 시그널은 판단을 내리는 첫 세션에서도 선행 데이터를
  그대로 가집니다.

## 판단은 언제 체결이 되는가

목표는 자기 세션까지의 행으로 계산하며, 그보다 나중 행은 절대 보지 않습니다.
리밸런싱은 두 시각을 모두 기록합니다. `signal_as_of`는 판단한 세션의 종가
시각이고, `execution_at`은 체결된 시각입니다.

`ExecutionMode.CLOSE`는 판단한 세션의 종가에 체결하며, 이는 종가 무렵에 판단이
이뤄진다고 가정합니다. `ExecutionMode.NEXT_OPEN`은 다음 세션의 시가에
체결하므로 오버나이트 갭을 없는 셈 치지 않고 지불하며, 판단은 언제나 체결보다
적은 정보로 내려집니다. 대기 중인 체결은 정확히 한 세션만 이월되며 시가에 다시
판단하지 않습니다.

## 리밸런싱의 비용

**바뀌는 것만 거래합니다.** 이미 있던 자리에 그대로 두는 보유는 팔았다 사지
않습니다. 실제 계좌가 그러지 않고, 라이브 planner 도 [자산배분 커널](allocation-kernel.md)의
`rebalance_tolerance_pct` 로 같은 결론에 닿습니다. 매 기간 책을 전부 돌리면
움직이지 않은 포지션에 수수료와 슬리피지를 물리게 되고, 전략이 실제보다 나쁘게
보이며, 같은 리밸런스를 두고 이 엔진과 라이브 엔진이 서로 다른 말을 합니다.

- **`rebalance_tolerance_pct`** — 보유가 목표에서 얼마나 벗어나야 거래할 값어치가
  있는지를 포트폴리오 대비 퍼센트로 말합니다. `0` 은 목표에 정확히 맞춘다는 뜻이고
  기본값입니다 — 허용 밴드는 정책이고, 말하지 않은 런에 이 엔진이 대신 골라 주지
  않습니다. 라이브 문서가 쓰는 값과 같게 두면 둘이 같은 거래를 합니다.

  `0` 에서 "정확히" 가 "아예 안 함" 과 같지는 않습니다. 사이징이 수수료를 빼기
  전 값을 쓰므로, 수수료를 문 라운드는 다음 라운드의 목표를 아주 조금 줄이고,
  움직이지 않은 책이 그 차이만큼을 되돌립니다. 라운드마다 수수료율만큼 줄어듭니다
  — 평평한 2종목 책에 `commission_rate=0.001` 이면 책의 0.1001%, 그 다음 0.0001%
  이며, 차액 거래 이전에는 매 기간 100% 였습니다. tolerance 를 0 이 아닌 값으로
  두면 사라집니다.

한 기간의 비용은 그 차이에 대해 청구됩니다.

- **수수료** — `commission_rate`가 차이의 양쪽 다리에 청구됩니다. 리밸런스가
  판 것과 산 것에 붙고, 그대로 들고 간 책에는 붙지 않습니다.
- **슬리피지** — `slippage_rate`는 체결가를 양방향 모두 런에 불리하게
  옮깁니다. 매수는 호가보다 높게, 매도는 낮게 체결됩니다. 리밸런스를 건너
  그대로 들고 간 포지션은 거래하지 않으므로 둘 다 물지 않습니다.
- **가격을 매길 수 없는 목표** — 목표가 지명했지만 체결 세션에 쓸 수 있는
  가격이 없는 심볼은 지어낸 가격으로 체결하지 않고 버립니다. 그 비중은 해당
  기간 동안 현금으로 남습니다.

## 런이 멈추는 경우

- **없거나 0 이하인 가격** — 런은 낡은 가격을 끌고 가거나 값을 매길 수 없는
  포지션을 마킹하는 대신 `AllocationPriceError`를 냅니다. 보유를 마킹하는 종가,
  리밸런싱이 체결·평가하는 시가와 종가, 그리고 세션 생존을 확인하는 저가가 모두
  여기 해당합니다.
- **아직 상장되지 않은 심볼** — 심볼의 첫 유효 종가 이전 세션은 결함이 아니라
  부재이므로 건너뜁니다. 거래되다가 호가가 끊긴 심볼은 여기 해당하지 않으며
  런을 멈춥니다.
- **저가 기준으로 값이 없어진 보유** — 현금에 세션 저가로 마킹한 보유를 더한
  값이 0 이하이면 런은 equity 0을 기록하고 거기서 끝납니다. 마이너스 계좌로
  이어가지 않습니다.

## 무엇이 나오는가

`run()`은 `AllocationRun`을 돌려줍니다.

- **`equity_curve`** — 걸은 세션마다 한 행인 `date`/`equity` 프레임이며 언제나
  종가로 마킹합니다.
- **`rebalances`** — 순서대로 담긴 모든 `RebalanceRecord`. 두 시각, 판단된 그대로의
  목표 비중, 그 판단의 기준이 된 포트폴리오 가치, 지불한 수수료, 그리고
  **`fills`** — 실제로 무엇을 거래했는지가 종목별로 들어 있습니다.

  `fills` 는 매도가 먼저, 매수가 나중입니다 — 매도가 만든 현금을 매수가 쓰기
  때문입니다. 각 체결은 수량, 체결 단가(슬리피지가 비싼 방향으로 이미 반영됨),
  명목, 그리고 그 수수료 몫을 싣습니다. 몫을 더하면 `commission` 입니다.

  이것이 런이 "무엇을 들고 있었나" 만이 아니라 **"무엇을 거래했나"** 를 말할 수
  있게 합니다. 목표가 그 자리에 두는 종목은 체결이 아예 생기지 않으므로,
  리밸런스의 `fills` 는 책이 아니라 그 차이입니다.
- **`final_weights`** — 마지막으로 걸은 세션에서 각 보유가 차지한 비중이며,
  보유가 없으면 비어 있습니다.

## 문서 하나로 돌리기

`ohlryn backtest`가 이 루프도 돌립니다. 어느 엔진으로 가는지는 플래그로 묻지 않고
문서에서 읽습니다 — `allocation` 객체를 가진 문서는 여기로 오고, 이미 있는 캔들
config는 그대로 돕니다. 둘 다 가진 문서는 우선순위를 매기지 않고 거절합니다.

```json
{
  "allocation": {
    "workspace": "./workspace",
    "strategy": "BalancedRotation",
    "universe": ["SPY", "QQQ", "IEF"],
    "data": {"directory": "./data/stocks"},
    "initial_capital": 10000.0,
    "commission_rate": 0.003,
    "slippage_rate": 0.001,
    "frequency": "monthly",
    "execution_mode": "close",
    "currency": "USD"
  }
}
```

`strategy`는 `workspace` 안의 클래스 이름이며, 캔들 전략이 지나는 그 로더가
`IAllocationStrategy` 기준으로 찾습니다. `universe`는 `data.directory`
(`--data`로 덮어씁니다)에서 전부 채워져야 합니다 — 저장된 프레임이 없는 종목은
조용히 빠지지 않고 이름이 불립니다. 다섯 중 넷으로 조용히 돈 런은 아무도
요청하지 않은 포트폴리오의 수익률을 보고하기 때문입니다. `currency`는 리포트의
표시일 뿐이고 아무것도 환산하지 않습니다.

### 무엇이 찍히는가

런이 자기를 밝히고, 그다음은 **캔들 런을 그리는 그 요약**으로 그려집니다 — 같은
`CanonicalReportModel`, 같은 지표 정의, 같은 renderer, 그리고 같은 `--renderer`·
`--report`·`--no-report`입니다. 같은 전략의 두 엔진 실행은 비교 가능해야 하고,
엔진마다 자기 ROI를 계산하면 비교가 안 됩니다.

값 없는 `--report`는 발행 후 로컬 브라우저 보고서를 엽니다. 지표 이름은 받지
않으며 output이 없으면 `./runs`에 발행합니다. `--output`으로 `runs`에 저장한 실행은
`Open report: ohlryn report runs/<run-id> --open`을 출력합니다. `--no-report`를 쓰면
터미널 요약을 끄고 보고서 열기 명령은 stderr로 보냅니다.

같은 비중으로 투자하는 합성 예제의 출력 일부입니다.

```
strategy: EqualWeight
universe: QQQ, SPY
rebalances: 13 (monthly, close)
equity: 9,990.00 -> 10,276.16 USD
last rebalance: 2025-04-30 -> QQQ 50.0%, SPY 50.0%
current: QQQ 50.3%, SPY 49.7%

Time Range: 2024-01-01T00:00:00.000000Z ~ 2025-05-14T00:00:00.000000Z
  ROI                  2.86% │   MDD                 -4.17%
  CAGR                 2.09% │   Calmar                 0.5
                             │   Underwater            350d
  Commission: -10.3 │ P&L Impact: -10.3
...
run_id: allocation
artifact: runs/allocation
Open report: ohlryn report runs/allocation --open
```

Calmar는 바로 위에 표시된 종가 평가 기준 `MDD`로 계산합니다. 왕복 거래를 닫으면 순손익을
Win Rate에 반영합니다. 실행이 끝날 때까지 보유한 포지션은 청산 손익이 없습니다.
수수료는 리밸런스마다 기록합니다.

### 무엇을 쓰는가

**`--output`이 run artifact를 발행합니다.** 캔들 런이 쓰는 것과 같은 것이고
`ohlryn report`가 여는 것과 같은 것입니다. 플래그가 없으면 아무것도 남기지
않았다고 여전히 말합니다 — 영수증을 남기지 않은 런은 나중에 아무것도 가리킬 수
없는 런이기 때문입니다.

provenance는 넘겨받지 않고 엔진에서 읽습니다. 실제로 로드한 가격, 심볼당 지문
하나, 그리고 비중을 결정한 전략의 소스입니다. artifact의 데이터셋과 그것을
증명하는 지문이 서로 다른 런에서 오지 못하게 하는 것이 그것입니다.

두 데이터셋은 0을 보고하는 대신 해당 없음이라고 말합니다 — 이 엔진은 수락·거절될
주문을 만들지 않고, 강제 청산할 것이 없는 현금 포트폴리오를 듭니다. **거래는
그 둘에 속하지 않습니다.** 아무것도 없는 데서 열려 아무것도 없는 데로 닫힌
종목이 왕복 거래이고, `ohlryn.backtest.allocation.trades`가 체결을 그것으로
짝짓습니다.

다만 보유보다 거래가 적게 보고될 수 있습니다 — 목표가 그대로 두는
종목은 들고 가는 것이지 닫는 것이 아니라서, 이름을 한 번도 빼지 않는 런은 닫는
것이 없습니다.

## 이 루프 밖의 것

호출자는 가격 이력·종목 집합·시계열 보정·거시 지표·설정·보고서를 준비합니다. 현금 보유, 방어 자산 전환, 투자 보류는 전략이 목표 비중으로 정합니다. 루프는 가격을 산정할 수 없는 자산만 거래에서 제외합니다.

라이브 주문 제출도 밖입니다. 백테스트는 프레임에서 읽은 가격에 체결합니다.
실제 계좌에 주문을 내는 일은 자산배분 커널의 planning 계약과 그 너머의 라이브
런타임이 맡습니다.
