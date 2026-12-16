---
title: "거래소별 지원 범위"
section: "엔진 동작 원리"
purpose: "거래소마다 지원하는 주문과 조회 방법을 비교합니다."
---

# 라이브 거래소 접속

`ohlryn.live`는 실제 거래소 계좌를 읽고 씁니다. 잔고, 포지션, 주문, 체결,
펀딩, 그리고 그것들을 실시간으로 알려주는 WebSocket 스트림을 다룹니다.

인증된 거래소 transport는 optional extra입니다. 커넥터 계층은 호출자가
주입한 credential을 사용하며 스스로 찾아내지 않습니다.

!!! warning "커넥터는 lifecycle owner가 아닙니다"

    여기에는 무엇을 거래할지 정하는 것이 없습니다. 커넥터는 인증된 transport와
    parsing을 수행합니다. 별도의 [라이브 실행 생명주기](live-execution.md)가 canonical
    주문 상태와 recovery를 소유합니다. [라이브 application](guide/live-trading.md)이
    전략을 조합하고 schedule을 구동하며, custom host도 이 library seam을 직접
    조합할 수 있습니다.

## 설치

레포지토리 checkout에서 설치합니다(아직 package index에 배포되지 않았습니다):

```
pip install '.[live]'
```

기본 설치에는 HTTP·WebSocket 클라이언트가 아예 없습니다. 백테스트는 소켓을 열지
않기 때문입니다. extra 없이 `ohlryn.live`를 호출하면 `LiveDependencyError`가
나며, transport 계층 내부에서 나온 `ImportError` 대신 위 명령을 알려줍니다.

## credential은 주입받지, 찾지 않습니다

커넥터는 credential **값**을 받습니다.

```python
from ohlryn.live import BinanceFuturesClient, BybitFuturesClient, Secret

client = BinanceFuturesClient(api_key=Secret(api_key), secret_key=Secret(secret_key))
# The same credential boundary applies to Bybit.
bybit = BybitFuturesClient(api_key=Secret(api_key), secret_key=Secret(secret_key))
```

`ohlryn.live`는 환경변수를 읽지 않고, account profile을 해석하지 않으며, 자신이
어느 계좌를 거래하는지 알지 못합니다. 배포가 사용하는 환경변수의 **이름**은 봇
문서가 적고(`api_key_env`, `secret_key_env`, …),
`ohlryn.application.live.account.resolve_credentials`가 그 값을 읽어 여기로 넘깁니다.

`Secret`은 문자열과 표현을 기본적으로 가리고, 서명·인증 transport 경계에서 명시적으로
`reveal()`을 호출할 때만 원문을 반환합니다. 각 커넥터의 `REQUIRED_CREDENTIALS` 선언을
사용하면 resolver가 거래소별 분기 없이 네트워크 접근 전에 설정을 검증할 수 있습니다.

이 분리 덕분에 커넥터 하나가 여러 계좌를 감당할 수 있고, credential이 run
artifact로 새어 나갈 수 없습니다. 이 패키지는 계좌와 비밀값의 대응 관계를 아예
가지고 있지 않기 때문입니다.

### credential 없이: 공개 시장만

Binance와 Bybit 커넥터는 credential 없이도 만들 수 있습니다. 모의 거래(paper)
실행이 시장을 읽는 방식입니다([모의 거래](guide/live-trading.md#모의-거래paper)).

```python
market = BinanceFuturesClient()  # both keys or neither
await market.initialize()
frame = await market.fetch_ohlcv("BTC/USDT:USDT", "1m", limit=100)
```

이런 클라이언트는 봉·가격·종목 규칙·정산된 펀딩비를 읽고, 계좌에 속한 것은
읽지 않습니다. 서명이 필요한 요청은 아무것도 보내기 전에 `CredentialsNotGiven`을
냅니다. Binance에서는 주문이 rate-limit 슬롯을 잡기 전에 거부됩니다.
Binance에서 `initialize()`는 계좌에만 물을 수 있는 주문 rate limit을 건너뛰고,
`get_max_leverage()`는 계좌의 레버리지 브래킷을 묻지 않고 `None`(모름)을
답합니다. 스트리밍할 계좌가 없으므로 `order_stream()`은 `UnsupportedOperation`을 냅니다. 어떤 클라이언트인지는
`public_only`로 알 수 있습니다. KIS는 공개 쪽이 없어 항상 credential이 필요합니다.

## 시계 동기화와 제한된 timestamp recovery

Binance와 Bybit에서 `initialize()`는 먼저 거래소의 public server-time endpoint를
표본화합니다(KIS는 서명 timestamp가 아니라 토큰으로 인증하므로 시계 표본을 뜨지
않습니다). offset은
응답이 지연 없이 왔다고 가정하지 않고 local 전송·수신 시각의 midpoint를 사용합니다.
동시에 발생한 timestamp refusal은 refresh 하나를 공유하며, 이미 기다리던 caller가
또 다른 refresh를 시작하지 않도록 generation을 확인합니다.

| 거래소 | 명시적 refusal | 자동 semantic retry |
| --- | --- | --- |
| Binance USDⓈ-M | signed `GET`이 `-1021` 반환 | 동기화한 뒤 새 timestamp와 signature로 그 read를 한 번 더 전송 |
| Binance USDⓈ-M | signed write가 `-1021` 반환 | 없음. refusal을 그대로 올림 |
| Bybit V5 | signed request가 `10002` 반환 | 동기화한 뒤 같은 query 또는 JSON body를 새 timestamp와 signature로 한 번 더 전송 |

recovery는 위의 parsed venue refusal만으로 시작합니다. timeout, connection loss,
ambiguous HTTP 5xx, unknown error는 이 recovery에 들어오거나 clock refresh를
시작하지 않으며, 이번 변경은 connector의 기존 transport/error retry 정책을 넓히지
않습니다. 그 기존 정책은 일부 connection·server·rate-limit 실패 뒤 signed write를
별도로 다시 보낼 수 있습니다. timestamp recovery 직후 한 번 보낸 요청은 최종
시도이며, 그 transport 또는 application error는 기존 정책에 다시 넣지 않고 그대로
올립니다. startup 동기화가 실패하면 host clock으로 initialization을 계속합니다.
refusal recovery 중 동기화하지 못하면 그 refusal을 올리고, 재시도한 요청도 timestamp
refusal을 받으면 두 번째 refusal을 그대로 올립니다.

이 동작은 2026-08-23에 Binance 공식
[timing security](https://developers.binance.com/docs/derivatives/usds-margined-futures/general-info),
[error codes](https://developers.binance.com/docs/derivatives/usds-margined-futures/error-code),
[server-time endpoint](https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Check-Server-Time)와
Bybit 공식 [authentication window](https://bybit-exchange.github.io/docs/v5/guide),
[`10002` definition](https://bybit-exchange.github.io/docs/v5/error),
[server-time endpoint](https://bybit-exchange.github.io/docs/v5/market/time),
[`pybit` retry classification](https://github.com/bybit-exchange/pybit/blob/master/pybit/_http_manager.py)을
대조했습니다.

## 계좌 읽기

```python
await client.initialize()

balances = await client.get_balance()
settlement_balance = balances[client.balance_currency]
positions = await client.get_positions()

for position in positions:
    print(position.symbol, position.direction, position.position_amount)

await client.close()
```

best-effort clock 표본화(있는 거래소의 경우) 뒤 `initialize()`는 거래소의 종목 제약과 주문 rate
limit을 불러옵니다. 거래 전에 한 번 호출하세요. 수량과 가격은 여기서 불러온 값에
맞춰 양자화되며, 양자화되지 않은 주문은 거절됩니다.

페어는 어느 쪽 표기든 됩니다. Ohlryn이 쓰는 `BTC/USDT:USDT`도, 거래소가 쓰는
`BTCUSDT`도 받습니다.

## 커넥터가 보고하는 값

거래소 응답은 그 자체로 별도의 값이며, 전략이 보는 `ohlryn.models.trade`의 도메인
타입과 분리되어 있습니다. `ExchangeOrder`는 거래소가 주문에 대해 말한 것이고,
`Order`는 전략의 회계가 그것을 해석한 결과입니다. 둘 사이의 변환은 소비자의
정책이므로 어떤 커넥터도 대신 하지 않습니다.

그중 둘은 특히 주의해서 읽을 값입니다.

**포지션 증거금은 진입 기준입니다.** 거래소는 포지션의 초기 증거금을 *mark* 명목
기준으로 발표하는데, 이 값은 시세를 따라 움직입니다. `ExchangePosition.initial_margin`은
대신 진입 평단 기준으로 실제로 투입된 증거금입니다. 자신의 진입 기록과 대조하는
쪽이 필요로 하는 것은 이쪽입니다.

**포지션 slot과 방향은 서로 다른 사실입니다.**
`ExchangePosition.position_side`는 거래소가 준 position-mode slot을 보존합니다.
one-way mode에서는 `BOTH`, hedge mode에서는 `LONG`/`SHORT`입니다. `direction`은
실제 열린 수량이 long인지 short인지 나타내며, `position_amount`는 항상 절댓값입니다.
거래소가 소수 레버리지를 줄 수 있으므로 leverage는 `float`입니다.

**관측된 비용은 모델링된 비용이 아닙니다.** `ObservedCostEvent`는 거래소가 실제로
청구한 금액입니다. 백테스트가 모델링하는 비용과는 의도적으로 다른 값이며, 둘을
더해서는 안 됩니다. `amount`의 부호는 거래소가 어떻게 부호를 붙였든 상관없이
원장이 읽는 방식을 따릅니다. **양수는 지불, 음수는 수취입니다.**

관측된 비용에는 계좌 식별자도, raw payload도 들어 있지 않습니다. 계좌는 배포의
비밀이고 raw row는 거래소의 사적인 형태입니다. 둘 중 하나가 필요한 소비자는 자기
기록을 따로 가집니다.

## 거래소가 하지 않는 일

거래소마다 제공하는 기능이 다르고, 이 계약은 그렇지 않은 척하지 않습니다. 답할 수
없는 곳에서는 빈 값으로 답하는 대신 그렇다고 말합니다.

- 거래소가 제공하지 않는 기능은 `UnsupportedOperation`을 냅니다. 미지원 원장 조회는
  빈 원장이 아니며, 둘을 같게 취급하면 계좌가 아무것도 청구받지 않았다고 말하는
  셈이 됩니다.
- `get_max_leverage()`는 최대 레버리지를 알 수 없을 때 `None`을 반환합니다. `None`은
  0이 아니라 모른다는 뜻입니다. 주문 진입을 막는 가드는 이 값을 통과시켜야 합니다.
  그러지 않으면 레버리지 구간을 발표하지 않는 거래소의 모든 페어가 막힙니다.
- `get_all_futures_pairs()`는 커넥터가 페어를 열거하지 않을 때 빈 리스트를
  반환합니다. 이는 거래소에 페어가 없다는 뜻이 아닙니다.
- `get_funding_rates(symbol, start, end)`는 거래소가 *정산*해 모두에게 공표한
  펀딩비를 오래된 순서로 `FundingRate` 값으로 돌려줍니다(거래소가 비율 옆에 가격을
  공표하지 않으면 `mark_price`는 `None`). 시장 데이터이지 계좌 원장이 아닙니다.
  원장은 `get_funding_fee_events()`입니다. Binance와 Bybit가 구현하고, 그 밖에서는
  `UnsupportedOperation`을 냅니다.
- Bybit UTA는 margin mode를 계좌 전체 설정으로 제공합니다. 공용
  `set_margin_mode(symbol, ...)`는 Bybit에서 명시적으로 미지원입니다. 이 호출이
  관련 없는 포지션까지 바꾼다면 symbol-scoped 계약을 위반하기 때문입니다.

### 거래 전 margin mode 보장

live runner는 binding batch마다 `ensure_margin_mode(symbols, desired_mode)`를
한 번 호출하고, 성공한 뒤에만 symbol별 leverage 설정·복구·주문을 진행합니다.
동일 symbol의 leverage 충돌은 이 호출 전에 거부합니다. 적용 범위는 connector가
소유하며, 기본 구현은 각 instrument에 기존 setter를 호출해 Binance 동작을 유지합니다.

Bybit linear는 비어 있지 않은 batch에 signed `GET /v5/account/info`를 한 번
호출합니다. 알려진 UTA status(`3`, `4`, `5`, `6`)에서 `cross`는 `REGULAR_MARGIN`,
`isolated`는 `ISOLATED_MARGIN`과 정확히 일치해야 합니다. Portfolio margin,
classic·미지 계정, 필수 필드 누락·미지 값, 불일치·조회 실패는 leverage·주문 전에
중단합니다. 무관한 optional/deprecated 필드는 무시합니다. 폐기된 symbol endpoint와
account-wide margin write는 호출하지 않으며 계정 mode 변경은 별도 operator 행동입니다.

universe 재선정 등 새 binding batch에서는 다시 조회합니다. 영구 cache나 다른 actor의
이후 계정 변경까지 보장하는 계약은 아닙니다. 기존 transport retry 정책을 유지하며,
orders-disabled 실행은 margin assurance와 leverage write를 모두 건너뜁니다.

2026-09-11 공식 [account info](https://bybit-exchange.github.io/docs/v5/account/account-info),
[account modes](https://bybit-exchange.github.io/docs/v5/acct-mode),
[margin mode 값](https://bybit-exchange.github.io/docs/v5/account/set-margin-mode),
[V5 changelog](https://bybit-exchange.github.io/docs/changelog/v5)와 대조했습니다.

## 스트림

스트림 매니저는 WebSocket 연결을 유지하고, 재연결이 일어나면 요청했던 구독을 다시
등록합니다.

```python
from ohlryn.live import BinanceStreamManager, BybitStreamManager, StreamType

stream = BinanceStreamManager(stream_type=StreamType.FUTURES)
await stream.start()
stream.add_stream_data_handler("btcusdt@markPrice@1s", on_mark_price)
await stream.subscribe("btcusdt@markPrice@1s")

bybit_stream = BybitStreamManager(stream_type=StreamType.FUTURES)
await bybit_stream.start()
await bybit_stream.subscribe("tickers.BTCUSDT")
```

구독한 내용은 연결보다 오래 남습니다. Binance는 단일 연결을 24시간 후에 끊으므로
재연결은 사고가 아니라 정상 동작이며, 매니저가 새 소켓에 구독을 다시 올립니다.

시장 스트림에는 수신 타임아웃이 있습니다. 이 스트림은 계속 데이터를 밀어 넣기
때문에 조용해졌다는 것은 거래소가 전송을 멈췄다는 뜻이고, 그것을 멀쩡한 소켓과
구분해 주는 것은 타임아웃뿐입니다. private 스트림에는 타임아웃이 없습니다. 활동이
없는 계좌는 원래 조용하며, 여기에 타임아웃을 두면 잘 동작하는 연결을 다시 맺게
됩니다.

Bybit private 소켓은 최초 연결뿐 아니라 재연결할 때마다 `auth` operation으로 다시
인증합니다. 스트림 유지는 20초마다 JSON `ping` operation을 직접 보냅니다. Linear
ticker는 snapshot 뒤에 부분 delta가 오므로, 매니저가 마지막 snapshot에 delta를
병합하고 완전한 snapshot이 아직 없으면 값을 만들어 내지 않습니다.

Private 주문 push에는 주문이 여러 개 들어올 수 있습니다. `parse_order_streams()`의
반환 리스트를 모두 소비해야 하며, 주문 push가 아닌 메시지는 빈 리스트를 반환합니다.

**어떤 스트림에 credential이 필요한가.** 시장 스트림(`StreamType.FUTURES`: Binance
`markPrice`, Bybit `tickers`)은 공개이므로 필요 없습니다. private 스트림은 계좌의
것입니다. Binance는 API 키로 발급받는 listen key로 열고 Bybit는 소켓을 인증하므로,
두 매니저 모두 credential 없는 `StreamType.PRIVATE`를 거부합니다.

**binding의 manager가 갖춰야 하는 것.** 거래소는 스트림을 `MarketStreamBinding`이나
`OrderStreamBinding`으로 실행에 건넵니다. 그 `manager`의 타입은 실행이 실제로 부르는
멤버만 적은 Protocol인 `MarketStreamManager`와 `OrderStreamManager`입니다. 그래서
모든 `BaseStreamManager`가 여기에 해당하고, 다른 거래소의 스트림을 감싼 객체처럼 그
멤버를 가진 것이면 무엇이든 됩니다. 실행은 manager에 `get_subscription_status()`,
`connected`, `connection_epoch`가 있으면 그것도 읽습니다. 뒤의 둘이 없으면 살아 있는
주문 스트림과 조용한 스트림을 구분하지 못하므로, 스트림이 없을 때처럼 계속 폴링합니다.

위 Bybit V5 동작은 2026-08-21 공식
[API 문서](https://bybit-exchange.github.io/docs/v5/guide),
[WebSocket 계약](https://bybit-exchange.github.io/docs/v5/ws/connect),
[changelog](https://bybit-exchange.github.io/docs/changelog/v5)를 기준으로 확인했습니다.
transport 테스트는 deterministic response fixture만 사용하며 계좌에 접속하거나 주문을
내지 않습니다.

## 스트림은 무엇을 위한 것이고, 폴링은 무엇을 위한 것인가

거래소는 계좌에 대해 두 가지를 말한다 — **무엇이 바뀌었는지**를 밀어 주고,
**지금 무엇인지**에 답한다. 다른 질문이고, 이 둘을 섞으면 거래 루프가
레이트 리밋을 기다리며 서 있게 된다.

| 역할 | 수단 | 왜 |
|---|---|---|
| **탐지** — 무엇이 바뀌었나 | 스트림 | 말할 것이 있을 때 오고, 즉시 온다 |
| **감사** — 놓친 것이 있나 | 폴링, 드물게 | 스트림은 전부 전달했음을 스스로 증명하지 못한다 |
| **행동** — 제출·수정·취소 | REST, 그때만 | 이것은 관측이 아니라 요청이다 |

탐지에 쓰는 폴링은 자주 돌 수밖에 없고, 자주 도는 폴링은 주문 제출과 같은
예산을 두고 경쟁한다.

### 이미 푸시에서 파생되는 것

포지션은 조회하지 않는다. `ORDER_TRADE_UPDATE`(Binance)와 `order`(Bybit)가
체결을 나르고, `LivePositionLedger.apply_fill` 이 누적하며, `expectation()` 이
그 결과를 보고한다 — *"전략들의 durable 원장이 함의하는 계좌 포지션"*. 수동·외부
주문도 포함된다. 두 거래소 모두 API 키 단위가 아니라 **계좌 단위**로 발행하기
때문이다.

가격도 같은 모양이다. `MarkPriceCache` 가 스트림이 민 값을 들고 있고
`IExchange.with_prices` 가 `/fapi/v1/ticker/price` 로 가기 전에 그것을 읽는다.
`PRICE_STALE_AFTER` 보다 오래된 캐시 가격은 싼 가격이 아니라 틀린 가격이므로,
읽기는 그것을 쓰지 않고 통과한다.

잔고도 푸시된다 — Binance 는 같은 이벤트의 `a.B`, Bybit 은 자기 `wallet` 토픽
으로, 둘 다 모니터가 원하는 계정 합계를 담아서 온다. 이것을 소비하는 런은
`/fapi/v2/balance` 를 타이머로 표본할 이유가 없다. 폴링에 남는 것은 아래의
감사이고, 그것은 감사의 주기로 돈다.

### 폴링만이 말해 줄 수 있는 것

- **끊긴 뒤의 완전성.** 두 거래소 모두 재연결 사이에 아무것도 누락되지 않았음을
  소비자가 증명할 수 있는 연속 번호를 발행하지 않는다.
- **주문이 없는 변화.** 펀딩 정산, ADL, 강제청산, 지갑 이체. 체결로 파생한 원장은
  거래소가 이미 가져간 포지션을 계속 있다고 믿는다.
- **변하지 않는 종목의 드리프트.** 푸시는 자기가 말하는 종목을 교정한다. 하루 종일
  조용했던 종목은 아무것도 교정하지 않는다.

목록은 이것이 전부이고, 이것이 온당한 감사 주기를 정한다 — **위 항목들을 그만큼
늦게 알아도 운영자가 견딜 수 있으면** 그 주기는 충분히 길다.
`runtime.account_audit_interval_seconds` 가 그것을 적으며 기본값은 1 분이다 —
거래소가 요청 weight 를 세는 창이 1 분이라, 창당 한 번이 자기 감사끼리 같은 예산을
다투지 않는 최대치다. 목록 중 하나는 주기를 기다리지 않는다. **주문 스트림이
재연결되면 즉시 감사한다** — 끊긴 소켓이 남긴 구간이 정확히 아무도 밀어주지 않은
체결이기 때문이다.

반대로 주기만 지나 기한이 된 감사는 전략의 선진입 구간이 열려 있는 동안 기다린다.
그렇지 않으면 몇 초 안에 거래소에 닿아야 하는 선진입 판단보다 먼저 돈다. 직전
감사가 성공했으므로 그 결과가 유효하고, 감사는 그 봉 마감 직후에 돈다.
거래소가 이미 접수를 확인한 걸어 둔 주문의 주기 조회도 같이 기다린다. 그 밖에는
기다리지 않는다 — 실패·거부된 감사, 재연결된 소켓, 요청된 주문 장부 조회, 비정상
스트림, 확인 기한이 남은 주문 — 그리고 미룬 구간 바로 뒤에 이어지는 구간은 미루지
않는다.

### 두 거래소는 같은 방식으로 밀지 않는다

[Binance USDⓈ-M user data
stream](https://developers.binance.com/docs/derivatives/usds-margined-futures/user-data-streams/Event-Balance-and-Position-Update),
[Bybit position](https://bybit-exchange.github.io/docs/v5/websocket/private/position),
[Bybit wallet](https://bybit-exchange.github.io/docs/v5/websocket/private/wallet)
공식 문서와 2026-09-17 라이브 계좌 실측으로 확인했다.

| | Binance `ACCOUNT_UPDATE` | Bybit `position` / `wallet` |
|---|---|---|
| 발화 조건 | 잔고·포지션이 **실제로 바뀌었을 때** | **주문 생성·수정·취소마다** (바뀌지 않아도) |
| 담는 것 | 바뀐 항목만 (`a.P`, `a.B`) | 해당 종목의 현재 상태 (변화 여부 무관) |
| 잔고 | 같은 이벤트의 `a.B` | **별도** `wallet` 토픽 |
| 사유 | `a.m` (`ORDER`, `FUNDING_FEE`, …) | **없음** — 추론해야 한다 |
| 주문 1 회 왕복당 | 3 건 | 6 건 |

어댑터에 주는 결론은 둘이다. Bybit 은 **중복 제거**가 필요하다 — 푸시가 곧
무엇이 움직였다는 증거가 아니며, 반복과 구분해 주는 것은 `seq` 다. Binance 는
**사유 코드를 읽어야** 한다. `a.m` 이 푸시를 서로 구분하는 유일한 수단이다:
`ORDER`, `FUNDING_FEE`, `DEPOSIT`, `WITHDRAW`, `WITHDRAW_REJECT`, `ADJUSTMENT`,
`INSURANCE_CLEAR`, `ADMIN_DEPOSIT`, `ADMIN_WITHDRAW`, `MARGIN_TRANSFER`,
`MARGIN_TYPE_CHANGE`, `ASSET_TRANSFER`, `OPTIONS_PREMIUM_FEE`,
`OPTIONS_SETTLE_PROFIT`, `AUTO_EXCHANGE`, `COIN_SWAP_DEPOSIT`,
`COIN_SWAP_WITHDRAW`. 펀딩은 잔고를 움직이고 포지션은 움직이지 않으며, 입금은
어떤 체결로도 설명되지 않는 잔고 변화다. 둘 중 하나를 주문으로 취급하면
틀리고, 잔고 변화를 설명되지 않는 것으로 남겨 두면 더 나쁘다 — 그 런은 감사와
감사 사이에 계좌 이력을 아예 갖지 못한다.

**즉 돈이 들어오고 나가는 것은 추정이 아니라 관측된다.** 이것은 수익률 곡선에
중요하다. 입금과 이익을 구분하지 못하는 에쿼티 시리즈는 전략을 재고 있는 것이
아니다.

그 자리는 이미 있다. `project_capital` 은 인증된 baseline 대비 수익률과 낙폭을
재면서 비교 대상 에쿼티에서 순현금흐름을 뺀다 — `kind` 가 `deposit` 또는
`withdrawal` 인 `flows`, 각각 `observed_from`/`observed_to` 창 안에 있고, 그
창들이 덮는 지점만 complete 로 친다. 오늘 그 기록은 `import_capital_evidence`
를 통해 **운영자가 서명한 문서**로 들어온다. `DEPOSIT`·`WITHDRAW` 를 `bc` 와
함께 발행하는 스트림은 같은 흐름을 공급할 수 있고, 그때 주장할 커버리지 창은
**스트림이 연결돼 있던 시간**이다 — 그 창이 가정이 아니라 실재해야 하는 이유이기도
하다.

두 거래소 모두 변화의 사실만이 아니라 **권위값**을 함께 민다. Binance 는 포지션의
`pa`/`ep` 와 잔고의 `wb`/`cw`/`bc` 를, Bybit 은 `size`/`entryPrice` 와 계정 블록
전체를 보낸다. 따라서 소비자는 받는 이벤트마다 자기 누적값을 거래소 값으로
스냅할 수 있고, 그것은 **감사를 기다리지 않는 드리프트 교정**이다. Bybit 은
`liqPrice` 와 `adlRankIndicator` 까지 밀어 주므로, 그 거래소에서는 ADL 위험이
사후에 발견되는 것이 아니라 사전에 통보된다.

### 예산은 공유되고 거래소가 그것을 알려 준다

Binance 는 모든 응답에 `X-MBX-USED-WEIGHT-1M` 을 담는데, 그 숫자는 이 프로세스가
아니라 **IP 전체의 소비량**이다. 여러 봇이 한 호스트에서 도는 환경에서는 각 봇이
가진 유일하게 정직한 신호다.

배포 호스트에서 2026-09-17 실측: 카운터는 매 분 경계에서 리셋되고, 그 전까지
2,400 한도 중 약 1,600 까지 차오른다. 거기서 사는 런은 **매 분 창의 끝에서**
거부당하며, 그래서 거부를 끌어낸 호출은 주기적이지 않은데도 거부는 주기적으로
보인다.

봉 조회는 이 숫자로만 속도를 조절한다. 현재 분에 보고된 사용량이 IP 분당 weight
(`exchangeInfo.rateLimits`, 작성 시점 2,400)의 80% 에 닿기 전까지는 바로 나가고,
닿으면 거래소 시계의 다음 분 경계까지 기다린다. 사용량은 요청을 **보낸** 분에
귀속하므로, 한 분 끝의 혼잡이 다음 분 첫 조회 — 봉 마감 판단이 기다리는 조회 — 를
붙잡지 않는다. 주문과 계좌 읽기는 이것으로 대기하지 않으며, 거래소의 429/418 거부는
만료될 때까지 모든 요청을 막는 그대로다.

Bybit 공개 봉 조회 응답에는 사용량 헤더가 없어 미리 속도를 맞출 근거가 없고, 그래서
속도를 맞추지 않는다. 신호는 거부다. 봉 조회가 `10006` 을 받으면 거부된 그 조회만이
아니라 프로세스의 모든 봉 조회가 그 backoff(1초, 반복되면 두 배) 동안 함께 기다리므로,
동시에 나가는 조회들이 같은 거부로 계속 걸어 들어가지 않는다. 계좌·주문 요청은 이것으로
기다리지 않는다.

거부를 큐 안에서 잠들어 응답하면 거래소 혼잡이 그대로 거래 지연이 된다. 그래서
감사가 하는 계좌 읽기는 잠들지 않는 읽기다. `get_positions` 와 `get_open_orders`
는 `retry_rate_limit=False` 를 받고, 커넥터는 기다렸다 다시 묻는 대신
`ExchangeRateLimited` 를 올린다. 자기 숫자 중 어느 것이 「너무 자주」인지는
커넥터가 아는 것이다 — `-1003` 과 `10006` 을 직접 비교하는 런은 최신으로 유지할
방법이 없는 표를 들고 다니게 되고, 한 거래소의 혼잡을 다른 거래소의 침묵으로
세게 된다.

런이 지는 쪽의 약속은 그 거부를 계좌가 아니라 그 분(minute)에 대한 것으로
다루는 것이다. 읽기를 건너뛰고, account-observation 실패 연속 카운터를 건드리지
않고, 그 읽기를 1분 쉰다 — 거래소가 세는 창이 1분이므로 다음 시도는 소진된
예산이 아니라 새 예산에 묻게 된다.

운영자 명령은 그것을 보낸 요청이 run 의 큐를 거쳐 처리한다. 노출을 늘리는 명령은
계좌를 다시 읽을 때까지 (`account_not_reconciled`) 거절되고, 위험을 줄이는 명령은
그대로 나간다. Binance 와 Bybit 은 요청 빈도 거절과, 오류 코드 문서가 요청·주문
검사로 명시한 다른 거절을 `DefinitiveOrderRejection` 으로 내므로, 거절된 주문은
들어갔을 수도 있는 모호한 제출이 아니라 거절된 것으로 읽힌다. 문서가 명시한
계정 제한 거절과, 문서에 없는 두 코드도 포함한다. Binance `-4411`(TradFi-Perps
약관 미서명)과 Bybit `110126`(필수 약관 미서명)이며, 둘 다 2026-10-13 진입을
거절한 응답에서 확인했다. 거절된 진입은 그 캔들이 결정 대상인 동안 다시 나간다.

그 변명은 한 window 로 끝난다. 거래소는 시간 단위 IP ban 을 붐비는 1 분과 같은
코드로 보고한다 — Binance 는 `-1003` 의 메시지에 `banned until` 을 담는다. 그래서
런이 한 window 를 통째로 묻지 않고 쉰 다음에도 살아남은 거부는 다른 실패한 관측과
똑같이 세고, 주문 스트림이 없는 런은 계좌를 다시 볼 때까지 「보지 못했다」고 보고한다.
그러지 않으면 ban 당한 런이 쉬고, 스스로를 reconciled 로 보고하고, ban 이 끝날
때까지 아무도 감사하지 않은 계좌를 상대로 계속 거래한다 — threshold 를 생략한 기본
설정에서는 그것을 막을 다른 것이 없다. 다시 묻는 대신 계속 쉰다. ban 당한 IP 는
물어본다고 덜 ban 되지 않으며, 반복이야말로 ban 을 늘리는 것이다.

### 새 거래소를 붙일 때

어댑터를 쓰기 전에 이 다섯을 답한다:

1. 어떤 푸시가 체결을 나르며, 이 키가 내지 않은 주문도 포함하는가?
2. 포지션 푸시는 무엇이 바뀌었다는 뜻인가, 아니면 무언가를 물었다는 뜻인가?
3. 사유 코드가 있는가? 없다면 펀딩과 체결을 무엇으로 구분하는가?
4. 거래소가 자기 레이트 리밋에 대해 무엇을 보고하며, 그것은 키 단위인가 IP 단위인가?
5. 강제 감축 전에 무엇을 발행하는가 — 청산가, ADL 순위, 아무것도 없음?

2 번과 3 번이 현재 지원하는 두 거래소가 가장 크게 갈리는 지점이다. 그 둘을
명시적으로 답한 어댑터라야 동작을 서로 비교할 수 있다.

4 번은 인터페이스가 되묻는 질문이기도 하다. `get_positions`·`get_open_orders`·
`get_balance` 는 키워드 전용 `retry_rate_limit` 을 받으며, 그것을 받지 않는
어댑터에 대해서는 런이 시작을 거부한다. `retry_rate_limit=False` 에서 어댑터는 자지 않아야 하고
`ExchangeRateLimited` 를 올려야 한다 — 요청 빈도 때문이었던 거부를 평범한
`ExchangeAPIError` 로 올리면 런은 그것을 「계좌를 볼 수 없다」로 읽고, 몇 번
쌓이면 스스로 진입을 halt 한다.

## KIS 미국 주식 계좌가 답하는 것과 답하지 않는 것

`KisUsStockClient`는 한국투자증권 해외주식 계좌를 미국 3개 시장(나스닥·뉴욕·아멕스)에 대해 읽습니다. 현금 계좌이며, 그 사실을 삼키지 않고 선언합니다 — `MAX_ACCOUNT_LEVERAGE`가 `1`, `MARGIN_SUPPORTED`와 `SHORT_SELLING_SUPPORTED`가 `False`이고, 세 축을 Ohlryn이 강제합니다 — 각각 실제로 강제할 수 있는 자리에서이며, 그 자리는 하나가 아닙니다. 레버리지 상한은 조립에서 거절합니다. 선언된 레버리지가 모든 주문 크기를 정하므로, 봉마다 발견하면 런 전체를 걸어가 "한 번도 거래하지 않은 전략"을 보고하게 됩니다. 마진 바인딩은 생략됩니다. runner가 `MARGIN_SUPPORTED`를 보고 마진 모드도 레버리지도 거래소에 설정하지 않습니다. 마진이 없는 거래소에는 그 호출 자체가 성립하지 않기 때문이며, 누군가 호출하면 커넥터가 거절합니다. 같은 이유로 조립은 bot 문서의 `account.margin.policy`가 `cash`가 아니면 거부합니다 — 콘솔은 문서의 정책을, 알림·비용 장부는 venue 선언을 읽으므로 둘이 어긋나면 한 봇이 곳에 따라 다른 계좌로 보입니다.

**숏은 intent 가 실제로 숏일 때 거절합니다** — `LiveExecutionCoordinator.submit` 이고, 조립이 아닙니다. 전략의 `can_short` 기본값이 참이라 선언으로 막으면 숏을 쓰지 않는 전략까지 전부 거부됩니다. 무엇이 숏인지는 **매도로 노출을 여는가**이고(driver 가 진입에 `INCREASE`, 청산에 `DECREASE` 를 답니다), 계좌가 들고 있는 주식을 파는 것은 영향받지 않습니다 — 현금 계좌가 하는 일의 대부분이 그것입니다.

### USD 주문가능금액과 자산

`get_balance().free`는 `inquire-psamount`의 `ovrs_ord_psbl_amt`, 즉 재사용 가능한
매도대금을 포함하는 최종 해외주문가능금액을 사용합니다. `ord_psbl_frcr_amt`만 읽으면
매도 후 재사용 금액이 빠집니다. 여기에 `sll_ruse_psbl_amt`를 직접 더하거나 환전후
금액인 `echm_af_ord_psbl_amt`를 쓰지 않습니다. 최종 금액이 누락·비수치·음수·무한대이면
잔고 조회를 거부하며 0은 유효합니다. 사용하지 않는 구성 필드는 없어도 됩니다.

`used`는 보유 주식 평가액과 미체결 매수 잔여 명목금액의 합입니다. equity는
`free + used`, 지갑 `total`은 equity에서 미실현 손익을 뺀 값입니다. 매도대금은
`free`에서 한 번만 반영하고 미체결 매도는 현금을 예약하지 않습니다. 조회는 여전히
서로 다른 시점의 관측이며 커넥터가 명시한 수수료·시점 차이의 한계가 있습니다.
필드와 실전·모의 TR은 2026-11-02에 [KIS 공식 예제](https://github.com/koreainvestment/open-trading-api/tree/d8c7f7936793f85dc1e9c364ba5dc66832353f8c/examples_llm/overseas_stock/inquire_psamount)로 확인했습니다.

### 거래소가 선언하는 것과, 각각이 강제되는 자리

아홉 개이고, 전부 제약인 것은 아닙니다. 넷은 금지라서 거절을 낳고, 넷은 거래소가
무엇을 해주는지라서 우리 행동을 바꿀 뿐이며, 하나는 커넥터를 만들기 전에 필요한
것입니다. **강제 지점이 다른 것은 의도입니다** — 모든 주문 크기를 정하는 상한은
첫 주문까지 기다릴 수 없고, intent 가 실제로 무엇인지에 달린 거절은 조립에서 할 수
없습니다. 다르지 않은 것은 선언을 **읽는 방법**입니다.
`VenueDeclarations.of(venue)` 가 모두를 한 번에, 커넥터가 어디에 선언했든
읽고, 잘못된 선언을 관대한 기본값으로 삼키는 대신 거절합니다.

| 선언 | 종류 | 강제 지점 | 왜 거기인가 |
|---|---|---|---|
| `REQUIRED_CREDENTIALS` | 요구사항 | composition | 네트워크 없이 답할 수 있으므로, 키 누락은 첫 인증 호출이 아니라 런 시작 전의 거절이다 |
| `INSTRUMENT_CATALOG_SUPPORTED` | 제공 여부 | composition | 카탈로그를 공개하지 않는 거래소에는 동적 유니버스의 출처가 없다 |
| `MAX_ACCOUNT_LEVERAGE` | 제약 | 조립 | 상한이 모든 주문 크기를 정한다. 진입에서 발견하면 런 전체가 틀린 숫자로 크기를 정한 뒤다 |
| `MARGIN_SUPPORTED` | 제약 | runner 가 마진을 바인딩하기 전 | 시작 시 1 회 계좌 바인딩이다. `False` 는 건너뛰어도 된다가 아니라 그 호출이 여기 없다는 뜻이다 |
| `SHORT_SELLING_SUPPORTED` | 제약 | 주문 제출 | 전략의 `can_short` 기본값이 참이라, 선언으로 막으면 숏을 쓰지 않는 전략까지 전부 거부된다 |
| `CLIENT_ORDER_ID_SUPPORTED` | 제공 여부 | 주문 제출과 취소 | 둘 다여야 한다. 아니면 coordinator 가 열 수는 있고 닫을 수 없는 포지션을 갖는다 |
| `CONDITIONAL_ORDERS_SUPPORTED` | 제공 여부 | 전략의 `venue` 배치를 해석할 때 | 손절·익절 주문 유형이 없는 거래소는 기준을 로컬에 둔다. 엔진이 가격을 감시해 시장가로 닫고, `venue` 배치는 `local`로 처리되며 그 이유가 배치 요약에 남는다 |
| `MARKET_ORDERS_SUPPORTED` | 제공 여부 | composition | `False` 면 리밸런싱을 지정가로 선언한(`execution = LimitLadder(...)`, [포트폴리오 리밸런싱](portfolio-rebalance.md#주문-방식)) 포트폴리오 전략만 돌리고, 시장가로 내는 전략은 기동에서 거부한다. `True`면 전략 선언대로 낸다. 커넥터가 시장가를 몰래 지정가로 바꾸지 않고, 가격을 정하는 쪽이 엔진이 되게 한다 |
| `INSTRUMENT_ID_GRAMMAR` | 제약 | 런 시작, runtime 디렉터리를 잡기 전 | 그 거래소에서 설정 종목 ID를 쓰는 형식이다. 기본은 선형 무기한선물의 `BASE/QUOTE:QUOTE`, KIS는 `AAPL`·`BRK/B` 같은 티커다. 다른 거래소 형식의 ID는 첫 주문에서 모르는 심볼로 만나지 않고 시작할 때 거부한다 |

커넥터는 이것을 `ClassVar` 로 선언하고, 인스턴스 수준 선언도 그대로
존중됩니다 — reader 가 위치를 따지지 않는 것이 이 모듈의 요점입니다.

### 주문 내기

지정가만 받습니다. KIS는 해외주식에 시장가를 공개하지 않으므로 `create_order`가
시장가를 이름을 불러 거절합니다 — 아무도 고르지 않은 가격의 공격적 지정가로
바꾸지 않습니다. 주문은 당일 유효하며 `create_order`가 돌려주는 주문의
`time_in_force`는 `DAY`입니다. 장 마감에 거래소가 미체결을 취소하는데 그것을
`GTC`로 보고하면 장 종이 치면 사라질 것을 "취소 전까지 유효"라고 말하는 셈입니다.
미체결·이력 조회로 다시 읽은 주문은 아직 `GTC`로 보고됩니다.
커넥터는 `MARKET_ORDERS_SUPPORTED = False`를 선언하고, 가격을 고르는 일은 엔진이
맡습니다. 여기서 포트폴리오 전략은 `execution = LimitLadder(...)`를 선언하고, 리밸런싱은
현재가에서 그 단계만큼 불리한 지정가로 나가고, 기한 안에 체결되지 않으면 한 단계 넓혀 다시 호가하며, 마지막
단계까지 남으면 다음 세션을 기다립니다.

**client order id가 없습니다.** 주문 body는 계좌·거래소·종목·수량·가격을 적고
그 밖의 것은 나오지 않습니다. 그래서 `client_order_id`는 되돌려주지 않고
거절합니다 — 돌려주면 신원처럼 보이지만 이후 어떤 읽기에도 실려 오지 않습니다.
여기서 자기 미체결 주문을 가리려면 거래소가 준 주문 번호를 씁니다.

그래도 라이브 candle driver는 이 거래소에서 돕니다. driver가 쓰는 주문 신원은
coordinator의 로컬 id이지 거래소가 저장한 값이 아닙니다.

커넥터가 이것을 선언합니다 — `CLIENT_ORDER_ID_SUPPORTED` 가 `False` 이고, 이것은
거래소가 그 값을 **저장하는가**를 말하지 무엇이 이 거래소를 몰 수 있는가를 말하지
않습니다. `LiveExecutionCoordinator` 는 이 거래소를 몹니다. 자기 장부를 키잉하는
id 는 **로컬**입니다 — 거래소를 부르기 전에 정해지고, 체크포인트·락·조회가 전부
그것을 씁니다. 선언은 그 id 를 **보내는 것**만 막고, 이름표 없이 오는 업데이트는
`_find_order` 가 거래소 번호로 되돌립니다.

**이런 거래소가 치르는 비용은 실재합니다 — 안전망 하나가 사라집니다.** caller 의
id 를 저장하는 거래소는 이미 본 id 를 단 두 번째 주문을 거절합니다.

Ohlryn 자신의 방어가 그 범위를 대부분 덮습니다. 런타임 디렉터리는 한 번에 한
프로세스만 쥐고, 재시작은 체크포인트에서 주문 장부를 복원하므로 같은 의도의
재제출은 프로세스 안에서 거절되며, allocation 런은 계좌에 미체결이 있으면 계획
자체를 내지 않습니다.

거래소가 덮어 주던 것 중 이것들이 못 덮던 것은 **따로 설정된 두 프로세스가 한
계좌에 붙는 경우**였습니다 — 각자의 런타임 디렉터리를 가진 live 문서 둘, 또는
live 드라이버 옆에서 도는 allocation 제출. 서로 다른 락을 쥐고 서로를 몰랐습니다.

이 기계 안에서는 이제 닫혔습니다. 계좌를 말할 수 있는 거래소는 문서가 지정한
디렉터리가 아니라 **계좌로** 잠깁니다 — `~/.ohlryn/accounts/<지문>/account.lock`
이고, live 런과 allocation 명령이 둘 다 이 파일을 잡습니다. **주문을 낼 수 있는
런만 잡습니다** — `runtime.orders` 가 꺼진 런은 쓰기가 불가능하므로, 그것까지
잠그면 live 드라이버 옆의 모니터링 런이나 읽기 전용 점검을 거절하면서 얻는 것은
없습니다. 경로를 계좌에서만
끌어내는 것은 의도입니다. 설정된 디렉터리 아래에 두면 그 디렉터리를 서로 다르게
적은 두 문서를 막지 못하는데, 그것이 바로 이 락이 막으려는 사고입니다. 계좌를
말할 수 없는 거래소는 지금까지의 보호를 그대로 유지합니다.

여기에 걸려 거절된 런은 `another Ohlryn process is already acting on this
account` 와 함께 2 로 끝납니다 — `ohlryn.application.accounts` 의 `AccountInUse`
이고, 런타임 디렉터리 거절과 같은 모양입니다. allocation 명령은 같은 파일 위에서
`AllocationRunInProgress` 를 냅니다 — "allocation 런이 이미 돈다" 가 *그* 명령의
운영자에게 필요한 말이기 때문입니다. 락 트리를 옮기려면
`OHLRYN_ACCOUNT_LOCK_ROOT` 를 씁니다. 문서 설정이 아니라 기계 상태인 이유는,
문서가 적을 수 있는 경로는 두 문서가 서로 다르게 적을 수 있는 경로이고 그것이
이 락이 막으려는 사고이기 때문입니다.

**기계가 둘이면 여전히 프로세스가 둘입니다.** `flock` 은 한 기계 안의 커널
락입니다. 두 기계에서 닿는 계좌에는 그 기계들이 공유하는 락이 필요하고, 이것은
그것이 아닙니다. 비행 중 끊긴 제출도 계좌를 보고 운영자가 푸는 일로 남습니다.

나머지는 더 좁습니다. 수락 응답이 오지 않은 제출은 거래소 번호도 없으므로 재시작
뒤에 이 실행의 것으로 가릴 수 없습니다 — coordinator 는 그것을 조용히 흘리지 않고
recovery 를 엽니다. `AmbiguousOrderSubmission` 이 났든 나지 않았든 그렇습니다.
그리고 수락보다 먼저 관측된 체결은 만료되는 미매칭 버퍼에만 실립니다. id 를 나르는
거래소였다면 그 업데이트는 이름표로 바로 매칭됐을 것입니다.

**쓰기는 네트워크 오류에 재시도하지 않습니다.** 읽기는 타임아웃돼도 다시 물으면
그만이지만, 주문은 이미 호가에 올라가 있을 수 있고 다시 보내면 두 개가 됩니다.
두 결과를 따로 보고하는 이유는 런타임이 둘을 다르게 다루기 때문입니다.

| 일어난 일 | 보고 | 그다음 |
| --- | --- | --- |
| KIS가 거절로 답함 | `DefinitiveOrderRejection` | 주문을 rejected로 놓습니다. 아무것도 들어가지 않았습니다 |
| KIS가 답하지 않음 | `AmbiguousOrderSubmission` | recovery가 열립니다. 주문이 살아 있을 수 있습니다 |
| 수락했지만 주문 번호가 없음 | `AmbiguousOrderSubmission` | 같습니다 — 거래소가 주는 유일한 손잡이입니다 |
| 보내기 전에 커넥터가 거절함 — 지정가가 아님, 정수 주가 안 됨 | `UnsupportedOperation` | 주문을 rejected로 놓습니다. 아무것도 보내지 않았습니다 |

KIS가 **답한** 거절이 definitive인 이유는 이 거래소가 HTTP 200 본문에 거절을
적기 때문입니다. 본문이 왔다는 것 자체가 요청을 읽고 거절했다는 뜻입니다.

**취소 거절은 주문 거절이 아닙니다.** 2026-09-17 실계좌 실측: 수락 직후 취소하면
`APBK0047` *거래소 미접수* 로 거절합니다 — KIS 는 주문을 받았지만 미국 거래소가
아직 접수하지 않았고, 접수 전에는 정정도 취소도 되지 않습니다. 몇 초 뒤 재시도는
성공했습니다. 그래서 취소 실패는 제출 결과로 번역하지 않고 거래소 오류 그대로
냅니다.

다시 시도해 주는 것은 없습니다. `LiveExecutionEngine` 은 `CANCEL_PENDING` 으로
남은 주문의 취소를 다시 요청하지만, intent 가 `rests` 인 주문은 건너뜁니다 —
오래 걸려 있을 주문을 초 단위 마감으로 만료시키지 않기 위한 의도입니다. 취소를
끝까지 봐야 하는 호출자는 `KisAPIError.code == "APBK0047"` 을 보고 다시
요청합니다.

취소는 그 주문의 잔량을 미체결 목록에서 다시 읽어서 적습니다. 다른 수량을 적으면 그만큼만
취소되고 나머지가 남습니다 — 거래소가 받아주므로 조용히 그렇게 됩니다. 일괄
취소가 없으므로 `cancel_all_open_orders`는 미체결마다 한 번씩 부릅니다. 첫
실패에서 멈추지 않고 전부 시도하며 — 중간에 멈추면 어느 것이 남았는지 기록도
없이 호가에 남습니다 — 전부 성공했을 때만 반환하고, 아니면 남은 것을 한 번에
이름으로 말합니다. 다른 커넥터가 공개하는 계약이 그것입니다: 반환됐다면 호가가
비었다는 뜻입니다.

### 봉 히스토리는 이동 창이고, 분봉 쪽이 짧습니다

2026-09-17 실계좌 AAPL 실측:

| Timeframe | 되짚는 구간 | 더 요청하면 |
| --- | --- | --- |
| `5m` 등 모든 분봉 | **약 34일** | `KisHistoryUnavailable`. 거래소가 줄 수 있는 가장 오래된 봉을, 하나도 없으면 없었다는 것을 함께 답합니다 |
| `1d` | 최소 5년 (1,818일에 걸쳐 1,249봉) | 정상 응답 |

분봉 한계는 페이지 크기가 아니라 거래소의 보유 한계입니다. 3주 전을 요청하면 2,688봉이 오고, 5주·7주·10주는 전부 **같은 경계**로 거절됩니다. 2026-03-06에 따로 측정한 "약 5주"와도 일치하므로 우연이 아닙니다.

`since`로 구간을 요청하면 `fetch_ohlcv`는 거래소가 주려 한 짧은 프레임 대신 거절합니다. `limit`만 주면 거래소가 보유한 만큼까지만 돌려줍니다. 조용히 짧아진 warmup은 아무도 요청하지 않은 구간에서 계산된 지표이고 스스로는 아무 신호도 내지 않습니다 — 예외 하나를 쓸 값이 있는 실패가 그것입니다. 경계를 감추려고 무엇을 채우거나 깎지 않습니다.

일봉은 기본이 오늘 기준 분할·배당 수정가(`MODP=1`)이고, `fetch_ohlcv(..., adjusted=False)`는 체결가(`MODP=0`)를 요청합니다. 주식 저장소에서 시드를 받는 라이브 계열은 체결가를 요청합니다. 실행이 계열 전체를 저장소의 계수로 조정하므로, KIS가 이미 조정한 봉은 두 번 조정되기 때문입니다. 분봉은 항상 체결가입니다.

전략 입장에서 따라오는 결론 둘:

- **일봉 전략은 다른 것이 필요 없습니다.** 라이브 실행이 쓸 어떤 warmup에서도 이 창은 제약이 아닙니다.
- **분봉 전략은 warmup을 34일 안에 넣거나, 다른 데서 가져와야 합니다.** 정규장만 5분봉 약 2,900봉, 연장시간 포함 약 6,700봉입니다. 지금 Ohlryn에 그 두 번째 소스는 배선돼 있지 않습니다. 저장된 히스토리는 `ohlryn.acquisition`이 소유하고, 두 소스를 이으려면 경계에서 봉이 일치함을 가정하는 대신 증명해야 합니다.

### 연장시간은 요청하지 않아도 옵니다

KIS는 분봉을 대략 04:00~19:00 ET로 발행하므로, 한 세션 봉의 절반 가까이가 정규장 밖입니다. 커넥터는 거래소가 보고하는 것을 보고하고, 세션 선택은 트레이딩 캘린더의 일입니다. 여기서 걸러내면 같은 종목의 저장된 히스토리와 라이브 읽기가 서로 어긋납니다.

### 가격 프레임은 문서를 옮긴 것이 아니라 실측한 것입니다

실제 `HDFSCNT0` 프레임은 **26필드**로, 벤더가 공표한 컬럼 리스트보다 하나 많습니다. 구독 키가 맨 앞에 오고 문서의 컬럼이 그 뒤에 이어지므로, 문서의 모든 위치가 한 칸씩 밀립니다.

리스트를 그대로 읽으면 현재가 자리에 당일 저가가 들어옵니다 — 그럴듯하고 정답에 가까운 값입니다. 그리고 티커 자리에 구독 키가 들어와 가격 캐시 조회가 전부 빗나가는데, 소켓은 열린 채로 아무 말도 하지 않습니다. 둘 다 문서를 다시 읽어서가 아니라 실제 프레임을 `LOW <= LAST <= HIGH`, `PBID < PASK` 로 검산해 찾았습니다.

### 시세와 체결통보가 공유하는 소켓 하나

같은 KIS 클라이언트의 가격·체결통보는 하나의 물리 연결을 공유합니다. 각 feed는 자기 구독의 ACK를 받아야 정상이며, 체결통보는 복호화 key/iv도 필요합니다. 가격 유니버스 변경이나 한 feed의 종료는 다른 feed의 구독·연결을 닫지 않고, 마지막 feed가 종료될 때 소켓을 닫습니다. 소켓 재연결뿐 아니라 같은 소켓에서 체결통보를 다시 시작해도 계좌 대조를 마치기 전에는 새 진입을 허용하지 않습니다.

[KIS의 2026-04-20 공지](https://apiportal.koreainvestment.com/community/10000000-0000-0011-0000-000000000001/post/d0d1a83f-6f8d-4437-9700-6d26702fd989)에 따라 계좌의 연결 하나에 총 41개를 등록할 수 있습니다. 체결통보는 HTS ID로 한 번 구독하여 연결된 여러 계좌의 주문을 받을 수 있으므로 가격에는 40개가 남습니다. 커넥터는 통보의 전체 계좌번호(10자리 또는 8-2 표기)가 설정된 계좌와 정확히 일치할 때만 전달합니다. 상품코드 없는 8자리·누락·잘못된 번호·다른 계좌는 전달하지 않고 REST 계좌 조회로 체결을 확인합니다. 실제 운영 통보의 계좌번호 표기는 아직 검증하지 않았습니다. 합계 한도를 넘으면 `KisSubscriptionLimitReached`를 냅니다. HTS ID가 없는 계정은 가격 연결만 사용하며 체결은 REST 조회로 확인합니다. HTS ID·인증키·복호화 key/iv·계좌가 포함된 이벤트 본문은 로그에 남기지 않습니다.

## 관련 문서

- [라이브 실행 생명주기](live-execution.md) — canonical 주문 identity, 누적 체결,
  cancel, recovery, query/command 경계
- [설정과 계좌](config-and-account.md) — 계좌와 credential 참조를 선언하는 곳
- [시장 데이터 수집](market-data-acquisition.md) — 과거 캔들 수집. 라이브 접속과
  분리되어 있습니다
- [비용 커널](cost-kernel.md) — 백테스트가 적용하는 모델링된 비용. 관측된 비용과
  구분됩니다
