# 운영자 명령

Basic 자격 증명이 운영자의 신원이다. 그것을 선언한 서버는 명령을 받고, monitor
Bearer 토큰만 선언한 서버는 읽기 전용으로 남는다. 별도 opt-in 플래그는 두지 않는다 —
기존 UI가 조회에도 같은 Basic 쌍으로 로그인하므로, 로그인하는 모든 배포에서 참이어야
하는 스위치는 틀릴 수만 있다.

인박스는 runtime의 원장(`trades.db`) 안에 있다. 지정할 두 번째 경로가 없으므로
가리킬 곳을 틀릴 수도 없다.

```python
application = LiveApplication(composition, clock=clock)
app = create_app(
    "bot",
    Path("/srv/bot-runtime"),
    observations=application.observations,
    market=application.market,
    basic_username=os.environ["WEB_USERNAME"],
    basic_password=os.environ["WEB_PASSWORD"],
    allowed_origins=["http://localhost:5173"],
    operator_commands=application.operator_command,
)
application.attach(YourHttpService(app))
```

기존 주문 활성화 gate와 safety latch는 그대로 적용된다. 제어 설정이나 `start`는 주문을
활성화하거나 safety halt를 rearm하지 않는다. Runtime JSON 설정은 바뀌지 않는다.

명령을 제출하려면 runtime 원장에 쓸 수 있어야 한다. 그 파일 쓰기 권한 자체가 운영자
권한이다. runner는 기존 runtime 배타 잠금을 잡고 canonical 주문·체결·포지션 상태를
같은 파일에 기록한다. 인박스가 원장 안에 있으므로 다른 runtime의 인박스를 실수로
집어 드는 경로가 없다. `operator_commands`를 넘기지 않으면 인박스는 명령을 기록하지만
주문 명령은 모두 `bot_not_running`으로 거절된다. 호스트 외부로 연결할 때 Basic 자격
증명은 HTTPS나 SSH 터널로 보호한다.

## HTTP 계약

`POST /api/v1/commands`는 유효한 Basic 인증, `application/json`, 최대 16 KiB
본문(`import_capital_baseline`·`import_cost_evidence`는 1 MiB)을 요구한다. 브라우저의 `Origin`이 있으면 명시적으로 허용한 origin과 정확히 일치해야
한다. Origin 없는 인증된 CLI 요청은 가능하다. 유효한 monitor Bearer의 POST는 403이다.
Basic 자격 증명을 선언하지 않은 서버에는 해당 라우트 자체가 없다(404).

```json
{"request_id":"operator-20260913-001","action":"stop"}
```

`request_id`는 ASCII 영문자, 숫자, `_`, `-`로 이루어진 1–128자다. 신규 요청은 202,
같은 ID와 canonical payload의 재요청은 저장된 receipt와 200, 같은 ID의 다른 payload는
409를 반환한다. 알 수 없는 action, 지원하지 않는 필드, 잘못된 숫자·본문은 422다.
HTTP 응답을 잃은 경우를 포함해 같은 작업을 재시도할 때는 같은 ID를 사용해야 한다.

요청은 응답하기 전에, 같은 프로세스에서 실행 중인 봇의 주문 인터페이스로 명령을
실행한다. 돌려받는 receipt가 곧 결과이며, 나중에 실행하겠다는 약속이 아니다. 아무것도
인박스를 읽지 않는다. 인박스는 무엇을 요청했고 어떻게 답했는지의 기록이다. 지금 실행할
수 없는 명령은 지금 거절되며, 이유는 `error.code`에 담긴다.

- `bot_not_running` — 이 API 뒤에 실행 중인 봇이 없거나, 봇이 시작·종료 중이다.
  나중에 보내려고 보관하지 않는다.
- `paused` — 봇이 일시 정지 중이고 명령이 노출을 늘린다(`manual_entry`, `manual_add`,
  `resolve_leverage`). 위험을 줄이는 명령은 실행한다.
- `account_not_reconciled` — 봇의 마지막 계좌 감사가 성공하지 못했고 명령이 노출을
  늘린다. 위험을 줄이는 명령은 실행한다.

receipt가 `queued`로 돌아오면 그 순간 인박스가 바빠 실행하지 못한 것이다. 같은
`request_id`로 같은 요청을 다시 보내면 그때 실행된다. 봇이 시작할 때 아직 queued인 주문성
명령은 그만큼 늦게 보내지 않고 거절(`bot_not_running`)한다.

`GET /api/v1/commands/{request_id}`로 receipt를 조회한다. 필드는 다음과 같다.

- `request_id`, `action`, UTC `accepted_at`, `updated_at`.
- `status`: `queued`, `executing`, `completed`, `rejected`, `uncertain`.
- `result`: null 또는 `outcomes`와 선택적인 `paused`를 가진 객체.
- `error`: null 또는 비밀값을 제거한 공개 설명 `{code, message}`.

각 outcome에는 `client_order_id`, `strategy_id`, `instrument_id`, `status`, nullable
`error`가 있다. 상태는 `planned`, `waiting_for_cancellation`, `submitted`,
`cancel_requested`, `deferred`, `rejected`, `uncertain`이다. Batch의 부분 성공·실패는
개별 outcome에 남는다. `completed`는 봇이 요청을 처리했다는 뜻이며, 거래소의
모든 주문 체결·취소가 끝났다는 뜻이 **아니다**. 증가 주문의 취소 확정을 기다려야 하는
청산은 `waiting_for_cancellation`과 함께 `executing`으로 남고, 시계가 아니라 그 주문의
업데이트(푸시 또는 조회)가 이어서 진행한다. `deferred`는 canonical decrease
admission이 보호 주문 뒤에 청산을 내구성 있게 보관했다는 뜻이다. 이후 거래소 상태는
명령 receipt가 아니라 기존 snapshot과 주문 event stream에서 확인한다.

`GET /api/v1/control/status`는 `enabled`, `runtime_identity`, 저장된 `paused`를 반환한다. heartbeat
필드는 없다 — 명령을 실행하는 프로세스가 이 질문에 답하는 프로세스이므로, 답을
받았다는 것 자체가 그 근거다. Python
소비자는 `ohlryn.application.live.control.read_control_status(runtime_directory)`로
파일을 만들지 않고 같은 상태를 읽을 수 있다. 원장이 없으면 `None`(한 번도 돌지 않은
run이며, "멈춰 있지 않다"와 다른 답이다), 상태가 잘못되었으면 `ValueError`다.

## Action과 소유권

| Action | 필드와 동작 |
| --- | --- |
| `start`, `stop` | 전략 판단 재개·일시 정지. 관측·체결 reconcile·위험을 줄이는 수동 명령은 계속하며 재시작 후에도 상태가 유지된다. 명령을 보낸 요청이 봇 유무와 관계없이 바로 적용한다. 인박스가 바빠 `queued`로 남은 것은 같은 요청을 다시 보내거나 다음 봇 시작 때 적용된다. |
| `safety_halt` | `reason`(공개 가능한 문자열, 500자 이하). runtime 원장에 진입 halt를 latch하고 같은 순간 이 run이 소유한 대기 진입 주문을 취소한다. receipt의 `result.safety`가 기록된 latch다. 봇이 그 디렉터리에서 실행 중이면 `ohlryn live safety halt`가 이것을 보낸다. |
| `safety_rearm` | `incident_id`: 현재 incident와 정확히 같아야 한다. latch를 re-arm하며, 오래된 id는 거부한다(`safety_rearm_refused`). 봇이 실행 중이면 `ohlryn live safety re-arm`이 이것을 보낸다. |
| `manual_entry` | `instrument_id`, `side` (`long`/`short`), 선택적 `strategy_id`, `stake_amount`, `leverage`. Stake 생략 시 선택된 native 전략의 `custom_stake_amount`를 사용한다. 해당 전략이 flat이어야 한다. |
| `manual_add` | `instrument_id`, 양수 `stake_amount`, 선택적 `strategy_id`. 기존 전략 포지션 방향으로 추가한다. |
| `manual_reduce` | `instrument_id`, 코인 수량인 양수 `amount`, 선택적 `strategy_id`. 소유 수량 이상이면 전량 청산한다. 거래소 최소치에 못 미치는 잔량은 주문 수량을 정할 때 decrease admission이 판단한다. |
| `close_position` | `instrument_id`, 선택적 `strategy_id`. 선택된 전략의 소유 수량만 청산한다. |
| `cancel_order` | `client_order_id` 및/또는 `venue_order_id`, 선택적 전략·종목 필터. 두 ID가 있으면 동일 managed 주문을 가리켜야 한다. |
| `cancel_grid_orders` | 선택적 전략·종목 필터. Native managed grid 주문만 취소한다. |
| `cancel_all_orders` | 선택적 전략·종목 필터. 보호 주문을 포함해 설정된 전략의 managed 주문만 취소한다. |
| `close_all_positions` | 선택적 전략·종목 필터. 최초 확정한 managed 전략 포지션 집합을 청산한다. |

수동 주문은 market 주문이다. `stake_amount`는 quote 통화 증거금이며 현재가와 설정된
전략 leverage로 수량을 계산한다. 정수 `leverage` override(1 이상)는 진입 수량을 정하고,
계정이 flat일 때만 변경을 허용하는 내구성 있는 leverage admission을 거쳐 종목에
적용된다. 결과가 `uncertain`인 변경은 `resolve_leverage`로 정리한다. 단일 포지션 작업은 설정된 전략 하나로
전략·종목 선택이 해소되어야 하며, 모호하거나 알 수 없는 대상은 거부한다. 종목은
설정의 canonical instrument 표기를 사용한다. 전역 `*_all_*` 작업은 의도적으로
대상에 해당하는 모든 설정 전략을 포함한다.

청산은 해당 전략의 pending increase를 먼저 취소하고 terminal 주문·체결 projection을
기다린 뒤 남은 전략 소유 수량을 계산한다. 대기 대상의 새 전략 increase는 억제한다.
보호 decrease는 native `StrategyDecreaseAdmission`의 내구성 있는 취소·defer·복구
경로를 사용한다. 계정 전체 venue cancel/flatten API와 외부 포지션은 사용하지 않는다.
수동 명령도 runner limits, 주문 활성화 gate, exposure safety admission을 통과한다.

`stop`은 local stop-loss를 포함한 모든 전략 callback을 정지한다. 거래소 보호 주문과
canonical 주문·체결 reconciliation은 유지하며, 일시 정지 중에 체결된 포지션(정지 직전에 보낸
진입이나 수동 진입)의 거래소 손절 등록도 유지한다. 이때 그 전략의 손절 callback을 한 번 묻는다. 전략이 판단하는 도중에 일시 정지가 들어오면
그 round는 아직 판단을 시작하지 않은 전략을 묻지 않고, 다른 전략의 답 중 노출 증가 주문은 보내지 않으며,
손절·청산 같은 감소 주문은 그대로 보낸다. 전략 callback을 멈추지 않고 exposure를
중단하려면 safety latch를 사용한다. 수동 취소는 전략을 비활성화하지 않으므로 후속 봉
마감이 새 주문을 요구할 수 있다.

모든 명령은 run의 직렬 큐 하나를 거쳐 실행되므로 판단이나 체결 반영과 나란히 돌지
않는다. 그래도 요청 안에서, 실행 중인 작업 하나까지만 기다리고 실행된다.

## 재시작과 불완전한 결과

Runner는 venue 호출 전에 claim과 batch 대상 ID를 기록한다. 프로세스 중단 후 executing
요청을 자동으로 다시 queue에 넣지 않는다. 해당 요청은 `uncertain`이 되며 canonical
주문과 대조할 child ID가 보존된다. 이미 checkpoint된 주문은 기존 coordinator가 같은
결정적 client ID로 복구한다. 주문을 전혀 보내기 전에 중단된 요청도 uncertain으로 남을
수 있다. 재전송이 안전하다고 추정하지 않기 위한 보수적인 결과다.

Uncertain 또는 부분 완료 batch에 새 ID를 자동으로 부여해 재요청하지 않는다. 먼저
child outcome과 canonical 주문을 확인한다. 취소 ACK만으로 취소 완료가 되지 않는다.

Force rebalance와 backtest 실행은 이번 운영자 slice에 포함되지 않는다. 계약 검증은 offline venue와 임시 runtime/control 디렉터리를
사용하며 실제 운영 거래소 호출을 요구하지 않는다.

애플리케이션 addon 라우트는 `from ohlryn.server import require_operator`를 FastAPI dependency로 재사용할 수 있다. `create_app(operator_writes_enabled=True)`는 live command inbox 없이 이 권한을 명시적으로 활성화하며 Basic 자격 증명이 필요하다. Basic 자격 증명을 선언하는 것만으로도 같은 권한이 활성화된다. POST는 JSON이 필요하고 DELETE는 본문이 있을 때만 JSON이 필요하다. 브라우저 origin은 정확히 일치해야 하며 monitor Bearer는 계속 읽기 전용이다.

## 번들 UI 전용 라우트

`create_app(bot_config=...)`은 이 프로젝트가 함께 배포하는 대시보드가 읽는
라우트도 `/api/v1/console` 아래에 붙인다. `/api/v1/` 아래의 다른 것들과 같은 자격
증명 뒤에 있고, `bot_config`를 지정하지 않은 배포에는 아예 없다.

**이것은 공개 API가 아니다.** 그 화면의 뷰다 — `is_running`·`position_side`·
`unrealized_pnl_pct`는 run이 무엇인지가 아니라 대시보드가 무엇을 그려야
하는지를 말한다. `ohlryn.server.console`의 어떤 것도 `ohlryn.server`에서 export하지
않으며, 공개 표면은 `create_app`·`ApiService`·`SnapshotDTO`·`ServedRuntime`·
`require_operator` 다섯 그대로다. 외부 소비자에게 이 경로·필드 이름·값의 안정성을
약속하지 않는다 — 화면이 바뀌면 함께 바뀐다. run 자체는
`/api/v1/snapshot`·`/api/v1/performance`로 읽는다.

## 운영 관측과 이력

`operator.db`와 공개 관측 reader는 더 이상 없다. run은 현재 상태를 메모리에, 로그를
runtime 디렉터리의 `bot.log`(자정마다 교체, 30일 보관, 없으면 `events.jsonl`을 읽음)에,
자본을 거래와 함께 `trades.db`에 둔다. 이것들은 run 안에서 관측 API
(`/api/v1/snapshot`·`/api/v1/performance`)로 읽고, 번들 UI는 위의 console 라우트로
읽는다(`/api/v1/console/logs`는 `limit` 1–5,000, `cursor`, 최소 `level`을 받는다).

## 리스크 관리는 엔진 밖에서

엔진은 계좌 단위 리스크 정책을 실행하지 않습니다. drawdown이 임계값을 넘었다고
run이 진입을 줄이거나 포지션을 닫는 일은 없습니다. 배포에 그런 관리가 필요하면
별도 프로세스가 관측 API를 읽고 위의 명령으로 조치합니다.

주문별 `sizing_leverage`는 coordinator checkpoint와 event에 보존되어, 설정 기본값이
바뀌어도 늦은 fill이 과거 주문의 sizing 근거를 씁니다. 라이브 리스크 서비스가 있던
엔진이 쓴 checkpoint는 주문과 대기 event마다 `risk_scale`·`risk_scale_eligible`을
갖고 있습니다. 이 두 필드는 읽을 때 버리므로 run은 그대로 다시 시작합니다.
