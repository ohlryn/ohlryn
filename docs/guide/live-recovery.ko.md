---
title: "재시작과 상태 복구"
section: "실거래와 운영"
purpose: "체결 기록의 위치와 재시작 절차를 확인하고 로그와 알림으로 상태를 점검합니다."
---

# 재시작과 상태 복구

## 봇 종료와 재시작

봇의 상태를 복구하거나 문제를 조사할 때는 `runtime.directory`에서 다음 파일을 확인하세요.

<div class="field-list" markdown="1">

| 파일 | 용도 | 생성 시점 |
|---|---|---|
| `live.lock` | 배타적 소유권. 같은 디렉터리를 쓰는 두 번째 프로세스는 거부된다. coordinator 둘이 각자 주문 장부를 소유한다고 믿게 되기 때문이다 | 모든 실행 |
| `safety.lock` | safety 래치 전이를 줄 세우는 process lock. 0 바이트이며 래치 자체는 `trades.db` 의 한 행이다 | 래치를 처음 arm 하거나 halt 한 뒤 |
| `checkpoint.json` | aggregate 하나. 변경마다 원자적으로 교체된다. 어떤 crash 뒤에도 이전 상태 아니면 새 상태이며 그 중간은 없다 | 저장할 주문 상태나 position-reconciliation evidence가 생긴 뒤 |
| `trades.db` | 실행의 trade, capital 시계열과 인증된 baseline, 운영자 인박스, 그리고 전략이 `Repository`로 저장한 상태. 변경마다 한 행씩 쓰는 SQLite | 모든 실행 |
| `events.jsonl` | 배달된 실행·reconciliation 이벤트 한 줄씩 | 둘 중 하나가 이벤트를 만든 뒤 |
| `bot.log` | 실행이 남기는 자기 로그. 자정마다 회전하고 30 일 보관. 같은 줄이 stderr 로도 나가며, 이 실행이 받은 자격 증명은 양쪽에서 지워진다 | 매 실행 |

</div>

기본 읽기 전용 실행에는 주문 상태가 없으므로 보통 lock과 `trades.db`만 남고
checkpoint와 이벤트 로그는 없다. 주문 artifact 부재는 「기록되지 않음」이지 빈
healthy 주문 장부가 아니다.

process lifecycle과 시장 상태는 여기 없다. 예전에는 `observation.json`과
`monitor.json`으로 썼고, 그것은 자기 것이 아닌 runtime을 다른 프로세스가 지켜보라고
있었다. 이제 그런 프로세스는 없고 — 관측 API는 run 안에서 서빙된다 — 멀리서 읽는
리더는 그 거리를 두 번 치렀다. 한 번은 쓰는 쪽에서, 또 한 번은 run이 밑에서
움직이지 않았음을 증명할 수 없을 때 거절하는 쪽에서.

API는 대신 run 자신의 상태를
받는다 — recorder가 쥐고 있는 문서와 coordinator 자신의 주문 snapshot이다. 둘 다
마지막 task만큼 신선하고 따라잡힐 대상이 아니므로, `runtime-updating`이라는 답은 이제
존재하지 않는다. 프로세스보다 오래 살아야 하는 것 — 수익률을 재는 계좌 baseline은
`trades.db`에 있다.

각 거래는 진입할 때의 계정도 함께 기록한다. 전략 weight를 곱하기 전 계정의 실현 자본
(`entry_account_capital`, 지갑 잔고), 그때 계정 전체의 미실현 손익, 그 전략의
`capital_weight`다. 콘솔은 비율을 저장하지 않고, 물을 때 이 값으로 거래의 리스크를
계산한다.

초기 손절이 그 실현 자본(`risk_pct`) 또는 equity(`risk_pct_equity`)에서
차지했을 비율이다. 백테스트도 거래에 같은 세 값을 기록한다. 미실현 값은 run이 이미 하는
계정 읽기에서 가져오므로 최대 한 번의 읽기만큼 지난 값일 수 있다. `trades.db`는 run이
열 때 스키마에 추가된 컬럼을 덧붙이므로, 오래된 장부도 따로 마이그레이션할 필요가 없다.

배달은 설계상 **at-least-once**다. 이벤트는 sink 호출이 성공할 때까지 checkpoint에
남으므로, 그 사이의 crash는 같은 `event_id`를 잃는 대신 다시 배달한다. 이벤트당
정확히 한 번 움직여야 하는 소비자는 줄 수가 아니라 `event_id`를 기준으로 삼는다.

`SIGINT`와 `SIGTERM`은 정상 종료다. 진행 중인 task가 끝나고 모든 자원이 획득한
순서의 역순으로 반납된다. startup이 도중에 실패해도 같은 되감기가 일어난다 —
열린 거래소 세션은 닫히고 lock은 풀린다 — 그래서 거부된 시작이 다음 실행을
막아 두는 일이 없다.

재시작하면 프로세스는 checkpoint를 읽고 거래소가 보고하는 것과 대조한다.
**거래소의 미체결 목록에 없다는 것은 종료의 증거가 아니다.** 알고 있던 주문은
관측이 종료 상태를 이름 붙일 때까지 계속 소유된다. 재시작이 불확실성을 조용히
취소로 바꾸지 않는다.

## 봇 여러 개 운영하기

배포 manifest는 봇마다 전략 문서 목록, environment 파일, monitor port, 명시적인
실행 위치를 이름 붙인다. 형식은 TOML이며, 옛 JSONC
`config`/`live` manifest는 받지 않는다.

```bash
ohlryn live run    --deploy deploy.toml --bot paper
ohlryn live doctor --deploy deploy.toml --bot paper
```

```toml
repository = "."

[monitor]
host = "0.0.0.0"
allow_origin = "http://127.0.0.1:5173"

[servers.server1]
host = "ops@10.0.1.20"
root = "/var/lib/ohlryn"

[bots.bot_a]
server = "server1"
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

전략 경로는 `repository`를, environment 경로는 manifest를 기준으로 해석한다.
Environment 파일은 `EXCHANGE`(`binance` 또는 `bybit`)로 거래소를 선언하며, 이
값이 자격증명 환경변수 이름, 거래소, candidate 검증 데이터를 정한다.

로컬 봇은 `server = "local"`을 반드시 쓰고, 원격 봇은 선언한 서버를
이름 붙인다. Monitor host와 허용 browser origin은 공통이다. 각 봇은 port를
정하며 Basic 인증은 environment 파일의 `WEB_USERNAME`과 `WEB_PASSWORD`를
항상 읽는다.

조립할 때 Ohlryn은 나열한 전략 문서를 `OHLRYN_ROOT` 아래의 bot 문서 하나로
합친다. 공통 account와 위험 설정은 같아야 한다. 봇의 레버리지는 전략에서 오며,
전략 문서는 계좌 전체 상한으로 `account.margin.max_leverage`를 쓸 수 있고 배포가
따로 넣는 값은 없다. 각 원본 문서의 `cost_model`은
해당 전략으로 복사되어 그 전략의 체결 비용에 쓰인다.

**`live doctor --deploy`는 한 봇에게 물을 수 없는 질문에 답한다.** 조립 입력을
검사하고 활성 봇끼리 서버 port가 겹치거나 같은 거래소 API 키를 쓰면 거절한다.
키는 비교할 때만 해시하며 출력하지 않는다.

## 서버에 봇 배포하기

`ohlryn build-candidate`는 검증한 후보를 봉인한다. `deploy plan`은 기록 없이
배포 단계를 읽는다. `deploy apply --candidate DIGEST`는 대상 상태를 다시 확인하고
비교와 rollout 계획을 보여 준 뒤 터미널에서 실행을 확인한다. 비대화형 실행은
`--yes`가 필요하다.

```bash
ohlryn build-candidate --deploy deploy.toml --bot bot_a
ohlryn deploy plan --deploy deploy.toml --bot bot_a --candidate <digest>
ohlryn deploy apply --deploy deploy.toml --bot bot_a --candidate <digest> --yes
```

Candidate 빌드는 bot 문서를 조립하고 source를 snapshot하고 설치된 CLI의
정확한 Ohlryn Git commit을 빌드한 뒤 검증 백테스트를
실행한다. 전략 코드의 정본은 Ohlryn이 아니라 전략 프로젝트가 계속 소유하고,
candidate에는 배포용 불변 snapshot만 담긴다. Candidate 선택은 manifest 필드가 아니다. 이전 candidate를 명시하려면
`--candidate <digest>`를 쓴다.

원격 순서는 **싣고, 확인하고, 재시작**이다.

1. 불변 capsule과 candidate를 전송하고 byte를 검증한다.
2. release를 materialize한다.
3. 옛 프로세스가 도는 동안 `live doctor`를 실행한다.
4. candidate를 등록·활성화하고 systemd unit을 설치한다.
5. needrestart 제외 규칙을 설치하고 검증한다.
6. 재시작한 뒤 같은 unit 프로세스가 active를 유지한 채 run이 시작 완료(복구 통과, 모든 전략
   시작)를 출력할 때까지 기다린다.

이미 같은 내용을 돌리는 봇은 `--restart` 없이는 다시 켜지 않고, 멈춘 봇은 `--start` 없이는
켜지 않는다([배포](deploying.md)). 그 밖에 이미 활성인 candidate를 다시 적용하면 1·2단계를 건너뛰고, 4단계에서 활성화 대신 그
candidate가 아직 활성인지 확인한다. 환경 파일과 unit만 다시 설치하고 재시작하며 registry는
바꾸지 않는다.

배포한 봇은 `ohlryn deploy status --bot bot_a`로 나중에 언제든 다시 확인한다. 읽기만 한다
([배포](deploying.md)).

로컬 봇은 `ohlryn live run --deploy ...`로 실행하며 원격 deploy 대상이 아니다.
다른 writer에서 계좌를 옮기는 것은 여전히 별도의 운영 전환이다.

## 실행 로그 확인

`ohlryn live run` 은 `runtime.directory` 에 `bot.log` 를 쓰고 같은 줄을 stderr
로도 보낸다. 둘 다인 것은 의도다 — 파일은 운영자 화면의 `/logs` 가 읽고
재시작을 넘어 남는 것이고, stderr 는 서비스 매니저가 수집하는 것이다. stdout
은 호출자가 읽을 것을 위해 비워 둔다.

여덟 글자보다 짧은 값은 맞추지 않고 모양 규칙에 맡긴다. 그 길이에서는
"자격 증명"이 보통 글자와 구분되지 않아서, `s` 를 맞추면 그 글자가 든 모든 줄이
잡음이 된다. 어느 변수가 그런지는 실행이 기동할 때 한 번 말한다 — 조용히 사라진
보호는 애초에 주장하지 않은 것보다 나쁘다.

**자격 증명은 어느 쪽에도 닿지 않는다.** `venue.credentials.*_env` 와
`runtime.notifier.token_env` 뒤의 값은 포맷 시점에 지워지므로, 같은 줄이 두
목적지로 가는 길에 똑같이 깨끗해진다 — traceback 도 그렇다. 그 텍스트는 포맷된
뒤에야 존재하기 때문이다. 비밀처럼 *보이는* 값도 지운다: `Authorization` 헤더,
키처럼 이름 붙은 필드, 비밀번호가 들어간 URL. 남의 라이브러리가 자기 요청을
찍을 때 어느 값이 비밀인지 알려줄 의무는 없다.

`--log-level` 이 한 실행의 레벨을 정하고 기본값은 `INFO` 다. 배포 설정이 아니라
진단 플래그다.

이것을 프로세스를 띄우는 쪽에 맡기지 않고 엔진이 소유하는 이유는, 로그에
필요한 두 사실이 엔진만 가진 것이기 때문이다 — 어느 디렉터리가 릴리스를 넘어
사는지, 그리고 어느 값이 이 실행의 자격 증명인지. 그러지 않으면 호스트 없이
띄운 봇은 로그를 남기지 않고 자기 키를 저널에 찍는다.

## 텔레그램 알림

`ohlryn[live]`를 설치하고 `runtime.notifier`에 아래 설정을 추가하면
`ohlryn live run`이 provider와 이벤트 연결·종료 처리를 직접 소유한다.
네 필드에는 모두 환경변수 이름을 지정한다.

```json
{
  "runtime": {
    "directory": "runtime",
    "notifier": {
      "type": "telegram",
      "token_env": "TELEGRAM_TOKEN",
      "chat_id_env": "TELEGRAM_CHAT_ID",
      "server_name_env": "SERVER_NAME"
    }
  }
}
```

기동 성공·실패, ERROR 로그, 종료, LIMIT 배치, 첫 진입, 추가/부분 축소 체결,
최종 청산을 알림으로 보낸다. cross-sectional 리밸런싱 결과는 목표마다 요약 하나로
보내고, 수수료가 확인되면 후속 메시지를 보낸다.

설정을 생략하면 log-only이며 기존 `runtime.plugins.notifier`도 유지한다.
두 방식을 동시에 지정하면 거부한다. token/chat 환경값이 없으면 log-only다.
`live doctor`는 외부 연결이나 비밀값 노출 없이 provider 이름만 보여 준다.

원장 반영 후 기본 `events.jsonl` 또는 지정한 event sink에 fan-out한다.
custom repository도 사용하며, 이미 사라진 LIMIT 주문의 재전달은 상세정보
부재 경고 한 건으로 처리해 이후 fill을 막지 않는다. terminal 이벤트는
체결 알림을 만들지 않는다.

전송은 메모리 FIFO·최대 3회 시도·요청별 10초·연결 오류 1/2초 backoff다.
429는 Telegram JSON `parameters.retry_after`를 읽으며 proxy header도 허용한다.
기동 실패 drain은 40초, 정상 drain과 마지막 worker stop은 각각 10초다.
venue/strategy 정리 중 ERROR까지 전달한 뒤 HTTP session과 handler를 닫는다.
provider 생성 이전의 config/composition/lock 오류는 로그로만 확인한다.

`telegram-receipts.sqlite3`는 event ID별 **로컬 전송 접수** 중복을 막는다.
실제 수신이나 exactly-once를 보장하지 않으므로 접수 직후 crash, 재시도
소진·drain timeout에서는 유실될 수 있고 모호한 HTTP retry는 중복될 수 있다.
JSONL에는 재전달도 남는다. HTTP fake 검증과 운영 실제 수신 확인은 별도다.

공식 [sendMessage](https://core.telegram.org/bots/api#sendmessage) 및
[ResponseParameters](https://core.telegram.org/bots/api#responseparameters)를
2026-09-13 Bot API 10.3 기준으로 대조했다.
