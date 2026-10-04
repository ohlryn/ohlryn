# 백테스트 실행 provider

연구 WFA의 Rust provider는 단일 실행 `run(request)` 외에 선택적
`run_batch(base_request, variants)`와 `schedulable_keys(class_name, fixed_params)`를
구현합니다. Host는 정본 문서를 창마다 한 번 해석하고 후보별 전체
`strategy_params`만 순서대로 보냅니다. `run_batch`는 각 후보에
`CandidateRun`을 반환하며, `candidate_run_id(base_fingerprint, base_run_id, index,
variant)`로 순서·값·기본 spec을 결합한 ID를 붙입니다. Host는 수, 순서,
backend identity, 유한한 거래·equity 값을 검증합니다. 이 연구 결과는
`RunArtifact`가 아니며 artifact 저장소에 발행하지 않습니다. 기본 fitness는
각 후보의 `equity_timestamps` NumPy `datetime64` 배열과 선택적
`min_equity`도 읽습니다. Provider가 이
공유 입력 실행을 지원하지 않으면 명확히 거부해야 합니다.

`ohlryn backtest --config config.jsonc`는 기본 Python backend를 사용합니다.
`--engine python`도 같습니다. `--engine rust`는 `rust`라는 이름으로 설치된
provider를 선택합니다. Ohlryn은 Rust provider나 전략 catalog를 포함하지 않고,
그런 provider가 링크할 [Rust 캔들 루프 코어](#rust-candle-loop-core)를
포함합니다. 없거나 중복되거나 로드가 깨진 provider는 Python으로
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

from your_package import _native  # the extension module that links ohlryn-engine

class Backend:
    identity = BackendIdentity("your_package.rust", "1.0.0")
    engine_contract = _native.ENGINE_CONTRACT

    def run(self, request: BacktestRequest) -> RunArtifact:
        # Execute your catalog against request.spec and return canonical data.
        raise BackendError("unsupported_spec", "this strategy is not implemented")
```

- `engine_contract`는 provider를 컴파일할 때 쓴 `ohlryn-engine`의 엔진 계약
  번호입니다. 숫자를 손으로 적지 말고 crate의 상수를 extension에서 그대로
  내보내야, 다른 crate로 다시 빌드했을 때 그 crate의 번호가 따라옵니다.

  ```rust
  m.add("ENGINE_CONTRACT", ohlryn_engine::ENGINE_CONTRACT)?;
  ```

  `load_backend`는 이 정수가 설치된 Ohlryn의 계약 번호인
  `ohlryn.backtest.backends.ENGINE_CONTRACT`와 같을 때만 provider를 받습니다.
  값이 없거나, 다르거나, 정수가 아니면 provider를 실행하기 전에 `load_failed`로
  거부하고 Python으로 대신 돌리지 않습니다. 정확히 같은 번호만 받습니다. 번호는
  캔들 루프 규칙이 바뀔 때만 바뀌고 두 패키지 버전과는 무관하므로, 엔진을 건드리지
  않은 Ohlryn 릴리스에서는 기존 provider가 그대로 로드됩니다. Crate를 링크하지 않는
  provider는 자기가 구현한 규칙의 계약 번호를 신고합니다. 번호를 올리는 때는
  [릴리스](releasing.md)에 있습니다.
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
보존됩니다. 기본 provider identity는 `ohlryn.python`이며 외부 provider는 이
이름을 사용할 수 없습니다. Manifest의 허용 key가 닫혀 있는 예전 Ohlryn reader는
새 선택 필드를 읽지 못합니다. 그래서 provider는 이 필드를 읽고 같은
`engine_contract`를 선언한 Ohlryn 릴리스를 요구합니다. 설정 schema 필드는 추가하지
않습니다.

## 오류와 한계

`BackendError.code`는 안정적인 분류이며 메시지는 거부 이유를 설명합니다. CLI는
종료 코드 2와 `backtest error:` 접두사를 유지합니다. Host 코드는 `unavailable`,
`ambiguous`, `load_failed`, `invalid_result`, `publication_failed`입니다. Provider는
`unsupported_spec`과 `execution_failed`를 사용합니다. 예상 밖 provider 예외는
원인을 연결한 `execution_failed`로 변환됩니다. 기존 Python 거부 메시지와 결함의
traceback은 유지됩니다. `KeyboardInterrupt`와 `SystemExit`은 전파됩니다.
Native abort는 잡을 수 없습니다. 다른 엔진 계약으로 빌드된 provider는 로드에서
멈춥니다.

```text
backtest error: load_failed: cannot load engine 'rust': provider was built with ohlryn-engine contract 2 and this Ohlryn loads only contract 1; rebuild the provider against an ohlryn-engine with ENGINE_CONTRACT = 1
```

외부 backend artifact는 봉인된 후보의 실행으로서, 그 후보 증거가 함께 있을 때만 Python live
전략의 검증 근거가 됩니다. 증거 없는 연구 artifact는 거부됩니다.
`ohlryn build-candidate --engine`은 검증 백테스트의 backend를 같은 `python|rust`
선택으로 받습니다. `--engine rust`는 그 CLI 옆에 설치된 provider를 씁니다.
Capsule은 index·Git의 정확한 고정 버전만 받으므로, provider의 설치 배포본을 그
한 번의 실행 동안 capsule runtime 옆에 복사해 둡니다. `maturin develop`처럼
`.pth`에 소스 트리 경로를 적는 editable 설치는 그 경로도 함께 올립니다. Provider가
없거나, editable 설치가 경로 대신 import hook을 쓰면 빌드 단계 전에 거부하고
Python으로 대신 돌리지 않습니다. 후보는 run
manifest와 요약에 provider identity를 남긴 채 봉인되고, 다른 backend의 후보로
재사용되지 않으며, Python으로 검증한 후보와 똑같이 배포됩니다. 라이브 주문 게이트는 여전히
provider가 attest한 Python 전략 소스와 후보가 묶은 capsule을 요구합니다. 추가로 믿는 것은
그 전략을 옮긴 provider의 포트입니다.
후보가 담을 엔진 revision은 `--engine-source`로 따로 고릅니다. Live Rust
실행과 native wheel build/release 검증은 제공하지 않습니다. Private 전략은
포함하지 않습니다.

## Rust 캔들 루프 코어 {#rust-candle-loop-core}

`crates/ohlryn-engine`은 Python 캔들 루프를 옮긴 순수 Rust 라이브러리입니다.
이벤트 순서, 체결, 비용, 증거금, 펀딩, parameter schedule, grid 레벨, 랭킹,
포트폴리오 리밸런스를 옮겼습니다. Python binding, 전략 catalog, config parser, 파일 reader는 없습니다. Provider가
이 crate를 링크하고, 해석된 run의 캔들과 펀딩 시리즈를 직접 읽고, 자기
`IStrategy` 구현을 공급하고, 결과를 canonical `RunArtifact`로 옮깁니다. 호출자가
공급할 것은 crate README에 있습니다. `ohlryn_engine::ENGINE_CONTRACT`는 crate가
구현한 규칙의 번호이고, provider는 이 값을 `engine_contract`로 신고합니다.

- Rust 전략과 그 Python 대응은 별개의 코드입니다. Crate가 보장하는 것은 둘을
  감싸는 루프가 같다는 것뿐입니다.
- 루프는 없는 펀딩 시리즈를 0 요율로 읽지 않고 run을 실패시킵니다.
- `RiskManager`는 루프가 risk service에 묻는 두 질문입니다. 답을 내는 service는
  provider의 것입니다.
- Rust 전략은 `IntervalSchedule`을 쓰는 Python `PortfolioStrategy`와 같은 방식으로
  포트폴리오 목표를 듭니다. `portfolio_rebalance_enable`을 켜고,
  `portfolio_schedule`과 `portfolio_data`를 선언하고, 주기마다 한 번
  `compute_portfolio_target`에 답합니다. 루프는 포지션 각자의 라이프사이클보다 먼저
  canonical 포트폴리오 단계를 돌리고, 그 전략의 종목은 자기 진입·청산 신호를
  건너뜁니다. 수량 step과 최소값은 `Backtester::with_quantity_rules`에서, 선언한
  보조 시계열은 `with_auxiliary_frames`에서 받습니다. 빠진 시계열은 run을
  실패시킵니다. 목표는 run 안에서만 살고, 전략이 주기 사이에 들고 가는 상태는
  전략의 것입니다. Candle 전략 형태(`portfolio_request`와 `portfolio_weights`)는
  옮기지 않았습니다.

대조 fixture가 두 루프를 맞춰 둡니다. Python suite는 시나리오를 다시 돌려
`crates/ohlryn-engine/tests/fixtures/python_parity.json`이 현재 Python 엔진과
같은지 보고, `cargo test`는 같은 파일에 기록된 거래 필드, 청산 사유, 모든 equity
봉을 Rust 루프가 재현하는지 봅니다. 시나리오는 신호 진입·청산, 초기·추적 손절,
전량 익절, 증액, 수수료, 슬리피지, 펀딩, 롱·숏 격리 증거금 청산, 보유 한도 아래
랭킹 진입, 혼합 timeframe의 여러 전략(가격·손절·걸린 익절을 종목의 가장 촘촘한
candle로 판정), 부분 익절, 자기 candle이 없는 종목을 candle이 올 때까지 보류하는
교차 증거금 청산, 전략별 수수료·슬리피지·펀딩, 그리고 포트폴리오 목표를 다룹니다.
포트폴리오 시나리오는 계좌가 일부만 댈 수 있는 예산으로 정한 신규 슬롯, 슬롯의
증감, 빠지거나 방향이 바뀐 슬롯의 청산, dust를 남기는 수량 step과 최소값, 이력
부족·결정 불가·유지·현금으로 건너뛴 주기, 고정 예산 안에서 다시 시도하는 거래,
청산으로 잃은 주기, 거래를 멈추게 하는 손절, 신호 전략과 계좌를 나눠 쓰는
포트폴리오입니다. Parameter schedule,
informative timeframe, grid 레벨, risk service는 옮겼지만 아직 fixture에 없습니다.
일부는 crate 단위 테스트가 있고 grid 레벨은 없습니다. Python 결과를 의도적으로 바꾸면 fixture를 다시 쓰고, Rust
루프가 따라올 때까지 `cargo test`가 실패합니다. 다시 쓴 fixture는 새 엔진 계약이기도
합니다. [릴리스](releasing.md#engine-contract)에 적힌 대로 다음 번호를 fixture 옆에
기록할 때까지 테스트가 실패합니다:

```bash
uv run python -m tests._rust_engine_parity
cargo test
```
