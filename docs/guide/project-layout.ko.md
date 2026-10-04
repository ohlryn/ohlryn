# 전략 프로젝트 구조

`ohlryn init PATH`는 전략 프로젝트를 만든다. `ohlryn.toml`이 있는 디렉터리에
전략 코드를 두고, 생성된 `[paths].root`에는 그 디렉터리의 절대 경로를 기록한다.
이 경로가 로컬 데이터와 생성 상태의 저장 위치를 정한다.

```text
my-project/
  ohlryn.toml              # project paths and optional Python dependencies
  deploy.toml              # bots and their placement
  strategies/              # authored Python classes and helpers
  configs/                 # authored strategy run documents
  env/
    demo.env.example       # tracked names and fixture values
    demo.env               # private values, ignored by Git
  data/                    # local market data
  runs/                    # backtest artifacts, ignored by Git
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

## 프로젝트 경로

생성되는 `ohlryn.toml`은 다음과 같다.

```toml
[paths]
root = "/absolute/path/to/my-project"
strategies = "strategies"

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
있다. `root`를 생략하면 기존처럼 로컬 상태는 프로젝트의 `.ohlryn/`,
데이터는 `data/`, 백테스트 결과는 명령 실행 위치의 `./runs`에 둔다.
예전 `ohlryn.toml`에 `schema_version`이 있어도 그 값은 읽지 않는다.

로컬 봇 상태는 `<root>/.ohlryn/bots/<runtime-id>/`에 저장한다. 봇 이름의
`_`는 `-`로 바뀐다. 시작 프로젝트의 `.gitignore`는 생성 상태 전체인
`.ohlryn/`을 제외하므로 새 로컬 봇의 상태도 Git에 나타나지 않는다.

`strategies`의 상대 경로는 프로젝트 기준으로 해석하며 프로젝트 안에
있어야 한다. 시작 프로젝트의 합성 데이터는 `<root>/data`에 있다.
별도 `data` 경로는 `<root>/data`보다 우선하고 공유 시장
데이터 저장소의 절대 경로도 지정할 수 있다. 로컬 백테스트·다운로드·후보
검증은 이 데이터 경로를 쓴다. 원격 검증과 라이브 봇은 대상 서버의 데이터
저장소를 쓴다.

전략 문서에서 `workspace.path`를 생략하면 프로젝트의 전략 디렉터리를 쓴다.
명시한 경로는 해당 전략 문서 기준으로 해석하고 기본값보다 우선한다.
`ohlryn.toml` 프로젝트에서는 그 디렉터리의 Python 전략 파일을 직접 찾는다.
기존처럼 내부에 `strategies/`가 있는 workspace를 지정할 때만
`workspace.layout = "nested"`를 명시한다. 한 봇에 묶인 문서는 같은 코드
디렉터리와 로딩 방식을 사용해야 한다. `ohlryn.toml`이 없는 기존 프로젝트의
workspace 동작은 유지된다. 후보를 빌드할 때는 Git snapshot을 만들 수 있도록
선택한 코드 디렉터리가 전략 프로젝트 안에 있어야 한다.

전략이 추가 Python 패키지를 import하면 `[runtime] dependencies`에 적는다.
새 후보는 설치된 Ohlryn CLI의 엔진을 사용한다. `build-candidate`가 엔진과
패키지 의존성을 해석하고 정확한 Git commit·wheel 해시·의존성 lock을 후보에
봉인한다. 이를 위해 프로젝트에 `pyproject.toml`이나 `uv.lock`을 만들 필요는
없다. `deploy apply --candidate DIGEST`는 이미 검증한 후보만 배포하며 새
실행 환경을 해석하지 않는다. 설치된 CLI를 업데이트해도 기존 후보는 바뀌지 않는다.

`OHLRYN_ROOT`는 프로젝트의 `root`보다 우선하며, 여기서 파생되는 로컬
상태와 데이터 경로를 바꾼다. 별도로 선언한 프로젝트 `data` 경로는 그대로
데이터 입력으로 쓴다. 전략 코드는 현재 프로젝트 checkout에서 계속 읽는다.
서버 상태는 배포 manifest에서 별도로 설정한다. 현재 서버는 실거래 봇 상태를
`<server-root>/<runtime-id>/`, 관리형 릴리스와 영수증을
`<server-root>/runtime/`, 레퍼런스를 `<server-root>/reference/`에 둔다.
로컬 `[paths].root` 설정은 이 서버 구조를 바꾸지 않는다.
