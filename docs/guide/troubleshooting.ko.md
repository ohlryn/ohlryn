# 막히는 지점 진단

엔진은 진술을 이행할 수 없으면 **돌기 전에 거부합니다.** 조용히 무시하거나
기본값으로 때우지 않습니다. 아래는 전부 실제 출력입니다.

## 먼저: 돌리지 않고 물어보기

이 절의 거부는 거의 전부 **실행 전에 판정되는 것들**입니다. 그러니 6개월치를
다 돌린 뒤에 알 필요가 없습니다.

```bash
ohlryn doctor --config examples/guide-walkthrough/config.jsonc
```

```
config: examples/guide-walkthrough/config.jsonc
  strategy 'crossover-spot' -> CrossoverStrategy @ 1d
    ok      DEMO/USDT  .../data/demo-venue/DEMO_USDT-1d.feather
  strategy 'crossover-perp' -> OpenInterestCrossoverStrategy @ 1d
    ok      DEMOPERP/USDT:USDT  .../data/demo-venue/futures/DEMOPERP_USDT_USDT-1d-futures.feather
  window: 2026-01-01T00:00:00+00:00 .. 2026-06-29T00:00:00+00:00
  every strategy loaded and passed the capability preflight
status: ok
```

config 해석, 전략 로드, capability preflight, 캔들 파일 존재까지 확인하고
**아무것도 실행하지 않고 멈춥니다.** 아티팩트도 남기지 않습니다.

`timeframe`을 `4h`로 잘못 적었다면:

```
  strategy 'crossover-spot' -> CrossoverStrategy @ 1d
    MISSING DEMO/USDT  .../data/demo-venue/DEMO_USDT-4h.feather
  refused: no candle file was found for this run, so its window cannot be read
  from the data; state data start and end, or point data dir elsewhere
status: error
```

**엔진이 열려고 한 경로를 그대로 보여줍니다.** [데이터 준비](data.md)의 조립 규칙과 눈으로 대조할
수 있으므로, venue·종목 id 표기·timeframe 중 무엇이 어긋났는지가 바로 보입니다.

`doctor`가 답할 수 **없는** 것이 하나 있습니다. 전략이 콜백 안에서 읽는 시리즈
(OI·taker·관측 funding)는 그 콜백이 실행돼야 알 수 있으므로 여기서 확인되지
않습니다. 아래 "시리즈 파일이 없을 때"를 보세요.

## 아래는 각 거부가 무엇을 뜻하는지

## config가 무언가를 빠뜨렸을 때

```
backtest error: invalid backtest config: profile requires cost_model
```

`account`·`instruments`·`cost_model`·`execution_policy`·`mark_policy`·
`liquidation_policy`는 필수입니다.

## calendar를 run에 적었을 때

```
backtest error: invalid backtest config: calendar is stated by each strategy, not by the run
```

`calendar`는 `strategies[]` 항목에 씁니다. 생략하면 `always_open`입니다.

## 이 런타임이 못 하는 것을 요구했을 때

```
backtest error: cash margin rejects max_leverage greater than 1
backtest error: this runtime resolves no cash-account liquidation; state cross or isolated margin
```

## 읽지 않는 필드를 적었을 때

```
backtest error: unknown top-level field: max_open_trades
backtest error: this runtime does not read data field 'format'; remove it rather than leave it unread
```

**적었는데 아무 일도 일어나지 않는 것보다 거부가 낫습니다.** 적용되지 않는
설정을 적고 적용됐다고 믿는 것이 이 계약이 막으려는 것입니다.

## capability preflight 거부

```
backtest error: Capability 'strategy.filters' is unsupported; execution cannot continue
```

전략이 오버라이드한 콜백에서 필요한 capability가 추론되고, 매니페스트가
`supported`가 아니면 **콜백이 한 번도 실행되기 전에** 거부됩니다. [전략 작성](writing-a-strategy.md)을 보세요.

## 전략이 선언하지 않은 파라미터

```
backtest error: strategy 'crossover-spot' sets fast_ma, which CrossoverStrategy does not declare
```

오타가 조용히 새 속성을 만들고 아무도 읽지 않는 상황을 막습니다. 타입이 다른
경우도 같은 방식으로 거부됩니다.

## 캔들 파일을 못 찾을 때

```
backtest error: no candle file was found for this run, so its window cannot be read
from the data; state data start and end, or point data dir elsewhere
```

stderr에 어떤 경로를 열려 했는지 함께 나옵니다. [데이터 준비](data.md)의 경로 조립 규칙과
대조하세요 — `data.exchange`, 종목 id 표기, 전략의 `timeframe` 중 하나가 어긋난
경우가 대부분입니다.

## 세션이 캔들을 전부 걸러냈을 때

```
backtest error: cannot attest instrument EXAMPLE/USDT: the run read no candles for it
```

캘린더가 이 종목의 캔들을 전부 제외했다는 뜻입니다. 데이터 구간이 선언한 세션
밖에 있는 경우입니다.

## 시리즈 파일이 없을 때

```
backtest error: oi series for DEMOPERP/USDT:USDT 1d was asked for and this run has
no file for it: .../data/demo-venue/futures/DEMOPERP_USDT_USDT-1d-oi.feather
```

전략이 콜백 안에서 요청한 시점에 판정되므로 `doctor`가 미리 잡지 못하는 유일한
부류입니다. [데이터 준비](data.md)의 시리즈 경로 규칙을 보세요.

## 자본이 모자랄 때 — 이건 실패가 아닙니다

```
2026-01-01 03:00:00+00:00: EXAMPLE/USDT [example] stake reduced to the strategy's
capital. Requested: 500.00, Placed: 10.00
```

**런은 계속되고, 주문은 남은 자본에 맞춰 줄어들어 체결됩니다.** 거부가
아닙니다. 이 메시지는 stderr로 가고 아티팩트에는 남지 않으므로, 전략이 요청한
사이징이 그대로 반영됐다고 가정하지 마세요. `trades`의 `initial_quantity`가
실제로 들어간 양입니다.

`capital_weight`를 쓰는 다중 전략 런에서는 전략별 한도와 계좌 전체 한도가 각각
걸리고, 메시지가 어느 쪽인지 구분해 알려줍니다.

---
