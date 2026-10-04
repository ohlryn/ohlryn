# 릴리스

Ohlryn은 이 저장소의 Git tag로 릴리스합니다. `ohlryn` Python 패키지와
`ohlryn-engine` crate는 아직 어느 registry에도 올리지 않습니다. PyPI와
crates.io는 저장소 공개 결정 뒤의 일입니다. 아직 tag를 단 릴리스가 없으므로,
첫 tag 전까지는 커밋으로 고정합니다.

## 세 가지 번호

릴리스에는 번호가 세 개 있고, 각각 자기 이유로만 바뀝니다.

| 번호 | 선언 위치 | 올리는 때 |
| --- | --- | --- |
| `ohlryn` 버전 (PEP 440) | `pyproject.toml` `[project] version`과 `ohlryn/__init__.py` `__version__` | 릴리스마다. tag 이름이 이 번호입니다 |
| `ohlryn-engine` 버전 (SemVer) | `crates/ohlryn-engine/Cargo.toml` `version` | crate의 공개 Rust API가 바뀔 때, SemVer 규칙대로 |
| 엔진 계약 번호 (정수) | `ohlryn/backtest/backends.py`와 `crates/ohlryn-engine/src/lib.rs`의 `ENGINE_CONTRACT` | 캔들 루프 규칙이 바뀔 때 |

두 패키지 버전을 같은 값으로 맞추지 않습니다. CLI나 console만 바꾼 Ohlryn
릴리스는 `ohlryn` 버전만 올리고 crate 버전과 엔진 계약 번호는 그대로 두므로,
이전 릴리스에 맞춰 빌드한 provider가 그대로 로드됩니다.

`ohlryn` 버전은 모든 run manifest가 기록하는 `engine_version`이기도 하고, 라이브
주문 게이트는 전략의 검증 run이 지금 도는 Ohlryn의 `engine_version`을 갖고 있기를
요구합니다. `ohlryn` 버전이 바뀐 릴리스를 배포하기 전에는 그 릴리스로 각 라이브
전략을 다시 검증합니다(후보를 다시 빌드합니다). 커밋된 예제 artifact도 이 번호를
기록하므로, 같은 변경에서 다시 쓰기 전까지 그것을 비교하는 테스트가 실패합니다.

## 엔진 계약 번호 {#engine-contract}

엔진 계약 번호는 두 엔진이 따르는 캔들 루프 규칙의 이름입니다. Native provider는
링크한 crate의 번호를 `engine_contract`로 신고하고, `load_backend`는 번호가 이
Ohlryn과 다른 provider를 거부합니다.
[Provider 계약](backtest-backends.md#provider-계약-버전-1)을 참고하세요.

규칙은 parity fixture
`crates/ohlryn-engine/tests/fixtures/python_parity.json`에 적혀 있습니다. 그 옆의
기록 `crates/ohlryn-engine/tests/fixtures/engine_contract.json`은 모든 계약 번호와
그 번호를 정한 fixture의 SHA-256을 나열합니다. 테스트가 요구하는 것은 다음과 같습니다.

- **마지막 항목이 현재 fixture의 해시입니다.** Fixture를 다시 쓰면 새 항목을 기록할
  때까지 테스트가 실패합니다.
- **계약 번호는 1, 2, 3, ... 순서이고 건너뛰거나 다시 쓰지 않습니다.** 그래서 새
  fixture는 마지막 해시를 바꾸는 대신 다음 번호를 받습니다.
- **두 상수가 마지막 항목과 같습니다.** `pytest`는 Python과 Rust 상수를, `cargo
  test`는 Rust 상수를 확인합니다.

Fixture를 다시 쓴 뒤 번호를 올리려면, 다음 번호와 새 해시를 덧붙이고 두 상수를 그
번호로 올립니다.

```bash
uv run python -m tests._rust_engine_parity
shasum -a 256 crates/ohlryn-engine/tests/fixtures/python_parity.json
```

Fixture를 바이트 그대로 두는 Rust 리팩터나 성능 변경은 번호를 유지합니다. 시나리오만
추가한 fixture 변경도 번호를 올립니다. 검사는 새 커버리지와 새 규칙을 구별하지
못하고, 한 번호 일찍 다시 빌드한 provider의 비용은 재빌드지만 바뀐 규칙으로 로드된
provider의 비용은 틀린 결과입니다.

## 릴리스 절차

1. 브랜치에서 `ohlryn` 버전을 선언한 두 곳을 올리고, 공개 API가 바뀌었다면 crate
   버전도 올립니다. 엔진 계약 번호는 이미 현재 상태입니다. 아니면 테스트가
   실패합니다.
2. 버전을 출력하는 커밋된 예제 artifact와 문서의 `ohlryn doctor` 출력을 다시 쓰고,
   전체 테스트와 `cargo test`를 돌립니다.
3. `main`에 머지하고, 머지 커밋에 `v`와 `ohlryn` 버전을 이은 tag를 달아 push합니다.
   Tag는 옮기지 않습니다.
4. 라이브 봇에 배포하기 전에 위에 적은 대로 각 라이브 전략을 다시 검증합니다.

## 릴리스로 고정하기

두 패키지를 같은 tag로 고정합니다. 그러면 provider의 crate와 그것을 로드하는
Ohlryn이 한 revision에서 오고, 그 revision의 엔진 계약 번호를 공유합니다.

```toml
# pyproject.toml
[tool.uv.sources]
ohlryn = { git = "ssh://git@github.com/ohlryn/ohlryn.git", tag = "v0.1.0a1" }
```

```toml
# Cargo.toml
[dependencies]
ohlryn-engine = { git = "ssh://git@github.com/ohlryn/ohlryn.git", tag = "v0.1.0a1" }
```

서로 다른 tag로 고정하면, 두 tag의 엔진 계약 번호가 같을 때만 provider가
로드됩니다. 로컬 checkout 경로를 커밋하지 않고 그것으로 빌드하려면 사용자 수준
`.cargo/config.toml`에 Cargo `[patch]`를 두고, Python은 그 checkout에
`uv run --with-editable`을 씁니다.
