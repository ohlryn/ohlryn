---
title: "서버 배포"
section: "실거래와 운영"
purpose: "배포할 설정과 실행 환경을 확인하고 이전 버전으로 복구하는 방법을 찾습니다."
---

# 봇 배포하기

배포는 백테스트한 전략 문서를 봇 하나로 묶는다. manifest에 실행 대상과 운영자 소유 환경 파일을 적는다. Ohlryn은 설치된 엔진과 의존성을 봉인해
후보를 검증한다. 배포는 계획을 확인한 뒤 후보의 digest로 적용한다.

[라이브 거래](live-trading.md)는 라이브 프로세스 자체를 설명한다. 이 장은
단독 배포 경계를 다룬다.

## 새 프로젝트에서 시작하기

CLI를 설치하고 `ohlryn init`을 실행하면 전략 두 개와 문서, 로컬 배포 manifest, 합성 봉, 시험용 자격 증명이 든 데모와 첫 Git 커밋을
만든다. Python 3.12 또는 3.13, `uv`, Git과 작성자 설정이 필요하다.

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

[프로젝트 구조](project-layout.md)는 `strategies/`·`configs/`·`data/`·`.ohlryn/`를 사용한다. `ohlryn.toml`이 기본값을 정하고 전략 문서의 `workspace.path`가 소스 경로를 덮어쓸 수 있다.

복제하거나 이동한 뒤 `[paths].root`를 새 절대 경로로 바꾼다. `.gitignore`는 자격 증명·새 시세·후보 상태·출력·가상환경을 제외한다. 합성 데이터는 예제 재현을 위해 커밋한다. CLI가 `PATH`에 없으면 `uv tool update-shell`을 실행한다.

후보는 CLI의 Git 커밋·wheel과 수집·실거래·운영 서버를 포함한 `ohlryn[deploy]`의 의존성 lock을 봉인한다. 프로젝트에 `uv.lock`이 있으면 [거기 적힌 패키지 버전](project-layout.md#후보의-패키지-버전)을 쓴다. 없으면 새로 고르고 1단계 출력에 표시한다. 버전을 고정하려면 `uv lock`을 실행하고 `uv.lock`을 커밋한다. 브랜치를 확인한다. Editable CLI는 깨끗한 로컬 커밋을 쓰므로 원격 URL이 필요 없다. Wheel 설치는 `build-candidate --engine-source git+URL@FULL_40_CHARACTER_COMMIT`을 지정한다. 설치 로그는 `build-candidate --verbose`로 본다.

`--engine`은 `backtest`·`wfa`와 같이 검증 엔진을 고른다. `--engine rust`는 프로젝트에서 `ohlryn provider build`로 CLI에 빌드한 provider를 사용한다. `uv tool` CLI는 프로젝트를 설치하지 않는다.

`pyproject.toml`·`crates/strategies/Cargo.toml`을 CLI 커밋에 맞추고 업그레이드 뒤 재빌드한다. `ohlryn doctor`는 핀이 어긋나면 알려 준다. 검증에는 커밋에 고정된 provider가 필요하며 배포 방법은 엔진에 관계없이 같다.

`crossover-spot.json`에서 거래 1건, `crossover-oi.json`에서 2건이 출력되고 candidate digest가
나온다. `plan`은 local 실행 위치와 미확정 원격 배포 단계를 표시한다. 이 명령들은
live bot을 시작하거나 거래소에 접속하거나 배포하지 않는다.

`build-candidate`는 **후보를 검증하고 봉인합니다. 배포는 별도입니다.**

| 단계 | 확인할 내용 |
| --- | --- |
| 1. 실행 패키지(capsule) 준비 | 같은 엔진 커밋의 `engine-builds/` wheel을 재사용합니다. 파일이 바뀌었거나 editable 설치면 다시 빌드합니다. |
| 2. 로컬 입력 확인 | 기존 파일만 확인합니다. 다운로드하지 않습니다. |
| 3. 로컬 백테스트 | 엔진과 의존성이 같으면 `verify-runtime/` 환경을 재사용합니다. [백테스트를 끈 프로젝트](#백테스트-없이-봉인하기)는 여기서 전략을 조립만 합니다. |
| 4. 서버 시세 준비 | 후보가 읽을 시세가 서버에 있는지 확인하고, 모자랄 때만 채웁니다. 서버에 설치하거나 전략을 불러오지 않으며 봇도 바꾸지 않습니다. |
| 5. 봉인 | 소요 시간, 후보 식별값, 기간·일수·거래 수·수익률·CAGR·MDD를 확인합니다. 과거 검증 결과입니다. |

실패하면 해당 단계와 원인, 다음 조치를 확인하세요. 후보는 봉인되지 않습니다. 체크포인트 재개는 전략 프로젝트에서 `ohlryn candidate-resume-check`로 별도 검사합니다.

터미널에는 단계별 시간과 재사용 내역이 남습니다. 출력을 파일로 보내면 진행 메시지도 일부 남습니다. 전체 로그·버전·지문·지표는 `--verbose`로 봅니다. 양쪽은 독립적으로 갱신하므로 데이터 지문이 다를 수 있습니다.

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
Materialize/inspect는 payload·설치 의존성·wheel·launcher bytes를 검증한다.
릴리스를 시작할 때는 bootstrap, capsule 신원, target만 확인하고 설치된 파일은 다시 읽지
않는다. 이전 버전으로 만든 릴리스는 자기 launcher를 그대로 쓰므로, 시작할 때마다 모든
파일을 대조하고 다르면 멈추지 않고 알린다.

이 동작은 capsule 안에 포함된 bootstrap에 속한다. 운영자 CLI를 업그레이드해도
기존 release의 불변 bootstrap은 교체되지 않는다. 커널 변경을 거절하는 이전
bootstrap의 release에는 새 후보를 빌드해 명시적으로 배포해야 한다.
저장된 capsule·receipt·launcher를 직접 수정하지 않는다.

의존성은 환경을 설치할 때 한 번 컴파일합니다. 릴리스는 `-B`로 실행하므로 봇과 서버 명령은 컴파일된 파일을 읽기만 하고 새로 쓰지 않습니다. 새 패키지에는 `"bytecode": "compiled"` 표시가 붙고 이 표시는 환경 이름에 들어갑니다. 그래서 이런 패키지의 첫 배포는 환경을 새로 설치하고, 의존성이 같은 다음 배포부터 재사용합니다. 서버에 이미 있는 미컴파일 환경은 바꾸지 않으며, 표시가 없는 패키지는 그 환경으로 계속 배포·롤백합니다.

`local`은 **실행 위치**이며 paper 거래나 testnet이 아니다. 조립된 봇은 기본적으로
주문이 enabled이고 실거래 endpoint를 사용한다. environment 파일이 `ACCOUNT=paper`라고
적을 때만 paper 계좌에서 거래한다([전략 문서와 environment 파일](#전략-문서와-environment-파일)).
Fixture 자격증명으로
`ohlryn live run --deploy ...`을 실행하지 않는다.

실제 원격 봇은 검토된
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
배포가 sudo로 만들고 ssh 로그인 계정 소유로 둔다.

이미 있는 디렉터리는 소유권을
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

KIS 봇은 `venue.market: "stock"`과 인증 변수 이름을 기록합니다. `KIS_HTS_ID`는 값이 있을 때만 포함합니다. `account.margin.policy: "cash"`가 필수이며 검증 백테스트도 레버리지 1·공매도 금지로 실행합니다.

- [모의 거래](paper-trading.md) — `ACCOUNT=paper`에는 시세 인증용 `KIS_APP_KEY`와 `KIS_APP_SECRET`만 넣으세요. **`KIS_ACCOUNT_NO`를 넣으면 실제 주문에 필요한 정보가 모두 갖춰집니다.** 모의 계좌도 거래소 시간을 따릅니다.
- 활성 봇끼리 앱 키를 공유하지 마세요. 앱마다 요청 한도가 있으며 배포 검사가 중복 키와 모의 계좌번호를 확인합니다.
- [Reference 갱신](#reference-갱신) — 봇과 같은 환경 파일과 토큰으로 초당 최대 2회 요청합니다.

권한은 `0600`으로 둔다. Telegram 변수 세 개가 필요 없는 봇은
`notifications = "none"`으로 설정한다. Ohlryn은 활성 봇 둘이 같은 거래소
계좌를 소유하는지 확인할 때만 API 키(`kis`는 계좌번호)를 해시하며 그 값을 출력하거나
저장하지 않는다.

`ACCOUNT=paper`이면 조립 문서는 `runtime.orders: "enabled"`를 그대로 두고 자격증명
대신 `venue.paper`를 적는다. 그래서 봇은 거래소의 실제 시장으로 판단하고, 주문은
runtime 디렉터리의 paper 계좌에서 백테스트가 가정한 시작 현금·수수료·슬리피지로 체결한다
([모의 거래](paper-trading.md)).

같은 verified run gate를 거친다. 거래소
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
keep_rollbacks = 3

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
**전체 백테스트는 서버가 아니라 로컬에서 실행한다.** 로컬용 capsule 안에서 `ohlryn.toml`의
로컬 데이터 root(설정된 경우 `OHLRYN_ROOT` 우선)를 snapshot해 사용한다.
필요한 로컬 봉·펀딩 파일이 없으면 실패하며, 서버 데이터를 복사하거나 자동 다운로드하지 않는다.

서버가 시세를 내려받을 때는 불완전한 이유를 가리되 한 가지 예외를 둔다. `live.instrument_universe`를
선언한 전략의 고정 `instruments`는 과거 snapshot일 뿐이고 live는 거래소가 trading으로
공개한 종목을 거래한다. 이런 전략만 요구하는 종목은 source가 채울 수 없다고 확정하면
후보를 실패시키지 않고 `WARNING excluded` 줄을 남긴 채 **제외**한다.

확정 근거는 Binance
klines의 `-1121 Invalid symbol`(상장폐지 계약)이거나 거래소의 현재 상장 목록이 더 이상
거래하지 않는 경우, 또는 source에 비어 있는 모든 구간을 요청했는데 아무것도 돌려주지
않은 경우(예: ICP의 2022-09 일봉처럼 거래소 쪽에 영구히 남은 구멍)다.

그 밖의 불완전
(요청하지 않은 구간, 요청 실패, 아직 받지 않은 데이터)은 그대로 실패하며, 고정 전략도
쓰는 종목은 제외하지 않고, 제외하고 남은 종목이 없는 universe
전략은 실패한다. 제외된 종목은 후보 기록에 `excluded`로 남는다.

서버가 스스로 받는 것은 `binance`·`bybit` candidate의 공개 봉과 펀딩뿐이다. 그 밖의 입력,
즉 주식 봉, `data.sources` 층, 거시 지표, 배당 원장, `signal_inputs`는 키가 있는 갱신이 채우는
저장소에서 읽는데, 봇이 그 서버에서 처음 돌기 전에는 하나도 없고 받아 올 벤더 키도 없다.

그래서 서버에 없는 이런 입력은 로컬 백테스트가 읽은 고정 로컬 파일을 **보내 채운다**.
한 번에 묶어 보내고, 바이트를 로컬 digest와 대조하고, 아직 아무것도 없는 자리에만 놓는다.
서버에 이미 있는 것은 그대로 두며, 그 뒤로는 봇의 reference 갱신이 env 파일의 키로 최신을
유지한다.

selector-only 전략은 고정 목록이 없다. build는 로컬 데이터 root의 봉과 보존한 분류 관측으로
종목을 한 번 해석해 capsule의 `candidate/universe-membership.json`에 담는다. 서버는 그 근거
이력 없이 정확히 그 종목만 준비하고, 모두 위의 snapshot 종목처럼 다룬다.

로컬 snapshot은
분류 관측도 고정하므로 새 관측이 생기면 로컬 데이터 지문이 바뀐다. 봇을 시작하는 서버는
history를 해석하지 않고 문서를 검증하며, reference refresh도 release의 bot 문서 옆에 실린
같은 membership으로 실행한다([Reference artifacts](../reference-artifacts.md) 참고).

원격 봇의 대상 패키지는 로컬과 엔진 커밋·wheel·전략 소스·봇 문서·의존성 잠금 파일이 같아야 합니다. 플랫폼별 의존성과 지문은 따로 기록합니다.

빌드는 서버에 실행 환경을 설치하지 않습니다. 4단계는 후보 설정이 읽는 봉과 펀딩을 `<OHLRYN_ROOT>/data`에서 확인합니다.

- **기간** — 설정의 시작일(기본값 2017-01-01, 상장일을 따름)부터 로컬 백테스트가 읽은 마지막 봉까지 빈 곳이 없어야 합니다. 파일이 있어도 기간이 모자라면 없는 것으로 봅니다. 그 뒤의 봉은 봇의 reference 갱신이 잇습니다.
- **다 있을 때** — 아무것도 내려받거나 보내지 않고 끝납니다. 로컬 백테스트가 읽은 봉이 다 있어도 서버의 봉 수가 전략의 `required_history_bars`보다 적으면 봇의 첫 판단에 봉이 모자랄 수 있으므로, 거래소에 더 앞선 봉이 있는지 한 번 내려받아 확인합니다. 받을 봉이 더 없었다는 기록은 봉 파일 옆 `.origin-answer.json`에 남아 다음 빌드는 다시 받지 않습니다. 이 내려받기가 실패하면 기록이 남지 않아 다음 빌드가 다시 시도합니다.
- **모자랄 때** — 서버에 이미 배포된 릴리스가 부족한 Binance·Bybit 봉과 펀딩을 내려받습니다.
- **상장 순간이 걸친 첫 봉** — 서버의 내려받기는 상장 시각 뒤에 시작하는 봉부터 받으므로 이 봉은 채우지 못합니다. 로컬 백테스트가 읽은 실제 봉이므로 로컬에서 보내고, 그 봉 안에서 정산된 펀딩도 함께 보냅니다. 서버에 있던 값은 바꾸지 않습니다. 내려받은 뒤에도 그 밖의 봉이 모자라면 빌드가 실패합니다.
- **배포된 릴리스가 없거나 내려받지 못할 때** — 로컬 백테스트가 읽은 파일을 보냅니다. 서버에 있던 봉은 지우지 않고 합칩니다. 그래도 모자라면 빌드가 실패합니다.

후보에는 `local-performance-server-data` 증거로 실제 로컬 실행 capsule, 원본 run
manifest, 로컬 데이터 지문과 서버 시세를 확인한 시점·파일별 결과를 기록한다.

| 결과 | 뜻 |
| --- | --- |
| `complete` | 설정이 읽는 기간이 모두 있습니다. |
| `backtest-window` | 로컬 백테스트가 읽은 기간은 있지만, 그보다 앞선 기간이나 펀딩을 원천에서 확인한 기록은 없습니다. |
| `present` | 서버가 직접 받지 않는 입력입니다. 파일이 있는지만 확인했고 기간은 확인하지 않았습니다. |
| `excluded` | 원천이 채울 수 없다고 확정해 제외했습니다. |

**서버 설치, 전략 로딩, 대상 Linux 의존성 조합의 백테스트는 이 증거에 없다.** 설치와 전략
로딩은 `deploy apply`가 옛 봇이 도는 동안 확인하고, 실패하면 옛 봇을 멈추지 않는다.
`deploy plan`에 각 출처와 이 한계를 표시한다. 이전 버전이 만든 후보는
`local-performance-target-smoke` 증거를 그대로 지니며 배포와 롤백도 전과 같다.

로컬 capsule과 데이터 지문이 같고 원본 run이 온전하면 성과 run을 재사용한다.
빌드할 때마다 서버 시세를 다시 확인해 새 후보에 기록하며 로컬 백테스트는 반복하지 않는다.
run이 정리되거나 손상됐으면 다시 실행한다. CLI와 선택한 엔진 wheel 모두 이 검증 계약을
지원해야 하며, `--engine-source`로 고른 구형 엔진이 후보 기록을 읽지 못하면 봉인한 후보를 저장하지 않는다.
로컬 전용 봇은 기존 동일 capsule 검증 경로를 유지한다.

### 백테스트 없이 봉인하기

기본값은 백테스트 실행입니다. PR 검사처럼 다른 곳에서 이미 거래를 비교하는 프로젝트는
manifest의 모든 봇에 대해 끌 수 있습니다.

```toml
[candidate]
backtest = false
```

그러면 3단계는 로컬 데이터로 전략을 조립만 하고 봉은 돌리지 않습니다. 후보에는
`capsule-only` 방식으로 기록되며, `deploy plan`, `live doctor`, 배포 기록
(`verification_backtest`)이 백테스트를 돌리지 않았다고 알립니다. 보여 줄 성적은 없습니다.

**주문은 여전히 봉인된 그대로일 때만 열립니다.** 봇은 시작할 때마다 설치된 설정, 전략 소스,
엔진, 패키지 파일을 후보와 비교하고, 하나라도 다르면 주문을 켠 채로 시작하지 않습니다.
설치된 릴리스 전체를 읽으므로 시작이 조금 길어집니다. 배포한 후보 없이 `live run`을 하면
지금처럼 `verified_run`이 가리키는 백테스트가 필요합니다. `server = "local"`인 봇도 같습니다.

**포지션이 있어도 이 검사는 건너뛰지 않습니다.** 봇이 시작하지 않으므로 닫는 주문도 내지
못합니다. 이미 도는 봇은 다음에 시작할 때까지 영향이 없습니다. 백테스트를 켠 후보는 다릅니다.
설치된 패키지 파일만 달라졌을 때는 시작합니다.

앞 후보로 되돌리거나 새 후보를 배포하세요. 서버의 후보들은 패키지와 엔진 폴더를 함께 쓰므로
오류에 따라 되는 방법이 다릅니다.

- `payload digest mismatch`(설정, 전략 소스): 설치 사본은 capsule(코드, 설정, 패키지 묶음)마다
  하나이고 같은 capsule의 후보들이 함께 씁니다. capsule이 다른 후보를 쓰세요. 입력을 그대로 두고
  다시 빌드한 후보도 거부됩니다.
- `dependencies/` 폴더(패키지): 패키지 버전이 다른 후보를 쓰거나, 백테스트를 켜고 봉인한 후보로
  되돌립니다. 패키지가 같은 `capsule-only` 후보는 똑같이 거부됩니다.
- `wheels/` 폴더(엔진): 엔진 커밋이 다른 후보를 씁니다.

| 빌드에서 계속 거부 | 빌드에서 더는 알 수 없음 |
| --- | --- |
| 불러올 수 없는 소스, 모르거나 잘못된 설정과 일정, 지원하지 않는 전략 기능, 계좌 상한을 넘는 레버리지 | 지표, 진입, 청산, 수량 등 봉마다 부르는 함수 안의 오류 |
| 없는 봉, 펀딩, 보조 봉, 신호 입력 | 한 번도 거래하지 않는 전략, 쓸 봉이 없는 기간 |
| `bot_start()`의 오류 | 달라진 거래와 성적 |

끄기 전에 오른쪽 항목을 프로젝트에서 직접 확인하세요. 백테스트가 있는 후보와 없는 후보는
서로 바꿔 배포하고 되돌릴 수 있습니다. 봉인하는 엔진이 이 기능을 지원해야 하며,
`--engine-source`로 고른 이전 커밋은 3단계에서 거부합니다. `build-candidate --engine rust`는
백테스트 엔진을 고르는 옵션이므로 함께 쓸 수 없습니다.

`deploy plan`은 **선택 사항이며 읽기 전용**입니다. manifest, 로컬 후보, 원격 등록 상태만 조회합니다. `deploy apply`도 같은 요약을 보여 주고 서버 상태를 다시 확인한 뒤 승인을 요청합니다.

| 화면 | 해석 |
| --- | --- |
| 후보 미지정 | 빌드하거나 식별값(digest)을 지정해야 정확한 단계를 알 수 있습니다. |
| 활성 후보와 비교 | 기간·일수·거래 수·수익률·CAGR·MDD를 비교합니다. 기간이 다르면 전략 변경만의 효과로 볼 수 없습니다. |
| 새 후보만 표시 | 첫 배포이거나 이미 활성인 후보입니다. `cannot compare`가 뜨면 기존 후보를 읽지 못한 상태입니다. 원격 조회 실패를 첫 배포로 간주하지 마세요. |

엔진 버전, 전략 파일, 패키지, 봇 설정, 대상 서비스와 단계를 검토하세요. 커밋 제목은 로컬에 두 버전이 있을 때만 표시합니다. 전체 변경과 검증 내역은 `--verbose`, 실행할 명령은 `--show-commands`로 확인하세요.

```bash
ohlryn deploy plan --deploy deploy.toml --bot bot_a
ohlryn deploy plan --deploy deploy.toml --bot bot_a --candidate <digest>
ohlryn deploy plan --deploy deploy.toml --bot bot_a --candidate <digest> --verbose
ohlryn deploy plan --deploy deploy.toml --bot bot_a --candidate <digest> --show-commands
ohlryn deploy plan --deploy deploy.toml --bot bot_a --candidate <digest> --json
```

`deploy apply`에는 이미 검증된 `--candidate DIGEST`가 필요하다. 대상 registry를
조회하고 새 후보·현재 후보·성적·변경 내용과 실행 요약을 먼저 보여준다. 터미널에서는
그 내용을 본 뒤 확인을 묻는다. 거절하면 receipt나 서버 변경이 없다. 스크립트에서는
`--yes`를 지정해야 하며, 터미널도 `--yes`도 없으면 배포 전에 종료한다. `--yes`는
질문만 생략한다.

확인 직후 대상 상태를 다시 읽어 검토 중 바뀌었다면 중단한다.
실행은 release 전송·검증, 후보 활성화, 서비스 설치, 재시작·상태 확인의 단계로
표시한다. 완료되면 배포를 요약한다. 봇과 이전·새 후보, 전체 시간, 봇 기동 결과, 종류별
기동 경고 수, 가장 오래 걸린 단계 셋, 되돌리는 명령을 보인 뒤 receipt 경로를 출력한다.
이전 `plan`은 저장된 실행 약속이 아니다.

```bash
ohlryn deploy apply --deploy deploy.toml --bot bot_a --candidate <digest>
ohlryn deploy apply --deploy deploy.toml --bot bot_a --candidate <digest> --yes
```

**`apply`가 할 일은 봇이 지금 무엇을 돌리는지로 정해집니다.** `plan`과 `apply`는 서버에 설치된 서비스 설정과 릴리스, 프로세스를 읽어 후보와 내용으로 견줍니다. 견주는 것은 엔진 파일, 전략 폴더 전체, 패키지, 환경 파일을 포함한 설정입니다. 식별값이나 커밋만 다르면 같은 것으로 봅니다.

| 서버의 봇 | `apply`가 하는 일 | 그래도 하려면 |
| --- | --- | --- |
| 같은 내용을 돌리는 중 | 아무것도 바꾸지 않고 코드 0으로 끝납니다. 등록된 후보도 그대로입니다 | `--restart` |
| 멈췄거나 실패한 상태 | 코드 2로 거절합니다 | `--start` |
| 새 설정에 없는 전략을 돌리는 중 | 전략 이름을 알리고 코드 2로 거절합니다 | `--remove-strategies` |
| 릴리스를 읽을 수 없음 | 빠진 전략을 알 수 없으므로 코드 2로 거절합니다 | `--remove-strategies` |
| 상태를 읽을 수 없음 | 코드 2로 거절합니다 | 원인을 먼저 고치세요 |

첫 배포에는 이 선택이 필요 없습니다. 서비스 설정을 마지막으로 설치하기 전에 시작한 프로세스는 바뀐 것으로 봅니다. 그래서 재시작 전에 끊긴 배포를 다시 시도하면 봇을 다시 켭니다.

`plan --candidate <digest> --json`은 견준 결과를 JSON 객체 하나로 출력합니다. 상태를 모르면 `running`이 `null`입니다. `refusals`에는 같은 선택으로 `apply`할 때 거절할 까닭이 들어갑니다. `part`는 `engine`, `strategies`, `packages`, `settings`, `service`, `bot`(첫 배포), `unknown` 중 하나입니다. 거절할 까닭이 있어도 `plan`은 코드 0으로 끝납니다.

```json
{
  "active_candidate": "<digest>",
  "bot": "bot_a",
  "candidate": "<digest>",
  "changed": true,
  "changes": [{"detail": "strategies/sample.py", "part": "strategies"}],
  "refusals": [],
  "running": true,
  "server": "prod"
}
```

**환경 파일이나 서비스 설정만 변경하려면** 활성 후보를 다시 지정하세요. `plan`과 `apply`가 재적용 단계를 표시합니다.

1. 검증 실행과 환경 파일을 설치합니다. 서버의 `live doctor`가 해당 릴리스의 엔진으로 봉인된 문서를 검사합니다.
2. 후보가 여전히 활성인지 확인합니다. 다른 배포가 후보를 변경했다면 서비스 설정을 건드리지 않고 중단합니다.
3. 서비스를 다시 설치하고 재시작합니다. 이전 릴리스에 준비 메시지가 없으면 경고만 합니다. 기동 실패 시 출력된 명령으로 `.before` 설정을 복원하세요.

패키지 전송·설치와 `prepare`·`activate`를 생략합니다. 등록 상태와 이력은 그대로이며 실행 기록에 `reapply: true`가 남습니다. 이전 버전에서 활성 후보에 남긴 pending 표시는 다음 배포가 덮어씁니다.

기존 `ohlryn deploy --bot ...`와 `--yes` 형태는 거부한다. `plan` 또는 `apply`를
명시해야 한다. `ohlryn deploy`만 입력하면 가능한 동작을 보여 준다.
`server = "local"`인 봇은 plan 조회와 로컬 candidate 빌드는 가능하지만
배포할 서버가 없으므로 apply는 할 수 없다.

**원격 배포 순서**

1. 패키지와 봉인된 후보, 검증 실행을 두 묶음으로 보냅니다. 대상에서 파일별 지문을 대조하고 환경 파일은 개별 검증합니다.
2. 릴리스를 설치하고 `live doctor`를 실행합니다. 통과한 뒤에만 후보 등록과 활성화를 한 번에 하고, 서비스 설정을 `.before`에 백업하고 needrestart 제외를 확인합니다.
3. **봇을 시작하는 배포는 첫 진입을 허용할 수 있습니다.** 재시작 직전에 처음 만든 런타임의 `uninitialized` 잠금만 해제합니다. 장부에 잠금 기록이 있는 봇은 Python을 띄우지 않고 넘어갑니다. `enabled = false`이거나 잠금을 읽지 못하면 해제하지 않습니다. 기존 사고는 해당 ID로 `live safety re-arm`해야 합니다. [안전 제어](live-safety.md#실행-중-안전-제어)

**결과 확인**

| 상태 | 판단 기준과 조치 |
| --- | --- |
| `deployed` | 120초 안에 해당 실행의 journal에 `live run ready: recovered and started every strategy`가 찍히고 같은 주 프로세스가 최소 10초간 active 상태여야 합니다. |
| `Startup warnings` | WARNING 이상 최대 200줄을 `startup_warnings`에 남깁니다. 외부 주문과 잔고 불일치를 확인하세요. `--strict`는 경고 시 코드 3으로 종료하지만 새 릴리스는 계속 실행됩니다. |
| 기동 실패 | 준비 메시지 누락·종료·재시작 시 `.before`와 출력된 `ohlryn rollback`을 확인하세요. 이전 릴리스로 복구할 때 준비 메시지 누락만 경고로 처리합니다. |

활성화 전 실패하면 이전 후보가 계속 실행됩니다. 활성화 후 재시작 전까지는 등록된 후보만 바뀝니다. 재시작 이후 실패하면 봇이 멈췄을 수 있습니다. 다시 시도할 때는 `deploy apply`가 현재 상태에서 새로 계획합니다.

**나중에 다시 확인하기**

`apply`는 켠 직후만 봅니다. `deploy status`는 그 뒤 언제든 봇이 켜져 있는지, 그 후보로 도는지, 저절로 다시 켜졌는지, 오류가 찍혔는지를 알려 줍니다. 읽기만 합니다. 기다리지 않고 한 번만 보므로 언제, 몇 번 물을지는 부르는 쪽이 정합니다.

```bash
ohlryn deploy status --deploy deploy.toml --bot bot_a
ohlryn deploy status --deploy deploy.toml --bot bot_a --candidate <digest> --since 2026-01-01T09:00:00Z --json
```

| 종료 코드 | 뜻 |
| --- | --- |
| 0 | 모두 확인했고 이상이 없습니다 |
| 1 | `problems`에 이상이 있습니다. 봇이 꺼졌거나, 그 후보로 돌지 않거나, 저절로 다시 켜졌거나, 오류가 찍혔습니다 |
| 2 | 찾은 이상은 없지만 서버에 닿지 못하는 등 확인하지 못한 것이 `unverified`에 있습니다. 잘못된 선택과 설정도 코드 2이며 이때는 stderr에 까닭만 나옵니다 |

- `--candidate`를 빼면 등록된 후보와 견줍니다. 지문이 달라도 내용이 같으면 `plan`처럼 같다고 봅니다. 내용을 견주려면 후보가 로컬 저장소에 있어야 합니다. 견주지 못하면 `changed`는 `null`이고 까닭은 `unverified`에 나옵니다.
- `--since`는 `Z`로 끝나는 UTC 시각입니다. 빼면 오류는 지금 프로세스가 켜진 때부터, 저절로 다시 켜진 횟수는 사람이나 배포가 마지막으로 켠 때부터 셉니다.
- 저절로 다시 켜진 횟수는 실패 뒤 systemd가 다시 켠 횟수입니다. `--since` 뒤에 서버가 재부팅된 것도 셉니다.
- `errors`는 봇의 journal에서 ERROR와 CRITICAL 줄을 센 값입니다. 로그 내용은 출력하지 않습니다.
- journal을 읽으려면 `apply`와 같은 `sudo -n` 권한이 필요합니다. journal이 그 기간의 시작까지 남아 있지 않으면 횟수를 확인하지 못한 것으로 답합니다.

`--json`의 항목 이름은 `plan --json`과 같습니다. `null`은 모른다는 뜻입니다.

```json
{
  "active_candidate": "<digest>",
  "automatic_restarts": 0,
  "bot": "bot_a",
  "candidate": "<digest>",
  "changed": false,
  "changes": [],
  "errors": 2,
  "problems": ["the bot logged 2 error line(s); read them on prod with: sudo journalctl -u ohlryn-bot-a.service"],
  "running": true,
  "server": "prod",
  "since": "2026-01-01T09:00:00Z",
  "unverified": []
}
```

**검증 파일과 기록**

- `OHLRYN_VERIFIED_RUN`은 모든 전략에 `<OHLRYN_ROOT>/runtime/verified/<candidate-digest>/`를 지정합니다. 여기에 지문을 검증한 `manifest.json`과 로컬 성과 후보의 `candidate.json`만 보냅니다. 백테스트 없는 후보는 `candidate.json`만 보냅니다. 데이터셋은 제외합니다. 별도 `verified_run` 설정, 증거 누락·불일치, 전략 소스·설정 불일치는 거부합니다.
- 서비스는 `monitor_port`와 `[monitor]` 설정을 `live run`의 `--serve-id`, `--serve-host`, `--serve-port`, `--allow-origin`으로 전달합니다.
- 단계별 시간과 실패 코드는 프로젝트의 `<root>/.ohlryn/deploy-records`(기존 설정은 `<OHLRYN_ROOT>/deploy-records`)와 서버의 `<OHLRYN_ROOT>/runtime/receipts/<receipt-id>.json`에 남습니다. `--verbose`로 소요 시간을 봅니다.
- `prepare`, `activate`, `rollback`, `retire` 이력은 봇별 JSONL에 추가되며 전체 또는 봇별로 조회합니다.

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

### 서버의 예전 실행 환경 지우기

배포할 때마다 `<OHLRYN_ROOT>/runtime/`에 release가 하나씩 설치된다. 기본값에서는 아무것도
지우지 않는다. `[servers.NAME]`에 `keep_rollbacks`를 적으면 봇마다 되돌릴 버전을 그 수만큼
남긴다. 1 이상이어야 한다.

새 버전이 기동하면 `deploy apply`가 배포한 봇의 되돌릴 버전을 최근 것부터 그 수만큼 남기고,
서버의 어느 봇도 쓰지 않는 release, 의존성 환경, wheel을 지운 뒤 지운 수와 되찾은 크기를
출력한다. 남기지 않은 버전은 `rollback`으로 고를 수 없다.

- 실행 중이거나 대기 중인 버전과 다른 봇이 남긴 버전은 지우지 않는다. 다른 봇의 되돌릴
  버전은 그 봇을 배포할 때까지 줄이지 않는다.
- 설치한 지 한 시간이 안 된 release는 다음 배포 때까지 남긴다.
- 이미 active인 candidate를 다시 적용하거나 `rollback`할 때는 지우지 않는다.
- 정리에 실패하면 경고를 출력하고 배포는 성공으로 끝난다.
- 기동에 실패한 버전도 되돌릴 버전 하나로 센다. 실패한 배포 뒤에도 그 전에 잘 돌던 버전이
  남도록 2 이상을 권한다.

이 봇에 다음 새 버전을 배포하면 무엇이 지워지고 크기가 얼마인지 바꾸지 않고 볼 수 있다.

```bash
ohlryn deploy cleanup-preview --deploy deploy.toml --bot bot_a
```

### 예전 빌드가 남긴 확인용 환경 지우기

이전 버전의 `build-candidate`는 서버의 `<OHLRYN_ROOT>/verify-runtime/`에 실행 환경을 설치했다.
이제 쓰지 않는다. 먼저 크기를 보고, `--yes`로 지운다. 배포된 `runtime/`은 건드리지 않는다.

```bash
ohlryn deploy remove-check-runtime --deploy deploy.toml --bot bot_a
ohlryn deploy remove-check-runtime --deploy deploy.toml --bot bot_a --yes
```

`--bot`은 서버를 고르는 데만 쓴다. 이전 버전의 빌드가 하루 안에 쓴 흔적이 있거나, 빌드가 만들지
않은 파일이 있으면 지우지 않고 이유를 알린다.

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
([KIS 봇이 잇는 미국 주식 이력](data.md#kis-봇이-잇는-미국-주식-이력)).

KIS는 일봉만 이으므로
다른 주기를 읽는 전략은 `reference-unavailable`로 실패하고, 마감 후 한 시간이 지난 최신
NYSE 세션을 KIS가 아직 게시하지 않았으면 한 세션 모자란 레퍼런스를 게시하지 않고
실패한다.

`data.sources`를 정한 KIS 봇은 vendor 갱신이 실패해도 이전 vendor 이력이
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
`availability.reference`를 본다.

`available`은 과거 백테스트 수치를 보여 주고,
`stale`은 필요한 완료 봉보다 데이터가 오래되었다는 뜻이다. `unavailable`과
`reference-not-found`는 아직 artifact가 없다는 뜻이며,
`reference-refresh-failed`는 갱신 실패를 가리킨다.

`unverified`와
`mismatch`는 현재 identity에 신뢰할 수 없는 artifact다. 상태와 함께
`ref_data_end`, `ref_generated_at`, `reference_reason`, `reference_failure`를
확인한다. 이 응답은 과거 reference만 서술한다. 엔진에는 그 옆에 보고할 live risk
상태가 없다.
