# 파라미터 스케줄

워크포워드 분석의 산출물은 "이 구간에는 이 파라미터"라는 구간 목록입니다.
Ohlryn은 그 목록을 **소비**하고, 이제 생산도 합니다. 구간이 어디서 오는지는
[워크포워드 윈도우](../wfa-windows.md)가, 그 값이 어떻게 정해지는지는
[워크포워드 탐색](../wfa-search.md)이 다룹니다.

전략 payload 안에 구간을 인라인으로 적습니다.

```jsonc
{
  "id": "crossover-spot",
  "class_name": "CrossoverStrategy",
  "instrument_ids": ["DEMO/USDT"],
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

구간은 **시작 포함·끝 배제**이고, 순서대로이며 겹치지 않아야 합니다. 겹치거나
역순이면 거부됩니다. 구간 밖(첫 구간 이전, 구간 사이의 공백)에서는 그 런이
주입한 파라미터가 다시 적용되고, 마지막 구간의 끝을 지나면 마지막 값이
유지됩니다.

## 전략이 무엇을 허용하는지가 기준입니다

[전략 작성](writing-a-strategy.md)의 `parameter_contracts`가 여기서 쓰입니다. 스케줄은 그 계약을 넘을 수
없습니다.

- `schedulable: false`인 파라미터를 스케줄하면 거부됩니다.
- **계약을 선언한 클래스에서, 계약에 없는 이름을 스케줄해도 거부됩니다.**
  무엇을 옮길 수 있는지 적어둔 클래스가 적지 않은 것까지 열어두지는 않기
  때문입니다.

```
backtest error: strategy 'crossover-spot' in schedule window 1 schedules can_short,
which CrossoverStrategy does not declare a scheduling contract for
```

- `effect`가 그 변경의 대가를 정합니다. `recompute-indicators`면 구간 경계에서
  지표 상태를 다시 만들고, `runtime-only`면 다음 평가부터 새 값을 씁니다.

`parameter_contracts`를 아예 선언하지 않은 클래스는 여기서 제약을 받지 않고,
구식 `indicator_param_keys` 목록이 effect를 답합니다.

## 증명

스케줄이 있는 런은 manifest에 `schedule_fingerprints`를 남깁니다.

```json
"schedule_fingerprints": {"crossover-spot": "..."}
```

이게 없으면 config·전략 소스·캔들이 전부 같은 두 런이 **다른 결과를 내면서 똑같이
증명**되게 됩니다.

---
