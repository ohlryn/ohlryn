# 막히는 지점 진단

오류 메시지를 먼저 읽고 아래에서 같은 메시지를 찾으세요.
Ohlryn은 요청한 설정을 적용할 수 없으면 멈춥니다. 설정을 몰래 무시하거나
기본값으로 바꾸지 않습니다. 아래 출력 블록은 실제 예시입니다.

## 먼저: 돌리지 않고 물어보기

긴 백테스트 전에 `doctor --config`를 실행하세요.
몇 달 치 캔들을 처리하지 않고도 아래 문제 대부분을 찾을 수 있습니다.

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

설정을 읽고, 전략을 불러오고, 기능 지원 여부와 캔들 파일의 존재를 확인합니다.
백테스트를 돌리거나 결과 파일을 쓰지는 않습니다. 다만 전략을 불러올 때 Python
코드는 실행되므로 신뢰하는 파일을 사용하세요.

예를 들어 `timeframe`을 `4h`로 잘못 적으면 다음과 같이 나옵니다.

```
  strategy 'crossover-spot' -> CrossoverStrategy @ 1d
    MISSING DEMO/USDT  .../data/demo-venue/DEMO_USDT-4h.feather
  refused: no candle file was found for this run, so its window cannot be read
  from the data; state data start and end, or point data dir elsewhere
status: error
```

열려고 한 경로를 [데이터 준비](data.md)와 비교하세요.
거래소 폴더, 종목 표기, 시간 단위를 확인하면 됩니다.

전략이 콜백 안에서 요청하는 OI, taker volume, 관측 펀딩 시리즈는
`doctor`로 확인할 수 없습니다. 콜백이 실행되어야 어떤 파일이 필요한지 알 수
있기 때문입니다. 아래의 “시리즈 파일이 없을 때”를 보세요.

## 아래는 각 거부가 무엇을 뜻하는지

### config가 무언가를 빠뜨렸을 때

```
backtest error: invalid backtest config: profile requires cost_model
```

빠진 필드를 추가하세요. `account`, `instruments`, `cost_model`,
`execution_policy`, `mark_policy`, `liquidation_policy`는 필수입니다.

### calendar를 run에 적었을 때

```
backtest error: invalid backtest config: calendar is stated by each strategy, not by the run
```

`calendar`를 해당 `strategies[]` 항목 안으로 옮기세요.
그 안에서 생략하면 `always_open`을 사용합니다.

### 이 런타임이 못 하는 것을 요구했을 때

```
backtest error: cash margin rejects max_leverage greater than 1
backtest error: this runtime resolves no cash-account liquidation; state cross or isolated margin
```

메시지에 나온 설정의 지원 값을 확인하세요.
스키마를 통과한 값이어도 이 실행 경로에서는 지원하지 않을 수 있습니다.

### 읽지 않는 필드를 적었을 때

```
backtest error: unknown top-level field: max_open_trades
backtest error: this runtime does not read data field 'format'; remove it rather than leave it unread
```

메시지에 나온 필드를 지우거나 고치세요. 쓰지 않는 설정을 받아들이면
실행에 적용되지 않은 값이 적용됐다고 믿게 될 수 있습니다.

### capability preflight 거부

```
backtest error: Capability 'strategy.filters' is unsupported; execution cannot continue
```

메시지에 나온 콜백을 확인하세요. Ohlryn은 바꿔 구현한 콜백을 보고 필요한 기능을
판단합니다. 기능이 `supported`가 아니면 콜백을 실행하기 전에 멈춥니다.
[전략 작성](writing-a-strategy.md)을 보세요.

### 전략이 선언하지 않은 파라미터

```
backtest error: strategy 'crossover-spot' sets fast_ma, which CrossoverStrategy does not declare
```

이름의 철자와 전략 클래스의 속성을 확인하세요.
없는 이름이나 자료형이 다른 값은 거부합니다. 오타로 사용하지 않는 속성이
만들어지는 것을 막습니다.

### 캔들 파일을 못 찾을 때

```
backtest error: no candle file was found for this run, so its window cannot be read
from the data; state data start and end, or point data dir elsewhere
```

stderr에 나온 경로를 [데이터 준비](data.md)와 비교하세요.
보통 `data.exchange`, 종목 ID 표기, 전략의 `timeframe` 중 하나가 파일 경로와 다릅니다.

### 세션이 캔들을 전부 걸러냈을 때

```
backtest error: cannot attest instrument EXAMPLE/USDT: the run read no candles for it
```

데이터의 날짜와 시간이 설정한 거래 시간과 겹치는지 확인하세요.
선택한 캘린더가 이 종목의 캔들을 모두 제외했다는 뜻입니다.

### 시리즈 파일이 없을 때

```
backtest error: oi series for DEMOPERP/USDT:USDT 1d was asked for and this run has
no file for it: .../data/demo-venue/futures/DEMOPERP_USDT_USDT-1d-oi.feather
```

전략이 콜백 안에서 요청한 파일입니다. `doctor`로는 이 요청을 미리 알 수 없습니다.
[데이터 준비](data.md)의 시리즈 경로를 확인하세요.

## 자본이 모자랄 때 — 이건 실패가 아닙니다

```
2026-01-01 03:00:00+00:00: EXAMPLE/USDT [example] stake reduced to the strategy's
capital. Requested: 500.00, Placed: 10.00
```

실행은 계속됩니다. 주문은 남은 자본에 맞춰 더 작은 수량으로 체결됩니다.
요청한 수량이 그대로 체결됐다고 가정하지 말고,
`trades`의 `initial_quantity`에서 실제 진입 수량을 확인하세요.

이 메시지는 stderr로 가며 결과 파일에는 저장하지 않습니다.
`capital_weight`를 쓰는 다중 전략 실행에서는 전략별 한도와 계좌 전체 한도를
따로 적용합니다. 메시지에서 어느 한도 때문에 수량을 줄였는지 알려줍니다.

---
