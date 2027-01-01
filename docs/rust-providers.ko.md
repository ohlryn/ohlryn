---
title: "Rust 실행 모듈"
section: "엔진 동작 원리"
purpose: "Rust로 옮긴 전략을 공통 캔들 처리 코드에 연결합니다."
---

# Rust provider

전략 저장소는 Python 전략을 Rust로 옮겨 `ohlryn backtest`, `ohlryn wfa`,
`ohlryn build-candidate`를 `--engine rust`로 돌릴 수 있습니다. 저장소가 쓰는 것은
Rust 전략 코드뿐입니다. 해석된 run과 캔들 루프 사이의 모든 것은 Ohlryn이
`crates/ohlryn-provider`로 제공하고, 저장소의 crate를 그것과 함께 빌드해 설치된
`rust` [백테스트 provider](backtest-backends.md)로 만듭니다.

기준은 계속 Python 전략입니다. Rust 포트는 parity fixture가 Python 엔진과 맞춰
두는 같은 Rust 캔들 루프 위에서 돌므로, 포트가 같은 신호를 계산하면 두 실행이
일치합니다.

## Provider crate

Rust 전략은 crate 폴더 하나에 있고, 이 폴더가 곧 provider의 Python 패키지입니다.
`ohlryn.toml`의 `[paths] rust`(기본값 `crates/strategies`)가 그 폴더를 가리키며 다른
곳에는 위치를 적지 않습니다. uv와 Cargo workspace 멤버 목록이 그 폴더를 포함하는지는
`ohlryn doctor`가 확인합니다.

`ohlryn.toml`이 없는 저장소는 uv workspace 멤버에서 찾고,
`ohlryn provider init`에는 `--crate`로 폴더를 알려 줍니다. Git이나 editable 체크아웃에서
설치한 Ohlryn은 `ohlryn init`으로 새 저장소에 Rust 빌드 설정을 씁니다. PyPI wheel은
Python 예제를 만들고 Rust 설정은 생략합니다. 기존 저장소에는 `ohlryn provider init`이 이미 있는 crate에, 또는 시작 전략과 함께 설정을 더하며 저장소
자체의 `pyproject.toml`과 Cargo workspace에 더 필요한 것을 알려 줍니다.

그 파일들은
고치지 않습니다. 전략 작성자는 `src/`에 Rust만
쓰고 설정은 건드리지 않습니다. 저장소 자체의 `pyproject.toml`은 원래 용도(자기 빌드
백엔드를 가진 패키지이든 아니든)를 그대로 두고, crate를 uv workspace 멤버로
설치합니다.

```toml
# pyproject.toml -- the project's own; any build backend, or none
[project]
name = "my-strategies"
version = "0.1.0"
dependencies = ["ohlryn[deploy]", "my-strategies-strategies"]

[tool.uv.workspace]
members = ["crates/strategies"]

[tool.uv.sources]
ohlryn = { git = "ssh://git@github.com/ohlryn/ohlryn.git", rev = "<commit>" }
my-strategies-strategies = { workspace = true }
```

```toml
# crates/strategies/pyproject.toml -- written by `ohlryn init`, left as is
[project]
name = "my-strategies-strategies"
version = "0.1.0"
dependencies = ["ohlryn"]

[build-system]
requires = ["ohlryn[provider]"]
build-backend = "ohlryn.provider_backend"

[tool.ohlryn.provider]
name = "my-strategies"

[tool.uv]
cache-keys = [
  { file = "pyproject.toml" },
  { file = "../../Cargo.toml" },
  { file = "../../Cargo.lock" },
  { file = "../../uv.lock" },
  { file = "../../.cargo/config.toml" },
  { file = "../../crates/**/Cargo.toml" },
  { file = "../../crates/**/build.rs" },
  { file = "../../crates/**/src/**" },
]
```

```toml
# crates/strategies/Cargo.toml
[dependencies]
ohlryn-provider = { git = "ssh://git@github.com/ohlryn/ohlryn.git", rev = "<commit>" }
serde_json = "1"
```

```rust
// crates/strategies/src/lib.rs
use ohlryn_provider::ohlryn_engine::strategy::IStrategy;
use ohlryn_provider::{Param, Strategy};

pub const STRATEGIES: &[Strategy] = &[
    Strategy::new("CrossoverStrategy", crossover)
        .parameters(&[Param::positive_int("fast"), Param::positive_int("slow")]),
];

fn crossover(params: &serde_json::Value) -> Box<dyn IStrategy> {
    Box::new(Crossover::from_params(params))
}
```

**uv로 설치하고 crate를 workspace 멤버로 두세요.** 그래야 `[tool.uv.sources] ohlryn`이 빌드 의존성 `ohlryn[provider]`에도 적용됩니다. 일반 경로 의존성이나 pip 설치로는 이 고정을 공유할 수 없습니다.

- `ohlryn init`은 `Cargo.toml`의 `ohlryn-provider`도 CLI와 같은 커밋(editable이면 로컬 경로)으로 고정합니다. `ohlryn doctor`로 두 고정값과 CLI가 일치하는지 확인하세요.
- `[tool.ohlryn.provider]`의 `name`으로 `<name>.rust`를 만듭니다. `IStrategy` 구현에는 `ohlryn-provider`가 다시 내보내는 `ohlryn_engine`을 쓰세요.

## PyPI 릴리스 사용

`0.1.0a2`부터 `ohlryn doctor`가 설치한 릴리스의 전체 소스 커밋을 표시합니다.
Rust를 설치하고 Python 예제 프로젝트를 만든 뒤 Rust provider 뼈대를 추가합니다.

```bash
uvx --from 'ohlryn==0.1.0a2' ohlryn init demo
cd demo
uvx --from 'ohlryn==0.1.0a2' ohlryn provider init
```

프로젝트 의존성의 `ohlryn[deploy]==0.1.0a2`를 유지하고 `demo-strategies`를 추가합니다.
`[tool.uv.workspace]`에 `crates/strategies`를 멤버로 적고, `[tool.uv.sources]`에
`demo-strategies = { workspace = true }`를 넣습니다. `ohlryn.toml`의 `[paths]` 아래
`rust = "crates/strategies"`를 넣고 프로젝트 루트에 다음 `Cargo.toml`을 추가합니다.

```toml
[workspace]
members = ["crates/strategies"]
resolver = "3"
```

생성된 설정은 `ohlryn-provider`를 소스 커밋에, Python 빌드 의존성을
`ohlryn[provider]==0.1.0a2`에 고정합니다. 기존 프로젝트를 올릴 때는 두 Python
의존성에 새 릴리스 버전을 쓰고, `[tool.uv.sources]`에서 `ohlryn`의 Git이나
로컬 경로 지정을 지웁니다. 새 릴리스의 `ohlryn doctor`가 보여 주는 전체 커밋을
`ohlryn-provider`와 직접 의존하는 `ohlryn-engine`의 `rev`에 적습니다.

```bash
cargo generate-lockfile
uv sync
uv run --locked ohlryn doctor
```

프로젝트 설정, 전략 소스, `uv.lock`과 `Cargo.lock`을 커밋합니다.
`uv run --locked ohlryn build-candidate --bot demo --engine rust`는 잠긴 Python
wheel과 설치된 Rust provider로 검증 백테스트를 합니다. 커밋이 다르면 doctor와
로더가 양쪽 빌드 정보를 보여 줍니다.

## 빌드와 실행

```bash
uv sync
uv run ohlryn backtest --engine rust --config configs/crossover-spot.json
```

저장소를 설치하면 provider가 빌드됩니다. `uv sync`는 crate를 컴파일하고 다른
패키지처럼 `uv.lock`에 기록하며, `uv run`은 crate의 cache key(Rust 소스, crate의
`Cargo.toml`, workspace의 `Cargo.lock`, crate의 `pyproject.toml`)가 바뀔 때마다 다시
컴파일합니다.
빌드에는 Rust toolchain(`cargo`)이 필요하고, maturin은 `ohlryn[provider]`와 함께 옵니다.

- **재빌드를 놓친 provider는 로드를 거부합니다.** Cargo가 컴파일한 입력(모든 로컬
  crate의 manifest·build script·`src/` 트리, workspace의 `Cargo.toml`·`Cargo.lock`·
  `.cargo/config.toml`)의 해시와 컴파일한 Ohlryn을 들고 있다가, 둘 중 하나라도 달라지면
  로드에서 멈춥니다. 고친 전략이 옛 전략으로, 옛 엔진이 새 엔진으로 도는 일은 없습니다.
  workspace가 그 호스트에 없으면(다른 곳에서 materialize한 후보 capsule, 옮기거나 지운
  checkout) 소스는 비교할 수 없어 Ohlryn 확인만 합니다. 위 cache key는 `crates/` 아래
  crate를 덮으므로, 다른 곳에 둔 crate는 수정 시 uv가 다시 빌드하도록 key를 따로 더해야
  합니다. 그래도 로드 확인은 그 수정을 잡습니다.
- **Rust가 없어도 저장소는 설치됩니다.** 그때 `rust` provider는 무엇을 설치해야 하는지
  알려 주며 거부하기만 합니다. Rust를 설치한 뒤 `uv sync --reinstall-package <crate 패키지>`를
  실행합니다.
- **환경마다 `rust` provider는 하나입니다.** `rust`를 등록한 다른 provider가 함께
  설치돼 있으면 선택이 모호해져 실행을 거부합니다.

`ohlryn provider build`는 저장소를 설치하지 않는 환경(예: 전역 `uv tool` CLI)을 위해 같은
패키지를 빌드합니다. wheel을 `target/ohlryn-provider/<name>/dist`에 쓰고 의존성 없이
설치합니다(`--no-install`은 빌드만, `--out`은 디렉터리 지정). 빌드마다 crate의 Cargo
target 디렉터리 아래 자기 디렉터리에 확장 crate를 생성하고 끝나면 지웁니다.

## 전략 선언

`Strategy::new`는 설정이 적는 Python 클래스 이름과, 해석된 파라미터로 포트를 만드는
함수를 받습니다. Ohlryn은 Python 전략이 값을 좁힌 뒤, 포트를 부르기 전에 설정된
파라미터를 모두 선언과 대조합니다. 포트가 선언하지 않은 파라미터나 모양이 다른
값은 포트의 기본값에 맡기지 않고 `unsupported_spec`으로 거부합니다.

| 선언 | 받는 값 |
| --- | --- |
| `Param::positive_int` / `non_negative_int` | 1(또는 0)부터 `i64::MAX`까지의 정수 |
| `Param::int32` | `i32` 범위의 정수 |
| `Param::number` / `optional_number` | 유한한 수 / 유한한 수 또는 null |
| `Param::number_list` | 유한한 수 목록 |
| `Param::execution_map` | 문자열 키 → null 또는 `{instrument, exposure}` 객체(비어 있지 않은 instrument·유한한 0 아닌 exposure) |
| `Param::boolean` / `Param::text` | 불리언 / 문자열 |
| `Param::choice` / `choice_ignoring_case` | 나열한 문자열 중 하나(소문자로 바꾼 뒤) |
| `Param::timeframe` | 고정 `m`/`h`/`d`/`w` timeframe |
| `Param::int_list` | `"10,20,50"`처럼 쉼표로 이은 양의 정수 |
| `Param::text_list` | 문자열 목록 |
| `Param::indexed_numbers` / `named_numbers` | 2**32 미만 정수 키 / 문자열 키에서 유한한 수로의 매핑 |

`.auxiliary_series(&["open_interest"])`는 포트가 읽는 가격 외 시계열을
선언합니다. Ohlryn은 그 시계열을 전략의 timeframe으로 읽어 같은 이름의 열로 캔들에
붙이고, 값이 없는 봉은 NaN으로 둡니다. `.timeframes(&["15m"])`는 포트가 돌 수 있는
캔들 timeframe을 제한합니다.

## Ohlryn이 포트 대신 하는 일

Provider는 canonical assembly로 run을 해석하므로, 포트는 Python 엔진과 같은 종목,
기간, 이력 시작, 비용, schedule 창, 펀딩 시계열을 봅니다.

Informative timeframe은
Python의 `merge_informative_pair`와 같은 방식으로 결합하고, parameter schedule은
분석 프레임을 바꾸는 창마다 프레임을 다시 만들며, WFA 연구 후보들은 입력 하나를
공유하고 분석 프레임에 닿는 파라미터가 같은 후보끼리 프레임도 공유합니다. 결과는
canonical `RunArtifact`로 돌아옵니다.

Rust 루프가 지킬 수 없는 것은 포트를 실행하기 전에 거부합니다.

- **계좌와 시장 제한.** 거래소 주문 정책, `position_worst`가 아닌 mark 정책,
  단위 계약이 아니거나 다른 통화로 정산하는 계약, crypto·주식 일봉 이외의 저장소.
  `max_leverage`는 Python과 같은 포지션별 레버리지 상한으로 검증합니다.
- **전략의 캔들을 하나도 남기지 않는 캘린더.** 루프는 Python이 넘긴 주문 가능 시각과
  전략이 읽는 캔들로 각 전략을 거르므로, 한 종목의 여러 캘린더, venue 보호 주문, 세션
  전에 열리는 캔들까지 Python 루프가 돌리는 캘린더를 모두 돌립니다. 다만 전략의
  캘린더가 실행 구간에서 그 종목의 캔들을 하나도 남기지 않으면 거부합니다. 주식 일봉의
  원천 날짜는 세션 개장 체결·마감 평가 시각으로 옮깁니다. 마감에 확인된 손절·익절은 다음 개장에
  체결하며, 종료 시점에 장이 닫혀 있으면 포지션을 열린 상태로 보존합니다.
- **지어내야 할 입력.** 저장된 캔들이 없을 때, Ohlryn이 읽을
  수 없는 시계열, 밀리초보다 정밀한 시각.

현금 계좌는 Python과 같은 공유 현금 한도·체결·비용으로 실행합니다. 기본 레버리지는
1이며 실제 숏 진입을 거부하고, 모든 전략의 펀딩을 꺼야 하며 보유 자산을 강제 청산하지
않습니다. 숏을 낼 수 있는 전략도 실제로 롱만 요청하면 실행할 수 있습니다.
`short_enabled`는 cross·isolated에서도 실제 진입 시 검사합니다. 전략별 펀딩 설정은
실행 전체 기본값보다 우선하므로, 모든 전략이 펀딩을 끄면 기본값이 켜져 있어도 실행합니다.

## 포트폴리오 입력과 실행

시장가·`LimitLadder`는 Python 캔들 시뮬레이터의 체결 의미(전역 slippage ceiling 포함)를
따르고, `capital_basis`로 실현 자본·계좌 평가자산을 선택합니다. 실제 거래소의 주문 교체
시뮬레이션은 아닙니다. 일정 중간의 실행 방식·자본 기준 변경은 거부합니다.

Python 포트폴리오 전략은 `native_portfolio_inputs(start, end, instrument_ids)`에서
원본 외부 자료와 거래소 달력만 준비할 수 있습니다. 목표 계산이나 Python 정책 fallback을
넣지 않습니다.

JSON은 `data`와 순서대로 겹치지 않는 `cycles`를 담고, 각 주기는
`start_ms`, `end_ms`, `signal_at`(nullable), `data_through`, `entry_until_ms`, `inputs`를
선언합니다. Rust는 `PortfolioContext.resolved_data`·`cycle_inputs`를 읽어 목표를 계산하고
진입 마감 이전에만 새 실행을 시작합니다.

전체 입력은 `series_fingerprints`의 `<strategy_id>:native_portfolio_inputs`에 기록합니다.
이 입력을 쓰는 연구 후보는 개별 resolve가 필요해 batch variants와 parameter schedule은
거부합니다. 주식 parameter schedule 및 `1d` 외 주식 timeframe도 거부합니다.

## 호환

확장 모듈은 crate가 컴파일된 Ohlryn(Git 커밋, 또는 checkout의 crate 소스)을 기록하고,
다른 Ohlryn 옆에서는 로드를 거부합니다. 다른 Ohlryn은 다른 엔진이기 때문입니다
([릴리스](releasing.md#rust-provider와-ohlryn-변경) 참고).

`ohlryn`과 `ohlryn-provider`를
같은 커밋으로 고정하면 둘이 같고, 저장소의 lock이 provider의 cache key에 있어 그 고정이
바뀌면 uv가 provider를 다시 빌드합니다. editable checkout으로 Ohlryn 자체를 고치는
중이라면 엔진 수정도 새 빌드이므로, `uv sync --reinstall-package`로 다시 빌드할 때까지
provider가 거부합니다.

`ohlryn build-candidate --engine rust`는 설치된 provider를 후보
자신의 Ohlryn(`uv.lock` 또는 Git `--engine-source`) 옆에 복사하므로, 그것이 provider가 컴파일된 Ohlryn,
즉 같은 Git 커밋이어야 합니다. 아니면 그곳에서 provider가 로드를 거부해 빌드가 멈춥니다.

## 예제

`examples/rust-provider`는 가이드의 crossover 전략을 옮긴 예제입니다. Ohlryn
checkout에서 현재 환경에 빌드하고, 가이드 데이터로 두 엔진을 돌립니다.

```bash
uv run ohlryn provider build --project examples/rust-provider
uv run ohlryn backtest --engine rust --config examples/rust-provider/config.jsonc --data examples/guide-walkthrough/data --output /tmp/ohlryn-rust
uv run ohlryn backtest --engine python --config examples/rust-provider/config.jsonc --data examples/guide-walkthrough/data --output /tmp/ohlryn-python
```

Integration 테스트가 같은 예제를 빌드해 모든 거래·체결·비용·equity 봉이 Python
엔진과 같은지 확인합니다.
