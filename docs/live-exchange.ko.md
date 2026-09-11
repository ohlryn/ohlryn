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
어느 계좌를 거래하는지 알지 못합니다. `LiveAccountProfile`은 배포가 사용하는
환경변수의 **이름**을 기록하고, 그것을 해석한 쪽이 결과값을 여기로 넘깁니다.

`Secret`은 문자열과 표현을 기본적으로 가리고, 서명·인증 transport 경계에서 명시적으로
`reveal()`을 호출할 때만 원문을 반환합니다. 각 커넥터의 `REQUIRED_CREDENTIALS` 선언을
사용하면 resolver가 거래소별 분기 없이 네트워크 접근 전에 설정을 검증할 수 있습니다.

이 분리 덕분에 커넥터 하나가 여러 계좌를 감당할 수 있고, credential이 run
artifact로 새어 나갈 수 없습니다. 이 패키지는 계좌와 비밀값의 대응 관계를 아예
가지고 있지 않기 때문입니다.

## 시계 동기화와 제한된 timestamp recovery

`initialize()`는 먼저 거래소의 public server-time endpoint를 표본화합니다. offset은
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

best-effort clock 표본화 뒤 `initialize()`는 거래소의 종목 제약과 주문 rate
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

위 Bybit V5 동작은 2026-08-21 공식
[API 문서](https://bybit-exchange.github.io/docs/v5/guide),
[WebSocket 계약](https://bybit-exchange.github.io/docs/v5/ws/connect),
[changelog](https://bybit-exchange.github.io/docs/changelog/v5)를 기준으로 확인했습니다.
transport 테스트는 deterministic response fixture만 사용하며 계좌에 접속하거나 주문을
내지 않습니다.

## 관련 문서

- [라이브 실행 생명주기](live-execution.md) — canonical 주문 identity, 누적 체결,
  cancel, recovery, query/command 경계
- [설정과 계좌](config-and-account.md) — 계좌와 credential 참조를 선언하는 곳
- [시장 데이터 수집](market-data-acquisition.md) — 과거 캔들 수집. 라이브 접속과
  분리되어 있습니다
- [비용 커널](cost-kernel.md) — 백테스트가 적용하는 모델링된 비용. 관측된 비용과
  구분됩니다
