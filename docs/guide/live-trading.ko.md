# 라이브 거래

라이브 거래는 이 프레임워크에서 틀리면 돈이 나가는 유일한 자리다. 그래서 이
장의 순서 자체가 방어다. 계좌 없이 먼저 증명하고, 계좌를 붙이되 주문 없이
증명하고, 그다음에야 의도적으로 주문을 연다.

기본값은 「건드리지 않기로 기억해 두는 설정」이 아니다. 주문을 여는 설정,
주문을 여는 명령, 그리고 승인된 릴리스 lock **셋을 모두** 받지 못한 실행이
쥐고 있는 것은 **주문 쓰기 메서드가 아예 없는** 거래소 능력이다. 실수로
주문을 낼 수 없다. 부를 것이 없기 때문이다.

## Ohlryn이 소유하는 것과 당신이 가져오는 것

Ohlryn은 프로세스를 소유한다. 설정 하나를 읽고, 계좌 프로필이 가리키는
환경변수를 secret 값으로 묶고, 당신의 plugin을 로드하고, 주문 게이트를
판정하고, 거래소를 열고, 마지막 checkpoint를 복구하고, tick을 돌리고, 멈추거나
멈춰질 때 획득한 순서의 역순으로 전부 되돌린다.

당신이 가져오는 것은 판단이다. 라이브 전략은 tick마다 한 번 「무엇을 할
것인가」를 질문받고 주문 명령으로 답한다. 그 의견이 어디서 나왔는지 —
캔들 위의 지표든, 모델이든, 다른 서비스든 — 는 전략 자신의 몫이다.

!!! note "이것은 백테스트 전략 계약이 아니다"

    `IStrategy`는 벡터화된 백테스트 계약이다. 종목의 실행된 타임라인 전체를
    프레임으로 받아 신호 컬럼으로 답한다. 그것을 라이브로 구동하려면 라이브
    캔들 조립, 지표 상태, 진입·청산 해석을 소유해야 하고 이번 릴리스는 그것을
    하지 않는다. 백테스트한 전략이 자동으로 라이브 전략이 되지는 않는다.
    백테스트 신호를 만들어 낸 것을 재료로, 라이브 판단은 당신이 직접 쓴다.

## 설치

라이브 커넥터는 이 패키지에서 인증하고 소켓을 여는 유일한 부분이므로 그
전송 의존성은 optional extra다. [설치와 첫 실행](installation.md)을 먼저 마친
뒤 extra를 더한다.

```bash
uv sync --extra live
```

uv 없이:

```bash
python -m pip install -e '.[live]'
```

## 오프라인 예제 실행

레포지토리에는 네트워크에 전혀 닿지 않는 라이브 실행이 들어 있다. 거래소는
같은 프로세스 안에 사는 plugin이고, 전략은 주문을 하나 내고 그다음부터는 그
주문을 알아본다. 여기서 거래소에 닿을 수 있는 것은 없다.

계좌 프로필이 환경변수 두 개를 가리키므로 아무 값이나 내보내면 된다 — demo
거래소는 그것으로 아무것도 서명하지 않는다.

```bash
export OHLRYN_DEMO_API_KEY=demo-key
export OHLRYN_DEMO_SECRET_KEY=demo-secret

ohlryn live doctor --config examples/live-walkthrough/config.jsonc
```

```
Ohlryn 0.0.1a0
config: examples/live-walkthrough/config.jsonc
account: demo-account  demo futures one-way
  credential api_key_env: $OHLRYN_DEMO_API_KEY resolved
  credential secret_key_env: $OHLRYN_DEMO_SECRET_KEY resolved
venue: demo_venue:make_connector -> demo
  no testnet requested: this run reaches the venue's own default endpoint
runtime: examples/live-walkthrough/runtime
  tick every 1s
  checkpoint portable file repository
  events portable JSONL event log
strategy 'demo' -> demo_strategy:DemoStrategy
  instruments BTC/USDT:USDT
release lock: none declared
orders: disabled
  closed because config states orders.mode 'disabled'
  closed because the command was run without --enable-orders
  closed because no verified release lock was accepted
status: ok
```

`live doctor`는 실행 전체를 조립한 뒤 멈춘다. 라이브 프로세스가 처음 1초 안에
마주칠 모든 거부 — 읽지 않는 설정 필드, import되지 않는 plugin, 루프가 부를
메서드가 없는 전략, 배포가 빠뜨린 환경변수, 다른 엔진의 릴리스 lock — 을
소켓 없이, 운영 시간대 없이 여기서 만날 수 있다.

그다음 실행한다. `--max-ticks`가 실행을 한정해 스스로 멈추게 한다.

```bash
ohlryn live run --config examples/live-walkthrough/config.jsonc --max-ticks 2
```

보고는 동일하고, 마지막 줄이 tick이 무엇을 했는지 말한다.

```
stopped after 2 ticks: 0 submitted, 0 cancelled, 2 suppressed, 0 refused
```

주문 두 건이 요청됐고 둘 다 나가지 않았다. 각각이 무엇이었을지는 진단
스트림에 남으므로, 리다이렉트하면 shadow 실행을 그대로 읽을 수 있다.

```
orders are disabled: not sending primary BUY BTC/USDT:USDT 0.01 @ market (client id demo:BTC_USDT_USDT:1)
```

## 라이브 설정이 서술하는 것

```jsonc
{
  "schema_version": 1,
  "workspace": "workspace",
  "runtime": {
    "directory": "runtime",
    "tick_interval_seconds": 5
  },
  "account": {"profile": "account.jsonc"},
  "strategies": [
    {
      "strategy_id": "momentum-btc",
      "strategy": {
        "loader": "my_strategies.momentum:MomentumLive",
        "params": {"lookback": 20}
      },
      "instrument_ids": ["BTC/USDT:USDT"]
    }
  ],
  "orders": {"mode": "disabled"}
}
```

| 필드 | 무엇을 서술하는가 |
|---|---|
| `workspace` | plugin을 푸는 동안 import 경로에 얹히는 디렉터리. 실행이 코드를 설정 옆에 둘 수 있게 한다 |
| `runtime.directory` | checkpoint, 이벤트 로그, 프로세스 lock이 사는 곳 |
| `runtime.tick_interval_seconds` | 모든 전략에게 묻는 주기. 기본값 5 |
| `account.profile` | `LiveAccountProfile` 문서의 경로 |
| `connector` | 계좌의 거래소가 Ohlryn이 제공하지 않는 곳일 때만. `binance`·`bybit`는 이 줄이 필요 없다 |
| `venue.testnet` | 커넥터에 리허설 endpoint를 요청한다. 그 요청을 받을 수 없는 커넥터는 조용히 실계좌 쪽을 쓰지 않고 거부한다 |
| `strategies[]` | 라이브 판단자 하나씩: 안정적인 id, plugin 참조, 파라미터, 종목 |
| `orders.mode` | `disabled`(기본) 또는 `enabled`. `enabled`는 `orders.release_lock`을 요구한다 |
| `plugins.repository` | 휴대용 파일 저장소 대신 쓸 당신의 `ExecutionRepository` |
| `plugins.event_sink` | 휴대용 JSONL 로그 대신 쓸 당신의 `EventSink` |

모든 경로는 설정 파일을 기준으로 풀린다. 그래서 어디에 체크아웃하든 같은
설정이 같은 실행이다. 이 런타임이 읽지 않는 필드는 무시되지 않고 거부된다.

## 계좌 프로필과 credential

계좌 프로필은 credential이 들어 있는 **환경변수 이름**을 가리킨다. 키, secret,
passphrase, `.env` 내용은 프로필의 필드도, run artifact의 필드도, 릴리스 lock의
필드도 아니다.

```jsonc
{
  "schema_version": 1,
  "account_id": "redacted_1f8eecd84180eb13",
  "exchange": "binance",
  "market": "futures",
  "position_mode": "one-way",
  "credentials": {
    "api_key_env": "redacted_1f8eecd84180eb13_API_KEY",
    "secret_key_env": "redacted_1f8eecd84180eb13_SECRET_KEY"
  }
}
```

그 변수를 읽는 것은 프로세스를 시작하는 명령뿐이다. `ohlryn.live`는 결코 읽지
않으며, 그것이 커넥터 하나가 여러 배포를 섬길 수 있는 이유다. 해석된 값은
커넥터 생성자까지만 가고 그 밖으로 나가지 않는다. 출력 가능한 형태가 없으므로
보고·거부 메시지·checkpoint·이벤트에 나타날 수 없다. `live doctor`는 변수의
**이름**을 찍고 해석됐다고만 말한다.

설정되지 않았거나 빈 변수는 아무것도 열리기 전에 이름으로 거부된다.

```
  refused: these environment variables are unset or empty: redacted_1f8eecd84180eb13_API_KEY
status: error
```

## 라이브 전략 작성

라이브 전략에는 `strategy_id`와 메서드 세 개가 필요하다. 설정 항목에서 온
키워드 인자로 생성된다.

```python
from ohlryn.application.live import LiveContext, SubmitOrder
from ohlryn.live import OrderIntent, OrderSide
from ohlryn.models.trade import OrderType


class MomentumLive:
    def __init__(self, *, strategy_id, params, instrument_ids):
        self.strategy_id = strategy_id
        self.instrument_ids = tuple(instrument_ids)
        self.stake = float(params["stake"])

    async def start(self, context: LiveContext) -> None:
        """Open whatever the run needs. Raising here refuses the whole run."""

    async def on_tick(self, context: LiveContext):
        symbol = self.instrument_ids[0]
        client_order_id = f"{self.strategy_id}:{symbol}:{context.now:%Y%m%d%H}"
        if context.order_book.get(client_order_id) is not None:
            return ()
        price = await context.market.get_current_price(symbol)
        if not self.wants_to_buy(price):
            return ()
        return (
            SubmitOrder(
                OrderIntent(
                    client_order_id=client_order_id,
                    symbol=symbol,
                    side=OrderSide.BUY,
                    order_type=OrderType.LIMIT,
                    amount=self.stake / price,
                    price=price,
                    strategy_id=self.strategy_id,
                )
            )
        )

    async def stop(self) -> None:
        """Called on every shutdown path, including one where `start` refused."""
```

이 모양에서 취향이 아니라 계약인 것이 셋이다.

**client order id는 당신의 것이고, 재현 가능해야 한다.** coordinator는 커넥터를
부르기 **전에** 그 id를 내구적으로 등록한다. 그래서 재시작한 프로세스가 다시
계산해 낼 수 있는 id가, 재시도를 두 번째 포지션으로 만들지 않는 유일한 장치다.
안정적인 것 — 전략, 종목, 그 주문이 속한 봉 — 에서 유도하는 것이 기법의
전부다.

**`context.market`은 언제나 읽기 전용이다.** 거래가 승인된 실행에서도 전략이
쥐는 거래소는 쓰기를 할 수 없다. 주문 식별과 누적 체결 워터마크는 coordinator의
것이고, 직접 쓰는 전략은 화해되지 않는 두 번째 장부를 갖게 된다.

**예외를 낸 tick은 그 tick만 잃는다.** 한 전략의 나쁜 오후가 다른 전략의 주문
관리를 멈추지 않는다. 실행 자체가 시작되면 안 된다고 말하는 방법은 `start`에서
거부하는 것이다.

취소는 `CancelOrder(client_order_id)`로 요청한다. 읽기 전용 실행에서는 두 명령
모두 보고된 뒤 버려진다. 그것이 그런 실행을 조용한 실행이 아니라 읽을 수 있는
dry run으로 만든다.

거래소 seam도 같은 발상이다. `connector`는 계좌 프로필이 해석한 credential을
키워드로 받아 `IExchange` 구현을 돌려주는 callable을 가리킨다.
`plugins.repository`와 `plugins.event_sink`는 `runtime_directory`를 받아
`ExecutionRepository`와 `EventSink`를 돌려준다. 그것들이 무엇을 약속해야 하는지는
[라이브 거래소 계약](../live-exchange.md)과
[라이브 실행 생명주기](../live-execution.md)에 있다.

## 상태, 종료, 재시작

`runtime.directory`에는 최대 세 가지가 있다.

| 파일 | 무엇인가 | 언제 생기는가 |
|---|---|---|
| `live.lock` | 배타적 소유권. 같은 디렉터리를 쓰는 두 번째 프로세스는 거부된다. coordinator 둘이 각자 주문 장부를 소유한다고 믿게 되기 때문이다 | 모든 실행 |
| `checkpoint.json` | aggregate 하나. 변경마다 원자적으로 교체된다. 어떤 crash 뒤에도 이전 상태 아니면 새 상태이며 그 중간은 없다 | 저장할 주문 상태가 생긴 뒤 |
| `events.jsonl` | 배달된 실행 이벤트 한 줄씩 | 주문이 이벤트를 만든 뒤 |

기본 읽기 전용 실행에는 주문 상태가 없으므로 lock 하나만 남는다. 그것은
실행이 제대로 돌아간 모습이지 쓰기에 실패한 모습이 아니다.

배달은 설계상 **at-least-once**다. 이벤트는 sink 호출이 성공할 때까지 checkpoint에
남으므로, 그 사이의 crash는 같은 `event_id`를 잃는 대신 다시 배달한다. 이벤트당
정확히 한 번 움직여야 하는 소비자는 줄 수가 아니라 `event_id`를 기준으로 삼는다.

`SIGINT`와 `SIGTERM`은 정상 종료다. 진행 중인 tick이 끝나고 모든 자원이 획득한
순서의 역순으로 반납된다. startup이 도중에 실패해도 같은 되감기가 일어난다 —
열린 거래소 세션은 닫히고 lock은 풀린다 — 그래서 거부된 시작이 다음 실행을
막아 두는 일이 없다.

재시작하면 프로세스는 checkpoint를 읽고 거래소가 보고하는 것과 대조한다.
**거래소의 미체결 목록에 없다는 것은 종료의 증거가 아니다.** 알고 있던 주문은
관측이 종료 상태를 이름 붙일 때까지 계속 소유된다. 재시작이 불확실성을 조용히
취소로 바꾸지 않는다.

## 주문 열기

서로 독립인 세 가지가 모두 동의해야 한다. 각각이 다른 행위라서, 편집 하나
플래그 하나 파일 하나로는 쓰기 경로가 열리지 않는다.

**1. 설정이 그렇게 서술하고, 릴리스 lock 하나를 이름 붙인다.**

```jsonc
{
  "orders": {
    "mode": "enabled",
    "release_lock": "release.lock"
  }
}
```

**2. 릴리스 lock이 승인된다.** lock은 검증된 run artifact에서 생성된 strict-JSON
projection이다. 엄격하게 파싱되고 — 중복 키와 non-finite 숫자는 모양을 보기
전에 거부된다 — 발행된 `release-lock.schema.json`에 맞춰지고, `verified` 판정을
요구하고, 지금 실행될 엔진을 가리킬 것을 요구한다. 이 실행의 계좌나
전략과 **대조하지는 않는다** — lock의 어떤 필드도 그것들을 이름 붙이지
않는다 — 그래서 `live doctor`가 lock의 fingerprint를 찍어 준다. 의도한
릴리스와 손으로 대조하라.

!!! warning "거래소가 제공한다면 testnet에서 리허설하라"

    `venue.testnet`은 실행이 리허설 endpoint를 원한다고 말하는 방법이다.

    ```jsonc
    {"venue": {"testnet": true}}
    ```

    이 패키지가 제공하는 커넥터 중 Binance USDⓈ-M은 리허설 endpoint를
    발행하고 Bybit V5는 발행하지 않는다. 그래서 Bybit 리허설에는 직접 만든
    `connector` plugin이 필요하다.

    `live doctor`는 셋 중 무엇이 일어났는지 별도 줄로 말한다. testnet을
    요구하지 않았거나, 요구했고 커넥터가 그 위에 있다고 **확인**했거나,
    요구했지만 커넥터가 어느 endpoint를 썼는지 말하지 않는다. 세 번째는
    믿고 쓸 리허설이 아니다 — 임의 키워드를 받는 커넥터는 `testnet`을 받아
    무시할 수 있다. 인자 자체를 받을 수 없는 커넥터와, 받고서 testnet이
    아니라고 보고하는 커넥터는 둘 다 그 자리에서 거부된다.

**3. 명령이, 이번 실행에 대해, 요청한다.**

```bash
ohlryn live doctor --config live.jsonc --enable-orders
ohlryn live run --config live.jsonc --enable-orders
```

`live doctor --enable-orders`를 먼저 돌려라. 아무것도 열지 않고 게이트 전체를
수행한 뒤 무엇을 증명했는지 보고한다.

주문을 허용하는 설정을 플래그 없이 시작하면 읽기 전용으로 돌면서 그 사실을
말한다. 그것이 의도된 일상의 모양이고, 실제 계좌를 거래하기 전에 지켜보는
방법이다. 반대는 안전한 쪽으로 내려가지 않고 거부된다. 설정이 금지하는데
명령이 주문을 요구하는 것은 같은 실행에 대한 두 진술이 어긋난 상태다.

```
  closed because the command was run without --enable-orders
```

!!! danger "이 지점을 넘으면 주문이 실계좌에 닿는다"

    세 관문을 모두 통과하면 `ohlryn live run`은 프로필이 가리키는 계좌에
    주문을 내고 취소한다. 첫 실행 전에 확인하라. 계좌가 의도한 그 계좌인지,
    설정이 서술하는 종목과 수량이 맞는지, `live doctor --enable-orders`를 돌려
    모든 줄을 읽었는지, 그리고 다른 전략의 checkpoint가 남지 않은 runtime
    디렉터리에서 시작하는지.

## 뭔가 잘못됐을 때

| 보이는 것 | 무슨 뜻인가 |
|---|---|
| `another process already owns this runtime directory` | 이미 라이브 프로세스가 돌고 있거나, 파일을 연 채로 죽었다. `--runtime-dir`로 새 실행을 다른 곳에 두거나 이전 것을 멈춰라 |
| `these environment variables are unset or empty` | 계좌 프로필이 가리키는 것을 배포가 내보내지 않았다. 메시지는 변수 이름만 말하고 값은 말하지 않는다 |
| `does not answer the live strategy contract` | plugin이 `strategy_id`·`start`·`on_tick`·`stop` 없는 것을 만들었다 |
| `must be spelled 'module.path:attribute'` | plugin 참조에 attribute 쪽이 없다 |
| `was generated by Ohlryn <version>, but this process is Ohlryn <version>` | 릴리스 lock이 다른 엔진에 대해 검증됐다. 다시 생성하거나 그것이 가리키는 엔진으로 돌려라 |
| `--enable-orders was given but the config states orders.mode 'disabled'` | 명령과 설정이 어긋난다. 둘 중 하나를 고쳐라. 어느 쪽도 말하지 않은 것을 실행하지 않는다 |
| `orders a read-only run cannot manage` | checkpoint에 살아 있는 주문이 있는데 이 실행은 취소할 수 없다. 주문이 활성화된 실행이 그 디렉터리를 넘겨받기 전까지 타임아웃이 구동되지 않는다 |
| `strategy <id> failed this tick` | 당신의 전략이 예외를 냈다. 그 tick은 잃었고 실행은 계속됐으며 traceback은 진단 스트림에 있다 |
| `<command> was refused` | coordinator나 거래소가 주문 명령을 거절했다 — 만료된 키, IP 차단, 부족한 증거금, 중복 id. 실행은 계속되고 **종료 코드는 0이 아니다.** 모든 명령이 거부된 실행이 조용한 실행과 똑같이 보이면 안 되기 때문이다 |
| `publishes no testnet endpoint to ask for` | 그 인자를 받을 수 없는 커넥터에 `venue.testnet`을 요구했다. 리허설 endpoint가 있는 커넥터를 가져와라 — 그 줄을 빼면 실행이 실계좌 endpoint로 간다 |
| `accepted venue.testnet and reports it is not on a testnet endpoint` | 커넥터가 인자를 받고 반영하지 않았다. 당신이 우회할 것이 아니라 그 커넥터가 고칠 결함이다 |

진단은 stderr로, 결과는 stdout으로 나간다. 서비스가 둘을 따로 담을 수 있다.

## 이것이 말해 주지 못하는 것

증거의 가장자리를 솔직하게 말하는 것도 계약의 일부다.

- **릴리스 lock 검사는 완전한 projection preflight가 아니다.** lock을 읽고,
  발행된 모양에 맞추고, `verified` 판정을 요구하고, 엔진 동일성을 요구한다.
  검증된 run artifact로부터 다섯 개의 component fingerprint를 **다시 계산해
  묶지는 않으며**, 원본 build receipt와 verification receipt를 읽지도 않는다.
  `live doctor`가 두 목록을 모두 찍으므로, 무엇이 증명됐는지 가정하지 말고
  읽어라.
- **lock의 어떤 필드도 계좌·설정·전략을 이름 붙이지 않는다.** 그래서 세 번째
  관문은 「이 실행이 검증된 그 실행이다」를 증명하지 못한다. 증명하는 것은
  「이 엔진의 검증된 릴리스가 존재하고, 의도적으로 그것을 가리켰다」까지다.
  운영자가 작성한 선언 둘 더하기 형식 검사 하나로 읽어라.
- **읽기 전용 실행은 체결을 관측하지만 아무것도 구동하지 않는다.** 복구한
  주문에 대해 거래소가 보고하는 것을 반영하므로 checkpoint와 이벤트 로그는
  정직하게 유지된다. 하지만 주문이 활성화된 실행이 runtime 디렉터리를
  넘겨받기 전까지 타임아웃도 만료되지 않고 취소도 요청되지 않는다. 그
  정직함의 대가는 tick마다 열린 주문 하나당 거래소 읽기 한 번이고 backoff는
  없다. 짧은 간격으로 주문 장부 위에 오래 띄워 두면 실제 요청 예산을 쓴다.
  오래 지켜볼 때는 `tick_interval_seconds`를 늘려라.
- **요구한 testnet이 언제나 받은 testnet은 아니다.** 임의 키워드를 받는
  커넥터는 그 요구를 삼킬 수 있다. `live doctor`가 확인된 것과 확인되지 않은
  것을 구분하니, 확인되지 않은 것은 모르는 것으로 다뤄라.
- **circuit breaker는 없다.** 거부는 세어지고 기록되고 종료 코드에 반영된다.
  몇 건부터 과한지는 당신의 정책이고, 이 패키지는 그 임계값을 발명하지 않는다.
- **오프라인 예제는 교육용 fixture이지 paper 거래소가 아니다.** 시장도, 지연도,
  거부도 없다. 그것을 상대로 한 실행은 이 패키지에 대한 증거이지 전략에 대한
  증거가 아니다.
- **실제 거래소의 인증, rate limit, 장시간 websocket staleness, 실주문의
  체결·취소 경합은 어느 것도 검증되지 않았다.** 첫 실거래가 발견하게 되는
  실패들이다.
- **주문 없는 실행은 사이징을 증명하지 않는다.** 무엇을 요청했을지를 증명할
  뿐, 거래소가 그것을 받아들였을지는 증명하지 않는다.

배포 대상·계획·롤백 receipt는 명세는 있지만 실행 가능하지 않고, 이 runner는
그것을 구현하지 않는다.
