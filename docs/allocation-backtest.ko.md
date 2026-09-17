# 자산배분 백테스트 루프

`ohlryn.backtest.allocation`은 달력에 맞춰 리밸런싱하는 포트폴리오를
백테스트합니다. [읽기 전용 자산배분 커널](allocation-kernel.md)의 상태 있는
반쪽입니다. 커널이 목표 하나를 검증하고 계좌 하나를 계획한다면, 이 루프는 가격
이력을 걸으며 주기가 지정한 세션마다 전략에게 목표를 묻고, 포트폴리오 전체를 그
목표로 옮기고, 그 비용을 청구합니다.

두 반쪽은 같은 객체에 같은 질문을 합니다. 전략은 `AllocationContext` 위에서
`compute_weights(context)`를 구현하는 평범한 Python 클래스이므로, 리서치와
라이브가 같은 판단 코드를 실행합니다. 다른 것은 그 답에 실제 돈을 거는 쪽이
누구인가뿐입니다.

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

리밸런싱은 보유 전량을 팔고 목표를 사므로, 한 기간의 회전은 양쪽 모두에서
청구됩니다.

- **수수료** — `commission_rate`가 기존 보유의 매도와 새 목표의 매수 양쪽에
  비례로 청구됩니다.
- **슬리피지** — `slippage_rate`는 체결가를 양방향 모두 런에 불리하게
  옮깁니다. 매수는 호가보다 높게, 매도는 낮게 체결되므로 전량 교체는 스프레드를
  두 번 지불합니다.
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
  목표 비중, 그 판단의 기준이 된 포트폴리오 가치, 지불한 수수료가 들어 있습니다.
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

```
strategy: BalancedRotation
universe: IEF, QQQ, SPY
rebalances: 23 (monthly, close)
equity: 9,990.00 -> 11,698.17 USD
last rebalance: 2024-05-31 -> QQQ 50.0%, SPY 50.0%
current: QQQ 50.4%, SPY 49.6%

Time Range: 2022-01-01T00:00:00.000000Z ~ 2024-06-18T00:00:00.000000Z
  ROI                  17.1% │   MDD                 -4.32%
  CAGR                 6.62% │   Underwater             27d
  Commission: -483.3 │ P&L Impact: -483.3
...
```

allocation 런이 열지 않은 축은 0이 아니라 "해당 없음"으로 말합니다. 체결은 해당
없음입니다 — 리밸런스는 비중을 옮길 뿐 왕복 거래를 닫지 않으므로 승률이라는 것이
없습니다. 강제청산도, 강제로 닫을 것이 없는 현금 포트폴리오이므로 해당 없음이고,
주문도, 세션 가격에 목표 비중을 채우는 루프이므로 해당 없음입니다. 수수료는
있습니다 — 엔진이 리밸런스마다 실제로 물리고, 두 주기를 비교한다는 것이 바로
그것을 비교하는 일이기 때문입니다.

### 무엇을 쓰지 않는가

**아직 run artifact를 쓰지 않습니다.** `--output`은 무시하지 않고 답합니다 —
아무것도 publish하지 않는다고 말하고 아무것도 쓰지 않습니다. 리포트 모델은 결과
원장에서 만들어지지만 artifact는 그것을 추가로 증명하는 것이고,
`RunManifest.spec`은 캔들 `BacktestSpec`으로 못박혀 있습니다. 그 자리를 넓히는
것은 artifact 계약과 그 모든 독자를 바꾸는 일입니다. 그때까지 `ohlryn report`가
읽을 allocation artifact는 없으며, 그 사이에 다른 형식을 지어내지 않습니다.

## 이 루프 밖의 것

가격 이력 적재, 유니버스 구성, 가격 시리즈 재구성·확장, 매크로 데이터 provider,
설정 방언, 리포트 지표는 호출자의 것입니다. 목표로 표현할 수 있는 위험 판단도
전부 그렇습니다 — 현금을 들든, 방어 유니버스로 돌든, 아예 투자하지 않든 그것은
목표 비중이고 전략이 정합니다. 루프에는 값을 매길 수 없는 것을 거래하지 않는다는
것 말고 자기만의 위험 규칙이 없습니다. 전략의 정책도 마찬가지입니다.
목표가 어떤 자산을 지명하는지와 그 이유는 전략의 몫이고, 이 패키지는 받은 목표를
계좌의 float 연산으로 바꾸는 것 말고는 손대지 않습니다.

라이브 주문 제출도 밖입니다. 백테스트는 프레임에서 읽은 가격에 체결합니다.
실제 계좌에 주문을 내는 일은 자산배분 커널의 planning 계약과 그 너머의 라이브
런타임이 맡습니다.
