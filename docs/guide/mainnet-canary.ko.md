# 메인넷 canary 관측

이 runbook은 라이브 canary를 검토할 evidence surface를 세운다. production 접근이나
주문을 **승인하지 않는다**. 계좌 준비, credential, 거래소 endpoint, 주문 활성화,
safety-control 초기화, 실제 circuit breaker threshold, rollback control은 각각
별도의 운영 결정이다.

먼저 [라이브 거래](live-trading.md)를 읽는다. 아래 읽기 전용 단계에서는
`runtime.orders`를 계속 `disabled`로 둔다.

## 설치하고 알려진 runtime 하나만 등록하기

live와 server extra를 설치한다.

```bash
uv sync --extra live --extra server
```

한 terminal에서 승인된 설정으로 live process를 시작한다. 일반적인 offline 형태는
다음과 같다.

```bash
ohlryn live run --config bot.jsonc
```

관측 API는 run **안에서** 서빙된다. `create_app`은 run 자신의 관측·시장 source를
필수로 요구하므로, 한 runtime을 위해 답할 수 있는 프로세스는 그 runtime을 실행하는
프로세스뿐이다. 따로 띄울 명령도, 디렉터리를 가리킬 대상도 없다. 엔진을 임베딩하는
애플리케이션이 app을 만들어 run에 붙인다.

```python
from ohlryn.application.live.runner import LiveApplication
from ohlryn.server import create_app

application = LiveApplication(composition, clock=clock)
app = create_app(
    "canary",
    runtime_directory,
    observations=application.observations,
    market=application.market,
)
application.attach(YourHttpService(app, host="127.0.0.1", port=8000))
```

`runtime_id`는 server가 snapshot에 넣는 identity로 남는다. 경로는 app을 조립할 때
고정되고 app 하나가 runtime 하나를 담당하며 HTTP·WebSocket request로는 경로를 넘길
수 없다. run 안에서 서빙한다는 것이 tick 중에도 모든 section이 답할 수 있는 이유다.
run과 리더 사이에 반쯤 쓰인 채로 잡힐 artifact가 없다. 이 endpoint는 directory를
수선하거나 runtime artifact를 쓰거나 trading import path에 들어가지 않는다.

loopback bind는 local development에서 인증 없이 실행할 수 있다. 그 밖에는 access
token이나 아래 Basic 쌍이 필요하다. 조회용 인증 정보는 거래소 credential과 별개이며
어느 것도 TLS를 대체하지 않는다. public 노출과 TLS를 종료하는 private proxy는 이
runbook 바깥의 배포 작업이다.


### 기존 ID/PW 클라이언트

Basic 인증은 명시적으로 설정하며 기본 ID/PW는 없다. 기존 `WEB_USERNAME`과
`WEB_PASSWORD`도 host가 직접 넘길 때만 읽힌다.

```python
app = create_app(
    "canary",
    runtime_directory,
    observations=application.observations,
    market=application.market,
    basic_username=os.environ["WEB_USERNAME"],
    basic_password=os.environ["WEB_PASSWORD"],
    allowed_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
)
```

`basic_username`과 `basic_password`는 함께 제공해야 한다.
빈 값·제어문자는 허용하지 않고 username의 콜론은 거부한다. UTF-8과 password의
콜론은 지원한다. 두 값을 고정 길이 digest로 비교하며 실패는 비밀값을 노출하지
않는 일반 401 challenge로 반환한다.

HTTP 조회에는 Basic과 기존 Bearer를 병행할 수 있고 기존 Bearer WebSocket
subprotocol은 유지된다. 비브라우저 WebSocket client는 Basic Authorization
header도 사용할 수 있다. header를 설정할 수 없는 브라우저는 Bearer WebSocket
또는 Basic HTTP polling을 사용한다. Basic만 설정해도 WebSocket 인증이 적용된다.
`localhost`·`127.0.0.1`과 포트가 다르면 각각 정확한 origin을 허용 목록에 넣는다.

인증만으로 제어 권한은 생기지 않으며 조회 endpoint만 제공한다. Basic credential의
전송은 TLS 또는 암호화된 로컬 터널로 보호한다. 2026-09-13에
[RFC 7617](https://www.rfc-editor.org/rfc/rfc7617) 및
[FastAPI HTTP Basic Auth](https://fastapi.tiangolo.com/advanced/security/http-basic-auth/)를 대조했다.

## v1 contract 읽기

전체 snapshot을 가져온다.

```bash
curl --fail --silent \
  http://127.0.0.1:8000/api/v1/snapshot
```

`ws://127.0.0.1:8000/api/v1/ws`를 구독한다. 첫 message는
`type: "snapshot"`이고, 이후 message는 `type: "delta"`다. delta는 이전 revision과
새 revision을 함께 이름 붙이고 바뀐 최상위 section만 담는다. revision이 그대로면
message를 보내지 않는다.

API는 이 server가 시작 시 등록한 runtime id, public safety state·incident, process lifecycle,
coordinator가 소유한 주문, 전략별 trade·position, 요약 evidence만 노출한다.
filesystem path, credential,
account id, raw venue payload, private strategy/config field는 노출하지 않는다.
검증된 [v1 snapshot 예제](../examples/live-observation-v1.json)를 참고한다. `safety`는
자체 `artifact_status`를 가진 직접적인 effective projection이라 safety artifact가
missing·invalid여도 `entry-halted`로 남는다. process, orders, strategies, evidence
section에는 `availability`, `reason`, `value`가 있다.

| 상태 | 운영자 의미 |
|---|---|
| `available` | 해당 artifact가 이 값을 뒷받침한다. 빈 list는 비어 있음이 확인된 것이다. |
| `unknown` | 비어 있거나 healthy하다고 추론하지 않는다. runtime이 갱신 중·stale이거나 artifact를 한 번도 기록하지 않았을 수 있다. |
| `unavailable` | runtime이나 artifact를 안전하게 읽을 수 없거나, 깨졌거나, 지원하지 않는 version이다. |

reason은 안정된 v1 문자열이다. `observation-not-recorded`,
`artifact-not-recorded`, `artifact-corrupt`, `artifact-unsupported`,
`execution-not-opened`, `runtime-stale`, `actual-fee-not-recorded`,
`cost-reconcile-pending`, `cost-reconcile-failed`, `cost-history-unavailable`가 있다. 실행 중인
process가 명시한 tick interval 세 번 동안 완료 tick을 남기지 않으면
`runtime-stale`이 된다. 진단용 process value는 반환하지만 availability는 여전히
`unknown`이다.

`actual_fee`는 모든 known owned order의 거래소 원장 reconcile이 끝난 뒤에만
available이다. `evidence.costs`에서 pending·failed·unavailable·unmatched·orphan·
last-success를 확인한다. 거래소가 확정한 0은 available zero이고, 없거나 실패한
evidence를 설정된 simulation fee로 바꾸지 않는다.

## Canary 단계

각 단계는 앞 단계 evidence를 깨끗하게 검토해야 들어갈 수 있다. 판단 시점의
unavailable·unknown·stale·updating은 통과가 아니라 정지다.

1. **P0 — offline rehearsal.** `live doctor`, offline example, disposable runtime을
   대상으로 한 server를 실행한다. absent·missing·empty가 서로 구분되고 server를
   멈춰도 run에 영향이 없음을 확인한다.
2. **P1 — 인증된 읽기 전용 shadow.** 계좌와 endpoint 접근을 별도로 승인받은 뒤에만
   승인된 계좌와 최소 instrument set을 사용한다. 계좌는 Ohlryn 전용일 필요가 없다.
   `runtime.orders`는 `disabled`로 둔다. process·order·position·reconciliation
   evidence를 거래소의 읽기 전용 화면과 대조한다.
3. **P2 — 관측 window당 production 주문 한 건. BLOCKED.** safety-control이
   배포되고 runtime을 의도적으로 초기화했으며 실제 automatic circuit breaker
   threshold를 선택했거나 명시적으로 비활성화했고, 운영자가 production 주문
   접근을 승인하기 전에는 진입하지 않는다. instrument 하나, review window 안 주문
   하나로 시작하며 열린 evidence가 있는 동안 size나 frequency를 늘리지 않는다.
4. **P3 — frequency 증가. BLOCKED.** stop condition 없는 완결된 review window가
   여러 번 쌓이고 거래소 fee ledger를 별도로 확보한 뒤에만 frequency를 올린다.
   각 증가는 새로운 운영자 결정이지 이 API가 healthy 값을 냈기 때문에 자동으로
   따라오는 결과가 아니다.

이 repository의 `live.safety_limits`는 경제적 notional·open-position 상한이며
runtime circuit breaker가 아니다. 별도의 persisted safety-control도 그 자체로
P2·P3을 승인하지 않는다.

## Advisory collision evidence

비어 있지 않은 reconciliation evidence와 증가한 unmanaged-order count는 공유 계좌가
Ohlryn 밖에서 바뀌었다는 뜻이다. 검토하고 보존하되 그것만으로 process를 멈추거나
order gate를 닫거나 strategy tick을 막지 않는다. 실제 계좌 state는 거래소가
authoritative source이고, strategy ledger는 Ohlryn-owned fill의 귀속에 대해서만
정본이다. 외부 수량을 전략에 채택하거나 ledger로 거래소 상태를 덮어쓰거나 외부
주문을 cancel·replace·flatten하지 않는다.

이 허용은 주문을 enable하거나 늘릴 권한이 아니다. verified-run, explicit order
enable, credential·account binding, margin/leverage, `max_notional`,
`max_open_positions`, connector failure와 아래 stage gate는 서로 독립적으로 유지된다.

## Stop condition

다음 중 하나라도 참이면 canary review를 멈추고 주문을 열거나 늘리지 않는다.

- 판단에 필요한 section이 `unknown` 또는 `unavailable`이다. `runtime-stale`,
  corrupt·unsupported artifact를 포함한다.
- safety가 `running`·exposure-allowed가 아니거나 아직 review하지 않은 incident를
  이름 붙인다.
- revision이 역행하거나, delta의 `from_revision`이 마지막 수락 revision과 다르거나,
  WebSocket이 끊긴 뒤 새 REST snapshot으로 연속성을 회복하지 못했다.
- refusal·limit-breach count가 늘었다.
- 실제 fee를 거래소 ledger에서 독립적으로 확보하지 못했다.
- review window에 관련된 cost reconcile pending·failed·unavailable·unmatched·orphan
  evidence가 있다.
- account·instrument·size·endpoint·config fingerprint가 승인된 review record와 다르다.

API는 관측 전용이다. 주문을 취소하거나 bot을 멈추거나 position을 평탄화할 수 없다.
stop condition에는 이 server가 아니라 별도로 승인된 운영 control로 대응한다.
collision advisory 자체는 stop condition이 아니다.

## 남길 evidence

각 review window마다 다음을 남긴다.

- 첫 전체 snapshot과 수락한 모든 revision/delta;
- process log와 관련 원장·checkpoint·event-log revision, 그리고 그때 그것들이
  담고 있던 safety 래치 상태;
- 승인된 config와 strategy component fingerprint;
- 거래소 read-only order·position·actual-fee ledger 대조;
- 시작·종료 시각, reviewer, stop-condition 결과, 다음 명시적 gate.

공유하기 전 credential, account id, absolute path, raw venue payload를 제거한다. 0인
counter도 그 section이 `available`일 때만 evidence다. 빠진 evidence는 0이 아니다.

명시적으로 활성화하는 거래 제어 계약은 [Operator commands](operator-controls.md)를 참고하세요.
