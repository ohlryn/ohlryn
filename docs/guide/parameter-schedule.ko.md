---
title: "기간별 설정 변경"
section: "전략 연구"
purpose: "기간마다 서로 다른 전략 설정을 적용합니다."
---

# 파라미터 스케줄

날짜 구간마다 다른 전략 설정값을 쓰려면 파라미터 스케줄을 사용하세요.
워크포워드 분석은 이런 구간과 값을 만듭니다. Ohlryn은 스케줄을 만들 수도,
받아서 실행할 수도 있습니다. 구간을 만드는 방법은 [워크포워드 구간](../wfa-windows.md),
값을 고르는 방법은 [워크포워드 탐색](../wfa-search.md)을 보세요.

단일 전략 문서는 옆의 `<문서 stem>.schedule.json`에 구간 JSON 배열을 두고
전략 항목에서 `parameter_schedule`을 생략할 수 있습니다.
[원본 예제](https://github.com/ohlryn/ohlryn/blob/main/examples/schedule-file-reference/source.json)와
[옆의 스케줄 파일](https://github.com/ohlryn/ohlryn/blob/main/examples/schedule-file-reference/source.schedule.json)을 보세요. 재생 문서는 원본 파일을 지정합니다.

```json
{"parameter_schedule": {"file": "source.schedule.json"}}
```

경로는 문서 디렉터리 기준 상대경로입니다. 다전략 문서는 지정 참조만 쓸 수 있으며
기본 파일이 함께 있으면 오류입니다. inline 배열과 기본 파일이 함께 있어도 오류입니다.
파일 없음, 잘못된 JSON·구간·객체 모양은 조립을 중단합니다.

전략 항목 안에 구간을 적는 방식도 계속 쓸 수 있습니다.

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
- 구간에 선택적으로 `source`(`wfa`, `prefix`, `bridge`, `carry_forward`)를
  적을 수 있습니다. 이는 실행과 스케줄 지문에 영향을 주지 않습니다.
  중첩 객체·배열을 포함한 파라미터 값의 JSON 타입은 그대로 유지됩니다.

## 스케줄이 할 수 있는 일은 전략이 정한다

바꿀 항목을 추가하기 전에 [전략 작성](writing-a-strategy.md)에 나온
`Annotated` 파라미터 선언을 확인하세요. `ScheduleEffect.RECOMPUTE_INDICATORS`는
분석 신호를 다시 만들고, `ScheduleEffect.RUNTIME_ONLY`는 콜백 값만 바꿉니다.
일반 클래스 속성은 설정할 수 있지만, Annotated 스케줄 파라미터가 있는 클래스에서는
스케줄할 수 없습니다.

- 기존 `parameter_contracts`에서 `schedulable: false`인 값은 스케줄로 바꿀 수 없습니다.
- 클래스가 스케줄 메타데이터를 선언했다면, 거기에 없는 이름도 스케줄할 수 없습니다.
  두 경우 모두 실행을 거부합니다.

```
backtest error: strategy 'crossover-spot' in schedule window 1 schedules can_short,
which CrossoverStrategy does not declare a scheduling contract for
```

선언된 효과는 구간 경계에서 무엇을 다시 계산할지 정합니다.

스케줄 메타데이터가 없는 클래스에는 이 스케줄 제한을 적용하지 않습니다.
이전 방식에서는 `indicator_param_keys`로 변경 효과를 정합니다.

## 출처 기록

실행 후 manifest의 `schedule_fingerprints`와 `schedule_sources`를 확인하세요.

```json
{
  "schedule_fingerprints": {"crossover-spot": "..."},
  "schedule_sources": {
    "crossover-spot": {
      "source": "default_file",
      "path": "/resolved/path/source.schedule.json",
      "content_hash": "<sha256 of the resolved JSON array>"
    }
  }
}
```

이 지문으로 어떤 스케줄을 썼는지 기록합니다.
이 기록이 없으면 설정, 전략 소스, 캔들이 같은 두 실행에서 서로 다른 스케줄을 써도
입력이 같았던 것처럼 보일 수 있습니다.

`source`는 `inline`, `default_file`, `file` 중 하나이며 inline의 경로는
`null`입니다. 같은 구간 값이면 출처와 관계없이 스케줄 지문과 실행 결과가 같습니다.
Python 도구는 `ohlryn.config.resolve_backtest_document(path)`에서 해석된 문서와
출처를, `load_backtest_spec_file(path)`에서 해석된 spec을 받을 수 있습니다.
워크포워드 검색에 `config_path=path`를 전달하면 같은 규칙으로 사전 검사해
후보를 덮어쓸 스케줄을 거부합니다.

---
