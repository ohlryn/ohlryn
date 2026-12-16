---
title: "반복 검증 명령"
section: "분석과 검증"
purpose: "명령줄에서 여러 구간의 탐색을 실행하고 결과를 확인합니다."
---

# CLI 워크포워드 연구

`ohlryn wfa`는 단일 전략을 기존 봉 데이터로 실행하고 후보를 비교한 뒤 인접
JSON 파라미터 스케줄을 갱신합니다. 기존 Python [`search()`](wfa-search.md)와
후보별 `FitnessFunction` 계약은 유지합니다.

```bash
ohlryn wfa --config strategy_configs/example.json --engine rust --data data
```

정본 설정 옆에 `<stem>.research.json`을 둡니다. 기본 결과 파일은
`experiments/<stem>_grid_wfa.json`, 실행 스케줄은 인접
`<stem>.schedule.json`입니다. `--results`로 결과 경로를 바꿀 수 있고
`--force`는 모든 창을 다시 실행합니다. 기존 봉 데이터와 Rust 실행 시 설치된
native batch provider가 필요합니다. 후보별 artifact를 발행하거나 데이터를
내려받지 않습니다.

```json
{
  "wfa": {
    "train_days": 180,
    "test_days": 30,
    "data_start": "2020-01-01",
    "grid": {"fast": [5, 10], "slow": {"start": 40, "end": 80, "step": 20}},
    "fitness": "sqn"
  }
}
```

`fitness`는 `sqn`, `sortino`, `cagr`, `calmar`를 허용하고 기본값은
`sqn`입니다. CLI는 후보의 거래와 equity 배열로 메모리의 정본 리포트를
만들어 `search()`와 같은 fitness 함수를 호출합니다. 점수를 정의할 수 없는
후보는 그 창의 승자가 될 수 없습니다.

## 창 단위 정책 확장

후보끼리 비교해야 하는 정책은 `fitness` 대신 `window_policy`를 사용합니다.
두 필드를 동시에 선언하면 거부합니다. 설치된 패키지는
`ohlryn.wfa.window_policies.v1` entry point에 callable을 등록하고 그 이름을
지정할 수 있습니다.

```json
{"wfa": {"train_days": 180, "test_days": 30, "grid": {"fast": [5, 10]}, "window_policy": "sample.rank"}}
```

정책은 순서가 있는 `Sequence[WindowCandidate]`와
`WindowContext(start, end, data_dir, workspace_path, document, options)`를
받습니다. 후보에는 grid `params`와 거래·equity·시각·선택적 최소 equity를
담은 미발행 `CandidateRun`이 있습니다. `options`는 연구 sidecar의 `wfa`
객체이며 Ohlryn은 정책 전용 필드를 해석하지 않고 전달합니다. 각 후보마다
입력과 같은 순서로 `WindowAssessment(run_id, score, eligible,
rejection_reason)`를 반환합니다. 승자는 `eligible=True`와 유한한
`FitnessScore`가 필요하고, 거부한 후보에는 `eligible=False`와 이유가
필요합니다. Ohlryn은 개수·순서·실행 ID·점수·자격을 검증합니다. 설치된
entry point 정책은 SHA-256 `implementation_digest`를 제공해 코드 변경 시
기존 결과를 재사용하지 않도록 합니다.

패키지 entry point가 없는 신뢰된 전략 workspace는 `--workspace` 안의
Python 파일을 직접 지정할 수 있습니다.

```json
{"wfa": {"train_days": 180, "test_days": 30, "grid": {"fast": [5, 10]}, "window_policy": "research/fitness.py:score_window"}}
```

```python
# <workspace>/research/fitness.py
from ohlryn.wfa import WindowAssessment, scored

def score_window(candidates, context):
    return tuple(
        WindowAssessment(candidate.run.run_id, scored(float(candidate.run.equity[-1])))
        for candidate in candidates
    )
```

파일은 실제 workspace 내부의 상대 `.py` 경로여야 합니다. 절대 경로,
`..`, workspace 밖으로 나가는 symlink를 거부합니다. 전략 파일과 마찬가지로
신뢰된 Python 코드로 실행합니다. 파일 bytes는 결과 재사용 해시에 포함됩니다.
별도 helper를 import하면 그 helper의 SHA-256 값을
`score_window.implementation_digest`에 설정해 함께 반영할 수 있습니다.

## 실행과 스케줄

후보는 원본 `strategy_params`에 grid와 선택적 유도 값을 합칩니다. 원본의
`parameter_schedule`, `pair_params`는 연구 후보에서 제거하고
`capital_weight`는 `1.0`로 설정합니다. 스케줄 키는 Python·Rust 전략
양쪽에서 재생 가능한지 native batch 실행 전에 검증합니다.

훈련 창의 승자는 다음 시험 창에서 측정합니다. 자격 있는 후보가 없는 창은
이전 결정을 이어가며, 최초 승자 전에는 빈 `params`로 원본 전략 값을
유지합니다. 모든 창이 미결정이면 기존 라이브 스케줄을 보존하고 실패합니다.
스케줄을 교체하기 전에 새 파일을 임시 경로에 작성합니다.

훈련·시험 구간은 경계 봉을 공유하지 않습니다. 마지막 저장 봉의 시작 시각에
타임프레임을 더해 최종 시험 창에 그 봉을 포함합니다. 결과 재사용 해시는
전체 설정, 전략 소스, 실행 엔진과 provider 구현 ID, WFA 정책 소스, 실제
데이터·workspace 경로를 포함합니다. 같은 데이터 경로의 과거 봉 내용을
수정했다면 `--force`가 필요합니다.
