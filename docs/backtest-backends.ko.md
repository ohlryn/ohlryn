# 백테스트 실행 provider

`ohlryn backtest --config config.jsonc`는 기본 Python backend를 사용합니다.
`--engine python`도 같습니다. `--engine rust`는 `rust`라는 이름으로 설치된
provider를 선택합니다. Ohlryn은 아직 Rust runtime이나 private 전략 catalog를
포함하지 않습니다. 없거나 중복되거나 로드가 깨진 provider는 Python으로
대체하지 않고 실패합니다. Allocation 문서는 기존 Python allocation runner를
사용하며, 외부 backend 선택은 거부합니다.

## 결정: 같은 프로세스의 Python provider (Q0)

| 경계 | 호출자와 전환 | 복잡성과 실패 형태 | 테스트 범위 |
| --- | --- | --- | --- |
| **선택: Python provider** | 하나의 CLI와 해석된 Python spec을 사용하며, 기존 native extension을 별도 설정 parser 없이 연결 | Native wheel 패키징은 provider 책임이고 native crash는 프로세스를 종료 | Factory 로딩, canonical 요청/결과, 구조화된 거부, 기존 저장소/리포트 테스트 |
| 별도 프로세스 executable | 별도 설치와 동일 실행의 JSON 전송 필요 | 추가 wire schema, 취소 protocol, stderr 변환, 부분 출력 소유권 필요; native crash 격리 | Provider 테스트에 전송·프로세스 수명·복구 검증 추가 |

기존 Python 조립·발행 경로는 이미 해석된 `BacktestSpec`을 공유합니다.
그 경계를 유지하면 두 번째 실행 protocol이 필요하지 않습니다. 실제 Rust
adapter를 연결하는 Q2에서 native crash 격리나 패키지 의존성 충돌이 관측되면
결정을 재검토합니다. Rust crate ABI는 plugin 경계로 노출하지 않습니다.
Provider는 workspace 전략처럼 신뢰하고 설치한 코드이며 sandbox가 아닙니다.

## Provider 계약, 버전 1

표준 Python packaging entry point에 인자 없는 factory를 등록합니다.

```toml
[project.entry-points."ohlryn.backtest.backends.v1"]
rust = "your_package.backend:Backend"
```

Factory는 `ohlryn.backtest.backends.BacktestBackend`를 구현한 객체를 반환합니다.

```python
from ohlryn.backtest.backends import BackendError, BackendIdentity, BacktestRequest
from ohlryn.backtest.artifacts import RunArtifact

class Backend:
    identity = BackendIdentity("your_package.rust", "1.0.0")

    def run(self, request: BacktestRequest) -> RunArtifact:
        # Execute your catalog against request.spec and return canonical data.
        raise BackendError("unsupported_spec", "this strategy is not implemented")
```

- `request.spec`은 분리·해석된 `BacktestSpec`이며 JSON이나 외부 설정 방언이
  아닙니다. Host가 설정/profile 해석을 소유합니다. Provider는 자기 전략
  catalog를 소유하고 지원하지 않는 시뮬레이션 의미를 반드시 거부합니다.
- `data_dir`과 `workspace_path`는 실제 적용할 입력의 절대 경로입니다. 설정
  경로는 설정 디렉터리 기준, CLI override는 기존 Python 경로처럼 호출
  디렉터리 기준입니다. Override는 spec이나 그 fingerprint를 다시 쓰지 않습니다.
- `run_id`와 UTC `created_at`은 host가 한 번 정합니다. 요청 spec과 함께
  `RunManifest`에 그대로 반환합니다.
- 메모리의 canonical `RunArtifact`를 반환합니다. Host가 artifact sink로서
  실행/spec/backend identity를 확인한 뒤 `LocalRunArtifactStore`에 씁니다.
  Provider는 출력 파일을 직접 쓰지 않습니다. 기존 저장소는 배타적·원자적
  발행을 제공하고 기존 run ID를 거부합니다. 발행 전 실패에는 최종 artifact가
  남지 않습니다. 취소는 재시도 없이 전파됩니다.
- 실제 strategy/source, data, schedule, 보조 series fingerprint를 기존 manifest
  계약으로 채웁니다. Native 구현은 실행하지 않은 Python class 대신 실제 실행한
  전략 source/build를 fingerprint해야 합니다. Host는 coverage와 SHA-256 형식을
  확인하지만 신뢰한 provider의 결과나 source digest가 진실한지 증명할 수 없습니다.
  Q2의 실제 Rust 연동과 봉별 trade/equity parity가 이를 검증해야 합니다.
- Provider는 설정 parser, report definition, report rendering을 소유하지 않습니다.
  소비자는 같은 `ArtifactReader`와 CLI `report` 경로를 사용합니다.

Factory는 Python 3.12의 선택 가능한
[`importlib.metadata.entry_points`](https://docs.python.org/3.12/library/importlib.metadata.html#entry-points)와
[버전이 붙은 packaging group](https://packaging.python.org/en/latest/specifications/entry-points/)으로
찾습니다. 선택한 factory만 로드합니다. `python`은 예약되어 plugin을 탐색하지 않습니다.

## Provenance 호환성

V1 manifest에 선택적 `backend` 객체가 있으며 `name`과 `version`만 담고 content
hash에 포함됩니다. 외부 provider는 자신의 `BackendIdentity`를 기록해야 하며,
host는 누락이나 다른 identity를 거부합니다. `engine_version`은 계속 Ohlryn
패키지 버전이며 native 구현 버전이 아닙니다.

`backend` 생략은 저장된 `engine_version`의 기존 Python 실행 의미를 유지합니다.
기존 기본 Python artifact 바이트, dataset 값, config fingerprint와 CLI 출력이
보존됩니다. 기본 provider identity는 `ohlryn.python`이며 외부 provider는 이
이름을 사용할 수 없습니다. Manifest의 허용 key가 닫혀 있는 예전 Ohlryn reader는
새 선택 필드를 읽지 못합니다. Provider는 이 계약을 도입한 Ohlryn revision을
의존성으로 요구해야 합니다. 설정 schema 필드는 추가하지 않습니다.

## 오류와 한계

`BackendError.code`는 안정적인 분류이며 메시지는 거부 이유를 설명합니다. CLI는
종료 코드 2와 `backtest error:` 접두사를 유지합니다. Host 코드는 `unavailable`,
`ambiguous`, `load_failed`, `invalid_result`, `publication_failed`입니다. Provider는
`unsupported_spec`과 `execution_failed`를 사용합니다. 예상 밖 provider 예외는
원인을 연결한 `execution_failed`로 변환됩니다. 기존 Python 거부 메시지와 결함의
traceback은 유지됩니다. `KeyboardInterrupt`와 `SystemExit`은 전파됩니다.
Native abort는 잡을 수 없습니다.

외부 backend artifact는 Python live 전략의 검증 근거로 거부됩니다. Live Rust
실행, generic Rust crate 소유권, native wheel build/release 검증은 Q0–Q1
범위 밖입니다. Vector import나 private 전략은 포함하지 않습니다.
