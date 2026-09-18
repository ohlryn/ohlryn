# 파라미터 스케줄

날짜 구간마다 다른 전략 설정값을 쓰려면 파라미터 스케줄을 사용하세요.
워크포워드 분석은 이런 구간과 값을 만듭니다. Ohlryn은 스케줄을 만들 수도,
받아서 실행할 수도 있습니다. 구간을 만드는 방법은 [워크포워드 구간](../wfa-windows.md),
값을 고르는 방법은 [워크포워드 탐색](../wfa-search.md)을 보세요.

전략 항목 안에 구간을 적습니다.

```jsonc
{
  "id": "crossover-spot",
  "class_name": "CrossoverStrategy",
  "instruments": ["DEMO/USDT"],
  "timeframe": "1d",
  "strategy_params": {"fast": 10, "slow": 40, "stake_amount": 4000.0},
  "parameter_schedule": [
    {"start": "2026-01-01T00:00:00Z", "end": "2026-04-01T00:00:00Z",
     "params": {"fast": 10, "slow": 40}},
    {"start": "2026-04-01T00:00:00Z", "end": "2026-07-01T00:00:00Z",
     "params": {"fast": 5, "slow": 20}}
  ]
}
```

실행 전에 날짜를 확인하세요.

- 시작 시각은 포함하고 종료 시각은 제외합니다.
- 구간은 시간순이어야 하며 겹치면 안 됩니다. 어기면 실행을 거부합니다.
- 첫 구간 전이나 구간 사이의 빈 시간에는 실행에 처음 주입한 설정값으로 돌아갑니다.
- 마지막 구간이 끝난 뒤에는 그 구간의 값을 계속 씁니다.

## 스케줄이 할 수 있는 일은 전략이 정한다

바꿀 항목을 추가하기 전에 전략의 `parameter_contracts`를 확인하세요.
[전략 작성](writing-a-strategy.md)에서 소개한 설정 변경 규칙입니다.

- `schedulable: false`인 값은 스케줄로 바꿀 수 없습니다.
- 클래스가 계약을 선언했다면, 그 계약에 없는 이름도 스케줄로 바꿀 수 없습니다.
  두 경우 모두 실행을 거부합니다.

```
backtest error: strategy 'crossover-spot' in schedule window 1 schedules can_short,
which CrossoverStrategy does not declare a scheduling contract for
```

`effect`는 값을 바꿀 때 무엇을 다시 계산할지 정합니다.
`recompute-indicators`는 구간 경계에서 지표를 다시 계산합니다.
`runtime-only`는 다음 평가부터 새 값을 사용합니다.

`parameter_contracts`가 없는 클래스에는 이 스케줄 제한을 적용하지 않습니다.
이전 방식에서는 `indicator_param_keys`로 변경 효과를 정합니다.

## 출처 기록

실행 후 manifest의 `schedule_fingerprints`를 확인하세요.

```json
"schedule_fingerprints": {"crossover-spot": "..."}
```

이 지문으로 어떤 스케줄을 썼는지 기록합니다.
이 기록이 없으면 설정, 전략 소스, 캔들이 같은 두 실행에서 서로 다른 스케줄을 써도
입력이 같았던 것처럼 보일 수 있습니다.

---
