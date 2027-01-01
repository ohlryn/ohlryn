---
title: "프로젝트 구조"
section: "전략 연구"
purpose: "전략 코드, 설정 파일, 입력 데이터와 실행 결과를 어디에 둘지 확인합니다."
---

# 전략 프로젝트 구조

`ohlryn init PATH`는 전략 프로젝트를 만들고 절대 경로를 `ohlryn.toml`의 `[paths].root`에 기록합니다. 이 경로가 로컬 데이터와 실행 상태의 기본 저장 위치입니다.

```text
my-project/
  ohlryn.toml              # project paths and optional Python dependencies
  deploy.toml              # bots and their placement
  strategies/              # authored Python classes and helpers
  configs/                 # authored strategy run documents
  pyproject.toml           # installs crates/strategies; pins Ohlryn
  Cargo.toml, Cargo.lock   # the Rust workspace and its lock
  crates/strategies/       # Rust ports of the Python strategies (src/)
    pyproject.toml         # generated provider build settings, left as is
  env/
    demo.env.example       # tracked names and fixture values
    demo.env               # private values, ignored by Git
  data/                    # local market data
  runs/                    # backtest artifacts, ignored by Git
  target/                  # Rust build output, ignored by Git
  .ohlryn/                 # generated local state, ignored by Git
    bots/demo/             # starter bot document and live runtime state
    candidates/            # local candidate store
    deploy-records/        # local deployment receipts
    reference/             # local reference results
```

초기화는 작은 합성 데이터 파일을 commit한다. 프로젝트를 clone하거나 이동한
뒤에는 데모 실행 전에 `ohlryn.toml`의 `[paths].root`를 새 프로젝트의 절대
경로로 바꿔야 한다. commit된 값은 원래 디렉터리를 가리킨다. 이후 다운로드한
시장 데이터는 Git에서 제외한다. `env/*.env`와
생성 상태 디렉터리도 제외한다. 실제 환경변수 파일 권한은 `0600`이어야 한다.
`deploy.toml`은 봇마다 사용할 설정 문서와 환경변수 파일을 명시한다.

## 설정마다 한 곳

설정은 그것을 소유한 파일 한 곳에 적는다. 다른 도구가 되풀이해야 하는 곳은
`ohlryn doctor`가 확인한다.

| 설정 | 적는 곳 | 되풀이되는 곳(`ohlryn doctor`가 확인) |
| --- | --- | --- |
| 프로젝트 폴더: 저장 루트, 전략, 데이터, Rust crate | `ohlryn.toml` `[paths]` | Rust crate를 `pyproject.toml` `[tool.uv.workspace] members`와 `Cargo.toml` `[workspace] members`에 |
| 후보에 들어갈 패키지 버전 | `uv.lock` | -- |
| 전략이 import하는 Python 패키지 | `ohlryn.toml` `[runtime] dependencies` | `pyproject.toml`이 만드는 환경에 설치 |
| 봇과 서버 | `ohlryn.toml` 옆의 `deploy.toml` | -- |
| 프로젝트가 쓰는 Ohlryn | `pyproject.toml` `[tool.uv.sources] ohlryn` | Rust crate의 `ohlryn-provider` 의존성 |
| Rust provider 빌드 설정 | crate의 생성된 `pyproject.toml` | -- |

`ohlryn.toml`의 상대 경로는 모두 그 파일이 있는 폴더 기준이다.

## 프로젝트 경로

생성되는 `ohlryn.toml`은 다음과 같다.

```toml
[paths]
root = "/absolute/path/to/my-project"
strategies = "strategies"
# The Rust strategy crate, which is also the `rust` provider's package.
rust = "crates/strategies"

[runtime]
dependencies = []
```

`ohlryn init`은 새 프로젝트 디렉터리의 절대 경로를 `root`에 기록한다. 위
경로는 그 형태를 보여 주는 예시다. 이후 작업용 worktree 밖의 안정적인
경로로 바꿀 수 있다. 파일시스템 루트가 아닌 절대 경로여야 한다. 데이터는
기본적으로 `<root>/data`에서 읽고, 생성 상태는 `<root>/.ohlryn/` 아래에 둔다.

봇 문서와 실거래 상태는 `bots/<runtime-id>/`, 후보는 `candidates/`, 배포
영수증은 `deploy-records/`, 로컬 레퍼런스는 `reference/`에 저장한다. 일봉·분봉
백테스트 결과의 기본 경로는 `<root>/runs`이며 `--output`으로 덮어쓸 수
있다.

`root`를 생략하면 기존처럼 로컬 상태는 프로젝트의 `.ohlryn/`,
데이터는 `data/`, 백테스트 결과는 명령 실행 위치의 `./runs`에 둔다.
예전 `ohlryn.toml`에 `schema_version`이 있어도 그 값은 읽지 않는다.

로컬 봇 상태는 `<root>/.ohlryn/bots/<runtime-id>/`에 저장한다. 봇 이름의
`_`는 `-`로 바뀐다. 시작 프로젝트의 `.gitignore`는 생성 상태 전체인
`.ohlryn/`을 제외하므로 새 로컬 봇의 상태도 Git에 나타나지 않는다.

`strategies`와 `rust`의 상대 경로는 프로젝트 기준으로 해석하며 프로젝트 안에
있어야 한다. `rust`의 기본값은 `crates/strategies`다. 시작 프로젝트의 합성 데이터는 `<root>/data`에 있다.
별도 `data` 경로는 `<root>/data`보다 우선하고 공유 시장
데이터 저장소의 절대 경로도 지정할 수 있다. 로컬 백테스트·다운로드·후보
검증은 이 데이터 경로를 쓴다. 원격 검증과 라이브 봇은 대상 서버의 데이터
저장소를 쓴다.

전략 문서에서 `workspace.path`를 생략하면 프로젝트의 전략 디렉터리를 쓴다.
명시한 경로는 해당 전략 문서 기준으로 해석하고 기본값보다 우선한다.
`ohlryn.toml` 프로젝트에서는 그 디렉터리의 Python 전략 파일을 직접 찾는다.
기존처럼 내부에 `strategies/`가 있는 workspace를 지정할 때만
`workspace.layout = "nested"`를 명시한다.

한 봇에 묶인 문서는 같은 코드
디렉터리와 로딩 방식을 사용해야 한다. `ohlryn.toml`이 없는 기존 프로젝트의
workspace 동작은 유지된다. 후보를 빌드할 때는 Git snapshot을 만들 수 있도록
선택한 코드 디렉터리가 전략 프로젝트 안에 있어야 한다.

전략이 추가 Python 패키지를 import하면 `[runtime] dependencies`에 적는다.
새 후보의 엔진은 설치된 Ohlryn CLI가 정하고, 나머지 패키지 버전은 프로젝트의
`uv.lock`이 정한다. `build-candidate`가 정확한 Git commit·wheel 해시·의존성
lock을 후보에 봉인한다.

### 후보의 패키지 버전

프로젝트에 `uv.lock`이 있으면 로컬 확인용과 서버용 후보 모두 거기 적힌 버전만
쓴다. 같은 `uv.lock`이면 언제 만들어도 버전이 같다. 배포할 봇에는 거래소 통신과
운영 서버 패키지도 필요하므로 `pyproject.toml`에 `ohlryn[deploy]`를 넣는다.
`ohlryn init`으로 만든 프로젝트에는 이미 들어 있다. `ohlryn`만 적은 기존
프로젝트에서는 다음을 실행하고 시험한 뒤 두 파일을 커밋한다.

```bash
uv add "ohlryn[deploy]"
git add pyproject.toml uv.lock
```

`uv add`는 `[tool.uv.sources]`의 Ohlryn 고정을 그대로 둔다.

| 프로젝트 상태 | `build-candidate`가 하는 일 |
| --- | --- |
| `uv.lock`이 `pyproject.toml`과 맞음 | 적힌 버전으로 만든다. |
| 필요한 패키지가 `uv.lock`에 없음 | 멈추고 빠진 패키지 전부와 넣는 명령을 알려 준다. |
| `uv.lock`이 `pyproject.toml`과 맞지 않음 | 멈춘다. `uv lock`을 실행하고 다시 시험한다. |
| 적힌 버전이 후보 엔진의 요구 범위를 벗어남 | 멈춘다. 프로젝트의 Ohlryn을 CLI와 같은 커밋으로 맞추고 `uv lock`을 실행한다. |
| 패키지를 Git이나 로컬 경로에서 가져옴 | 후보에 필요한 패키지면 멈춘다. 공개된 버전으로 바꾼다. |
| 서버나 로컬 Python이 `requires-python` 밖 | 멈춘다. 프로젝트와 Ohlryn이 모두 지원하는 Python으로 `uv lock`을 실행한다. |
| `uv.lock`이 없음 | 만들 때마다 버전을 새로 고르고, 1단계 출력에 `package versions newly chosen`으로 표시한다. |

백테스트하는 환경은 `pyproject.toml`로 설치하므로
같은 패키지를 거기에도 적는다. 그 환경에 빠진 패키지는 `ohlryn doctor`가 경고한다. `deploy apply --candidate DIGEST`는 이미 검증한 후보만 배포하며 새
실행 환경을 해석하지 않는다. 설치된 CLI를 업데이트해도 기존 후보는 바뀌지 않는다.

## Rust 전략

Git이나 editable 체크아웃에서 설치한 Ohlryn은 `ohlryn init`으로 아래 Rust 구조를
만듭니다. PyPI wheel은 Python 예제를 만들고 Rust 설정은 생략합니다.

`[paths] rust`가 가리키는 폴더 `crates/strategies`가 프로젝트의 `rust` 백테스트
엔진이다. 생성된 `pyproject.toml`이 `src/`의 Rust 포트를 provider 패키지로 빌드하고,
프로젝트의 `pyproject.toml`은 초기화가 고정한 Ohlryn 커밋으로 그 패키지를 uv workspace
멤버로 설치한다. crate를 다른 곳에 두려면 `rust`와 두 workspace 멤버 목록을 함께
바꾼다.

옛 폴더를 가리키는 목록이 남으면 `ohlryn doctor`가 알려 준다. `uv sync`는 포트를 컴파일하고, `uv run`은 수정한 뒤 다시 컴파일한다.
Python 전략·설정·배포는 이 파일들에 기대지 않으며, Rust toolchain이 없어도 프로젝트는
설치된다. 그때는 `--engine rust`만 쓸 수 없다.
[Rust 포트 실행](backtesting.md#rust-포트로-더-빠르게-실행하기)을 참고한다.

`OHLRYN_ROOT`는 프로젝트의 `root`보다 우선하며, 여기서 파생되는 로컬
상태와 데이터 경로를 바꾼다. 별도로 선언한 프로젝트 `data` 경로는 그대로
데이터 입력으로 쓴다. 전략 코드는 현재 프로젝트 checkout에서 계속 읽는다.
서버 상태는 배포 manifest에서 별도로 설정한다.

현재 서버는 실거래 봇 상태를
`<server-root>/<runtime-id>/`, 관리형 릴리스와 영수증을
`<server-root>/runtime/`, 레퍼런스를 `<server-root>/reference/`에 둔다.
로컬 `[paths].root` 설정은 이 서버 구조를 바꾸지 않는다.
