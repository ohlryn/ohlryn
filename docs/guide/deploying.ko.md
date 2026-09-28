# 봇 배포하기

배포는 백테스트한 전략 문서 하나 이상을 봇 하나로 만든다. 배포 manifest는
봇이 어디서 실행되고 어떤 운영자 소유 environment 파일을 쓰는지만 선언한다. Ohlryn은
bot 문서를 조립하고, 전략 프로젝트가 고정한 정확한 엔진 revision을 빌드해
백테스트로 검증한 뒤 배포 계획을 보여 준다.

[라이브 거래](live-trading.md)는 라이브 프로세스 자체를 설명한다. 이 장은
단독 배포 경계를 다룬다.

## 입력

프로젝트에는 세 종류의 입력이 필요하다.

- 거래 동작과 각 전략의 `cost_model`을 소유하는 전략 문서
- 봇마다 하나이며 거래소도 선언하는 비밀 environment 파일
- 배치를 선언하는 TOML deploy manifest

프로젝트의 `uv.lock`은 Ohlryn을 정확한 Git commit으로 고정해야 한다. Candidate
빌드는 이 revision을 사용하므로 검증과 배포가 조용히 다른 엔진을 쓸 수 없다.
전략 코드의 정본은 계속 전략 프로젝트가 소유하며 Ohlryn 저장소나 패키지에 넣지
않는다. Candidate에는 배포 시점의 불변 전략 코드 snapshot만 담긴다.

일반적인 배치는 다음과 같다.

```text
strategy-project/
  pyproject.toml
  uv.lock
  deploy.toml
  strategy_configs/
    strategy-a.json
    strategy-b.json
  workspace/
    strategies/
      strategy_a.py
      strategy_b.py
```

도구가 소유하는 데이터는 프로젝트 안에 두지 않는다. 기본적으로 로컬 candidate,
생성된 bot 문서, receipt, 공유 시장 데이터는 `~/.local/share/ohlryn` 아래에
있다. 다른 위치를 쓰려면 절대 경로 `OHLRYN_ROOT`를 지정한다. 서버 기본값은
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

Environment 파일은 `EXCHANGE`(`binance` 또는 `bybit`)로 거래소를 선언한다. 이
값이 고정된 자격증명 환경변수 이름, 봇이 거래하는 거래소, 조립된 bot 문서가 읽는
데이터를 정하므로 candidate 검증 백테스트와 레퍼런스는 실제 거래소 데이터로 돈다.
전략 문서의 `data.exchange`는 그 문서를 단독으로 연구할 때만 쓰이며, 같은 전략
문서를 거래소가 다른 봇들이 함께 쓸 수 있다. `EXCHANGE`가 없거나 비었거나 지원하지
않는 값이면 거절하며, 거절 메시지에는 파일과 변수 이름만 나오고 파일의 값은 나오지
않는다.

Environment 파일은 거래소, 그 자격증명 값, monitor 로그인, 그리고 알림을 끄지
않았다면 Telegram 설정을 담는다.

| 변수 | 필수 조건 | 용도 |
|---|---|---|
| `EXCHANGE` | 항상 | `binance` 또는 `bybit`. 거래할 거래소, 아래 자격증명 이름, candidate 검증 데이터를 정한다 |
| `BINANCE_API_KEY`, `BINANCE_SECRET_KEY` | `EXCHANGE=binance`일 때 | 거래소 자격증명 |
| `BYBIT_API_KEY`, `BYBIT_SECRET_KEY` | `EXCHANGE=bybit`일 때 | 거래소 자격증명 |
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

Bybit 봇은 `EXCHANGE=bybit`와 함께 `BYBIT_API_KEY`, `BYBIT_SECRET_KEY`를 쓴다.
`EXCHANGE`가 가리키지 않는 거래소의 자격증명과 표에 없는 변수는 배포가 읽지
않는다. 다만 파일 전체가 서버에 unit 환경으로 설치되므로 봇에 필요한 값만 둔다.

권한은 `0600`으로 둔다. Telegram 변수 세 개가 필요 없는 봇은
`notifications = "none"`으로 설정한다. Ohlryn은 활성 봇 둘이 같은 거래소
계좌를 소유하는지 확인할 때만 API 키를 해시하며 키를 출력하거나 저장하지 않는다.

## TOML manifest

`server`는 필수다. 원격 봇은 선언한 서버 이름을, 현재 기계에서 실행할 봇은
예약값 `"local"`을 쓴다.

```toml
schema_version = 2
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
strategies = ["strategy_configs/strategy-a.json", "strategy_configs/strategy-b.json"]
environment_file = ".secrets/bot-a.env"
monitor_port = 8014

[bots.paper]
server = "local"
strategies = ["strategy_configs/strategy-a.json"]
environment_file = ".secrets/paper.env"
monitor_port = 8114
notifications = "none"
```

전략 경로는 `repository`를, 나머지 상대 manifest 경로는 manifest 디렉터리를
기준으로 한다. `[servers]` 아래에는 `local`을 선언할 수 없다. Runtime ID와
systemd unit 이름은 봇 이름에서 파생한다(`bot_a` → `bot-a`와
`ohlryn-bot-a.service`). Monitor 인증은 항상 `WEB_USERNAME`과 `WEB_PASSWORD`를
쓰며 token 인증은 이 manifest 계약에 없다.

기본 manifest는 `~/.config/ohlryn/deploy.toml`이다. 다른 파일은 `--deploy`로
넘기거나 `OHLRYN_DEPLOY`로 지정한다.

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

Ohlryn은 bot 문서 하나를 조립하고, 선언한 전략 source를 snapshot하고, 프로젝트가
고정한 Ohlryn revision을 빌드하고, 검증 백테스트를 실행한 뒤 결과를 봉인한다.
Capsule 내용이 같으면 이미 검증한 candidate를 재사용한다.

`deploy`는 현재 프로젝트 상태의 candidate를 빌드하거나 재사용한 뒤 비교와 계획을
출력한다. `--yes`가 없으면 서버는 바뀌지 않는다.

```bash
ohlryn deploy --deploy deploy.toml --bot bot_a
ohlryn deploy --deploy deploy.toml --bot bot_a --yes
```

이미 빌드한 candidate를 배포하려면 digest를 명령행에 지정한다. Candidate 선택은
의도적으로 manifest에 기록하지 않는다.

```bash
ohlryn deploy --deploy deploy.toml --bot bot_a --candidate <digest>
```

원격 흐름은 불변 byte를 전송·검증하고, release를 materialize하고, `live doctor`를
실행하고, candidate를 활성화하고, 안정적인 `.before` unit 백업 하나를 설치하고,
needrestart 제외를 검증한 뒤에만 봇을 재시작한다. 봇 문서는 검증 백테스트보다 먼저 봉인되므로
문서에 `verified_run`을 적을 수 없다. 대신 candidate가 봉인한 검증 run의 `manifest.json`
하나(데이터셋은 보내지 않는다)를 해시 대조 후 `<OHLRYN_ROOT>/runtime/verified/<candidate-digest>/`에
두고, unit이 `OHLRYN_VERIFIED_RUN`으로 그 디렉터리를 모든 전략의 verified run으로 넘긴다.
문서에 자체 `verified_run`이 있는 전략과 함께 쓰면 거부한다. Release에는 manifest가 함께 가지
않으므로 unit은 manifest의 monitor 설정(`monitor_port`, `[monitor]`의 host·allow_origin)을
`live run`의 `--serve-id`·`--serve-host`·`--serve-port`·`--allow-origin`으로 넘긴다. Receipt는
로컬 `<OHLRYN_ROOT>/deploy-records`와 대상 서버의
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

실패한 전략이 하나라도 있으면 실행이 exit 1로 끝나고 unit이 failed가 된다. 알림은
운영자가 정한다. 예를 들어 `OnFailure=` drop-in으로 자신의 알림 명령을 실행하는
unit을 띄울 수 있다.

직접 한 번 갱신하려면 호스트에서 service 사용자로 같은 명령을 실행한다
(`--root`가 `OHLRYN_ROOT`보다 우선한다).
