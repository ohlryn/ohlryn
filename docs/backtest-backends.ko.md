---
title: "Python과 Rust 비교"
section: "엔진 동작 원리"
purpose: "기본 엔진은 Python입니다. Rust로 옮긴 전략은 별도 실행 모듈을 설치해 선택합니다."
---

# 백테스트 실행 provider

Rust WFA provider는 `run(request)` 외에 `run_batch(base_request, variants)`와
`schedulable_keys(class_name, fixed_params)`를 선택 구현합니다. 호스트는 창당 기본 spec 하나를 해석해 후보별 전체
`strategy_params`를 순서대로 보냅니다.

`CandidateRun`의 ID는 `candidate_run_id(base_fingerprint,
base_run_id, index, variant)`로 계산합니다. 호스트는 개수·순서·백엔드·유한한 거래 및 자산 값을 검사합니다. 기본 점수는
`equity_timestamps`(NumPy `datetime64`)와 선택적 `min_equity`도 읽습니다. 결과는 `RunArtifact`로 발행하지
않습니다. 지원하지 않는 배치는 명시적으로 거부합니다.

`ohlryn backtest --config config.jsonc`는 기본 Python backend를 사용합니다.
`--engine python`도 같습니다. `--engine rust`는 `rust`라는 이름으로 설치된
provider를 선택합니다. Ohlryn은 전략 catalog를 포함하지 않습니다.

[Rust 캔들 루프 코어](#rust-candle-loop-core)와, 전략 저장소의 Rust 전략을 그 위에서
돌리는 공통 provider 라이브러리를 포함하며, 이것을 `ohlryn provider build`가 빌드·설치합니다
([Rust provider](rust-providers.md)).

없거나 중복되거나 로드가 깨진 provider는 Python으로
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

- Provider는 자기가 링크한 캔들 루프로 돌므로, 그것은 provider를 로드하는 Ohlryn의
  엔진이어야 합니다. Ohlryn의 provider 라이브러리로 전략 crate를 빌드한 provider
  ([Rust provider](rust-providers.md) 참고)는 컴파일할 때 쓴 Ohlryn을 기록하고, 다른
  Ohlryn 옆에서는 `load_failed`로 로드를 거부하며 Python으로 대신 돌리지 않습니다.
  `ohlryn-engine`을 직접 링크해 손으로 쓴 provider도 같은 확인을 해야 합니다.
- `request.spec`은 분리·해석된 `BacktestSpec`이며 JSON이나 외부 설정 방언이
  아닙니다. Host가 설정/profile 해석을 소유합니다. Provider는 자기 전략
  catalog를 소유하고 지원하지 않는 시뮬레이션 의미를 반드시 거부합니다.
- `data_dir`과 `workspace_path`는 실제 적용할 입력의 절대 경로입니다. 설정
  경로는 설정 디렉터리 기준, CLI override는 기존 Python 경로처럼 호출
  디렉터리 기준입니다. Override는 spec이나 그 fingerprint를 다시 쓰지 않습니다.
- `run_id`와 UTC `created_at`은 host가 한 번 정합니다. 요청 spec과 함께
  `RunManifest`에 그대로 반환합니다.
- `build_attestation`은 비워 둡니다. Materialize된 capsule 안에서는 host가
  자기 값을 찍습니다. Provider가 값을 넣으면 host의 값과 같아야 하며, 다르면
  `invalid_result`로 거부됩니다.
- 메모리의 canonical `RunArtifact`를 반환합니다. Host가 artifact sink로서
  실행/spec/backend identity를 확인한 뒤 `LocalRunArtifactStore`에 씁니다.
  Provider는 출력 파일을 직접 쓰지 않습니다. 기존 저장소는 배타적·원자적
  발행을 제공하고 기존 run ID를 거부합니다. 발행 전 실패에는 최종 artifact가
  남지 않습니다. 취소는 재시도 없이 전파됩니다.
- equity 곡선은 봉마다 레코드를 만들지 말고 런이 이미 가진 배열 그대로
  `ArtifactEquityColumns`로 반환합니다 —
  [런 아티팩트 리포팅](run-artifact-reporting.md#equity-record-fields) 참고.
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
보존됩니다.

기본 provider identity는 `ohlryn.python`이며 외부 provider는 이
이름을 사용할 수 없습니다. Manifest의 허용 key가 닫혀 있는 예전 Ohlryn reader는
새 선택 필드를 읽지 못합니다. 그래서 provider는 자기가 빌드된 Ohlryn을 요구합니다.
설정 schema 필드는 추가하지 않습니다.

## 오류와 한계

`BackendError.code`는 안정적인 분류이며 메시지는 거부 이유를 설명합니다. CLI는
종료 코드 2와 `backtest error:` 접두사를 유지합니다. Host 코드는 `unavailable`,
`ambiguous`, `load_failed`, `invalid_result`, `publication_failed`입니다. Provider는
`unsupported_spec`과 `execution_failed`를 사용합니다.

예상 밖 provider 예외는
원인을 연결한 `execution_failed`로 변환됩니다. 기존 Python 거부 메시지와 결함의
traceback은 유지됩니다. `KeyboardInterrupt`와 `SystemExit`은 전파됩니다.
Native abort는 잡을 수 없습니다. 다른 Ohlryn으로 컴파일된 provider는 로드에서
멈춥니다.

```text
backtest error: load_failed: cannot load engine 'rust': this provider was compiled against Ohlryn commit 0123456789ab but Ohlryn commit 89abcdef0123 is running; rebuild it (`uv sync --reinstall-package <provider package>`, or `ohlryn provider build` for a global CLI)
```

외부 backend artifact는 봉인된 후보의 실행으로서, 그 후보 증거가 함께 있을 때만 Python live
전략의 검증 근거가 됩니다. 증거 없는 연구 artifact는 거부됩니다.
`ohlryn build-candidate --engine`은 검증 백테스트의 backend를 같은 `python|rust`
선택으로 받습니다. `--engine rust`는 그 CLI 옆에 설치된 provider를 씁니다.

Capsule은 index·Git의 정확한 고정 버전만 받으므로, provider의 설치 배포본을 그
한 번의 실행 동안 capsule runtime 옆에 복사해 둡니다. `maturin develop`처럼
`.pth`에 소스 트리 경로를 적는 editable 설치는 그 경로도 함께 올립니다. Provider가
없거나, editable 설치가 경로 대신 import hook을 쓰면 빌드 단계 전에 거부하고
Python으로 대신 돌리지 않습니다.

후보는 run
manifest와 요약에 provider identity를 남긴 채 봉인되고, 다른 backend의 후보로
재사용되지 않으며, Python으로 검증한 후보와 똑같이 배포됩니다. 라이브 주문 게이트는 여전히
provider가 attest한 Python 전략 소스와 후보가 묶은 capsule을 요구합니다.

추가로 믿는 것은
그 전략을 옮긴 provider의 포트입니다.
후보가 담을 엔진 revision은 `--engine-source`로 따로 고릅니다. Live Rust
실행과, 빌드한 provider wheel을 서버로 배포하는 일은 제공하지 않습니다. `ohlryn
provider build`는 로컬 환경에 설치합니다. Private 전략은
포함하지 않습니다.

## Rust 캔들 루프 코어 {#rust-candle-loop-core}

`crates/ohlryn-engine`은 Python 캔들 루프를 옮긴 순수 Rust 라이브러리입니다.
이벤트 순서, 체결, 비용, 증거금, 펀딩, parameter schedule, grid 레벨, 랭킹,
포트폴리오 리밸런스를 옮겼습니다. Python binding, 전략 catalog, config parser, 파일 reader는 없습니다.

Provider가
이 crate를 링크하고, 해석된 run의 캔들과 펀딩 시리즈를 직접 읽고, 자기
`IStrategy` 구현을 공급하고, 결과를 canonical `RunArtifact`로 옮깁니다. 호출자가
공급할 것은 crate README에 있습니다.

- Rust 전략과 그 Python 대응은 별개의 코드입니다. Crate가 보장하는 것은 둘을
  감싸는 루프가 같다는 것뿐입니다.
- 루프는 없는 펀딩 시리즈를 0 요율로 읽지 않고 run을 실패시킵니다.
- Rust 전략은 `IntervalSchedule`을 쓰는 Python `PortfolioStrategy`와 같은 방식으로
  포트폴리오 목표를 듭니다. `portfolio_rebalance_enable`을 켜고,
  `portfolio_schedule`과 `portfolio_data`를 선언하고, 주기마다 한 번
  `compute_portfolio_target`에 답합니다. 루프는 포지션 각자의 라이프사이클보다 먼저
  canonical 포트폴리오 단계를 돌리고, 그 전략의 종목은 자기 진입·청산 신호를
  건너뜁니다. 수량 step과 최소값은 `Backtester::with_quantity_rules`에서, 선언한
  보조 시계열은 `with_auxiliary_frames`에서 받습니다. 빠진 시계열은 run을
  실패시킵니다. 목표는 run 안에서만 살고, 전략이 주기 사이에 들고 가는 상태는
  전략의 것입니다. Candle 전략 형태(`portfolio_request`와 `portfolio_weights`)는
  옮기지 않았습니다. 이 단계는 시장가로 체결하므로, `execution = LimitLadder(...)`를
  선언한 Python 전략은 시장가로 돌리지 않고 거부합니다.

Python 시험은 현재 엔진 결과를 `crates/ohlryn-engine/tests/fixtures/python_parity.json`과 비교합니다. `cargo test`는 Rust의 거래 필드·청산 사유·모든 봉의 계좌 가치가 같은지 검사합니다.

- 주문과 비용 — 진입·청산 신호, 손절·추적 손절, 전량·부분 익절, 증액·그리드, 전략별 수수료·슬리피지·펀딩
- 계좌 — 롱·숏 격리 청산, 봉 누락 시 교차 청산 보류, 보유 한도와 순위, 여러 전략의 계좌 공유
- 데이터와 배분 — 혼합 봉 주기, 보조 봉 결합, 파라미터 스케줄 공백, 예산·최소 수량, 목표 변경·재시도·중단

Python 동작을 바꾸면 기준 파일을 갱신하고 Rust 결과를 맞추세요. 이전 빌드로 컴파일한 provider는 다시 빌드해야 합니다.

```bash
uv run python -m tests._rust_engine_parity
cargo test
```
