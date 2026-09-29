# 전략 프로젝트 구조

`ohlryn init PATH`는 전략 프로젝트를 만든다. `ohlryn.toml`이 있는 디렉터리가
프로젝트 루트이고, `.ohlryn/`은 그 안에서 생성되는 로컬 상태다.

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
  .ohlryn/                 # candidates, receipts and other generated state
```

초기화는 작은 합성 데이터 파일을 commit하므로 clone한 프로젝트에서도 데모를
실행할 수 있다. 이후 다운로드한 시장 데이터는 Git에서 제외한다. `env/*.env`,
`.ohlryn/`, `runs/`도 제외한다. 실제 환경변수 파일 권한은 `0600`이어야 한다.
`deploy.toml`은 봇마다 사용할 설정 문서와 환경변수 파일을 명시한다.

## 프로젝트 경로

생성되는 `ohlryn.toml`은 다음과 같다.

```toml
[paths]
strategies = "strategies"
data = "data"

[runtime]
dependencies = []
```

두 경로를 생략하면 위 값이 기본값이다. 상대 경로는 프로젝트 루트 기준이다.
예전 `ohlryn.toml`에 `schema_version`이 있어도 그 값은 읽지 않는다.
`strategies`는 프로젝트 안에 있어야 하고, `data`에는 공유 시장 데이터 저장소의
절대 경로도 지정할 수 있다. 로컬 백테스트·다운로드·후보 검증은 이 데이터
경로를 쓴다. 원격 검증과 라이브 봇은 대상 서버의 데이터 저장소를 쓴다.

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

`OHLRYN_ROOT`를 설정하면 생성되는 로컬 상태의 위치를 바꿀 수 있다.
프로젝트의 `data` 경로는 그대로 데이터 입력으로 사용한다. 서버 상태는 배포
manifest에서 별도로 설정한다.
