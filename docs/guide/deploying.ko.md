# 봇 배포하기

배포는 백테스트한 전략 문서 하나 이상을 봇 하나로 만든다. 배포 manifest는
봇이 어디서 실행되고 어떤 운영자 소유 environment 파일을 쓰는지 선언한다. Ohlryn은
bot 문서를 조립하고, 설치된 CLI의 정확한 엔진 revision과 의존성을 후보에 봉인해
백테스트로 검증한다. 배포할 때는 그 후보의 digest를 지정한다.

[라이브 거래](live-trading.md)는 라이브 프로세스 자체를 설명한다. 이 장은
단독 배포 경계를 다룬다.

## 새 프로젝트에서 시작하기

Ohlryn을 CLI 도구로 설치한 다음 `ohlryn init`으로 데모 프로젝트를 만든다.
전략 문서 2개와 source, local 배포 manifest, 합성 캔들 데이터, fixture 전용
자격증명이 포함된다. 초기화 명령은 프로젝트의 첫 Git commit을 만든다.
전체 walkthrough에는 Python 3.12 이상, `uv`, Git, 설정된 Git 작성자 정보가 필요하다.

```bash
uv tool install "ohlryn @ git+https://github.com/ohlryn/ohlryn.git"
export PROJECT="$(mktemp -d)/ohlryn-demo"
ohlryn init "$PROJECT"
cd "$PROJECT"
ohlryn backtest --config configs/crossover-spot.json --output runs --no-report
ohlryn backtest --config configs/crossover-oi.json --output runs --no-report
ohlryn build-candidate --deploy deploy.toml --bot demo
ohlryn deploy plan --deploy deploy.toml --bot demo
```

프로젝트의 [기본 구조](project-layout.md)는 `strategies/`에 전략 코드,
`configs/`에 실행 문서, `data/`에 시장 데이터, `.ohlryn/`에 생성 상태를 둔다.
`ohlryn.toml`이 기본 경로를 정하고 전략 문서의 `workspace.path`가 이를 덮어쓸 수
있다. Candidate는 설치된 CLI의 정확한 Git revision·엔진 wheel·의존성 lock을 담는다.
후보는 데이터 수집·실거래·운영 서버를 묶은 `ohlryn[deploy]` runtime을 잠근다.
Editable CLI는 깨끗한 로컬 Git checkout의 현재 커밋을 사용하며 원격 URL이 필요 없다.
후보를 만들기 전에 해당 checkout이 의도한 브랜치에 있는지 확인한다.
Wheel에서 설치했다면 `build-candidate`에 `--engine-source git+URL@FULL_40_CHARACTER_COMMIT`을
넘긴다. `build-candidate`의 `--engine`은 `backtest`·`wfa`와 같은 백테스트 backend 선택이다.
`--engine rust`는 CLI 옆에 설치된 provider로 후보를 검증하며, 그 후보도 다른 후보와 똑같이
배포한다. `uv tool` CLI는 프로젝트를 설치하지 않으므로, 먼저 프로젝트에서
`ohlryn provider build`를 실행해 그 CLI에 provider를 빌드해 넣는다. provider는 자기가
컴파일된 Ohlryn 옆에서만 돌고 후보는 CLI의 Ohlryn을 담으므로, 프로젝트의 두 Ohlryn
고정(`pyproject.toml`, `crates/strategies/Cargo.toml`)을 CLI의 커밋에 맞춰 둔다. CLI를
업데이트하면 둘 다 옮기고 다시 빌드하며, 어긋나면 프로젝트에서 `ohlryn doctor`가
알려 준다. editable checkout으로 컴파일한 provider는 커밋을 담는 후보를 검증할 수
없으므로, 그때는 커밋으로 고정한다. `.gitignore`는 자격증명,
새로 다운로드한 시장 데이터, candidate 저장소, 실행 결과, 가상환경을 제외한다.
작은 합성 fixture 데이터는 clone 뒤에도 예제를 재현할 수 있도록 commit한다.
clone하거나 이동한 뒤에는 데모 실행 전에 commit된 `[paths].root`를 새 절대
경로로 바꾼다. `ohlryn`이 `PATH`에 없으면 `uv tool update-shell`을 실행한다.

`crossover-spot.json`에서 거래 1건, `crossover-oi.json`에서 2건이 출력되고 candidate digest가
나온다. `plan`은 local 실행 위치와 미확정 원격 배포 단계를 표시한다. 이 명령들은
live bot을 시작하거나 거래소에 접속하거나 배포하지 않는다.

`build-candidate`는 영어 5단계 진행 화면으로 capsule 준비, 로컬 기존 데이터 확인,
로컬 백테스트, 대상 환경 검증, 후보 봉인을 표시한다. 로컬 입력 확인은 다운로드하지
않으며 원격 대상의 데이터 확인·갱신은 로컬 백테스트 성공 뒤에 실행된다. 원격 단계는
서버에서 백테스트를 실행하거나 live bot을 바꾸지 않는다. 빌드는 checkpoint resume을
검사하지 않는다. 그 검사는 전략 프로젝트의 테스트가 맡는다(`ohlryn candidate-resume-check`,
백테스트 엔진 문서 참조). 로컬 백테스트는 로컬 candidate 저장소의 `verify-runtime/`에서 실행되고
이후 빌드가 이를 재사용한다. 의존성 closure와 엔진이 앞선 빌드와 같으면 설치와 새 환경의
느린 첫 실행을 건너뛴다. 저장소가 이미 빌드한 엔진 commit이면(`--engine-source`나 Git으로
설치한 CLI) 다시 clone·빌드하지 않고 저장소의 `engine-builds/`에 남긴 wheel을 쓴다.
bytes가 기록과 다른 항목은 다시 만든다. TTY에서는 현재 단계 아래에
세부 진행이 임시로 보이고, 단계가 끝나면 지워진다. 완료된 단계와
각 소요 시간은 남는다. 출력을 리다이렉트하면 단계 시작·완료와 제한된 진행 메시지가
새 줄로 남는다. 다른 도구의 원문 출력(git, uv, 설치된 패키지 목록)은 종목과 timeframe별
영구 상세 내역과 함께 `build-candidate --verbose`에서만 보이고, verbose 줄마다 그 단계에서
지난 초가 앞에 붙는다.
끝난 단계마다 걸린 시간과 무엇을 재사용했고 무엇을 새로 했는지가 남는다. 엔진 wheel을
저장소에서 재사용했는지, 저장소에 없는 commit이라 새로 빌드했는지, editable checkout에서
빌드했는지(매번 다시 빌드한다), 로컬 검증 환경을 재사용했는지 새로 설치했는지, 로컬 파일을
몇 개 확인했는지(다운로드는 없다), 검증된 로컬 실행을 재사용했는지 백테스트를 돌렸는지,
서버 검증 환경을 재사용했는지 설치했는지와 서버 파일 수, 로컬에서 채운 입력 수다.
완료 출력은 결론부터 보인다. 준비됐지만 배포하지 않았다는 것, 빌드에 걸린 시간, 짧은 후보
digest가 한 줄이다. 이어서 이 후보의 검증 백테스트를 표 하나(기간, 일수, 거래 수, 수익률,
CAGR, MDD)로, 예측이 아닌 확인이라는 표시와 함께 보이고, 다음 명령으로 `deploy apply`와
선택적 미리보기 `deploy plan`을 보인다. 데이터 줄은 로컬과 서버가 준비한 파일 집합이 다를
때만 나온다. 양쪽 지문이 다른 것은 정상이다. 양쪽이 각자 갱신하고 백테스트는 로컬 데이터만
읽는다. `--verbose`에는 전체 후보·capsule digest, 양쪽 데이터 지문과 그 관계, provider의 전체
버전, 모든 지표가 나온다. 실패는 단계를 밝힌 뒤 원인, 운영 중인 봇이 바뀌지 않았다는 사실,
다음 행동을 각각 한 줄로 보인다. 실패한 후보는 봉인되거나 배포되지 않는다.

`build-candidate`와 `deploy` 출력의 숫자는 같은 규칙으로 읽힌다. 개수는 천 단위를 끊고
(`7,944`), 퍼센트는 소수 둘째 자리(`79.63%`), digest는 `--verbose`가 아니면 앞 12자,
시각은 분 단위 UTC(`2026-10-16 21:32 UTC`)다. 기간 수익률이 1,000% 이상이면 일곱 자리
퍼센트는 한눈에 읽히지 않으므로 끝 자산이 시작 자산의 몇 배인지로 보인다.
`2,074,086.58%`는 `20,742x`로 읽히고, 표 아래에 `x`의 뜻이 함께 나온다.

단계를 하나라도 시작한 빌드는 candidate 저장소의 `build-records/<UTC 시각>-<봇>-<id>.json`에
기록을 남긴다. 단계마다 걸린 초와 재사용 여부, 후보 digest가 들어가고, 실패한 빌드는 실패한
단계·원인·초가 들어간다. 이 기록은 후보나 capsule digest에 들어가지 않으며, 기록을 쓰지
못하면 안내만 출력하고 빌드 결과는 바뀌지 않는다. 마지막 빌드가 어디서 시간을 썼는지는
다음처럼 본다.

```bash
ls -t <candidate_root>/build-records | head -1
jq '.stages[] | {name, seconds, outcome}' <candidate_root>/build-records/<record>.json
```

이후 후보에 쓸 엔진을 업데이트하려면 설치된 CLI를 업그레이드하고 새 후보를
빌드한다. 기존 후보에는 봉인된 엔진과 의존성이 그대로 남는다. Apply는 재빌드하지 않는다.

호스트는 기록된 target의 동일성과 실행 호환성을 별도로 검사한다.
`platform_release` 또는 `platform_version`(커널 관측값)만 바뀌면 이전·현재 값을
담은 `WARNING kernel observations changed`를 출력하고 launch·inspect·materialize를
계속한다. Python 버전·구현·ABI·CPU·OS·플랫폼 태그 변경은 계속 거절한다.
누락·알 수 없는·유효하지 않은 target 필드도 거절한다. Capsule·dependency·receipt의
digest에는 원래 target을 유지하며 커널 변경 때문에 문서를 다시 봉인하지 않는다.
Materialize/inspect는 payload·설치 의존성·wheel·launcher bytes를 계속 검증하고,
restart는 기존 integrity-warning 정책을 유지한다.

이 동작은 capsule 안에 포함된 bootstrap에 속한다. 운영자 CLI를 업그레이드해도
기존 release의 불변 bootstrap은 교체되지 않는다. 커널 변경을 거절하는 이전
bootstrap의 release에는 새 후보를 빌드해 명시적으로 배포해야 한다.
저장된 capsule·receipt·launcher를 직접 수정하지 않는다.

의존성 환경은 설치할 때 한 번 바이트코드로 컴파일하고, 그 파일은 layer의 기록된 inventory에
포함된다. Release는 `-B`로 실행되어 바이트코드를 쓰지 않고, 컴파일된 것을 읽기만 한다.
그래서 그 환경에서 시작하는 프로세스(`live doctor`, 봇, reference refresh마다)가 import를
다시 컴파일하지 않는다(2코어 서버에서 시작당 약 2초). 엔진·전략 wheel과 payload는 각자의
inventory와 파일 단위로 대조하므로 컴파일하지 않는다. Capsule은 의존성 정보에
`"bytecode": "compiled"`를 기록하고, 이 표식은 환경 이름(키)에 들어간다. 그래서 새 capsule은
바이트코드 없이 설치된 이전 환경을 재사용하지 않는다. 서버마다 이런 capsule의 첫 배포가 환경을
한 번 더 설치하고(그 materialize 단계가 2코어 서버에서 컴파일 약 16초만큼 길어진다), 이후 배포는
그 환경을 재사용한다. 이전 환경은 바꾸지 않는다. 거기서 실행 중인 release와 롤백 대상은 전과 같이
시작·검사되고, 표식이 없는 capsule은 늘 쓰던 환경 이름을 그대로 쓴다.

`local`은 **실행 위치**이며 paper 거래나 testnet이 아니다. 조립된 봇은 기본적으로
주문이 enabled이고 실거래 endpoint를 사용한다. environment 파일이 `ACCOUNT=paper`라고
적을 때만 paper 계좌에서 거래한다([전략 문서와 environment 파일](#전략-문서와-environment-파일)).
Fixture 자격증명으로
`ohlryn live run --deploy ...`을 실행하지 않는다. 실제 원격 봇은 검토된
`[servers.NAME]`과 `server = "NAME"`, 실제 데이터·자격증명으로 바꾼 뒤
`build-candidate`를 실행한 뒤 `deploy plan --candidate DIGEST`를 확인하고
`deploy apply --candidate DIGEST`를 명시적으로 실행한다. `apply`,
`live run`, `rollback --yes`는 실행 중인 봇에 영향을 줄 수 있다. 이 합성
walkthrough는 해당 명령 전에 끝난다.

## 입력

프로젝트에는 세 종류의 입력이 필요하다.

- 거래 동작과 각 전략의 `cost_model`을 소유하는 전략 문서
- 봇마다 하나이며 거래소도 선언하는 비밀 environment 파일
- 배치를 선언하는 TOML deploy manifest

프로젝트에서 Ohlryn 버전을 고정할 필요는 없다. Candidate 빌드는 정확한 엔진
revision, wheel, 해석된 실행 의존성을 불변 후보에 기록한다.
전략 코드의 정본은 계속 전략 프로젝트가 소유하며 Ohlryn 저장소나 패키지에 넣지
않는다. Candidate에는 배포 시점의 불변 전략 코드 snapshot만 담긴다.

일반적인 배치는 다음과 같다.

```text
strategy-project/
  ohlryn.toml
  deploy.toml
  configs/
    strategy-a.json
    strategy-b.json
  strategies/
    strategy_a.py
    strategy_b.py
  env/
    bot-a.env.example
    bot-a.env
  data/
  .ohlryn/
```

`ohlryn.toml` 프로젝트에서 시장 데이터 기본 경로는 `data/`, 생성 상태 기본
경로는 `.ohlryn/`이다. 프로젝트 설정에서 data 경로를 바꿀 수 있고,
`[paths].root`가 있으면 데이터·백테스트 결과는 `<root>/data`·`<root>/runs`,
로컬 봇 상태·후보·영수증은 `<root>/.ohlryn/` 아래에 둔다.
`OHLRYN_ROOT`는 로컬 프로젝트 root를 덮어쓴다. 기존 프로젝트는
`~/.local/share/ohlryn` 기본값을 유지한다. 서버 기본값은
`/var/lib/ohlryn`이다. 서버 루트와 그 아래 `runtime`·`data`·`reference`가 없으면
배포가 sudo로 만들고 ssh 로그인 계정 소유로 둔다. 이미 있는 디렉터리는 소유권을
바꾸지 않는다. 봇 runtime 디렉터리는 ssh 로그인 계정 소유이고 다른 사용자가 쓸 수
없어야 한다. 봇과 레퍼런스 타이머도 이 계정으로 돈다. 실행 계정을 따로 지정하는
설정은 없으며, `host`의 `user@`나 `~/.ssh/config`의 `User`로 정해진다. 이 계정은
비밀번호 없는 sudo가 필요하다.

## 전략 문서와 environment 파일

봇 하나의 `strategies` 배열은 `repository`를 기준으로 해석되고 순서대로
조립된다. 정산 통화, `initial_cash`, 마진 방식, 가격 평가 방식, 청산 정책은
같아야 한다. 중복 전략 ID는 거절한다. `capital_weight`는 재정규화하지 않고
문서 값을 그대로 보존한다.

각 원본 문서의 `cost_model`은 그 문서의 전략에 복사되어 해당 전략 체결에
쓰인다. 따라서 cost model은 서로 같을 필요가 없다. 파라미터 스케줄 파일은
해석한 뒤 생성된 bot 문서에 inline한다.

봇의 레버리지는 전략에서 온다. 전략 문서는 계좌 전체 상한으로
`account.margin.max_leverage`를 선택적으로 쓸 수 있다. 이 값도 다른 마진 설정처럼
봇의 전략 문서끼리 같아야 하며, 배포가 따로 넣는 값은 없다.

Environment 파일은 `EXCHANGE`(`binance`, `bybit`, `kis`)로 거래소를 선언한다. 이
값이 고정된 자격증명 환경변수 이름, 봇이 거래하는 거래소, 조립된 bot 문서가 읽는
데이터를 정하므로 candidate 검증 백테스트와 레퍼런스는 실제 거래소 데이터로 돈다.
미국 주식 증권사는 검증에 쓸 자체 이력을 내지 않으므로 `kis` 봇은 전략을 연구한 것과
같은 `us` 저장소를 읽는다.
전략 문서의 `data.exchange`는 그 문서를 단독으로 연구할 때만 쓰이며, 같은 전략
문서를 거래소가 다른 봇들이 함께 쓸 수 있다. `EXCHANGE`가 없거나 비었거나 지원하지
않는 값이면 거절하며, 거절 메시지에는 파일과 변수 이름만 나오고 파일의 값은 나오지
않는다.

반면 전략 문서의 `data.start`는 봇에 실린다. candidate 검증이 내려받고 훑는 이력이
거기서 시작하고, 그래서 모든 레퍼런스 갱신도 거기서 시작한다. 없으면 이력은 각
종목의 상장 시점부터이고, 1분봉 전략이라면 갱신마다 수백만 봉을 다시 훑는다. 한 봇의
전략 문서들은 같은 `data.start`를 적거나 모두 적지 않는다. `data.end`는 싣지 않는다.
배포된 봇의 레퍼런스는 방금 닫힌 봉까지 계속 닿아야 하기 때문이다.

`data.sources`도 같은 방식으로 실린다. 한 봇의 전략 문서들은 같은 원천을 적거나 모두
적지 않는다. 봇의 레퍼런스 갱신은 이 원천에서 environment 파일의 키로 벤더 데이터를
받는다. 없으면 봇은 출처 미표시 파일을 읽고 그 파일을 이어 쓴다. 봇 문서에
`ohlryn live doctor`를 돌리면 원천, 각 원천의 키를 찾은 위치, 선언한 배당마다 최신
배당락일을 보여 준다.

Environment 파일은 거래소, 그 자격증명 값, monitor 로그인, 그리고 알림을 끄지
않았다면 Telegram 설정을 담는다.

| 변수 | 필수 조건 | 용도 |
|---|---|---|
| `EXCHANGE` | 항상 | `binance`, `bybit`, `kis`. 거래할 거래소, 아래 자격증명 이름, candidate 검증 데이터를 정한다 |
| `ACCOUNT` | 선택 | `paper`이면 봇이 스스로 두는 paper 계좌, 비우면 키가 여는 계좌 |
| `BINANCE_API_KEY`, `BINANCE_SECRET_KEY` | `EXCHANGE=binance`일 때, `ACCOUNT=paper`이면 불필요 | 거래소 자격증명 |
| `BYBIT_API_KEY`, `BYBIT_SECRET_KEY` | `EXCHANGE=bybit`일 때, `ACCOUNT=paper`이면 불필요 | 거래소 자격증명 |
| `KIS_APP_KEY`, `KIS_APP_SECRET`, `KIS_ACCOUNT_NO` | `EXCHANGE=kis`일 때. `ACCOUNT=paper`이면 앱 키·앱 시크릿만 | 앱 키, 앱 시크릿, 계좌번호(`12345678-01`). paper 봇은 앱 키로 시세를 읽고 계좌를 적지 않는다 |
| `KIS_HTS_ID` | 선택, `EXCHANGE=kis` | 체결통보 스트림용 HTS ID. 없으면 체결을 폴링으로 안다 |
| `EODHD_API_KEY`, `MASSIVE_API_KEY`, `FRED_API_KEY` | 전략의 `data.sources`, `macro`, `signal_inputs`가 그 원천을 정할 때 | 데이터 벤더 키. 봇의 레퍼런스 갱신이 이 고정 이름으로 읽으므로, 이 원천을 정한 봇은 거래소와 무관하게 레퍼런스 unit이 이 파일을 읽는다. 없으면 배포 검사가 지적한다 |
| `WEB_USERNAME`, `WEB_PASSWORD` | 항상 | 봇 monitor의 Basic 로그인 |
| `TELEGRAM_TOKEN`, `TELEGRAM_CHAT_ID` | `notifications = "none"`이 아닐 때 | 봇 메시지를 보낼 곳 |
| `SERVER_NAME` | `notifications = "none"`이 아닐 때 | 모든 Telegram 메시지 앞에 붙는 서버 이름 |

Binance 봇의 파일은 다음과 같다.

```bash
EXCHANGE=binance
BINANCE_API_KEY=...
BINANCE_SECRET_KEY=...
WEB_USERNAME=operator
WEB_PASSWORD=...
TELEGRAM_TOKEN=...
TELEGRAM_CHAT_ID=...
SERVER_NAME=trading1
```

paper 봇의 파일은 키 대신 paper 계좌를 적는다.

```bash
EXCHANGE=binance
ACCOUNT=paper
WEB_USERNAME=operator
WEB_PASSWORD=...
```

Bybit 봇은 `EXCHANGE=bybit`와 함께 `BYBIT_API_KEY`, `BYBIT_SECRET_KEY`를 쓴다.
`EXCHANGE`가 가리키지 않는 거래소의 자격증명과 표에 없는 변수는 배포가 읽지
않는다. 다만 파일 전체가 서버에 unit 환경으로 설치되므로 봇에 필요한 값만 둔다.

KIS 봇은 미국 주식 현금 계좌를 거래한다.

```bash
EXCHANGE=kis
KIS_APP_KEY=...
KIS_APP_SECRET=...
KIS_ACCOUNT_NO=12345678-01
KIS_HTS_ID=...
WEB_USERNAME=operator
WEB_PASSWORD=...
TELEGRAM_TOKEN=...
TELEGRAM_CHAT_ID=...
SERVER_NAME=trading1
```

조립 문서는 `venue.market: "stock"`과 KIS 자격증명 이름을 적고, `KIS_HTS_ID`는
파일에 값이 있을 때만 적는다. 계좌가 무엇을 허용하는지는 커넥터가 선언한다. KIS에는
마진이 없으므로 KIS 봇의 전략 문서는 `account.margin.policy: "cash"`를 적어야 하며 —
그래서 이들을 검증하는 백테스트도 레버리지 1·숏 금지로 돈다 — 다른 정책은 조립이
거부한다. `ACCOUNT=paper`인 KIS 봇은 `KIS_APP_KEY`와 `KIS_APP_SECRET`만 둔다. KIS는
모든 시세에 서명하기 때문이다. 조립 문서는 그 둘만 적고 계좌번호는 적지 않으며, paper
장부는 거래소 시간을 지키는 현금 계좌다([모의 거래](live-trading.md#모의-거래paper)).
파일에 `KIS_ACCOUNT_NO`를 두면 안 된다. 앱 키 옆의 계좌번호는 주문에 필요한 전부다.
그 키는 어떤 계좌도 소유한 것으로 세지 않지만 앱 하나는 KIS의 요청 예산 하나이므로,
활성 봇 둘(paper든 자금이든)이 같은 `KIS_APP_KEY`를 쓰면 안 된다. paper 봇에는 앱을
따로 둔다. 둘 다 배포 검사가 지적한다. KIS 봇의 레퍼런스 갱신은 봇의 키로 자기 이력을 갱신한다.
레퍼런스 unit이 봇과 같은 환경 파일을 읽고, 봇의 토큰으로 초당 2회 이하만 요청한다
([Reference 갱신](#reference-갱신)).

권한은 `0600`으로 둔다. Telegram 변수 세 개가 필요 없는 봇은
`notifications = "none"`으로 설정한다. Ohlryn은 활성 봇 둘이 같은 거래소
계좌를 소유하는지 확인할 때만 API 키(`kis`는 계좌번호)를 해시하며 그 값을 출력하거나
저장하지 않는다.

`ACCOUNT=paper`이면 조립 문서는 `runtime.orders: "enabled"`를 그대로 두고 자격증명
대신 `venue.paper`를 적는다. 그래서 봇은 거래소의 실제 시장으로 판단하고, 주문은
runtime 디렉터리의 paper 계좌에서 백테스트가 가정한 시작 현금·수수료·슬리피지로 체결한다
([모의 거래](live-trading.md#모의-거래paper)). 같은 verified run gate를 거친다. 거래소
시세를 읽는 데 필요한 키만 있으면 되고(Binance·Bybit는 없음, KIS는 앱 키 둘), 어떤
키도 계좌를 소유한 것으로 세지 않는다. `ACCOUNT`는 `paper`이거나 비어 있어야 하며, 다른 값은 짐작하지 않고
거부한다. paper 봇 이름은 따로 둔다. 계좌 원장이 있는 runtime 디렉터리는 paper
실행을 거부하고, 그 반대도 거부한다.

## TOML manifest

`server`는 필수다. 원격 봇은 선언한 서버 이름을, 현재 기계에서 실행할 봇은
예약값 `"local"`을 쓴다.

```toml
repository = "."

[monitor]
host = "0.0.0.0"
allow_origin = "http://127.0.0.1:5173,http://localhost:5173"

[servers.trading1]
host = "ops@10.0.1.20"
root = "/var/lib/ohlryn"
ohlryn = "/opt/ohlryn/bin/ohlryn"

[bots.bot_a]
server = "trading1"
strategies = ["configs/strategy-a.json", "configs/strategy-b.json"]
environment_file = "env/bot-a.env"
monitor_port = 8014

[bots.paper]
server = "local"
strategies = ["configs/strategy-a.json"]
environment_file = "env/paper.env"
monitor_port = 8114
notifications = "none"
```

전략 경로는 `repository`를, 나머지 상대 manifest 경로는 manifest 디렉터리를
기준으로 한다. `[servers]` 아래에는 `local`을 선언할 수 없다. Runtime ID와
systemd unit 이름은 봇 이름에서 파생한다(`bot_a` → `bot-a`와
`ohlryn-bot-a.service`). Monitor 인증은 항상 `WEB_USERNAME`과 `WEB_PASSWORD`를
쓰며 token 인증은 이 manifest 계약에 없다.

`--deploy`가 없으면 `OHLRYN_DEPLOY`를, 그것도 없으면 프로젝트 안에서는 `ohlryn.toml`
옆의 `deploy.toml`을, 프로젝트 밖에서는 `~/.config/ohlryn/deploy.toml`을 읽는다.
프로젝트에 자기 manifest가 있는데 `~/.config/ohlryn/deploy.toml`도 있으면
`--deploy`나 `OHLRYN_DEPLOY`로 하나를 지정할 때까지 거부한다.
예전 manifest에 `schema_version`이 있어도 그 값은 읽지 않는다.

## 로컬 봇 실행

로컬 봇은 `OHLRYN_ROOT` 아래의 생성 문서로 조립된다. 작성한 전략 문서는
수정하지 않는다.

```bash
ohlryn live doctor --deploy deploy.toml --bot paper
ohlryn live run --deploy deploy.toml --bot paper
```

`doctor`는 라이브 프로세스를 열기 전에 조립 문서와 환경을 검증한다. 주문 gate는
여전히 일치하는 verified run을 요구한다.

## Candidate 빌드와 배포

빌드는 명시적으로 실행하며 아무것도 활성화하지 않는다.

```bash
ohlryn build-candidate --deploy deploy.toml --bot bot_a
```

Ohlryn은 bot 문서, 전략 source와 설치된 CLI의 정확한 엔진 wheel을 고정한다.
**전체 백테스트는 항상 로컬에서 실행한다.** 로컬용 capsule 안에서 `ohlryn.toml`의
로컬 데이터 root(설정된 경우 `OHLRYN_ROOT` 우선)를 snapshot해 사용한다.
필요한 로컬 봉·펀딩 파일이 없으면 실패하며, 서버 데이터를 복사하거나 자동 다운로드하지 않는다.

서버 데이터 점검은 불완전한 이유를 가리되 한 가지 예외를 둔다. `live.instrument_universe`를
선언한 전략의 고정 `instruments`는 과거 snapshot일 뿐이고 live는 거래소가 trading으로
공개한 종목을 거래한다. 이런 전략만 요구하는 종목은 source가 채울 수 없다고 확정하면
후보를 실패시키지 않고 `WARNING excluded` 줄을 남긴 채 **제외**한다. 확정 근거는 Binance
klines의 `-1121 Invalid symbol`(상장폐지 계약)이거나 거래소의 현재 상장 목록이 더 이상
거래하지 않는 경우, 또는 source에 비어 있는 모든 구간을 요청했는데 아무것도 돌려주지
않은 경우(예: ICP의 2022-09 일봉처럼 거래소 쪽에 영구히 남은 구멍)다. 그 밖의 불완전
(요청하지 않은 구간, 요청 실패, 아직 받지 않은 데이터)은 그대로 실패하며, 고정 전략도
쓰는 종목은 제외하지 않고, 제외하고 남은 종목이 없는 universe
전략은 실패한다. 제외된 종목은 서버 데이터 지문에 파일을 더하지 않는다.

서버가 스스로 받는 것은 `binance`·`bybit` candidate의 공개 봉과 펀딩뿐이다. 그 밖의 입력,
즉 주식 봉, `data.sources` 층, 거시 지표, 배당 원장, `signal_inputs`는 키가 있는 갱신이 채우는
저장소에서 읽는데, 봇이 그 서버에서 처음 돌기 전에는 하나도 없고 받아 올 벤더 키도 없다.
그래서 서버에 없는 이런 입력은 로컬 백테스트가 읽은 고정 로컬 파일로 **채운다(seed)**.
`scp`로 복사하고, 바이트를 로컬 digest와 대조하고, 아직 아무것도 없는 자리에만 놓는다.
서버에 이미 있는 것은 그대로 두며, 그 뒤로는 봇의 reference 갱신이 env 파일의 키로 최신을
유지한다.

selector-only 전략은 고정 목록이 없다. build는 로컬 데이터 root의 봉과 보존한 분류 관측으로
종목을 한 번 해석해 capsule의 `candidate/universe-membership.json`에 담는다. 서버는 그 근거
이력 없이 정확히 그 종목만 준비하고, 모두 위의 snapshot 종목처럼 다룬다. 로컬 snapshot은
분류 관측도 고정하므로 새 관측이 생기면 로컬 데이터 지문이 바뀐다. 봇을 시작하는 서버는
history를 해석하지 않고 문서를 검증하며, reference refresh도 release의 bot 문서 옆에 실린
같은 membership으로 실행한다([Reference artifacts](../reference-artifacts.md) 참고).

원격 봇은 대상용 capsule도 별도로 만든다. 두 capsule의 엔진 commit·wheel bytes,
전략 source, bot 문서와 dependency lock은 같아야 한다. 플랫폼에 따라 선택된 의존성과
capsule digest는 구분해서 보존한다. Capsule은 ssh 접속 한 번에 archive 하나로 보내고,
모든 파일을 쓴 뒤 서버 디스크에서 다시 읽어 digest와 대조해 모두 맞아야 최종 이름을 준다. 서버는 이를
`<OHLRYN_ROOT>/verify-runtime/`에 materialize한다. 배포의 runtime root(`runtime/`) 옆에 있는
별도 root이며 점검은 `runtime/`을 건드리지 않는다. 설치는 남겨 두어, 의존성 closure가 같은
다음 빌드가 설치된 환경을 재사용한다. 빌드마다 점검하는 release에 lease를 잡고, 끝날 때
lease가 없고 7일 동안 어느 빌드도 쓰지 않은 release와, 남은 release가 쓰지 않고 7일 동안 쓰이지
않은 wheel·의존성 layer를 지운다. 분류할 수 없는 release가 있으면 layer는 하나도 지우지 않는다. Capsule 자체는 빌드마다 `<OHLRYN_ROOT>/verify-incoming/`에 두었다가 끝나면
지운다. 그다음 그 release의 프로세스 하나가 서버의 `<OHLRYN_ROOT>/data`에 부족한
Binance·Bybit 봉·펀딩을 준비하고 전략 import·지문 계산을 점검한다(import 점검 제한 60초).
서버에서 전체 백테스트를 실행하거나 시장 데이터를 로컬로 보내지 않는다. 데이터 시작일이 없으면 2017-01-01부터 확인하되 거래소가
공개한 상장 경계를 따른다.

후보에는 `local-performance-target-smoke` 증거로 실제 로컬 실행 capsule, 원본 run
manifest, 로컬 데이터 지문, 별도의 서버 데이터 지문·시점과 설치/import 점검을 기록한다.
**대상 Linux 의존성 조합에서 전체 백테스트를 통과했다는 보장이나 로컬·서버 데이터 및
성과의 동일성은 제공하지 않는다.** `deploy plan`에 각 출처와 이 한계를 표시한다.

로컬 capsule과 데이터 지문이 같고 원본 run이 온전하면 성과 run을 재사용한다.
서버 데이터만 바뀌면 서버 증거를 갱신해 새 후보를 만들며 로컬 백테스트는 반복하지 않는다.
run이 정리되거나 손상됐으면 다시 실행한다. CLI와 선택한 엔진 wheel 모두 이 검증 계약을
지원해야 하며, 구형 대상 엔진은 import 점검에서 거부된다.
로컬 전용 봇은 기존 동일 capsule 검증 경로를 유지한다.

`deploy plan`은 **선택적 읽기 전용 미리보기**다. `deploy apply`를 실행하기 전에
반드시 거칠 필요는 없다. `apply`가 같은 후보·변경·성과 요약을 보여주고 서버 상태를
다시 확인한 다음 배포 여부를 묻는다. `plan`은 manifest, 로컬 candidate 저장소와 원격 봇의 대상 registry를
조회한다. Candidate 빌드, 업로드, 백테스트, unit·registry 변경, receipt 작성은
하지 않는다. Digest를 지정하지 않으면 현재 프로젝트와 일치하는 candidate 및 정확한
배포 단계는 아직 알 수 없다. 출력에 빌드 또는 candidate 선택이 필요하다고 표시된다.
원격 registry 조회 실패는 첫 배포로 간주하지 않고 미확인으로 표시한다.
Candidate를 선택하면 plan은 활성 후보와 비교해 검토 화면을 보인다. 두 검증 백테스트가
표 하나에 나란히 놓인다(기간, 일수, 거래 수, 수익률, CAGR, MDD). 표 제목은 두 실행이 같은
기간인지 말하고, 기간이 다르면 같은 조건의 비교가 아니라고 알린다. 그때 숫자는 전략 변경만의
차이가 아니기 때문이다. 표 아래에는 바뀐 내용이 나온다. 엔진은 두 revision과, 이 CLI의
editable Git checkout에 두 commit이 모두 있으면 최신순 commit 제목을 보인다(없으면
revision만 보이고, 아무것도 fetch하지 않는다). 이어서 바뀐 전략 소스 파일, 버전이 바뀐
패키지(`이름 old -> new`), 봇 문서에서 바뀐 필드 상위 몇 개, 그 밖에 바뀐 문서, 기간이
다르면 어느 끝이 얼마나 움직였는지를 보인다. 검증 내용은 한 번만 말한다. 로컬 백테스트,
서버 설치·import 확인, 서버 백테스트 없음, 서버가 따로 갱신한 데이터는 로컬과 다른 것이
정상이라는 점이다. 데이터 상세는 양쪽이 준비한 파일 집합이 다를 때만 나온다. 첫 배포나
이미 활성인 후보는 새 후보만 보인다. 활성 후보를 읽을 수 없으면(registry에 닿지 못하거나
저장소에 그 후보가 없으면) `cannot compare` 줄을 먼저 보이고 새 후보만 보인다. 검토 화면을
그리지 못하면 새 후보만으로, 그것도 안 되면 한 줄로 내려가며 명령을 실패시키지 않는다.
기본 화면에는 대상 service·관리 환경 파일 수·배포 단계 수와 실행 흐름도 표시한다.
`--verbose`는 모든 변경 필드와 commit 제목, 후보별 전체 digest·증거·데이터 지문·지표,
단계 이름을, `--show-commands`는 실제 실행 명령까지 표시한다. plan은 읽기 전용이며
apply는 대상 상태를 다시 확인한다.

```bash
ohlryn deploy plan --deploy deploy.toml --bot bot_a
ohlryn deploy plan --deploy deploy.toml --bot bot_a --candidate <digest>
ohlryn deploy plan --deploy deploy.toml --bot bot_a --candidate <digest> --verbose
ohlryn deploy plan --deploy deploy.toml --bot bot_a --candidate <digest> --show-commands
```

`deploy apply`에는 이미 검증된 `--candidate DIGEST`가 필요하다. 대상 registry를
조회하고 새 후보·현재 후보·성적·변경 내용과 실행 요약을 먼저 보여준다. 터미널에서는
그 내용을 본 뒤 확인을 묻는다. 거절하면 receipt나 서버 변경이 없다. 스크립트에서는
`--yes`를 지정해야 하며, 터미널도 `--yes`도 없으면 배포 전에 종료한다. `--yes`는
질문만 생략한다. 확인 직후 대상 상태를 다시 읽어 검토 중 바뀌었다면 중단한다.
실행은 release 전송·검증, 후보 활성화, 서비스 설치, 재시작·상태 확인의 단계로
표시한다. 완료되면 배포를 요약한다. 봇과 이전·새 후보, 전체 시간, 봇 기동 결과, 종류별
기동 경고 수, 가장 오래 걸린 단계 셋, 되돌리는 명령을 보인 뒤 receipt 경로를 출력한다.
이전 `plan`은 저장된 실행 약속이 아니다.

```bash
ohlryn deploy apply --deploy deploy.toml --bot bot_a --candidate <digest>
ohlryn deploy apply --deploy deploy.toml --bot bot_a --candidate <digest> --yes
```

이미 활성인 후보를 지정하면 apply는 그 후보를 **재적용**한다. 환경 파일이나 unit만
바꿀 때 쓰는 경로다. Capsule 전송·materialize와 registry `prepare`·`activate`를
하지 않는다. 검증 run과 관리 환경 파일을 설치하고 `live doctor`로 release를 확인한 뒤,
활성화 대신 그 후보가 아직 활성인지 확인하고 unit을 다시 설치해 재시작·기동 확인까지
한다. 재적용하는 release는 ready 줄이 생기기 전에 빌드됐을 수 있으므로 기동 확인은
`ohlryn rollback`처럼 그 줄이 없으면 경고만 한다. 봉인된 봇 문서도 이 CLI의 로더로 다시 읽지 않는다.
엔진 규칙이 바뀐 뒤에도 재적용할 수 있도록, 문서 확인은 서버의 `live doctor`가 release 자신의 엔진으로 한다. Registry와 사건 이력은 그대로이며
receipt에 `reapply: true`가 남는다. 확인 단계
전에 다른 배포가 활성 후보를 바꿨으면 unit을 건드리기 전에 중단한다. `plan`과 apply
화면은 재적용 단계 목록을 보여 주고, 재적용한 봇이 기동하지 못하면 교체된 `.before`
unit으로 되돌리는 명령을 출력한다. 이전 버전에서는 활성 후보의 apply가 등록 후 활성화에서
실패해 registry의 pending에도 활성 후보가 남을 수 있다. 이 표시는 어떤 동작도 일으키지
않고 다른 후보를 배포할 때 덮어써진다. `plan`과 apply는 이를 대기 중인 후보가 아니라고
따로 표시한다.

기존 `ohlryn deploy --bot ...`와 `--yes` 형태는 거부한다. `plan` 또는 `apply`를
명시해야 한다. `ohlryn deploy`만 입력하면 가능한 동작을 보여 준다.
`server = "local"`인 봇은 plan 조회와 로컬 candidate 빌드는 가능하지만
배포할 서버가 없으므로 apply는 할 수 없다.

원격 흐름은 불변 byte를 전송·검증하고(capsule과 봉인된 candidate를 archive 하나로, 이어서
verified run을 또 하나로 보내며, 각 파일은 이름을 갖기 전에 대상에서 digest와 대조한다. managed
environment 파일은 지금처럼 하나씩 복사·검증한다),
release를 materialize하고, `live doctor`를
실행하고, candidate를 활성화하고, 안정적인 `.before` unit 백업 하나를 설치하고,
needrestart 제외를 검증한 뒤에만 봇을 재시작한다. 봇을 시작하는 apply는 그 재시작 직전에,
runtime 디렉터리에 안전 잠금이 한 번도 없었다면 그것을 켠다. 새 봇의 디렉터리는
`uninitialized` incident로 진입이 잠긴 채 시작하고
([Runtime safety-control](live-trading.md#runtime-safety-control)), 봇을 시작하는
plan을 보고 apply하는 것이 그 봇에게 거래를 허락하는 결정이기 때문이다. 그 밖에는
켜지 않는다. 사고로 걸린 잠금은 여전히 그 incident id로 `live safety re-arm`해야 하고,
읽을 수 없는 잠금은 운영자에게 남긴다. `enabled = false`인 봇은 켜지 않는다. apply는 재시작한 run이 시작 복구를 통과하고
모든 전략을 시작한 뒤 출력하는 `live run ready: recovered and started every strategy`를 그 unit
실행의 journal에서 120초 안에 확인하고, 같은 main 프로세스가 최소 10초 active를 유지해야
`deployed`로 보고한다. 그 전에 종료·재시작하거나 끝내 출력이 없으면 apply 단계가 실패하고,
교체된 unit의 보관 위치(`.before`)와 이전 candidate로 되돌리는 `ohlryn rollback` 명령을
출력한다. `ohlryn rollback`도 같은 방식으로 기다리지만, 이 줄이 생기기 전에 빌드된 release는
출력하지 않으므로 줄이 없으면 경고만 한다. 종료·재시작은 여전히 실패다. 기동이
확인되면 apply는 그 실행이 남긴 WARNING·ERROR·CRITICAL 줄을 run이 쓴 `[WARNING]`/`[ERROR]`/`[CRITICAL]` 레벨
텍스트로 골라(최대 200줄) `Startup warnings` 아래에 출력한다. 소유하지 않은 거래소 주문과
ledger·거래소 불일치는 나머지와 구분해서 보인다. receipt의 `startup_warnings`에도 남는다.
경고가 있어도 apply는 성공으로 끝나고, `--strict`를 주면 경고가 있을 때 3으로 끝난다.
어느 쪽이든 새 release는 이미 실행 중이며 롤백하지 않는다. 봇 문서는 검증 백테스트보다 먼저 봉인되므로
문서에 `verified_run`을 적을 수 없다. 대신 candidate가 봉인한 검증 run의 `manifest.json`
하나(데이터셋은 보내지 않는다)를 해시 대조 후 `<OHLRYN_ROOT>/runtime/verified/<candidate-digest>/`에
두고, unit이 `OHLRYN_VERIFIED_RUN`으로 그 디렉터리를 모든 전략의 verified run으로 넘긴다.
로컬 성과 후보는 같은 경로에 `candidate.json` 증거도 전송한다. 주문 검증은 이 증거와
원본 manifest 해시, 로컬 실행 identity, 현재 대상 capsule을 대조한 뒤 전략 source·설정을
검사한다. 증거 누락·불일치는 거부하며 기존 run의 동일 빌드 검사는 유지한다.
문서에 자체 `verified_run`이 있는 전략과 함께 쓰면 거부한다. Release에는 manifest가 함께 가지
않으므로 unit은 manifest의 monitor 설정(`monitor_port`, `[monitor]`의 host·allow_origin)을
`live run`의 `--serve-id`·`--serve-host`·`--serve-port`·`--allow-origin`으로 넘긴다.
Receipt는 완료한 단계마다 걸린 초를, 실패한 단계는 exit code와 초를 남긴다. 실패는 실패한
단계, 원인(그 단계의 마지막 줄들, 한 줄씩), 멈춘 위치로 판단한 운영 봇 상태, 다음 행동 순서로
출력한다. 활성화 전에 멈추면 봇은 이전 후보로 그대로 실행 중이고, 활성화 뒤면 registry는 새
후보를 가리키지만 재시작 전까지 이전 프로세스가 돈다. 재시작부터는 봇이 멈춰 있을 수 있다.
`--verbose`는 끝난 단계와 시간을 한 줄씩 남기고, 완료 시 전체 시간을 출력한다. Receipt는 실행
기록이며 이어서 재개하지 않는다. 재시도는 새 `deploy apply`이고 대상의 현재 상태로 다시 계획한다.
영수증은 `[paths].root` 프로젝트에서 로컬 `<root>/.ohlryn/deploy-records`에,
기존 로컬 설정에서는 `<OHLRYN_ROOT>/deploy-records`에 기록한다. 대상 서버에도
`<OHLRYN_ROOT>/runtime/receipts/<receipt-id>.json`에 남는다. Registry의
`prepare`, `activate`, `rollback`, `retire` 사건은 봇별 append-only JSONL에
기록된다. 전체 원격 이력이나 봇 하나의 이력을 시간순 JSONL로 읽을 수 있다.

```bash
ohlryn deploy history --deploy deploy.toml
ohlryn deploy history --deploy deploy.toml --bot bot_a
```

## 롤백과 정리

롤백은 원격에 보존된 candidate를 고른다. 아무것도 전송하지 않으며 `--yes`가
없으면 실행하지 않는다.

```bash
ohlryn rollback --deploy deploy.toml --bot bot_a --to <digest-prefix>
ohlryn rollback --deploy deploy.toml --bot bot_a --to <digest-prefix> --yes
```

Candidate 선택은 배포 registry의 사건이다. 이후 기본 deploy는 현재 프로젝트
상태를 다시 평가하며 manifest를 수정하지 않는다.

로컬 배포 참조와 도달 가능한 모든 원격 registry 어디에도 active, pending,
retained 상태가 아닌 candidate의 원시 검증 artifact만 정리할 수 있다.

```bash
ohlryn prune-candidates --deploy deploy.toml
```

같은 명령은 `verify-runtime/`에서 남긴 candidate의 로컬 실행이 쓰지 않은 release, 엔진
wheel, 의존성 환경을 만든 지 한 시간이 지나면 지운다. 빌드가 그 root를 쓰는 중이면
그대로 두고 그렇다고 알린다.

## Reference 갱신

원격 배포는 봇 unit 옆에 reference 갱신 unit을 함께 설치한다.
`ohlryn-reference-<runtime-id>.service`와 같은 이름의 timer가 15분마다 이를
실행한다. service는 봇 자신의 release로
`<release>/bin/ohlryn reference refresh --config <봇 문서> --bot <runtime-id>`를
실행하므로, reference는 봇이 돌리는 엔진과 전략 그대로 만들어진다. 롤백하면
롤백된 release를 가리키도록 다시 설치된다. 로컬 봇에는 timer가 없다.

한 호스트의 모든 봇은 `flock -w 900`으로 같은 lock
(`<OHLRYN_ROOT>/runtime/reference.lock`)을 잡으므로 한 번에 하나씩 갱신된다. 그보다
오래 기다린 실행은 실패로 끝나고 timer가 다음 주기에 다시 시도한다.

결과는 봇 monitor가 읽는 `<OHLRYN_ROOT>/reference/<runtime-id>/`에 쓰이고, 시장
데이터는 공유 `<OHLRYN_ROOT>/data/` 저장소에 쌓인다. 전략별 결과와 봇 단위 요약은
journal에 남는다.

```bash
journalctl -u ohlryn-reference-<runtime-id>
systemctl list-timers 'ohlryn-reference-*'
```

실패한 전략이 하나라도 있으면 실행이 exit 1로 끝나고 unit이 failed가 된다. `binance`·
`bybit` 이력은 공개·무인증 원천에서 받는다. `kis` 봇의 이력은 봇의 키로 서명해 KIS에서
받는다 — 모든 종목의 일봉과, 전략이 `dividends`로 선언한 종목의 현금배당이다
([KIS 봇이 잇는 미국 주식 이력](data.md#kis-봇이-잇는-미국-주식-이력)). KIS는 일봉만 이으므로
다른 주기를 읽는 전략은 `reference-unavailable`로 실패하고, 마감 후 한 시간이 지난 최신
NYSE 세션을 KIS가 아직 게시하지 않았으면 한 세션 모자란 레퍼런스를 게시하지 않고
실패한다. `data.sources`를 정한 KIS 봇은 vendor 갱신이 실패해도 이전 vendor 이력이
저장돼 있으면 다섯 세션까지 이어 간다. unit은 성공하고 journal에 `WARNING vendor refresh: ...`가 남는다
([KIS 봇이 잇는 미국 주식 이력](data.md#kis-봇이-잇는-미국-주식-이력)). 알림은
운영자가 정한다. 예를 들어 `OnFailure=` drop-in으로 자신의 알림 명령을 실행하는
unit을 띄울 수 있다.

직접 한 번 갱신하려면 호스트에서 service 사용자로 같은 명령을 실행한다
(`--root`가 `OHLRYN_ROOT`보다 우선한다).

### 첫 reference와 반복 갱신 확인

원격 `apply` 후 `systemctl list-timers 'ohlryn-reference-*'`와
`journalctl -u ohlryn-reference-<runtime-id>`를 확인한다. Timer는 15분마다
실행하므로 첫 성공 전에는 reference가 없을 수 있다. 이후 갱신은 전략별 상태와 이유를 기록한다(예: 갱신 시각이 아직 아니면
`SKIP_NOT_DUE`). 전략 하나라도 실패하면 service가 exit 1로 끝나고 이전의
정상 artifact를 유지한다. 한 번 다시 실행하려면 호스트에서 service 사용자로
해당 release의 `ohlryn reference refresh --config <봇 문서> --bot
<runtime-id> --root <서버 루트>`를 실행한다. 이 명령은 reference를 쓰고 시장
데이터를 가져올 수 있으므로 합성 walkthrough에서는 실행하지 않는다.

Console의 Reference 요약은 봇 monitor의 `GET /api/v1/console/risk_status`(또는
`/api/v1/console/risk_status?config=<strategy-id>`)를 읽는다. 전략별
`availability.reference`를 본다. `available`은 과거 백테스트 수치를 보여 주고,
`stale`은 필요한 완료 봉보다 데이터가 오래되었다는 뜻이다. `unavailable`과
`reference-not-found`는 아직 artifact가 없다는 뜻이며,
`reference-refresh-failed`는 갱신 실패를 가리킨다. `unverified`와
`mismatch`는 현재 identity에 신뢰할 수 없는 artifact다. 상태와 함께
`ref_data_end`, `ref_generated_at`, `reference_reason`, `reference_failure`를
확인한다. 이 응답은 과거 reference만 서술한다. 엔진에는 그 옆에 보고할 live risk
상태가 없다.
