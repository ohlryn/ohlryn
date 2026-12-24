---
title: "주문 추적과 복구"
section: "엔진 동작 원리"
purpose: "주문 응답이 끊겼을 때 주문 ID와 누적 체결량으로 이전 상태를 확인합니다."
---

# 라이브 실행 생명주기

`ohlryn.live.execution`은 라이브 주문의 정체성, 상태, 누적 체결 watermark,
replay, timeout, restart recovery를 소유하는 canonical single source of truth입니다.
`IExchange`를 조합하며 connector를 대체하거나 전략이 무엇을 거래할지 결정하지
않습니다.

## `bot.log`에서 실행 상태 읽기

라이브 러너는 `ohlryn.live.health` 로거로 매분 상태를 한 줄 기록합니다.

```text
[...] [INFO] [ohlryn.live.health] [...] status | 0 unresolved | scheduler ok | prices ok (3) | account audit ok
[...] [WARNING] [ohlryn.live.health] [...] stream down | orders
[...] [ERROR] [ohlryn.live.health] [...] status | 2 unresolved | order refused: demo ETH/USDT:USDT BUY 28s x3 | stream down: orders 48s | scheduler ok | prices ok (3) | account audit ok
[...] [INFO] [ohlryn.live.health] [...] recovered | stream down | orders | the stream is connected | WARNING for 56s | 1 unresolved
```

- 새 문제는 해당 레벨로 즉시 기록합니다. 같은 문제는 원인이 바뀌거나 레벨이
  올라갈 때만 다시 기록하고, 그 밖에는 분당 줄에 지속 시간과 횟수를 적습니다.
- 분당 줄의 레벨은 해결되지 않은 문제 중 가장 높은 레벨입니다. 시작 중이거나
  스케줄러·시세·계좌를 확인할 수 없으면 최소 `WARNING`입니다. 그래서 배포 시작
  확인이 보고하는 경고에 `starting` 줄이 포함될 수 있습니다.
- 복구는 그 문제가 풀렸다는 근거를 확인했을 때 한 번 기록합니다. 더는 해당하지
  않게 된 문제는 복구로 적지 않고 `closed`로 기록합니다.
- 시세는 가격 변화가 아니라 수신 시각으로 판단하며 60초가 지나면 지연입니다.
  러너가 직접 조회하는 시세는 70초이며, 포지션을 잡기 전에 감시하는 진입 레벨도
  포함합니다.
  장이 닫혀 있으면 `prices waiting`입니다.
- 상태는 실행 중인 프로세스가 이미 메모리에 가진 값만 읽습니다. 거래소 요청을
  보내지 않으며 이 줄은 텔레그램으로 전달하지 않습니다.

## 로컬 실행 로그 조회

라이브 러너는 `bot.log`와 주문 원장이 있는 디렉터리에 `trace.jsonl`을 기록합니다.
백그라운드 기록기는 날짜가 바뀌거나 16 MiB에 이르면 파일을
`trace.jsonl.YYYY-MM-DD.NNNN`으로 닫습니다. 별도 스레드가 닫힌 파일을 `.gz`로
압축하고, 압축을 풀어 내용이 같은지 확인한 뒤 원본을 지웁니다. 닫힌 파일은
기록이 있는 날짜 30일, 합계 512 MiB까지 보관하고 오래된 것부터 지웁니다. 최근
48시간 안에 닫힌 파일은 한도를 넘어도 보관하고 상태 줄에 알립니다. 순번이 없는
이전 버전의 날짜 파일은 압축하거나 지우지 않습니다.

저장소에서 Python 표준 라이브러리만으로 런타임 디렉터리 하나 또는 JSONL 파일
하나를 조회할 수 있습니다.

```sh
python3 scripts/query_live_trace.py /path/to/runtime --summary --since 2026-12-19T00:00:00Z
python3 scripts/query_live_trace.py /path/to/runtime --route '/api/v1/commands/{request_id}' --error-type 503
python3 scripts/query_live_trace.py /path/to/runtime --trace-id TRACE_ID
python3 scripts/query_live_trace.py /path/to/runtime --order-key ORDER_KEY
python3 scripts/query_live_trace.py /path/to/runtime --rollups
```

평문과 gzip 파일을 함께 읽습니다.

집계는 완료한 HTTP 요청을 메서드와 경로 템플릿별로 묶습니다. HTTP 400 이상,
처리되지 않은 예외, 요청 취소를 오류로 세며 P50과 P95는 오름차순에서 해당
백분위 순위를 올림해 구합니다. 기간의 시작은 포함하고 끝은 제외하며 완료 시각을
기준으로 조회합니다.

주문 키로 거래소 응답, 주문 원장 사건, 이후의 보호·대사 구간을 따라갈 수 있습니다.
같은 원장 사건이 다시 기록되어도 한 건으로 집계합니다. 거래소 어댑터 호출 안에
실제 HTTP 시도 구간이 기록되며 제한 대기와 재시도에는 별도 기록이 붙습니다.
접수 기록은 거래소의 응답을, 체결 사건은 주문 코디네이터가 체결을 적용한 사실을
나타냅니다. 페이퍼 주문은 HTTP 시도 없이 접수되고 체결될 수 있습니다. 명령
영수증에는 바깥 API의 HTTP 결과와 별도로 장부에 저장된 명령 상태가 기록됩니다.

성공한 가격 감시, 수동 레벨 확인, 정기 점검 가운데 실행과 지연이 각각 1초
미만이고 하위 구간이나 추가 속성이 없는 작업은 분당 한 줄로 합쳐 횟수, 합계,
최대 소요 시간, 최대 지연을 남깁니다. 이 줄은 `--rollups`로 조회합니다. 요청
예산이 부족해 보내기 전에 미룬 이력 조회는 실패한 요청으로 남기지 않고 계좌
점검 구간에 이유별 건수로 기록합니다. 실패와 실제로 보낸 요청은 각각 기록합니다.

회전, 기록 대기열 포화, 프로세스 중단으로 로그에 빈 구간이 생길 수 있습니다.
지속되는 주문 상태는 주문 원장에서 확인합니다.

## 공개 경계

```python
from ohlryn.live import (
    ExecutionCheckpoint,
    ExecutionPolicy,
    ExecutionRepository,
    EventSink,
    LiveExecutionCoordinator,
    OrderIntent,
)
```

`LiveExecutionCoordinator`는 `submit()`, `cancel()`, `on_exchange_update()`,
`tick()`, `recover()`, `reconcile_position()` 명령을 제공합니다. 소비자는
`get_order()`, `orders()`, `pending_orders()`, `pending_pairs()`,
`has_pending_order()`로 불변 snapshot을 질의합니다.

무상태 어댑터는 조회·명령을 변환할 수 있지만 상태 복제나 수명주기 소유는 하지 않는다. 계좌 ID, 봇 이름, 자격 증명, DB, 알림, 배포는 소비자
책임이다.

coordinator는 승인한 `OrderIntent`의 수량이나 청산 여부를 스스로 변경하지 않는다.

## 종목 정체성 경계

설정한 instrument id가 애플리케이션·전략·원장·coordinator의 정체성입니다.
connector는 여전히 거래소 표기로 보내고 파싱합니다. 불변 `InstrumentSymbols`
registry 하나가 계정이나 주문 관측이 애플리케이션으로 들어올 때만 번역합니다.

### canonical 종목 표기 정책

Ohlryn 라이브 설정은
[CCXT unified contract naming convention](https://docs.ccxt.com/#/README?id=contract-naming-conventions)을
바탕으로 한 자체 canonical pair 정책을 씁니다. pair 자체가 시장을 말하므로, 그것과
어긋날 수 있는 두 번째 시장 유형 플래그가 없습니다.

이것은 Ohlryn의 계약이며 다른
트레이딩 프레임워크에 대한 런타임·설정 의존을 뜻하지 않습니다. 함께 제공하는 Binance
USD-M과 Bybit linear connector는 linear perpetual을 거래하므로 라이브 정책은 그 시장
정체성만 받습니다. spot, inverse 계약, 만기 선물, 옵션은 이 정책을 넓히기 전에 명시적인
connector 시장 능력 계약이 필요합니다.

| 시장 정체성 | 설정 canonical 형식 | 예 | 라이브 검증 |
| --- | --- | --- | --- |
| linear perpetual | `BASE/QUOTE:QUOTE` | `BTC/USDT:USDT` | 대문자 영숫자 통화 코드, settlement는 quote와 같아야 함 |
| 거래소 전송 | 거래소 표기 | `BTCUSDT` | 설정 canonical id로는 절대 유효하지 않음, wire 별칭으로만 등록 |
| 미관리 관측 | 위에 등록되지 않은 거래소 보고 심볼 | `MANUALUSDT` | 바이트 그대로 보존, 표기 검증이 외부 활동을 채택하거나 거부하지 않음 |

설정 id는 connector 초기화 전에 검증합니다. 심볼 대조에서는 구분자를 지우고 legacy
별칭을 대문자로 맞출 수 있지만, 그 키는 애플리케이션 정체성이 아니며 설정 id 정책을
절대 완화하지 않습니다.

| 경계 | connector 입력 | 애플리케이션 출력 | 알 수 없는 심볼 |
| --- | --- | --- | --- |
| 시작 바인딩 | 설정 id + `IExchange.clean_symbol()` | canonical ↔ 거래소 registry | 등록하지 않음 |
| REST 포지션 | `DOGEUSDT` 같은 `ExchangePosition.symbol` | runner 대조는 `DOGE/USDT:USDT`로 봄 | 미관리로 그대로 보존 |
| REST 제출 ACK·조회·복구 | 거래소 표기의 `ExchangeOrder.symbol` | coordinator snapshot과 checkpoint는 설정 id를 씀 | 보존, 주문 소유는 여전히 client/order id로 정함 |
| private 주문 WebSocket | Binance 일반/algo 또는 Bybit batch의 모든 행 | `StreamedFills`가 같은 coordinator 입구로 넣음 | 보존, 심볼만으로는 절대 채택하지 않음 |
| 시장 WebSocket과 가격 캐시 | `dogeusdt@markPrice@1s` 같은 거래소 topic/key | 전송 키 그대로 | 그대로 |

registry는 `IExchange.initialize()` 전에 바인딩합니다. Binance 초기화는 서명된 계정
한도 조회를 할 수 있으므로, 이 순서가 하나의 거래소 심볼로 겹치는 두 설정 id를 첫
private 계정 읽기·쓰기 전에 거부하는 보장입니다. registry는 정체성 라벨만 바꿉니다.
거래소의 수량·상태·체결·수수료가 그대로 기준입니다.

### 초기화 결정 기록

| 날짜 | 결정 | 이유 | 이후 connector 규칙 |
| --- | --- | --- | --- |
| 2026-08-28 | 동기 `IExchange.clean_symbol()`을 세션 전 계약으로 보고 `initialize()` 전에 한 번 바인딩 | `IExchange` 생애주기를 나누거나 decorator를 더하지 않고, Binance가 서명된 초기화 조회를 하기 전에 충돌 거부를 강제함 | 표기에 정말로 초기화된 메타데이터가 필요한 거래소는 별도의 최소 생애주기 계약 검토가 필요함. Binance와 Bybit에는 추측성 단계 추상화를 두지 않음 |

| 공식 계약 확인 2026-08-28 | fixture가 쓰는 심볼·batch 근거 |
| --- | --- |
| [Binance USD-M User Data Streams](https://developers.binance.info/en/docs/products/derivatives-trading-usds-futures/user-data-streams)와 [schemas](https://developers.binance.info/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/ws-streams/~schemas) | `ORDER_TRADE_UPDATE`와 `ALGO_UPDATE`는 `s`가 거래소 심볼인 주문 객체를 담음. 새 선택 필드는 안전하게 무시함 |
| [Binance USD-M changelog](https://developers.binance.info/en/docs/products/derivatives-trading-usds-futures/change-log) | 2026-08 변경은 심볼 소유를 바꾸지 않고 선택적 계정·algo 필드를 더함 |
| [Bybit Get Position Info](https://bybit-exchange.github.io/docs/v5/position) | 포지션 행마다 `BTCUSDT` 형식 거래소 표기의 `symbol`이 있음 |
| [Bybit private Order stream](https://bybit-exchange.github.io/docs/v5/websocket/private/order) | `data`는 배열이고 모든 주문 행에 `symbol`·정체성·상태·`cumExecQty`가 있음. 취소·체결 경합 중 중복 `Filled` 행은 문서화돼 있고 안전함 |
| [Bybit private Execution stream](https://bybit-exchange.github.io/docs/v5/websocket/private/execution) | 메시지 하나에 체결이 여러 개 있을 수 있음. `execId`·`execQty`·`seq`는 애플리케이션 원장 키가 아니라 선택적 connector 근거로 남음 |
| [Bybit private Position stream](https://bybit-exchange.github.io/docs/v5/websocket/private/position)과 [V5 changelog](https://bybit-exchange.github.io/docs/changelog/v5) | 포지션 푸시는 심볼을 담은 행의 배열을 씀. 새로 추가된 선택 필드는 무시해도 안전함 |

## 타이머, 이벤트, 큐

라이브 run에는 주기 tick이 없습니다. 예정 시각이 있는 일은 정확히 그 시각의 타이머이고,
없는 일은 이벤트로 오며, 모두 직렬 큐 하나(`application/live/schedule.py`)를 지납니다.
큐는 한 번에 한 작업을 돌리고, 작업이 끝날 때마다 due인 것 중 가장 급한 것을 고릅니다.

위험을 줄이는 것(가격이 닿은 손절, 수렴할 안전 정지, 보호할 체결), 그다음 주문을 정산하는
것(밀려온 갱신, 기한, 운영자 명령), 그다음 전략 판단, 그다음 부수 기록 순입니다. due인
작업은 이미 실행 중인 작업 하나까지만 기다립니다. 판단은 작업 **안에서** 동시입니다 —
봉이 함께 닫히는 전략들은 나란히 읽고 판단하며 하나씩 제출합니다 — 직렬인 것은
작업뿐입니다.

| 계기 | 타이머 또는 이벤트 | 실행되는 것 |
|---|---|---|
| 전략의 분석 봉 마감 | 타이머, 경계 1초 뒤, 전략별, 함께 due인 전략은 한 작업으로 | 닫힌 봉: 손절 갱신, 증감, 청산 신호, `custom_exit`, 진입, 사다리, 목표가 — 백테스트의 순서. 관리 콜백은 새 봉의 시가로 |
| 마감 `entry_lead_seconds` 전 | 타이머, 선진입 전략별 | 그 전략의 진입만, 형성 중인 봉으로 |
| 판단에 이르지 못함(닫힌 봉 미발행, 읽기 실패) | 타이머, 1초에서 두 배씩 30초까지, 봉 안에서 | 같은 마감 다시 |
| 거절된 진입의 대기 종료(#391: 1분에서 두 배씩 30분까지) | 타이머, 종목별 | 같은 마감 다시, 재시도를 낸다 |
| 주문 기한, 취소 확인, 결과 불분명 제출의 조회, 버퍼된 갱신 만료, outbox 재시도, 은퇴 주문 정리 | `coordinator.next_due_at()` 시각의 타이머 하나, run이 만들거나 들은 모든 변화 뒤 재설정 | `coordinator.tick()` |
| 거래소가 민 가격 | 이벤트, 합쳐서 최소 250ms 간격; 그리고 스트림 유무와 무관한 5초 타이머 — 가격을 밀지 않는 거래소에서는 감시 그 자체, 스트림 아래에서는 안전망(캐시된 가격을 읽어 요청 비용이 없다) | 등록된 로컬 손절·목표가·돌파 레벨, 그리고 거래소가 확인하지 않은 거래소 손절 수량을 가격과 대조. 콜백 없음 |
| 거래소가 민 주문 갱신 | 이벤트, 도착 순 | coordinator를 거쳐 반영한 뒤 기다리던 것: 보류된 감소, 운영자 명령, 소유 전략의 사다리·감소 재시도, `after_close_position`, 끝난 포지션의 보호 회수 |
| 진입·증량 체결이 원장에 반영 | 이벤트 | `protect_position`: 손절과 목표가를 즉시 등록 |
| 포트폴리오 리밸런스 체결 | 이벤트 | 포트폴리오 목표 이어가기 |
| 주문 스트림이 새 소켓으로 복귀 | 이벤트 | 모든 미체결 주문 조회 뒤 계좌 전체 대조. 끝날 때까지 노출 증가 주문 보류 |
| 안전 latch 닫힘 | 이벤트, 자동 trip 또는 운영자 API | 대기 진입 주문 취소 |
| 운영자 명령 도착 | 큐를 거쳐 요청 안에서 즉시 | 그 명령 |
| `account_audit_interval_seconds` | 타이머, 선진입 창 안이면 routine일 때 창 뒤로 | 계좌·미체결 읽기. 스트림이 정상이면 관측 전용 |
| 모니터 주기(스트림 정상이면 `stream_safety_net_seconds`, 아니면 1분) | 타이머 | 화면의 잔고·시세, 전략의 sizing capital, 자본 이력 |
| 동적 유니버스의 `refresh_interval_seconds` | 타이머, 전략별 | 카탈로그 재조회 |
| 30초마다 | 타이머 | 내부 점검: 관측 API용 heartbeat, 그리고 위 항목 중 타이머가 없는 것 찾기 — 있으면 그때 실행하고 경고·알림을 남기고 센다 |

점검은 거래소에 아무것도 묻지 않습니다. 정상 run은 어떤 주기에서도 아무것도 찾지
못합니다. 찾는 것은 run 자신의 스케줄 결함이며, 그래서 설정이 아니라 상수입니다.

**노출을 늘리는 주문이 나갈 수 있는가**는 주문 스트림이 답합니다. 소켓이 살아 있고
마지막 전체 대조가 덮은 소켓이면 나가고, 끊긴 순간부터 재연결 대조가 끝날 때까지
보류합니다. 주문 스트림이 없는 거래소는 마지막 계좌 감사로 답합니다. 위험을 줄이는
주문은 이것 때문에 보류되지 않습니다.

**주기 감사는 관측입니다.** 스트림이 정상인 동안 불일치를 로그·알림·대조 evidence로
알리고, 둘이 다시 맞으면 보류를 풉니다. 보류 자체는 startup과 재연결 뒤의 전체 대조가
겁니다. 스트림이 끊겼거나 없으면 감사가 다시 run의 거래소 그림이 되고 예전처럼
보류합니다.

판단마다 예정·시작·판단·제출 시각을 전략·계기별로 로그와 운영자 문서의 `schedule`
절에 남기며, 그 옆에 run이 지금 들고 있는 타이머를 보입니다.

## 주문 정체성과 상태

`OrderIntent` 하나는 명시적인 `client_order_id`를 가진 한 번의 semantic attempt입니다.
coordinator는 `create_order()`를 호출하기 전에 `SUBMITTING`을 checkpoint하므로,
restart 후 불확실한 submission을 새 주문을 만들어 내지 않고 복구할 수 있습니다.
관리 중인 client ID를 다시 쓰면 오류입니다.

모든 intent는 서로 독립인 두 execution fact도 가집니다. `logical_risk`는 해당 전략이
소유한 포지션에 대한 `INCREASE` 또는 `DECREASE`이고, `reduce_only`는 venue의
account-level wire flag일 뿐입니다. safety admission, 설정 limit, halt convergence는
`logical_risk`를 사용합니다.

따라서 one-way primary `OPEN`/`ADD`/`REDUCE`/`CLOSE`는
다른 전략이나 수동 활동이 상쇄한 venue net을 전략 청산이 키우는 경우에도 항상
`reduce_only=false`인 일반 signed order입니다. 명시적인 account-level protective
order만 `reduce_only=true`를 씁니다.

`logical_risk`는 **숏과 매도를 가르는 것**이기도 합니다. `SHORT_SELLING_SUPPORTED
= False`를 선언한 거래소 — 현금 주식 계좌 — 에서는 `submit()`이 `SELL`이면서
`INCREASE`인 intent를 `ShortSellingUnsupported`로 거절합니다. 주문이 장부에
등록되기 전, 거래소를 부르기 전입니다.

계좌가 들고 있는 것을 파는 것은
`DECREASE`라 영향받지 않습니다 — 그런 계좌가 하는 일의 대부분이 그것이고,
side만 보면 롱 포지션의 모든 청산이 막힙니다. 이 거절은 확정적이므로(보낸 것도
존재하는 것도 없습니다) 운영자 명령은 `short_selling_unsupported` 사유와 함께
`rejected`로 보고합니다. 불확실한 제출이 아닙니다.

connector도 같은 방식으로 주문을 거절할 수 있습니다. 주문이 등록된 뒤, 요청이
process를 떠나기 전입니다: 거래소 수량 단위에서 0으로 내림되는 수량, 못 미치는
최소값, 빠진 가격. Binance와 Bybit은 이 구간의 실패를 어떤 검사였든 모두
`OrderNotSent`로 내고, 요청받은 일을 할 수 없는 거래소의 `UnsupportedOperation`도
같은 뜻입니다.

`submit()`은 둘 다 `REJECTED`로 닫으므로 그 주문이 맡았던 결정은
다시 시도할 수 있고, 운영자 명령은 `order_not_sent` 사유와 함께 `rejected`로
보고합니다. `OrderNotSent`는 `ValueError`이기도 합니다. 이름이 생기기 전 이
거절들이 그 타입이었습니다.

거절된 진입은 그것을 요청한 캔들을 소진하지 않습니다. 아무것도 들어가지
않았으므로 신호는 여전히 유효하고, strategy driver는 진입을 다시 냅니다. 거절
1분 뒤, 그다음 2분, 4분처럼 두 배씩 늘려 최대 30분 간격으로, 그 캔들이 결정
대상인 동안 계속합니다. 다음 캔들이 닫히면 거절된 신호는 대체된 것이므로 다시
묻지 않습니다.

재시도마다 대체하는 attempt와 지금까지의 거절 횟수에서 파생한
자기 id를 쓰므로 같은 label을 두 번 보내지 않습니다. 재시작한 process는 복원한
order book에서 같은 사슬을 따라가, 다음 재시도를 즉시가 아니라 같은 일정에
냅니다. 재시도마다 재시작처럼 전략에 다시 물으므로 수량과 가격 수준은 그 시점의
값입니다. 재시도는 대체하는 주문이 끝났을 시각에 끝납니다.

캔들이 끝날 때까지
걸려 있는 breakout 주문은 캔들 안 어느 시점에 다시 내든 여전히 캔들과 함께
끝납니다. 무엇이 거절인지는 주문의 lifecycle에서 읽습니다.
`ExecutionOrderSnapshot.refused_on_submission`, 즉 제출한 호출 자체가 거절한
주문이며, 거래소 거절·`OrderNotSent`·`UnsupportedOperation`이 모두 여기에
해당합니다.

유실된 요청(`AmbiguousOrderSubmission`)은 들어갔을 수 있으므로,
coordinator가 나중에 never placed로 닫더라도 다시 내지 않습니다. 청산, 손절,
조정, grid 레벨, ranking 전략의 진입은 각자의 처리를 그대로 따릅니다. 거래소가
다시 거절한 재시도는 하나하나가 `runtime.safety.order_command_refusal_threshold`로
가는 routed 거절 한 건입니다.

선택적 strategy `tag`는 snapshot, checkpoint,
event, projection된 trade order까지 보존되며 public order observation도 세 필드를
모두 노출합니다.

driver가 생성하는 ID는 128-bit digest를 가진 versioned opaque identity입니다. 일반
decision은 `oh1_`, grid 주문은 private `ohg_` namespace를 사용하므로 grid reconciliation은
가변 identity segment를 parse하거나 다른 resting limit를 grid로 취급하지 않습니다.
logical component를 length-framing한 뒤 hash하며, 모든 결과는 영문자·숫자·`_`만 쓰는
36자로 Binance와 Bybit wire contract를 모두 만족합니다.

해당하는 경우 strategy, raw
canonical symbol, decision candle과 kind, grid/protective level, placement attempt,
마지막 durable closed round trip이 입력에 포함됩니다. 마지막 값은 연속 grid cycle을
구분하며 restart 후에도 같습니다.

driver는 legacy colon ID를 정확한 restart candidate로만 재계산하며, 새 ID를 parse해
retry·protective ownership을 판정하지 않습니다. connector는 실제로 보낼 typed client
ID를 request 전에 검증하고 generic `params`가 venue identity field를 덮어쓰지 못하게
합니다.

Binance conditional order는 `clientAlgoId`를 보내고, owned client ID로 ordinary
lookup에서 algo lookup으로 fallback합니다. 복원한 legacy 주문은 venue order ID가
있으면 그대로 query·cancel할 수 있습니다. venue가 거절하는 legacy client ID만 남은
경우 connector는 이를 truncate·alias하거나 replacement order를 만들지 않고 local에서
fail-closed합니다.

비종료 상태는 `SUBMITTING`, `PENDING`, `PARTIALLY_FILLED`, `CANCEL_PENDING`이고,
종료 상태는 `FILLED`, `CANCELED`, `EXPIRED`, `REJECTED`입니다. 종료 상태는 바뀌지
않습니다. 다만 retired identity 보존 기간 안의 늦은 관측은 fill watermark를 더
진행시킬 수 있습니다.

Cumulative filled quantity is a monotonic watermark. REST, WebSocket, recovery
관측은 저장된 수량을 넘는 양의 차이만 적용합니다. 따라서 중복·out-of-order 관측은
체결을 두 번 세거나 watermark를 뒤로 움직일 수 없습니다. 기본값으로 market order의
부분 체결은 terminal cumulative 관측까지 미뤄 migration parity를 유지합니다.

반영된 체결 증분은 같은 client order ID에서도 각각 보존합니다. SQLite의
`orders.fill_index`는 해당 주문 안의 증분 순서이며, 저장·재개방·재저장은 같은 행을
유지하고 후속 체결만 추가합니다. 체결과 중복 방지 watermark는 한 transaction으로
저장합니다. 확정 commission은 venue 주문별 전체 수량과 한 번 대조하고, 여러
체결 행 중 첫 행에 전체 비용을 귀속해 수수료 합계를 중복시키지 않습니다.

기존 DB는 열 때 `fill_index=0`을 추가한 뒤 복합 unique index를 갱신하며, 이미
잃어버린 체결은 추정 복원하지 않습니다. read-only snapshot은 기존·새 DB를 모두
읽습니다. 이 upgrade 이후 구버전의 두 열 기준 upsert는 쓸 수 없으므로, writer를
구버전으로 rollback하려면 upgrade 전 DB 백업도 함께 복원해야 합니다.

거래소 보호 주문은 보유량 위의 인접 float를 최대 4개 순서대로 확인하고, 처음
만나는 정상 lot만 표현 오차로 보정합니다. 상대 비율로 수량을 키우지 않으며 실제
fractional remainder는 계속 내립니다. 기존 stop의 계좌 reduce-only 정책은 유지합니다.

REST acknowledgement 전에 venue order ID만 가진 update가 오면 30초 동안 checkpoint해
두었다가 identity를 알게 될 때 replay합니다. 단, 이 coordinator가 같은 pair의 pending
order를 소유한 동안 들어온 partial 또는 filled 관측만 대상입니다.

소유하지 않은 account
stream event는 흡수하지 않습니다. terminal identity는 늦은 fill 매칭을 위해 5분간
유지합니다. connector가 받는 symbol alias는 같은 per-pair lock으로 합쳐집니다.

`FILL_APPLIED`는 양의 quantity·quote delta, 파생 fill price, side, order role,
strategy ID, 누적 watermark를 담습니다. stream에 cumulative quote가 없으면 coordinator가
cumulative quantity와 average price로 파생합니다.

## Timeout과 cancel

A cancel response is only a transport acknowledgement. `cancel()`은 connector를
호출하기 전에 `CANCEL_PENDING`으로 들어가고, REST나 WebSocket이 terminal status를
확인할 때까지 pending ownership을 유지합니다.

process가 `CANCEL_PENDING` checkpoint 뒤 transport 전에 멈추거나 connector가 자체
transport retry를 소진하면, run의 타이머가 coordinator의 다음 due 시각에 돌리는 `tick()`이 주문을 조회하고 여전히 open일 때 cancel을
다시 보냅니다. 같은 cancel command를 반복하는 것이며 replacement order가 아닙니다.

order deadline이 지나면 `tick()`은 같은 주문을 읽고 여전히 open이면 cancel을
요청합니다. That action never becomes a second semantic order attempt. query가 관측을
돌려주지 않으면 coordinator는 ownership을 유지하고 `RECOVERY_REQUIRED`를 내보낸 뒤
다시 확인합니다. 메모리에서 cancel 처리하거나 replacement를 만들지 않습니다.
connector-level transport retry는 별개입니다.

한 가지 모양만은 거래소의 답으로 닫습니다. 거치하지 않는 `MARKET` 주문이고, 거래소
주문 번호도 체결도 받은 적이 없으며, client order ID를 싣는 거래소라면, 거래소가
`ExecutionPolicy.unacknowledged_order_grace`(5분) 동안 일반·조건부 주문장 모두에서
계속 "그런 주문 없음"으로 답하고, 첫 그런 답으로부터 유예 시간 이상 지난 뒤 잰 그
종목의 최신 포지션 대조가 원장과 일치하면 `SUBMISSION_REJECTED` 경고와 함께
`REJECTED`로 닫습니다.

시장가 주문은 호가에 머물 수 없으므로, 거래소가 받았다면 그
label 조회에 체결이나 만료로 나옵니다. 아무도 못 본 체결은 원장이 아니라 계좌를
움직이므로 대조가 불일치로 보고합니다. 체결된 주문을 닫으면 driver가 두 번째 청산을
보내는데, 그것은 reduce-only가 아니라 반대 포지션을 엽니다.

그래서 일치하는 대조가
없으면 주문을 유지하고 경고도 유지합니다.
유예는 주문 나이가 아니라 이 process가 처음 그 답을 들은 때부터 셉니다. 거래소가
한 번이라도 보여준 주문은 더는 `SUBMITTING`이 아니므로 이렇게 닫히지 않습니다. 지정가·거치·조건부 주문과 client order ID를 싣지 않는 거래소는
이렇게 닫지 않습니다.

시작 복구와 주문 스트림 재연결 뒤 감사는 이 모양의 주문을 거래소가 부인해도 실행을 거부하지
않고 열어 둡니다. 거부하면 그 주문을 닫는 타이머도 멈추므로, 그런 주문을 안고 재시작한
process는 다시는 시작하지 못합니다. 그 밖의 관리 주문이 조회되지 않으면 여전히 시작을 멈춥니다.

한계는 거래소의 기억입니다. Binance는 90일 지난 주문, 체결 없이 만료된 주문은 3일
지나면 답하지 않고, Bybit 이력은 기본 7일을 거슬러 읽습니다. process가 그보다 오래
멈춘 뒤 처음 조회한 주문은 체결됐는데도 없다고 나올 수 있습니다. 그런 주문이 닫히지
않게 막는 것이 포지션 대조입니다.

### Strategy decrease admission

모든 primary logical `DECREASE`는 `(canonical_symbol, strategy_id)`로 keyed된 하나의
in-memory admission 경계를 지난다.

이 경계는 최신 strategy-owned
`Trade.current_amount`만 읽고, 이미 pending인 managed decrease의 미체결 잔량을 뺀다.
venue account net, external residual, manual activity, 다른 strategy ownership을 닫을
수량으로 adopt하거나 차감하지 않는다. managed protector 충돌이 없는 정상 decrease는
order 조회 없이 기존 submit transport로 곧바로 간다. primary decrease는 아래 한 가지
예외를 빼고 계속 `reduce_only=false`, account-level protector는 계속
`reduce_only=true`다.

run의 venue 최소 기준도 decrease에 적용한다. 실행 뒤 strategy에 남을 수량이 venue
최소 수량 미만이거나, 남을 금액이 최소 주문 금액의 110% 미만이면 그 잔량까지 함께
닫는다.

비율 기준은 쓰지 않으므로 큰 보유량의 부분 감소는 부분 감소로 남고, 운영자
`manual_reduce`도 같은 기준을 따른다. 최소 수량 미만인 decrease는 아예 보내지 않고
한 번만 보고한다. 보내면 거절되고 driver가 매 판단마다 새 id로 다시 요청하며, 거절
임계값이 있으면 그것이 봇 전체 halt가 된다.

최소 주문 금액만 못 미치는 decrease는
계좌가 닫는 방향으로 그 이상을 들고 있을 때 `reduce_only=true`로 보낸다 — Binance는
reduce-only 주문에 MIN_NOTIONAL을 적용하지 않고, Bybit은 청산 주문을 최소 주문 금액에서
면제한다 — 그렇지 않으면 같은 방식으로 보고하며, 운영자 명령은 `below_venue_minimum`을
받는다.

최소 주문 금액이 선언됐고 주문에 가격이 없을 때만 가격을 읽고, 계좌 포지션은
reduce-only 판단에서만 읽는다. 그런 뒤 decrease는 venue가 실제로 받을 수량으로
기록한다(0.001 단위에서 0.013의 절반은 0.0065가 아니라 0.006).

그래서 그 주문에 대한
예약분이 보낸 수량과 같다. venue take-profit도 같은 잔량 기준과 같은 수량을 쓰고,
알림 marker도 그 수량을 공유한다. 백테스트에는
venue 최소 기준이 없으므로 라이브는 strategy의 마지막 lot 일부를 백테스트보다 일찍
닫을 수 있다.

청산 주문이 같은 전략·종목의 손절·익절 주문과 충돌하면 청산 요청을 저장하고 보호 주문을 모두 취소 요청합니다. **취소 응답만으로 청산하지 않습니다.**

| 보호 주문 결과 | 원장 반영 후 청산 수량 |
| --- | --- |
| 전량 체결 | 0 |
| 일부 체결 후 취소 | 남은 수량 |
| 미체결 취소 | 최신 보유량 전체 |

누적 체결과 최종 상태를 반영한 뒤 종목 잠금 안에서 잔량을 다시 계산해 최대 한 번 제출합니다. 반영 실패 시 완료 주문을 다시 조회하지 않고 저장된 미처리 체결만 재시도합니다. 마지막 반영이 확인되면 같은 호출에서 청산을 재개합니다. 대기 건이 없으면 통신이나 체크포인트 쓰기도 없습니다.

private order WebSocket이 즉시 재개 경로다. duplicate·out-of-order update는 admission을
다시 보기 전에 coordinator cumulative watermark와 ledger의 durable projection
idempotency를 그대로 거친다. restart 또는 stream gap에서는 durable deferred state가
지목한 managed decrease dependency만 bounded `get_order` query를 받으며, 정상
no-conflict 경로에는 새 network round trip이 없다.

이미 checkpoint된 primary client
ID가 stale deferred state보다 우선하므로 recovery가 semantic replacement를 만들지
않는다.

## Checkpoint, outbox, recovery

`ExecutionRepository.save_checkpoint()`는 coordinator writer 하나에 대해 완전한
`ExecutionCheckpoint` 하나를 atomic replace해야 합니다. 이 aggregate에는 주문,
누적 watermark, unmatched update, pending event가 함께 들어갑니다.

event는 `EventSink.emit()` 전에 checkpoint되고 호출 성공 전까지 pending으로 남습니다.
sink 실패는 durable order command를 막지 않습니다. recovery나 이후 lifecycle pass가
같은 `event_id`로 다시 전달합니다.

이는 at-least-once delivery 계약이며 sink-side
idempotency가 필요합니다. It is not an exactly-once guarantee across the repository
and an external database, notification, or other side effect. multi-writer fencing은
이 계약 밖입니다.

strategy ownership projection은 일반 event delivery보다 좁고 강합니다. managed
`FILL_APPLIED`는 변경된 `Trade`와 `event_id`/client-order cumulative watermark를 한
SQLite transaction으로 commit합니다. duplicate, late update, process restart,
redelivered close event는 두 번 적용될 수 없습니다. projection 실패는 operations
sink에 전달한 뒤 다시 raise해 coordinator durable outbox에 남깁니다. managed strategy
identity가 없는 fill은 external evidence로 남고 임의 귀속하지 않습니다.

### 실거래 슬리피지 기록

coordinator는 명시 주문 가격을 우선하고, 가격이 없는 시장가는 주문 결정의
`OrderIntent.reference_price`를 기준으로 삼습니다. 이를 checkpoint outbox의
`FILL_APPLIED.reference_price`에 보존하고 `LedgerFedSink`가 nullable
`Order.reference_price`로 저장합니다.

체결 기록과 cumulative watermark가 같은
SQLite transaction에 들어가므로 중복·재시작·수수료 재저장은 다시 합산하지 않습니다.
알림은 보호 주문 장부와 별개로 이 저장된 기준을 읽습니다.

기존 `Order.slippage`·`Trade.slippage`는 퍼센트가 아닌 비음수 quote 통화 금액입니다.
실거래에서는 `|체결가−기준가| × 신규 귀속 체결량 × trade.multiplier`를 기록합니다.
OPEN은 합계를 초기화하고 ADD/REDUCE/CLOSE는 신규 증분만 더합니다.

초과 청산은
전략이 실제 소유한 수량만 측정합니다. 체결가에 이미 반영된 영향을 cash·net PnL에서
다시 차감하지 않으며 기존 백테스트 비용·손익 계산과 checkpoint 상태 digest는
바꾸지 않습니다. 모델 dict와 백테스트 checkpoint는 미설정 live reference를 생략하고
이전 기록을 읽을 때 None으로 복원합니다.

알림과 Console 주문의 `slippage_pct`는
`(체결가/기준가−1) × 100 × 방향`입니다. 매수 방향은 +1, 매도는 −1이므로
불리한 체결은 양수, 유리한 체결은 음수입니다. 기존 금액 필드에는 양쪽의 절대
크기를 합산합니다. Console 거래 퍼센트는 이 총액을 모든 체결의 기준 명목금액
합계(`기준가 × 수량 × multiplier`)로 나눈 절대 크기이며 signed 수익률이 아닙니다.

Console은 기존 numeric `slippage`를 유지하고 `slippage_availability`와 nullable
`slippage_pct`를 추가합니다. 주문에는 `reference_price`도 제공합니다. 모든 체결이
측정됐으면 `available`, 일부만 측정됐으면 `partial`, 없으면 `unavailable`입니다.

완전 측정 전 거래 퍼센트는 null입니다. 기준가·필수 가격 관측이 없거나 유효하지
않으면 미측정이며, 유효한 기준과 같은 체결은 측정된 0입니다. 화면은 미측정·부분
합계를 숫자로 인증하지 않고, 주문별 기준과 signed 퍼센트를 표시합니다.

필드 없는 기존 모델 dict·SQLite·pending event는 읽을 수 있습니다. writable local
store는 nullable 열만 추가하고 read-only legacy 조회는 DB를 변경하지 않습니다.

근거 없는 legacy 0·nonzero와 availability 없는 이전 Console 응답은 미측정으로
취급하며 과거 backfill은 수행하지 않습니다. 새 event 필드를 담은 checkpoint는
이 버전 reader가 필요하고, 이전 strict reader로 rollback해 읽을 수는 없습니다.

Grid order는 durable level key를 `tag`로 사용합니다. 부분 체결된 terminal level은
귀속 후 retire하고, zero-fill terminal level만 deterministic한 새 wire ID로 re-arm할 수
있습니다. pending re-arm과 복원한 checkpoint가 같은 attempt의 두 번째 제출을 막습니다.

Absence from an open-order snapshot is not terminal evidence. `recover()`는 소유한
주문을 명시적으로 식별하는 관측만 적용합니다. snapshot에 없는 주문은 이후 terminal
관측이 결과를 확인할 때까지 계속 소유합니다.

## Position reconciliation

거래소는 계좌 actual state의 정본으로 남습니다. ledger는 strategy attribution에만
정본이며 advisory residual `Q_external = Q_exchange - ΣQ_strategy - Q_manual`을 보고합니다.

`Q_manual`은 운영자가 예약 owner `manual` 아래에 자기 몫으로 둔 수량입니다. residual이
0이 아니어도 external/manual 주문·포지션을 adopt·cancel·replace·flatten하지 않으며,
그 사실만으로 판단이나 routing을 halt하지 않습니다.

`reconcile_position()`은 소비자의 trade book을 바꾸지 않고 분류합니다. `MATCHED`,
`DEFERRED_RECENT_FILL`, `MISSING`, `DISCOVERED`, `QUANTITY_CHANGED`, `SIDE_CHANGED`를
반환합니다. fill 후 30초 동안 missing position은 `DEFERRED_RECENT_FILL`입니다.
호출자가 venue minimum quantity를 넘기면 그보다 작은 dust는 absent로 취급합니다.

일시적이지 않은 mismatch는 모두 persisted `POSITION_RECONCILIATION_REQUIRED` event를
`INFO` severity로 발행하고 expected/observed direction과 quantity를 담습니다.
recent-fill deferral은 legacy `WARNING` 가시성을 유지합니다. routing과 rendering은
소비자가 소유하며 canonical 계층은 이를 새로운 critical alert 정책으로 승격하지
않습니다.

## 거래소 근거

fail-closed cancel과 watermark 규칙은 현재 공식 venue 계약과 일치합니다.

[Binance USD-M New Order](https://developers.binance.com/docs/derivatives/usds-margined-futures/trade/rest-api/New-Order),
[Bybit V5 Place Order](https://bybit-exchange.github.io/docs/v5/order/create-order),
[Bybit cancellation](https://bybit-exchange.github.io/docs/v5/order/cancel-order)은
비동기이며, [Bybit private order stream](https://bybit-exchange.github.io/docs/v5/websocket/private/order)은
중복 terminal message와 cumulative execution quantity를 명시합니다.

[Binance USD-M cancel response](https://developers.binance.com/docs/derivatives/usds-margined-futures/trade/rest-api/Cancel-Order)는
누적 `executedQty`와 client order identity를 반환합니다.

connector 설정과 parsing은
[Live exchange access](live-exchange.md)에 계속 기록합니다.

## 전략이 함께 읽는 라이브 봉

런은 봉 시리즈 하나를 모든 전략을 위해 한 번만 읽습니다. 런이 봉 캐시 하나를
만들고 구동되는 전략마다 그 캐시를 구독하므로, 시리즈의 키는 전략이 아니라
종목과 timeframe입니다.

- **시리즈당 한 번 읽기.** 진행 중인 읽기에는 다시 요청하지 않고 합류하며, 이번
  그 시점에 성공한 읽기는 모든 전략에 유효합니다. 진입 lead 구간 안에서는 선진입
  판단마다 읽고, 구간 밖에서는 직전 봉을 받은 뒤로 봉마다 한 번 읽습니다.
- **실패는 남기지 않습니다.** 실패한 읽기를 기다리던 전략은 모두 그 실패를 보고,
  다음 요청은 거래소에 다시 묻습니다. 한 전략이 포기해도(판단 취소·시간 초과)
  다른 전략이 기다리는 읽기는 취소되지 않습니다.
- **이력.** 시리즈의 첫 읽기 길이와 보관 길이는 그 시리즈를 읽는 전략이 선언한
  가장 긴 이력을 따릅니다. 각 전략은 혼자였을 때 읽었을 창을 봅니다. 처음 본
  frame에서 자기가 선언한 최신 봉들, 그 뒤에 들어온 모든 봉, 그리고 자기 보관
  길이까지입니다. (예외는 봉 저장소로 채운 첫 읽기입니다. 혼자였다면 선언한 이력
  위에 저장소 끝부터 지금까지의 봉도 함께 들고 있었겠지만, 공유할 때는 선언한
  이력만큼 봅니다.) 더 긴 이력을 선언한 전략이 나중에 시리즈를 읽기 시작하면 다음
  읽기는 창 전체를 다시 읽습니다. universe에서 종목이 빠진 전략은 그 종목을
  놓을 뿐이고, 다른 전략이 읽는 동안 시리즈와 봉, refresh 커서는 남습니다.
- **스냅샷.** 각 전략은 받기 단계가 끝날 때(판단의 읽기 뒤, 그리고 종목별 재시도
  뒤에 다시) 읽을 것을 고정합니다. 그래서 한 판단이 어떤 timeframe은 받은
  그대로, 다른 timeframe은 다른 전략이 그 뒤에 받은 대로 섞어 읽지 않습니다.
- **상한 하나.** 진행 중인 봉 읽기는 전략마다 8개가 아니라 런 전체에서 최대
  8개입니다.
- **공유 대상.** 같은 방식으로 읽는 전략끼리만 시리즈를 공유합니다. 같은
  calendar, 같은 봉 저장소, 요청에 쓰는 timeframe 표기도 같아야 합니다(`60m`과
  `1h`는 따로 읽습니다).

공유하지 않는 것: 분석 frame, 전략의 읽기 기준 시각(진입 lead 포함), 그리고
전략에 넘기는 frame. 넘기는 frame은 읽기 전용 봉 열의 사본입니다.

## 전략은 함께 판단한다

봉 마감은 그 봉이 닫힌 모든 전략에 한꺼번에 묻습니다. 봉을 읽고 판단하는 일은 다른 전략의 읽기,
판단, 주문을 기다리지 않습니다. 그래서 봇의 마지막 전략이 다른 전략이 모두 읽고
판단하고 제출한 뒤에야 판단하는 일이 없어졌습니다.

제출은 판단이 끝난 순서대로 한 전략씩 합니다. 주문이 거치는 관문(계정 한도, 같은
종목 레버리지, 안전 래치, 거절 연속 횟수)은 계정이 들고 있고 이미 요청한 것을
읽습니다. 그래서 각 전략의 주문은 앞 전략의 주문 뒤에 관문을 지나고, 그 전략의
체결 보호까지 마친 뒤에 다음 전략의 주문이 들어갑니다.

먼저 판단을 끝낸 전략은
가장 느린 전략을 기다리지 않습니다. 따라서 계정 한도가 거의 찬 경우 어느 전략이
먼저 들어가는지는 그 마감에 각 전략이 판단한 속도에 달려 있고, 고정 순서로
전략을 도는 백테스트와 다를 수 있습니다.

한 전략이 판단에 실패하면 그 전략의 주문만 잃습니다. 제출이 깨지면(그 제출로 생긴
체결의 손절 주문 제출 포함. 손절 callback 자체의 실패는 로그만 남기고 다음 마감에
맡깁니다) round가 실패하고, 그 사이 자기 차례를 기다리던 전략도 제출하지 않습니다. 깨진 것이 진입을
막아 두는 장치일 수 있기 때문입니다. 예를 들어 기록하지 못한 안전 halt가 그렇습니다.

round가 도는 중에 일시정지가 들어오면, 아직 판단을 시작하지 않은 전략에는 묻지
않습니다. 다른 전략의 답은 진입만 빼고 그대로 보냅니다.

포트폴리오 목표 전략은 함께 판단하지 않는 예외입니다. 그 판단은 계정 전체를
읽습니다. 거래소 순포지션과 모든 전략의 ledger를 대조하고, 잔고와 모든 대기 주문이
잡는 증거금도 봅니다. 그래서 다른 전략의 제출 사이, 제출 차례 안에서 판단하고 같은
차례에 제출합니다. 이 전략이 있는 봇에서도 다른 전략은 함께 판단하지만, 포트폴리오
목표 전략이 판단하는 동안 판단을 끝낸 전략은 그 차례가 끝난 뒤에 제출합니다.

그 밖에 전략이 판단 중에 읽고 쓰는 것은 자기 것입니다. ledger의 포지션과 왕복
거래, 주문 장부의 주문, trade store의 기록(store는 한 번에 한 호출씩 씁니다)이 모두
전략 기준으로 나뉘어 있고, 전략들이 판단하는 동안 전략의 주문은 제출 차례를 통해서만
거래소에 갑니다.

그 단계 밖에서 나가는 주문은 차례를 거치지 않습니다. tick 사이
체결에 거는 손절, 주문이 정리된 뒤 재개되는 청산, 요청 안에서 바로 처리되는 운영자
주문 명령이 그렇습니다. 이 중 판단 도중에 들어올 수 있는 것은 뒤의
둘뿐이므로, 포트폴리오 목표 전략의 판단은 함께 판단하기 전과 마찬가지로 이런 주문과
겹칠 수 있습니다.

## 저장 파일 읽기와 메모리

라이브 프로세스는 시작 seed와 콘솔 기간 조회를 위해 저장된 캔들 파일(feather,
시리즈당 파일 하나)을 읽습니다. 일부만 쓰려고 파일 전체를 읽지 않습니다. feather
파일은 따로 압축된 record batch의 목록입니다(수십만 행짜리 15m 시리즈는 파일당 약
4개). seed는 마지막 batch부터 거꾸로 열고, 캘린더가 여는 최신 `last`개 봉이 모이면
멈춥니다.

기간 조회는 open time이 `[start, end)`에 닿는 batch만 엽니다. 읽은
batch만 정규화하고, 읽기 사이에 파일 크기의 프레임을 들고 있지 않습니다. 두 경로는
읽은 뒤 `pyarrow.default_memory_pool().release_unused()`를 호출해 압축 해제에 빌린
메모리를 Arrow 풀이 돌려주게 합니다. parquet(주식) 파일과 백테스트 로딩은 그대로입니다.
읽지 않은 batch는 검증하지 않고, 그것들이 남긴 봉보다 오래됐는지만 확인합니다.
그렇지 않으면 파일 전체를 읽습니다.

이유는 측정으로 확인했습니다. 끝부분만 쓰려고 15m 파일 전체를 읽고 정규화하면
Arrow의 mimalloc 풀이 압축을 푼 크기만큼을 쥐고 스스로 반납하지 않아, 봇의 RSS가
시작 직후 수백 MB 부풀고 그대로 유지됐습니다. 한 호스트에서 15m 파일 11개 복사본,
`last=1000`, 각 3회 측정한 anonymous RSS입니다(읽기 전 약 61 MB).

| 단계 | 파일 전체 읽기 | batch 읽기 + 반납 |
| --- | --- | --- |
| seed를 시리즈당 한 번 | 220-229 MB | 116 MB |
| seed를 두 번 | 268-294 MB | 77-99 MB |
| 콘솔 기간 조회 33페이지 후 | 332-352 MB | 132-163 MB |

seed는 시리즈당 0.04초에서 0.05-0.06초가 됐습니다. 기간 조회는 파일 전체 캐시 프레임
대신 batch를 다시 읽습니다: 페이지당 0.014초에서 0.065초.

라이브 프로세스의 메모리를 조사하려면 `OHLRYN_MEMORY_DIAGNOSTICS=1`을 켜고
(`ohlryn.application.live.memory_diagnostics` 참고) 보고서의 RSS와 `tracemalloc`
추적 합계를 비교합니다. 추적 합계에 없는 RSS 증가는 Python 할당기 밖(Arrow나 C
라이브러리의 풀)에서 나온 것이며, Python 객체 수를 세어서는 찾을 수 없습니다.

## 라이브 거래 알림

Standalone application의 built-in Telegram provider는 실행 outbox와 별도의
`telegram-receipts.sqlite3`에 체결 알림 대상과 확인 진행 상태를 저장합니다.
체결은 포지션 원장에 먼저 적용하고 알림 대상으로 저장한 뒤 outbox에서 넘깁니다.
수수료·보호 확인을 기다리는 동안에도 다음 체결과 전략의 보호 집행은 계속됩니다.

정상 체결은 전략 이름/ID·거래 ID, 체결, 청산 손익, 보호, 비용, 사유·시간을
항목 제목과 빈 줄 없이 간결한 줄로 보냅니다. 진입 증거금·레버리지는 체결 줄에,
비용은 한 줄에 묶고 추가 진입·부분 청산에는 남은 수량을 표시합니다.
첫 거래소 체결 이벤트 시각부터 최대 10초 동안 비용과
보호 근거를 모읍니다. 같은 주문의 추가 체결·조회·재시작은 이 상한을 늦추지 않습니다.

체결을 묶으면 수량·평균 체결가와 첫~마지막 이벤트의 초 단위 KST 범위를 표시합니다.
현재 polling 간격은 0.5초입니다. 개별 알림 주기는 원장에서 열린 거래와 알림을
기다리는 거래를 읽고, 그 읽기 동안 체결 전달을 붙잡지 않습니다. 보호 주문 근거는 실행
코디네이터의 메모리 장부에서 읽으며, 시작 직후 장부 복구 전에는 확인 중으로 남깁니다.

Live runner 밖에서 `TelegramNotifier`를 쓰면 복구를 마친 뒤
`notifier.observe_orders(coordinator.orders)`로 장부를 직접 연결해야 합니다. 연결하지 않으면
거래소 보호와 청산 후 주문 정리가 계속 확인 중으로 나가고(봇 보호는 장부 없이 확인합니다),
슬리피지는 별도로 체결에 저장된 기준 가격을 읽습니다. 거래소 근거가 아직 필요한 알림은 대기열에
계속 남고, 매 주기 해당 거래를 다시 읽습니다.

봇 보호는 성공한 전략 콜백의 저장 근거로, 거래소 보호는 현재 가격·잔여 수량·주문
소유권이 맞고 독립적인 venue 관측이 있는 활성 주문으로 판정합니다. 제출 ACK만으로
`거래소 ✓`를 표시하지 않습니다. 미사용 TP는 생략하며 부분 TP는 실제 활성 단계의
비중을 표시합니다. SL/TP 체결은 부분/전체 청산의 사유로 표시합니다.

수수료는 소유한 전체 체결 수량을 덮는 execution history를 확인한 뒤 표시합니다.
빈/불완전 내역은 기존 비용 worker가 재확인하며, 확인된 0과 미확인을 구분합니다.
한 주문이 여러 알림으로 나뉘면 수수료는 주문 누적값임을 명시합니다. 전체 청산에는
전체 거래 수수료와 확인된 펀딩을 표시하고, 미수집 펀딩은 미확인으로 남깁니다.

현금 계좌(`MARGIN_SUPPORTED = False`)에는 펀딩이 없으므로 비용 worker가 거래소에 묻지
않고 빈 펀딩 원장을 확정하며, 알림에도 펀딩 문구가 없습니다.
기존 `trade.pnl`의 실현 손익과 `pnl_pct`/청산 아이콘 기준은 바꾸지 않습니다.
주문 기준 가격이 남아 있으면 체결 평균가와 비교한 슬리피지를 측정하며,
매수/매도 모두 불리한 체결을 양수로 표시합니다. 기준 가격이 없으면 미측정입니다.

보호 실패는 비용을 기다리지 않고 알리며, 지연 항목 확인·보호 복구는 후속 메시지로
보냅니다. 거래 없는 보호 가격 변경은 최초 설정/본전 이동을 즉시 보내고,
연속 변경은 첫 변경부터 고정된 60초 창으로 묶습니다. 거래에 따른 보호 변경은
거래 알림에 포함합니다. pending 알림과 변경 묶음, 실패/복구 상태는 재시작 후 이어집니다.

### 포트폴리오 결과 알림

새 built-in 포트폴리오 실행은 정상 주문별 체결·보호 초기 설정·개별 비용 후속 대신
리밸런싱 결과 요약 1건을 보냅니다. 정상 시작·ACK·부분 체결·진행 알림은 없습니다.
진단 실패는 서로 다른 사유별로 묶어 1건씩 보내고 같은 target 복구 후 완료는 허용합니다.
주문 없는 변경 없음 완료는 무알림입니다.

귀속은 전송 전에 저장한 `portfolio.order:{client_order_id}`의 target·단계 연결입니다.
전략 ID·시각·tag만으로 독립 손절·익절·수동 청산을 숨기지 않습니다. 이관된 과거
v1 주기는 개별 알림 정책을 유지하며 소급 요약하지 않습니다. 보호 실패·복구와
venue/원장 불일치 경고는 즉시 유지합니다. 긴급 보호 projection은 요약의 시세 조회보다
먼저 처리하고, 느린 가격 보강은 250ms로 제한해 미실현 평가를 미확인으로 남깁니다.

정상 완료는 최종 대조 뒤 최대 10초 동안 비용·보호 확인을 보강합니다. 이번 target의
고유 청산·축소 증분에서 발생한 가격 손익과 청산·축소·신규·증액 수수료를 표시하며,
전체 비용이 확인된 때만 차감 후 금액을 표시합니다. 과거 축소 손익·target 밖 진입
수수료·펀딩은 제외합니다. 거래 생애 손익이나 개별 수익률 평균을 포트폴리오 주기
수익률로 부르지 않습니다. 실제 남은 보유의 미실현은 현재 읽기 전용 평가 가격으로
별도 표시하며 가격이 없으면 0이나 과거 가격 대신 미확인입니다.

구성과 보호는 전송 시점의 실제 보유를 보여 줍니다. 10초 대기 중 손절이 나면 완료 당시
목표 대조와 이후 구성 변경을 구분합니다. 차등 목표 증거금 비중은 전략 배정 자본과
저장된 공통 스케일을 분모·축소 기준으로 사용하며 dust나 변경 구성을 목표와 정확히
일치한 비중으로 표시하지 않습니다. built-in runner는 현재 가격을 자동 연결합니다.

별도 notifier 사용자는 `observe_portfolio_prices(market.get_current_price)`로 연결할 수
있고, 연결하지 않으면 현재 미실현 평가를 미확인으로 남깁니다.

built-in runner는 venue의 결제 통화와 현금 계좌 여부도
`observe_venue(market.balance_currency, cash_account=...)`로 연결합니다. 금액 단위는 그
통화입니다(KIS 종목 `AAPL`처럼 심볼에 quote 통화가 없어도 맞습니다). 현금 계좌에서는
진입 알림이 증거금·배율 대신 금액을, 청산 알림이 펀딩 문구 없이, 포트폴리오 요약이
숏 줄 없이 `목표 금액` 기준을 표시합니다. 연결하지 않으면 심볼에서 통화를 읽고
증거금 표기를 유지합니다.

완료 또는 영구 중단된 리밸런싱의 전체 수수료가 확인되면 집계 비용 후속을 최대 1건
보내며 최신 실현손익·수수료·차감 후 금액을 함께 표시합니다. ACK-only 상태에서
중단된 주문은 금융 집계를 열어 두며, 아직 체결 행이 없다는 이유로 미종료 주문의
수수료를 최종 0으로 확정하지 않습니다.

종료 상태·누적 수량은 execution outbox
ACK 전에 독립 journal table에 저장해 worker crash·오래된 결과 state write·terminal
snapshot 만료·재시작에도 보존합니다. 늦은 terminal 체결로 확정 금액이 바뀌면 비용
확인의 무효화 상태를 중간에 polling하지 않았어도 변경을 감지합니다.

잔여 실행이 있는 일시 실패는 이 최종
후속을 소비하지 않습니다. 결과 payload·상태 receipt·target/결과 종류 dispatch claim은
`telegram-receipts.sqlite3`에 원자적으로 저장하며 실패 뒤 완료는 별도 결과로 허용합니다.
재시작은 claim된 요약이나 과거 완료 거래를 다시 발송하지 않습니다.

Dispatch receipt는 **로컬 전송 큐에 넣기 전의 claim**입니다. 실제 Telegram 수신
확인이나 exactly-once 전송 증거가 아닙니다. claim과 enqueue 사이의 crash 또는
transport retry 실패로 알림이 유실될 수 있으며, 운영 rendering/delivery 확인은
배포 후 별도로 수행해야 합니다. 종료가 10초 상한보다 빠르면 알림은 강제 전송하지
않고 다음 시작 때 이어갑니다.
