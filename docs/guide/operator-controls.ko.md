---
title: "운영자 명령"
section: "실거래와 운영"
purpose: "상태를 읽는 작업과 실행을 변경하는 명령의 차이를 확인합니다."
---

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
  `resolve_leverage`, `resume_portfolio`). 위험을 줄이는 명령은 실행한다.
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
| `manual_entry` | `instrument_id`, `side` (`long`/`short`), 선택적 `strategy_id`, `stake_amount`, `leverage`. Stake 생략 시 선택된 native 전략의 `custom_stake_amount`를 사용한다. 해당 전략이 flat이어야 한다. 운영자 자신의 주문(`strategy_id: "manual"`)은 `amount`, `order_type`/`price`, `exits`도 받는다. 수동 보유분 절 참조. |
| `manual_add` | `instrument_id`, 양수 `stake_amount`, 선택적 `strategy_id`. 기존 전략 포지션 방향으로 추가한다. |
| `manual_reduce` | `instrument_id`, 코인 수량인 양수 `amount`, 선택적 `strategy_id`. 소유 수량 이상이면 전량 청산한다. 거래소 최소치에 못 미치는 잔량은 주문 수량을 정할 때 decrease admission이 판단한다. |
| `close_position` | `instrument_id`, 선택적 `strategy_id`. 선택된 전략의 소유 수량만 청산한다. |
| `cancel_order` | `client_order_id` 및/또는 `venue_order_id`, 선택적 전략·종목 필터. 두 ID가 있으면 동일 managed 주문을 가리켜야 한다. |
| `cancel_grid_orders` | 선택적 전략·종목 필터. Native managed grid 주문만 취소한다. |
| `cancel_all_orders` | 선택적 전략·종목 필터. 보호 주문을 포함해 설정된 전략의 managed 주문만 취소한다. |
| `close_all_positions` | 선택적 전략·종목 필터. 최초 확정한 managed 전략 포지션 집합을 청산한다. `strategy_id`가 없으면 운영자 자신의 보유분(아래)은 건드리지 않고, `strategy_id: "manual"`이면 그 보유분을 청산한다. |
| `adopt_residual` | `instrument_id`, `side` (`long`/`short`), 양수 `amount`, 선택적 `strategy_id`. 설명되지 않는 계좌 차이를 운영자 자신의 보유분으로 -- 전략을 지정하면 그 전략의 보유로 -- 기록한다. 주문은 보내지 않는다. 아래 수동 보유분 절 참조. |
| `release_manual` | `instrument_id`. 그 종목의 운영자 보유분 기록을 지운다. 주문은 보내지 않는다. |
| `restate_split` | `instrument_id`, `ratio`(기존 1주당 새 주식 수: `2`, `0.1` 또는 `"1/10"`), 양수 `expected_venue_amount`. 계좌에 이미 반영된 분할에 맞춰 그 종목의 모든 보유를 고쳐 쓴다. 주문은 보내지 않는다. 아래 분할 절 참조. |
| `manual_exit_set` | `instrument_id`, `role`(`tp`/`sl`), `kind`(`limit`/`market`), `price`, 선택적 `size`((0, 1] 비율, 생략하면 보유 전체)와 `exit_id`(그 단계를 옮기거나 크기를 바꿈). 운영자 보유분의 청산 단계다. |
| `manual_exit_remove` | `instrument_id`, `exit_id`. 청산 단계를 지우고 그 주문을 취소한다. |
| `manual_watch` | `instrument_id`, `watch`(boolean). 수동 거래 화면의 연결별 관심 종목에 넣거나 뺀다. 주문은 보내지 않는다. |
| `block_entries` | `scope`(`bot`/`instrument`/`strategy`), `target`(`bot`은 없음), 선택적 `starts_at`, `ends_at` 또는 `duration_seconds`, `cancel_pending`(기본 true), `include_operator`(기본 false), `reason`. 기간 동안 새 진입을 막는다. 진입 금지 절 참조. |
| `lift_entry_block` | `block_id`, 선택적 `reason`. 금지를 지금 끝내거나, 시작 전이면 취소한다. |
| `resume_portfolio` | `strategy_id`. 그 포트폴리오 전략의 멈춘 target -- 중단됐거나 다음 세션으로 이월된 -- 을 전략 보유 기준으로 다시 계획하고 지정가 단계를 처음부터 시작한다. 재개한 target은 시작 구간이 지나도 완료될 때까지 세션마다 이월한다. `strategy_missing_or_ambiguous`, `portfolio_not_configured`(포트폴리오 전략이 아님), `portfolio_not_started`, `portfolio_complete`, `portfolio_not_stopped`, `portfolio_orders_pending`으로 거절하며, 다른 증가 명령처럼 일시 정지 중이나 계좌 대조 전에도 거절한다. [포트폴리오 리밸런싱](../portfolio-rebalance.md) 참조. |

전략 수동 주문은 market 주문이다. `stake_amount`는 quote 통화 증거금이며 현재가와 설정된
전략 leverage로 수량을 계산한다. 전략 수동 주문은 다른 레버리지를 고르지 못한다. 종목에 묶인
값(레버리지 기록, 없으면 전략 선언값)과 다른 `leverage`는 `leverage_fixed_by_strategy`로
거절하고 같은 값은 받는다. `limit` 주문은 `limit_requires_manual_owner`, `amount`는
`amount_requires_manual_owner`로 거절한다. 둘 다 운영자 보유분에만 쓴다. 이 주문에는
`operator_*` 태그가 붙고, 콘솔은 그것으로 열거나 닫은 거래를 Signal이 아닌 Operator로
표시한다(`entry_origin`/`exit_origin`). 단일 포지션 작업은 설정된 전략 하나로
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

## 수동 보유분

운영자가 어느 전략과도 무관하게 자기 몫으로 들고 있는 포지션은 예약 owner `manual` 아래에
기록한다. 어떤 전략 신호도 이것을 열거나 늘리거나 줄이거나 닫지 않으며, 콘솔의 전략
포지션·거래 이력·성과에서도 빠진다. 설정은 id가 `manual`인 전략을 선언할 수 없다.

그래서 수동 주문은 두 종류이고 서로 섞이지 않는다.

- **전략 수동 주문** -- 전략을 지정한 `manual_entry`, `manual_add`, `manual_reduce`,
  `close_position` -- 은 그 전략의 포지션이 되고, 이후 그 전략의 신호가 관리한다. 위와 같이
  stake로, 전략의 레버리지로 수량을 정한다.
- **운영자 자신의 주문** -- 같은 action에 `strategy_id: "manual"` -- 은 주문의 client id로
  수동 보유분에 귀속된다. 수량은 `amount`(기초 자산 수량)나 `stake_amount`로 정한다. 다른
  주문과 같은 관문을 지난다: 일시 정지, 계좌 대조, safety latch, order enable, 거래소 최소치.
  전략의 `max_open_positions`와 `max_notional`은 그 전략의 한도이므로 여기에는 적용되지
  않는다. `strategy_id` 없는 `cancel_all_orders`는 `close_all_positions`가 보유분을 남기듯
  이 주문을 남긴다.

### 운영자 주문이 거래할 수 있는 것

이 run의 전략이 거래하는 종목만이 아니라, 거래소가 거래 중으로 올렸고 계좌 통화(전략 계약들의
정산 통화)로 정산하는 perpetual이면 어느 것이든 된다(아니면 `instrument_unknown_to_venue`,
`instrument_not_tradable`, `instrument_settles_in_another_currency`). 새 종목의 첫 주문이
거래소 alias와 계정의 마진 모드를 묶고 그것을 기억하므로, 재시작하면 보유분을 복구하기 전에
다시 묶는다.

`order_type: "limit"`과 `price`를 주면 체결되거나 `cancel_order`로 거둘 때까지 GTC 지정가로
걸린다. 기본은 시장가다. 보유분과 같은 방향의 진입은 추가가 되고, 반대 방향은
`opposite_to_manual_holding`으로 거절한다(줄이거나 청산한다).

레버리지는 그 종목에 기대는 쪽을 따르며 한 곳에서 정한다.

| 종목이 | 레버리지 | 다른 `leverage` |
| --- | --- | --- |
| 전략이 선언한 종목(flat이어도, 동적 universe 포함) | 전략의 값 | `leverage_fixed_by_strategy` |
| manual이 보유하거나 주문 중인 종목 | 그 보유분의 값 | `leverage_fixed_by_manual_holding` |
| 둘 다 아님 | 요청한 값. 계좌가 그 종목에서 flat일 때 설정 | 생략하면 `leverage_required` |

복구한 manual 보유분의 레버리지가 같은 종목을 선언한 전략과 다르면 run은 시작을 거부한다.
실행 중 동적 universe가 그런 종목을 고르면 오류로 알리고 manual 값을 유지한다. 그 전략의
증가 주문은 leverage admission이 거절한다.

### 청산 단계

manual 보유분마다 청산 단계를 둔다: 익절(`tp`)이나 손절(`sl`), 가격, 보유 전체(Full) 또는
고정 비율. 익절은 걸어 두는 `limit`이거나 트리거에서 나가는 `market`이고, 손절은 항상 stop
market이다(`stop_loss_is_stop_market`). `manual_exit_set`으로 두거나 진입의 `exits`(
`{role, kind, price, size?}` 목록, `size`는 진입 체결량의 비율)로 붙인다. 붙인 단계는 체결된
만큼으로 만들어지고, Full 단계는 그쪽의 기존 Full을 바꾼다. 거절 코드:
`exit_on_the_wrong_side`(익절은 진입가에서 유리한 쪽, 손절은 불리한 쪽), `exit_would_fire_now`
(마크 기준 바로 발동), `full_level_exists`, `exits_exceed_holding`, `exit_not_found`,
`invalid_size`, `manual_not_held`. `exits`를 실은 전략 주문은 `exits_require_manual_owner`로
거절한다.

run은 거래소 주문을 단계에 맞춰 유지한다.

- 쪽마다 고정 단계가 진입가에 가까운 것부터 수량을 갖고, 보유가 줄면 진입가에서 먼 것부터
  줄인다. Full 단계는 남은 수량을 덮고, 남은 게 없으면 내지 않는다.
- 고정 단계는 주문이 체결된 만큼 소진된다. 아직 닫지 않은 수량만 덮고 다 닫으면 지워진다. Full
  단계는 소진할 수량이 없어 보유가 남아 있는 동안 유지된다. 진입에 붙은 단계는 만들어진 뒤 진입이 더 체결된
  만큼만 커지므로, 이미 닫은 몫이 되살아나지 않는다.
- 주문은 reduce-only다. 단, 같은 종목에서 전략이 반대 방향을 들고 있으면 익절과 손절을 manual
  수량만큼의 일반 주문으로 내고(콘솔은 "plain, not reduce-only"로 표시), 그 수량이 바뀌는 즉시
  내리며, 전략이 flat이 되거나 같은 방향이 되면 다시 reduce-only로 낸다.
- **그 종목에서 받아들인 위험.** 거래소는 일반 주문을 상쇄하지 않고, 한쪽이 체결돼도 다른 쪽을
  취소하지 않는다. 보유 전체의 익절과 손절이 함께 걸리면 합이 보유의 두 배다. 한쪽이 체결되면
  run이 그 체결을 받는 즉시 다른 쪽을 내린다. 그 순간 run이 꺼져 있거나 거래소와 끊겨 있으면 남은
  쪽이 거래소에 그대로 있고, 발동하면 어느 원장에도 없는 포지션을 연다. run이 다시 시작하거나 주문
  스트림이 재연결될 때 하는 전체 대조가 그 포지션을 설명 안 되는 차이로 잡고, 등록하거나 닫을
  때까지 그 종목의 새 전략 진입을 막는다. 체결 뒤 일반 손절을 바꿔 걸 때는 옛 주문을 먼저
  내리므로 손절이 없는 짧은 공백이 생긴다.
- 옛 주문과 새 주문이 모두 reduce-only stop인 교체는 새 주문을 먼저 걸어 보호 공백이 없게 하고,
  그 밖의 교체는 옛 주문을 먼저 취소한다.
- 거래소가 거절한 단계는 내용이 바뀔 때까지 다시 내지 않고 거절 사유를 단계에 보인다. 거래소가
  거절했거나 거래소 최소 수량보다 작은 손절은 그만큼 보유분에 손절이 없으므로 상태 알림도 한 번
  보낸다. 거래소의 조건부 주문 개수 한도와 최소 주문 금액은 미리 검사하지 않는다.
- 트리거는 Binance·Bybit 모두 거래소 Last 가격이다.
- 보유분이 닫히면 단계도 함께 지워, 그 종목의 다음 보유분이 옛 손절을 물려받지 않는다.

### 손절 리스크 이력

manual 보유분의 수량이나 손절이 바뀔 때마다 `trades.db`의 `manual_risk_events`에 한 줄을
덧붙이고 고쳐 쓰지 않는다. 그 시점의 손절들, 모두 발동했을 때의 위험(`Σ (진입가 − 손절가) ×
방향 × 수량`, 음수는 잠긴 이익), 그때 읽은 계좌의 자본·평가금 대비 비율, 덮는 비율, 원인(대시보드,
거래소 앱, 등록, 청산 체결, 해제)이 들어간다. 콘솔은 포지션별로
(`/api/v1/console/manual/risk?position_id=`) 읽고, 닫힌 보유분은 그동안의 최대 위험과 함께
나열한다(`/manual/history`).

### 계좌가 들고 있어야 할 수량

계좌가 들고 있어야 할 기대 수량은 전략 합계 **더하기** 수동 보유분이다. 거래소 포지션이 이와
맞으면 대조 일치로 보므로 진입을 보류하지도, 불일치 알림을 보내지도 않는다. 남는 것은 설명되지
않는 차이 `venue − strategies − manual`이고, 이것은 지금과 똑같이 다룬다.

**Ohlryn 밖에서 낸 주문의 체결은 저절로 manual이 된다.** 감사가 설명되지 않는 차이를 찾으면
run은 그 종목이 마지막으로 일치했던 때(5분 여유, 최대 7일)부터 계좌의 주문 이력을 읽는다.
Ohlryn run이 낸 주문(그 client id), 거래소가 스스로 낸 주문 -- Binance(`autoclose-`,
`adl_autoclose`, `settlement_autoclose-`, 유형 `LIQUIDATION`)와 Bybit(`createType`)가 문서로
밝힌 강제청산·자동 디레버리징·상장폐지 정산 -- 과 이 run이 이미 아는 주문은 뺀다. Binance
조건부 주문이 발동하면 거래소 client id로 별도 주문이 나가는데, 이력은 그 부모(algo 주문의
`actualOrderId`)를 붙이고 부모를 Ohlryn이 냈으면 그것도 뺀다. 기록하기 전에는 그 종목에 걸어 둔
이 run의 손절·익절을 하나씩 거래소에 물어, 트리거를 기다리는 상태가 아니면 아직 원장에 들어오지 않은
그 체결이 차이일 수 있으므로 기록하지 않는다. 거래소 응답이 누가 낸 체결인지
말하지 못하면 -- 주문 조회가 실패해 체결로 다시 만든 주문, 발동 부모를 다 읽지 못한 주문 --
아무것도 기록하지 않는다. 남은 체결의
합이 차이와 정확히 같을 때만 기록하며, 각각 `external:<거래소 주문 id>`로 기록하므로 같은 체결을
두 번 기록하지 않는다. 같은 차이는 한 번만 읽고, 원장에 체결이 들어온 뒤 30초 안에는 읽지
않는다. 같은 계좌의 다른 자동매매 주문도 같은 방식으로 기록된다: Ohlryn도 거래소도 내지 않은
것은 운영자의 몫이다. 이력으로 정확히 설명되지 않는 차이는 차이로 남는다.

`adopt_residual`은 증명할 체결이 없는 차이를 운영자가 자기 것으로 알아볼 때 쓰는 대체 경로다.
compare-and-set이다: 명령은 화면이 보여 준 부호 있는 차이(`side`와 `amount`)를 싣고, 봇은
계좌를 다시 읽어 다르면 거절한다. 거절 코드는 다음과 같다.

- `residual_changed` — 차이가 보낸 값과 더 이상 같지 않다.
- `no_unexplained_difference` — 계좌와 원장이 일치한다.
- `orders_unresolved` — 봇은 계좌를 읽기 전에 그 종목의 열린 주문을 모두 거래소에 물어, 아직
  도착하지 않은 체결이 운영자 몫으로 기록되지 않고 그 전략에 반영되게 한다. 거래소가 찾지 못한
  주문이 있으면 등록을 거절한다.
- `orders_in_flight` / `fill_just_landed` — 그 종목의 시장가 주문이 아직 정리되지 않았거나,
  체결을 기록하는 중이거나, 최근 30초 안에 체결이 들어왔다. 그 차이는 거래소가 아직 보고하지
  않은 전략 체결일 수 있으니 잠시 뒤 다시 시도한다.
- `instrument_not_traded_by_this_run` — 이 run의 어떤 전략도, manual도 그 종목을 거래하지
  않는다.

`strategy_id`를 지정하면 그 차이를 그 전략의 보유로 기록한다: 운영자가 그 전략을 위해
손으로 진입한 것이며, 전략은 이를 보유로 보고 계획한다. 멈춘 포트폴리오 target을 손으로
마칠 때 다음 재개나 주기가 같은 수량을 다시 사지 않게 하는 경로다. 전략이 그 종목을
거래해야 한다(`strategy_missing_or_ambiguous`, `instrument_not_traded_by_strategy`).
run이 계좌 이력으로 이미 운영자 몫으로 기록한 체결은 운영자가 먼저 `release_manual`로 해제해야 한다.
그러면 다시 설명되지 않는 차이가 되어 전략에 등록할 수 있다.

성공하면 그 종목을 바로 대조하고, 이후에 새로 생긴 차이는 다시 불일치가 된다.
`release_manual`은 그 반대로 주문 없이 보유분 기록만 지운다(보유분이 없으면
`manual_not_held`, 그 종목의 수동 주문이 열려 있으면 `manual_orders_pending`). 계좌가 그
수량을 아직 들고 있으면 다음 감사가 다시 불일치로 보고한다. 등록·해제, 밖에서 낸 체결의 기록,
수동 주문 체결은 정보성 알림으로 보낸다.

### 분할

분할은 체결이 아니다. 분할 다음 날 계좌는 새 주식 수를, 장부는 옛 주식 수를 들고 있고, 그
종목을 보유한 모든 전략이 이 불일치에서 멈춘다 — 포트폴리오 target은 매분 재시도만 하고
새 계획을 세우지 못한다. 주식 venue에서는 불일치 알림이 그 모양에 맞는 비율과 이를 해소할
`restate_split`을 함께 알려 준다. `adopt_residual`로 차이를 등록하면 오늘 가격의 체결로
기록돼 원가와 손익이 틀어진다.

`restate_split`은 그 종목의 모든 소유자(각 전략과 운영자)의 보유를 분할 후 단위로 고쳐 쓴다.
수량은 비율을 곱하고, 가격(평균가·진입가·손절·익절, 보유를 이루는 체결)은 비율로 나누며,
지불·실현 금액은 그대로 둔다. 그 보유를 세는 포트폴리오 target도 같은 트랜잭션에서 함께
고쳐 써서, 완료된 리밸런싱이 바뀐 것으로 읽히지 않는다. 비교 후 쓰기다. 계좌를 다시 읽어
정확히 장부 × 비율일 때(`account_is_not_this_split` — 단주 현금정산 잔량은 반올림하지 않고
거절한다), 그리고 정확히 `expected_venue_amount`일 때(`venue_amount_changed`)만 실행한다.
그 종목의 주문이 열려 있으면(`orders_pending`), 운영자 청산 레벨이 걸려 있으면
(`manual_exits_set` — 가격이 옛 단위이므로 지우고 다시 건다), 체결이 반영 중이면, 보유가
없으면(`nothing_held`) 거절한다. 실행된 뒤 다시 보내면 계좌가 이미 일치해 거절되므로 두 번
적용되지 않는다. 아무것도 묻지 않고 보유를 고쳐 쓰지 않는다.

## 진입 금지

`block_entries`는 기간 동안 새 진입을 막는다: 봇 전체, 한 종목(그 종목의 모든 전략), 한
전략(그 전략의 모든 종목). 금지 중에는 진입·추가하려는 전략 신호를 보내지 않으며, 봉마다 한
번만 판단하므로 그 신호는 금지 뒤로 미뤄지지 않고 건너뛴다. 감소·청산·손절·익절은 계속한다.
`cancel_pending`이면 금지가 시작될 때 덮는 대기 진입 주문을 한 번 취소한다. 운영자 진입 --
전략 수동 주문이나 manual owner의 주문 -- 은 `include_operator`일 때만 막는다
(`entry_blocked`). 전략 범위 금지는 manual owner를 덮지 않는다.

금지는 `trades.db`(`entry_blocks`)에 남고 지우지 않으므로 재시작해도 유지되고, 언제 왜
풀렸는지와 함께 이력에 남는다. 설정·해제는 정보성 알림으로 보낸다. 거절 코드:
`invalid_block_target`, `block_already_over`(끝이 시작보다 늦지 않음), `block_not_found`,
`block_not_in_force`(이미 끝난 것을 해제).

## 신호 상태

전략·종목마다 운영자 문서의 `strategies[].instruments[].signal`에 마지막 닫힌 봉이 무엇을
결정했고 어떻게 됐는지를 싣는다: 결정(`long`, `short`, 없음), 주문 장부에서 읽은 결과
(`filled`, `working`, `rejected`, `expired`, `already_in_position`, `no_order`, `not_sent`,
`none`, 또는 runner가 보류한 사유와 함께 `held` -- `entry_block`, `position_mismatch`,
`account_not_reconciled`, `unowned_conditional_order`, `operator_close_in_progress`,
`paused`, `safety_limit`, `order_gate`), 가격이 있는 대기 진입은 계획(방향·가격·주문 유형·유효
시각), 다음 결정 시각. 재시작 뒤에는 복원하지 않으므로 다음 봉이 닫힐 때까지 `unknown`이다.

## 콘솔의 수동 거래 화면

번들 콘솔은 연결마다 수동 거래 화면(`/manual/:connectionId`)을 둔다: 계좌와 수동 보유분,
거래소 perpetual 검색과 관심 종목(`manual_watch`, 연결별 저장), 보유분·단계·대기 주문을 그린
임의 종목 차트, 주문 패널(지정가·시장가, 코인 또는 USDT 수량, 위 표가 정하는 레버리지, 청산
단계, 쓰는 증거금, 추정 청산가, 손절 리스크), 그리고 포지션·대기 주문·리스크 이력이 있는 닫힌
포지션·확인이 필요한 차이 탭. 새 주문과 등록은 확인을 받고, 걸린 주문이나 단계를 끌어 옮기면
바로 반영하고 되돌리기를 준다. 읽는 곳은 `/api/v1/console/manual`, `/manual/instruments`,
`/manual/quote`, `/manual/candles`, `/manual/risk`, `/manual/history`, `/manual/chart/fills`,
`/entry_blocks`(아래 화면
전용 라우트)이고, 어떤 전략도 스트림으로 받지 않는 종목의 가격·마크·펀딩·캔들은 화면이 물을
때만 REST로 읽는다. 봇 화면은 신호 상태, 전략의 운영자 주문, 진입 금지, 거래별 Origin을
보인다. 공개 `/api/v1/snapshot`은 수동 보유분을 전략 옆의 owner `manual`로 보여 준다.

주문 패널에서 TP / SL을 켜고 진입가·수량·SL 가격을 입력하면 주문 전부터 SL 도달 시 예상
손실액(계좌 통화), 잔고 대비 비율, 평가자산(잔고 + 미실현 손익) 대비 비율을 각각 보여 준다.
입력을 바꾸면 즉시 갱신되고 주문 확인 단계에도 유지된다. 부분 SL이면 덮는 진입 수량의
비율과 해당 수량만의 손실을 표시한다. 가격·수량이 없으면 계산을 기다리고, 잔고·평가자산이
없거나 양수가 아니면 해당 비율을 `—`로 표시한다. 수수료·슬리피지는 추정에 포함하지 않는다.

차트 상단의 **Limit / TP / SL**에서 TP 또는 SL을 고른 뒤 가격을 찍으면 수량 창이 열린다.
평소 차트 클릭은 설정을 만들지 않는다. 도구를 명시적으로 고른 뒤 한 번만 가격을 지정하며,
지정 후·Esc·도구 재클릭·종목 전환으로 해제된다. 창에는 적용 대상(현재 보유분 또는 신규 진입),
가격, 비율 또는 기초자산 수량이 표시된다.
SL은 Full이 기본이고 일부 수량으로 바꿀 수 있다. TP는 수량 입력이 기본이며 비율이나 실제
수량을 직접 정해야 한다. Full TP 선택도 가능하다. 확인 전이나 취소했을 때는 요청하지 않는다.

- 수동 보유분이 있으면 차트 TP/SL은 그 보유분을 대상으로 `manual_exit_set`을 보낸다.
  같은 종류의 Full 단계가 있으면 그 ID를 갱신한다. 고정 부분 단계는 유지하며 Full은 남은
  수량을 덮는다. 수량 합과 즉시 발동 가격은 저장 직전 최신 관측값으로 검사한다. 요청 수락은
  거래소 등록 완료와 구별하며 **Positions**의 단계 상태를 확인한다.
- 보유분이 없으면 차트에서 정한 단계는 **NEW ENTRY** 패널에 반영하고 신규 주문과 함께
  제출한다. 이 패널의 입력은 보유 여부와 무관하게 항상 신규 진입용이다. 아직 제출하지 않은
  차트 선은 **New entry**, 대기 진입에 붙은 단계는 **pending**으로 구분한다. 직접 가격과 수량을
  정한 단계만 진입에 첨부하고 미지정 TP/SL을 자동 등록하지 않는다.

지정가·TP/SL의 가로 가격선 본체를 수직으로 끌면 가격을, 수량 chip을 수평으로 끌면 비율을 바꾼다. 선의 chip을
클릭하거나 Enter를 누르면 가격·수량 입력 창에서 수정할 수 있다. 보유 단계의 drop은 바로
반영하고 Undo를 제공한다. 신규 진입 설정의 수정은 주문 패널과 손실 미리보기에만 반영된다.
미제출 지정가 주문선도 도구 미선택 상태에서 수직 드래그할 수 있고 가격·수량·손실 리스크를
즉시 갱신한다. 이 동작은 주문 전송이나 대기 주문 취소를 하지 않으며 Esc로 취소할 수 있다.
클릭만 하거나 작은 이동, Esc·pointercancel은 요청하지 않는다. 이동 중 종목·보유·주문이
바뀌면 원래 대상으로 보내지 않으며, 거절되면 관측된 값으로 돌아온다.
기존 포지션의 여러 단계는 **Positions → Edit TP / SL → Save levels**에서도 편집한다.

각 TP/SL은 입력·수량 창·차트 chip과 드래그 중에 **Est. PnL**을 표시한다. 방향에 따른
진입가와 청산가의 차이 × 해당 단계의 실제 청산 수량이며, 레버리지를 다시 곱하지 않는다.
고정 수량 단계 이후 Full은 같은 종류(TP 또는 SL)의 잔량을 덮는다. 보유분은 실제 평균 진입가와
coverage를 쓰고 신규 진입은 별도로 계산한다. 방향·가격·수량이 부족하거나 잘못되면 `—`이며,
수수료·펀딩·슬리피지를 제외한 계좌 통화의 추정치다. 전체 SL risk 요약은 그대로 유지한다.

제출된 진입 주문에 붙은 TP/SL은 예상 PnL과 함께 **Pending · read only**로 보인다. 독립적으로
이동하려면 진입을 취소하고 재등록해야 하며 취소 중 체결로 수량이 달라질 수 있다. 체결 후
보유분의 단계를 편집한다. 기존 지정가 이동도 취소·재등록 방식이다. 부분 체결은 관측된
잔량을 재등록하고 부속 단계를 보존하며, 재등록 거절 시 원래 주문 복구 동작을 제공한다.
취소 receipt의 completed는 최종 체결 확정이 아니므로 이 경로는 원자적 변경을 보장하지 않는다.

차트 도구의 **Trade history**는 기본 off다. 켜면 현재 봇·종목의 보이는 봉 구간을 중심으로
실제 Manual 체결 원장을 읽어 ENTRY/ADD/REDUCE/CLOSE와 LONG/SHORT flag를 표시한다.
같은 봉의 여러 체결은 `N fills`로 묶고 flag를 클릭하면 각각의 시각·체결가·수량과 원장에
기록된 실현 PnL(축소·청산, 수수료·펀딩 제외)을 읽을 수 있다. 로드되지 않은 봉에 체결을
붙이거나 위험 snapshot에서 가짜 체결을 만들지 않는다. 등록·기록 해제·미체결/취소 주문은
제외한다. on에서는 기존 현재 보유 진입 마커와 중복하지 않으며 off에서도 보유·주문 선은
유지된다. 설정은 브라우저의 해당 봇별로 보존된다.

이 조회는 `/api/v1/console/manual/chart/fills?instrument=...&start=...&end=...&limit=1000`의
읽기 전용 콘솔 경로를 사용한다(start 포함, end 제외, UTC 초). 열린/종료된 Manual 보유의
체결을 함께 읽고 전략 history/performance의 Manual 제외 정책은 바꾸지 않는다. 최근 최대
1,000건 제한·불완전 기록 누락·기록 없음·조회 불가/구버전 미지원을 화면에 구별해 표시한다.
표시 토글을 끄면 조회하지 않는다.

**NEW ENTRY**의 각 TP/SL 가격 옆 조준 버튼으로 차트에서 가격을 고를 수 있다. 보유분이
있어도 이 경로는 신규 주문 설정만 바꾼다. 고른 가격은 수량 창에 채워지고, 이후 선을 끌면
입력값과 손실 미리보기도 함께 바뀐다.

보유분의 평균 진입가 수평선에는 평균 가격·보유 수량과 최초 진입 날짜·시각을 표시한다. 시각은
브라우저 현지 시각(`local`)이며, 추가 진입으로 평균가가 바뀌어도 최초 진입 시각은 유지한다.
최초 진입 시점이 표시 캔들 구간 안에 있으면 해당 봉에 BUY/SELL 방향 마커를 표시한다.

주문 패널은 기본 금액 단위가 USDT(현금 계좌는 자체 통화)이며 증거금이 아닌 주문 금액이다.
기초자산 단위도 선택할 수 있다. 초기 열기·종목 전환·주문 성공 뒤에는 금액 단위로 돌아간다.
입력 영역과 손실/리스크·주문 버튼을 분리해 분할 단계가 많아져도 주요 요약과 버튼을 유지한다.
반복 안내는 짧은 대상 표시와 도움말로 제공한다.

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
