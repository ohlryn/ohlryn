# 릴리스

저장소를 공개하기 전까지 Ohlryn에는 tag도 registry 릴리스도 없습니다. 소비자는
Git 커밋으로 고정하고, 아래 버전 번호는 그래도 코드와 함께 움직입니다. tag와
PyPI·crates.io는 저장소를 공개할 때부터이며, [릴리스 절차](#릴리스-절차)의 tag
단계는 그때를 위한 것입니다.

## 두 가지 버전 번호

패키지마다 자기 버전을 자기 이유로만 올립니다.

| 번호 | 선언 위치 | 올리는 때 |
| --- | --- | --- |
| `ohlryn` 버전 (PEP 440) | `pyproject.toml` `[project] version`과 `ohlryn/__init__.py` `__version__` | 릴리스마다. tag 이름이 이 번호입니다 |
| `ohlryn-engine` 버전 (SemVer) | `crates/ohlryn-engine/Cargo.toml` `version` | crate의 공개 Rust API가 바뀔 때, SemVer 규칙대로 |

두 버전을 같은 값으로 맞추지 않으며, 둘 다 Rust provider가 돌 수 있는지를 정하지
않습니다. [Rust provider와 Ohlryn 변경](#rust-provider와-ohlryn-변경)을 참고하세요.

`ohlryn` 버전은 모든 run manifest가 기록하는 `engine_version`이기도 하고, 라이브
주문 게이트는 전략의 검증 run이 지금 도는 Ohlryn의 `engine_version`을 갖고 있기를
요구합니다. `ohlryn` 버전이 바뀐 릴리스를 배포하기 전에는 그 릴리스로 각 라이브
전략을 다시 검증합니다(후보를 다시 빌드합니다). 커밋된 예제 artifact도 이 번호를
기록하므로, 같은 변경에서 다시 쓰기 전까지 그것을 비교하는 테스트가 실패합니다.

## Rust provider와 Ohlryn 변경

Rust provider는 Ohlryn 하나에 맞춰 컴파일됩니다. 그 crate들이 온 Git 커밋이거나, 빌드에
쓴 checkout의 crate 소스입니다. provider는 그 빌드를 기록하고 다른 Ohlryn 옆에서는 로드를
거부하므로, 캔들 루프가 바뀔 때 사람이 올려야 할 번호가 없습니다. 다른 Ohlryn은 곧 다른
빌드입니다. uv로 provider를 설치하는 저장소는 Ohlryn 고정이 바뀌면 provider를 다시
빌드합니다. 저장소의 lock이 provider의 cache key이기 때문입니다. 전역 CLI 옆에 설치한
provider는 `ohlryn provider build`로 다시 빌드합니다.

parity fixture(`crates/ohlryn-engine/tests/fixtures/python_parity.json`)는 Rust 루프를
Python 엔진의 결과에 맞춰 두는 테스트이지 버전이 아닙니다. 그 결과를 바꾸는 변경이면
fixture를 다시 쓰고 Rust 루프를 맞춥니다.

```bash
uv run python -m tests._rust_engine_parity
cargo test
```

## 릴리스 절차

1. 브랜치에서 `ohlryn` 버전을 선언한 두 곳을 올리고, 공개 API가 바뀌었다면 crate
   버전도 올립니다.
2. 버전을 출력하는 커밋된 예제 artifact와 문서의 `ohlryn doctor` 출력을 다시 쓰고,
   전체 테스트와 `cargo test`를 돌립니다.
3. `main`에 머지합니다. 소비자는 머지 커밋으로 고정합니다. 저장소를 공개한 뒤에는
   머지 커밋에 `v`와 `ohlryn` 버전을 이은 tag도 달아 push하며, tag는 옮기지 않습니다.
4. 라이브 봇에 배포하기 전에 위에 적은 대로 각 라이브 전략을 다시 검증합니다.

## 릴리스로 고정하기

Python 패키지와 provider crate를 같은 커밋으로 고정합니다(`ohlryn init`이 둘 다
씁니다). 그러면 provider의 crate와 그것을 로드하는 Ohlryn이 한 revision에서 옵니다.

```toml
# pyproject.toml
[tool.uv.sources]
ohlryn = { git = "ssh://git@github.com/ohlryn/ohlryn.git", rev = "<commit>" }
```

```toml
# crates/strategies/Cargo.toml
[dependencies]
ohlryn-provider = { git = "ssh://git@github.com/ohlryn/ohlryn.git", rev = "<commit>" }
```

서로 다른 커밋으로 고정하면 provider는 로드를 거부하고, `ohlryn doctor`가 그 차이를
먼저 경고합니다. 공개 뒤에는 tag(`tag = "v…"`)로도 같은 방식으로 고정합니다. 로컬
checkout 경로를 커밋하지 않고 그것으로 빌드하려면 사용자 수준 `.cargo/config.toml`에
Cargo `[patch]`를 두고, Python은 그 checkout에 `uv run --with-editable`을 씁니다.
