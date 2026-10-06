# 운영자 명령

Basic 자격 증명이 운영자의 신원이다. 그것을 선언한 서버는 명령을 받고, monitor
Bearer 토큰만 선언한 서버는 읽기 전용으로 남는다. 별도 opt-in 플래그는 두지 않는다 —
기존 UI가 조회에도 같은 Basic 쌍으로 로그인하므로, 로그인하는 모든 배포에서 참이어야
하는 스위치는 틀릴 수만 있다.

인박스는 runtime의 원장(`trades.db`) 안에 있다. 지정할 두 번째 경로가 없으므로
가리킬 곳을 틀릴 수도 없다.

```python
application = LiveApplication(composition, clock=clock, control_enabled=True)
app = create_app(
    "bot",
    Path("/srv/bot-runtime"),
    observations=application.observations,
    market=application.market,
    basic_username=os.environ["WEB_USERNAME"],
    basic_password=os.environ["WEB_PASSWORD"],
    allowed_origins=["http://localhost:5173"],
)
application.attach(YourHttpService(app))
```

기존 주문 활성화 gate와 safety latch는 그대로 적용된다. 제어 설정이나 `start`는 주문을
활성화하거나 safety halt를 rearm하지 않는다. Runtime JSON 설정은 바뀌지 않는다.

명령을 제출하려면 runtime 원장에 쓸 수 있어야 한다. 그 파일 쓰기 권한 자체가 운영자
권한이다. runner는 기존 runtime 배타 잠금을 잡고 canonical 주문·체결·포지션 상태를
같은 파일에 기록한다. 인박스가 원장 안에 있으므로 다른 runtime의 인박스를 실수로
집어 드는 경로가 없다. 호스트 외부로 연결할 때 Basic 자격 증명은 HTTPS나 SSH
터널로 보호한다.

## HTTP 계약

`POST /api/v1/commands`는 유효한 Basic 인증, `application/json`, 최대 16 KiB 본문을
요구한다. 브라우저의 `Origin`이 있으면 명시적으로 허용한 origin과 정확히 일치해야
한다. Origin 없는 인증된 CLI 요청은 가능하다. 유효한 monitor Bearer의 POST는 403이다.
Control opt-in이 없으면 해당 라우트 자체가 없다(404).

```json
{"request_id":"operator-20260913-001","action":"stop"}
```

`request_id`는 ASCII 영문자, 숫자, `_`, `-`로 이루어진 1–128자다. 신규 요청은 202,
같은 ID와 canonical payload의 재요청은 저장된 receipt와 200, 같은 ID의 다른 payload는
409를 반환한다. 알 수 없는 action, 지원하지 않는 필드, 잘못된 숫자·본문은 422다.
HTTP 응답을 잃은 경우를 포함해 같은 작업을 재시도할 때는 같은 ID를 사용해야 한다.

요청은 응답하기 전에, 같은 프로세스에서 실행 중인 봇의 주문 인터페이스로 명령을
실행한다. 돌려받는 receipt가 곧 결과이며, 나중에 실행하겠다는 약속이 아니다. tick은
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
청산은 `waiting_for_cancellation`과 함께 `executing`으로 남고, tick이 아니라 그 주문의
업데이트(푸시 또는 조회)가 이어서 진행한다. `deferred`는 canonical decrease
admission이 보호 주문 뒤에 청산을 내구성 있게 보관했다는 뜻이다. 이후 거래소 상태는
명령 receipt가 아니라 기존 snapshot과 주문 event stream에서 확인한다.

`GET /api/v1/control/status`는 `enabled`와 저장된 `paused`를 반환한다. heartbeat
필드는 없다 — 명령을 실행하는 프로세스가 이 질문에 답하는 프로세스이므로, 답을
받았다는 것 자체가 그 근거다. Python
소비자는 `ohlryn.application.live.control.read_control_status(runtime_directory)`로
파일을 만들지 않고 같은 상태를 읽을 수 있다. 원장이 없으면 `None`(한 번도 돌지 않은
run이며, "멈춰 있지 않다"와 다른 답이다), 상태가 잘못되었으면 `ValueError`다.

## Action과 소유권

| Action | 필드와 동작 |
| --- | --- |
| `start`, `stop` | 전략 tick 재개·일시 정지. 관측·체결 reconcile·위험을 줄이는 수동 명령은 계속하며 재시작 후에도 상태가 유지된다. 명령을 보낸 요청이 봇 유무와 관계없이 바로 적용한다. 인박스가 바빠 `queued`로 남은 것은 같은 요청을 다시 보내거나 다음 봇 시작 때 적용된다. |
| `manual_entry` | `instrument_id`, `side` (`long`/`short`), 선택적 `strategy_id`, `stake_amount`, `leverage`. Stake 생략 시 선택된 native 전략의 `custom_stake_amount`를 사용한다. 해당 전략이 flat이어야 한다. |
| `manual_add` | `instrument_id`, 양수 `stake_amount`, 선택적 `strategy_id`. 기존 전략 포지션 방향으로 추가한다. |
| `manual_reduce` | `instrument_id`, 코인 수량인 양수 `amount`, 선택적 `strategy_id`. 소유 수량의 99.9% 이상이면 전량 청산한다. |
| `close_position` | `instrument_id`, 선택적 `strategy_id`. 선택된 전략의 소유 수량만 청산한다. |
| `cancel_order` | `client_order_id` 및/또는 `venue_order_id`, 선택적 전략·종목 필터. 두 ID가 있으면 동일 managed 주문을 가리켜야 한다. |
| `cancel_grid_orders` | 선택적 전략·종목 필터. Native managed grid 주문만 취소한다. |
| `cancel_all_orders` | 선택적 전략·종목 필터. 보호 주문을 포함해 설정된 전략의 managed 주문만 취소한다. |
| `close_all_positions` | 선택적 전략·종목 필터. 최초 확정한 managed 전략 포지션 집합을 청산한다. |

수동 주문은 market 주문이다. `stake_amount`는 quote 통화 증거금이며 현재가와 설정된
전략 leverage로 수량을 계산한다. 설정과 다른 leverage override는 명시적으로 거부한다.
공유 계정의 leverage 변경은 이번 범위 밖이다. 단일 포지션 작업은 설정된 전략 하나로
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
그 tick은 아직 묻지 않은 전략을 더 묻지 않고, 이미 받은 답 중 노출 증가 주문은 보내지 않으며,
손절·청산 같은 감소 주문은 그대로 보낸다. 전략 callback을 멈추지 않고 exposure를
중단하려면 safety latch를 사용한다. 수동 취소는 전략을 비활성화하지 않으므로 후속 전략
tick이 새 주문을 요구할 수 있다.

## 재시작과 불완전한 결과

Runner는 venue 호출 전에 claim과 batch 대상 ID를 기록한다. 프로세스 중단 후 executing
요청을 자동으로 다시 queue에 넣지 않는다. 해당 요청은 `uncertain`이 되며 canonical
주문과 대조할 child ID가 보존된다. 이미 checkpoint된 주문은 기존 coordinator가 같은
결정적 client ID로 복구한다. 주문을 전혀 보내기 전에 중단된 요청도 uncertain으로 남을
수 있다. 재전송이 안전하다고 추정하지 않기 위한 보수적인 결과다.

Uncertain 또는 부분 완료 batch에 새 ID를 자동으로 부여해 재요청하지 않는다. 먼저
child outcome과 canonical 주문을 확인한다. 취소 ACK만으로 취소 완료가 되지 않는다.

Force rebalance와 backtest 실행은 이번 운영자 slice에 포함되지 않는다. Leverage 변경은
명시적인 호환성 gap이다. 계약 검증은 offline venue와 임시 runtime/control 디렉터리를
사용하며 실제 운영 거래소 호출을 요구하지 않는다.

애플리케이션 addon 라우트는 `from ohlryn.server import require_operator`를 FastAPI dependency로 재사용할 수 있다. `create_app(operator_writes_enabled=True)`는 live command inbox 없이 이 권한을 명시적으로 활성화하며 Basic 자격 증명이 필요하다. Control-directory opt-in도 같은 권한을 활성화한다. POST는 JSON이 필요하고 DELETE는 본문이 있을 때만 JSON이 필요하다. 브라우저 origin은 정확히 일치해야 하며 monitor Bearer는 계속 읽기 전용이다.

## 번들 UI 전용 라우트

`create_app(bot_config=...)`은 이 프로젝트가 함께 배포하는 대시보드가 읽는
라우트도 `/api/v1/console` 아래에 붙인다. `/api/v1/` 아래의 다른 것들과 같은 자격
증명 뒤에 있고, `bot_config`를 지정하지 않은 배포에는 아예 없다.

**이것은 공개 API가 아니다.** 그 화면의 뷰다 — `is_running`·`position_side`·
`unrealized_pnl_pct`는 run이 무엇인지가 아니라 대시보드가 무엇을 그려야
하는지를 말한다. `ohlryn.server.console`의 어떤 것도 `ohlryn.server`에서 export하지
않으며, 공개 표면은 `create_app`·`SnapshotDTO`·`ServedRuntime`·
`require_operator` 넷 그대로다. 외부 소비자에게 이 경로·필드 이름·값의 안정성을
약속하지 않는다 — 화면이 바뀌면 함께 바뀐다. run 자체는
`/api/v1/snapshot`·`/api/v1/performance`로 읽는다.

## 운영 관측과 이력

Runner는 runtime 단일 writer lock을 보유한 동안 `operator.db`에 관측과 Python
로그를 기록합니다. Observer는 파일을 만들거나 거래소에 연결하지 않고 공개 async
reader로 읽습니다.

```python
from ohlryn.application.live.operator_observation import OperatorObservationReader

reader = OperatorObservationReader(runtime_directory)
current = await reader.read()
history = await reader.read_history(
    strategy_id="momentum", instrument_id="BTC/USDT:USDT", timeframe="1h",
    since=utc_datetime, limit=0,
)
logs = await reader.read_logs(limit=500, level="ERROR")
costs = await reader.read_costs(limit=200)
```

모든 메서드는 `ObservationValue[dict]`를 반환합니다.

현재 관측에는 실제 전략 인스턴스의 동적·상속 charts와 종목별 분석 보유 여부
(`analyzed`)가 포함됩니다. override로 거래하는 종목만 자기 charts를 싣고 그것을
우선합니다. analyzed 행은 요청할 때 읽습니다. 행은 명시된
`as_of`에 닫힌 캔들만 포함하며 비유한 값은 null입니다. `read_history`는
`strategy_id`, `instrument_id`, `timeframe`을 지정하고 UTC datetime의 `since`를
포함, `before`를 제외합니다. `limit=0`은 보존된 전체 이력입니다. 페이지의 `as_of`를
유지하고 ISO `next_cursor`를 다음 `before`로 전달하면 동일 봉 수정에도 같은
관측 시점을 유지합니다. 현재 프로세스와 관측 발행 자체의 3 tick 지연을 각각
검사하며, 프로세스 근거가 없거나 손상되면 최신값으로 인증하지 않습니다.
과거 이력은 프로세스 freshness와 독립적으로 읽을 수 있습니다.

selection은 실제 ranking 후보·선택 방향·보유 포지션을 구분합니다.
`cross_sectional` capability와 동적 유니버스 여부는 별개이며 선택 시각을 리밸런싱
완료 시각으로 추정하지 않습니다. streams는 실제 등록·활성·대기·실패·예상·누락
구독을 발행하고 실패 원문은 제거합니다. 실제 risk service가 없으면 disabled입니다.

로그는 최근 50,000건을 보존하고 명시된 자격증명 값, Authorization 및 credential
필드를 마스킹합니다. `cursor=None`은 최신 구간, 문자열 cursor는 이후 순방향입니다.
`next_cursor`는 단조 증가 record ID이며 byte offset이 아닙니다. 보존 범위를 지나친
cursor는 `truncated`로 알립니다. level은 최소 심각도여서 ERROR에 CRITICAL도
포함합니다. 로그 limit은 최대 5,000, 비용은 최대 1,000입니다. 저장 실패는 원문을
출력하거나 거래를 멈추지 않고 dropped_records로 집계합니다.

capital의 account는 monitor에 보존된 `baseline_at`, `baseline_equity`와 현재 잔고를
사용합니다. 전략 sizing capital은 `basis_at`(따라가는 지갑 잔고를 마지막으로 반영한 시각)과
`source=account_wallet_times_weight`를 별도로 명시하므로 더 긴 거래 이력의
초기 자본으로 사용하지 않습니다. 비용은 canonical trade ledger의 commission 상태를
보존하고 funding 이력의 완전성이 인증되기 전에는 null을 반환합니다.
`observed_funding`은 기록된 값 자체이며 완전성을 뜻하지 않습니다. 이 조회는 누락된
재무 근거를 복구하거나 import하지 않습니다.

## 실제 RiskManager 정책 주입

`LiveApplication(..., risk_service=service)`는 공개
`ohlryn.application.live.risk.LiveRiskService`를 받습니다. 정책 입력에는 detached
canonical trades, 전략 자본 기준과 계좌 관측 시각이 포함됩니다. 소비자가 소유한
참조 정책을 그대로 실행하며 live 거래를 참조 백테스트 자료로 바꾸지 않습니다.

`entry_scale`은 거래소 수량 정규화 전에 일반 자동 진입에만 적용합니다. 수동
진입·추가, 자동 증액과 grid의 기존 정책 범위는 유지합니다. 정책 실패·누락·비정상
응답은 일반 자동 진입을 거부하지만 감소는 허용합니다. 기본 정책은 없으며,
새 진입 차단만으로 기존 resting 주문을 취소하지 않습니다.

`should_close`는 이후 정책 조회 실패와 독립적인 durable `cb_close` 의도를 남깁니다.
소유 증액 주문의 취소·terminal fill 반영을 기다린 후 실제 잔량을 보호 주문 감소
admission으로 청산합니다. 진행 중 청산의 추가 증액 차단은 재시작해도 유지합니다.
주문별 목표 ID는 전송 전에 저장하며 전송 후 coordinator 근거를 잃으면 uncertain으로
표시하고 자동 재전송하지 않습니다. terminal 주문 뒤 잔량은
`terminal_with_residual`로 명시하며 별도의 운영자 명령으로 해소할 수 있습니다.

주문별 sizing_leverage/risk_scale/risk_scale_eligible는 checkpoint와 event에 보존되어
늦은 fill에도 과거 주문의 sizing 근거를 사용합니다. trade의 risk_scale과 주문별
order_risk_scales를 기록하며, 과거 checkpoint의 누락 필드는 기존 기본값을 유지합니다.
