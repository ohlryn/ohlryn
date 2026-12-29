---
title: "전략과 주문 설정"
section: "실거래와 운영"
purpose: "주문 방식과 수량을 결정하는 설정, 실거래에서 지원하는 콜백을 확인합니다."
---

# 전략과 주문 설정

## 주문 정책 우선순위

일반 진입·청산·수량 조절 주문은 아래에서 처음 해당하는 규칙을 따릅니다.

1. **전략 설정** — `strategies[].live.execution_policy.orders`는 해당 전략에만 적용됩니다.
2. **봇 기본값** — 전략에 별도 정책이 없으면 봇의 `execution_policy.orders`를 사용합니다.
3. **전략 코드** — 두 설정이 모두 없으면 콜백이 반환한 `OrderSpec`을 사용합니다. [지정가 진입 예제](writing-a-strategy.md#지정가-진입)를 참고하세요.

정책이 `MARKET`이면 콜백에서 지정가를 요청해도 시장가 주문을 냅니다.
정책이 `LIMIT`이면 콜백이 반환한 양수 가격에 설정의 `time_in_force`와
`timeout_seconds`를 적용합니다. 지정가 주문을 한 번 시도하며 자동으로 시장가로 전환하지 않습니다.
[손절과 익절의 실행 위치](live-protection.md)는 별도로 설정합니다.

## 주문 금액과 보유 종목 수 제한

가격이 100이고 수량이 6이면 주문 금액은 600입니다. `max_notional: 1000`일 때
이런 주문 두 건은 합계가 1,200이어도 각각 금액 검사를 통과합니다.
두 한도는 포지션을 줄이거나 닫는 주문에 적용되지 않습니다.

<div class="field-list" markdown="1">

| 설정 | 엔진이 확인하는 값 |
|---|---|
| `max_notional` | 노출을 늘리는 주문 한 건의 수량 × 가격. 시장가 주문에는 현재가가 필요합니다. |
| `max_open_positions` | 전략이 보유한 종목 수. 포트폴리오 리밸런싱은 노출 증가 주문이 대기 중인 종목도 포함합니다. |

</div>

## 백테스트와 실거래의 공통 설정

봇 설정의 `strategies[]`에 전략을 하나씩 추가합니다. 아래 예제는 배열에 넣을 항목 하나입니다.

```jsonc
{
  "id": "momentum-btc",
  "class_name": "MomentumStrategy",
  "strategy_params": {"lookback": 20, "stake_amount": 100.0},
  "instruments": ["BTC/USDT:USDT"],
  "calendar": "always_open",
  "timeframe": "1h",
  "required_history_bars": 200,
  "informative_timeframes": [],
  "live": {
    "stop_loss": "venue"
  },
  "capital_weight": 1.0
}
```

<div class="field-list" markdown="1">

| 설정 | 의미 |
|---|---|
| `id` | 주문 ID와 보고서에 계속 사용할 전략 식별자 |
| `class_name` | `workspace/strategies`에서 선택할 `IStrategy` **클래스 이름** |
| `strategy_params` | 전략 클래스에 선언한 속성에 넣을 값. 선언하지 않은 이름은 사용할 수 없습니다. |
| `instruments` | 거래할 종목. 표준 ID(`BASE/QUOTE` 또는 `BASE/QUOTE:QUOTE`)나 종목 객체를 사용합니다 |
| `calendar` | 거래를 허용할 시간대와 세션. 기본값은 `always_open`입니다. |
| `timeframe` | 백테스트와 실거래에서 판단에 사용하는 기본 봉의 길이 |
| `informative_timeframes` | 기본 봉과 함께 읽는 보조 봉의 길이 목록. 실거래, Python·Rust 백테스트, 후보 검증과 참조 실행에서 각 주기에 지정한 개수만큼 갱신합니다. |
| `dividends` | 전략이 읽을 현금배당의 종목(거래하지 않아도 됨). `self.dp.load_dividends(symbol)`로 읽으며 판단 시점으로 제한된다. 이력을 봇의 키로 읽는 거래소(KIS)의 레퍼런스 갱신이 `stocks/us/dividends/`에 보관하거나([KIS 봇이 잇는 미국 주식 이력](data.md#kis-봇이-잇는-미국-주식-이력)), `data.sources`가 정한 출처 층에 둔다([출처별 저장](data.md#출처별-저장과-하나로-합친-읽기)) |
| `macro` | 전략이 읽는 발표 매크로 시리즈. `SOURCE:CODE:CADENCE`(`FRED:UNRATE:1mo`)로 적고 `self.dp.load_macro_series(...)`로 읽는다. `ohlryn download --config`와 봇의 레퍼런스 갱신이 최신으로 유지하며, 배포에는 봇 환경 파일에 그 원천의 키(`FRED_API_KEY`)가 있어야 한다 |
| `signal_inputs` | 다른 시장의 저장소에서 읽어 판단에 쓰는 데이터. 예: 펀드를 추종하는 선물의 판단에 쓰는 그 펀드의 일봉 종가. 데이터 디렉터리에서 읽고, 선언한 캘린더의 세션에 정렬하며, 거래하지 않습니다. 기대 세션이 없으면 판단을 보류합니다([신호 입력](data.md#신호-입력-거래소가-시세를-주지-않는-데이터로-판단하기)) |
| `required_history_bars` | 전략이 판단 전에 읽는 마감 캔들 수. live 실행은 시작할 때 이만큼 받아오고, 데이터 시작보다 늦게 시작하는 백테스트는 적어도 이만큼 먼저 읽는다(timeframe 중 가장 깊은 시작점 기준). 0을 포함해 선언값 그대로 쓰며, 설정이 없으면 모든 timeframe이 기본 1000개를 받는다. scalar는 모든 선언 timeframe에 적용되고 map은 primary와 각 informative timeframe을 정확히 한 번 서술한다 |
| `capital_weight` | 진입 금액 계산에 사용할 전략별 지갑 잔고 비율. 수량을 정하는 순간의 상한입니다([남겨 둔 몫의 쓰임](configuration.md)). 미실현 손익을 제외하며 잔고를 읽을 때마다 갱신합니다. 스트림이 정상일 때 잔고 조회 주기(`stream_safety_net_seconds`)의 기본값은 5분입니다. |
| `live.safety_limits.max_notional` | 노출을 늘리는 주문 한 건의 최대 금액 |
| `live.safety_limits.max_open_positions` | 전략별 최대 보유 종목 수 |
| `live.stop_loss` | [손절 실행 위치](live-protection.md)의 기본값은 `local`입니다. 거래소에 맡기려면 `venue`를 지정하세요. `both`는 지원하지 않습니다. |
| `live.take_profit` | 기본값은 `local`입니다. [지정가 익절](writing-a-strategy.md#지정가로-익절하기)에는 `venue`가 필요합니다. 시장가 익절은 두 위치에서 지원합니다. |
| `live.entry_target` | 돌파 진입(`long_entry_target`·`short_entry_target`)의 목표가에 시장이 아직 닿지 않았을 때 어디서 기다리는가: `venue`(기본)면 거래소 stop-market 주문으로, `local`이면 엔진이 가격 스트림으로 감시하다 닿으면 시장가로 들어간다. 어느 쪽이든 그 봉이 끝나면 거둔다 |

</div>

`timeframe`, `informative_timeframes`, `required_history_bars`는 전략 공통 입력이다. 저장소나 다른 전략의 cache에 데이터가 있어도, 이 전략이 선언하지 않은 candle timeframe 요청은 데이터 제공 전에 오류로 거부한다. 이미 제공받은 봉을 전략 내부에서 재집계하는 계산은 저장 시리즈 요청이 아니다.

`data_requirements`와 `live.informative_timeframes`는 migration 오류로 거부하며, 같은 값의 중복 선언도 허용하지 않는다. 기존 `primary_timeframe`은 `timeframe`으로, 나머지 데이터 항목은 그 옆으로 옮긴다. 이벤트 시점을 명시하려면 공통 `event_timing: "closed-candle-only"`만 지원한다.

봉 수는 calendar 필터를 적용한 뒤 센다. 명시한 0은 그대로 0개를 뜻한다. `required_history_bars`를 생략하면 선언한 모든 timeframe의 기본값은 1000개다. 시작할 때 venue가 제공한 마감 봉이 목표보다 적으면 경고한다.

엔진과 설정을 함께 갱신하고, 새 보조 봉을 포함해 백테스트·후보 검증 run을 다시 만든 뒤 배포한다. Rust provider도 새 엔진으로 rebuild한다. 이전 Reference identity와 checkpoint/flat-resume은 재사용하지 않고 full refresh한다. 15m이 최신이어도 1h·4h가 누락되거나 오래됐으면 Reference는 unavailable 또는 stale이다. 코드 검증이 운영 다운로드·배포·실거래 대조를 완료했다는 뜻은 아니다.

## 주문 실행 정책과 종목 선택

다음 예제에서 봇의 기본 주문은 시장가입니다. 모멘텀 전략만 지정가로 주문하고 60초 동안 기다립니다.

```jsonc
{
  "execution_policy": {
    "event_order": "candle_event_order_v1",
    "orders": {
      "order_type": "MARKET",
      "timeout_seconds": 60
    }
  },
  "strategies": [{
    "id": "momentum",
    "class_name": "MomentumStrategy",
    "instruments": ["BTC/USDT:USDT", "ETH/USDT:USDT"],
    "timeframe": "1h",
    "strategy_params": {"lookback": 20, "threshold": 1.5},
    "pair_params": {"ETH/USDT:USDT": {"threshold": 2.5}},
    "parameter_schedule": [{
      "start": "2026-09-01T00:00:00Z",
      "end": "2026-09-02T00:00:00Z",
      "params": {"lookback": 30}
    }],
    "required_history_bars": {"1h": 200, "4h": 100, "1d": 80},
    "informative_timeframes": ["4h", "1d"],
    "live": {
      "instrument_universe": {
        "source": "exchange", "quote": "USDT", "contract": "perpetual",
        "status": "trading", "refresh_interval_seconds": 300
      },
      "execution_policy": {
        "orders": {"order_type": "LIMIT", "time_in_force": "GTC", "timeout_seconds": 60}
      }
    }
  }]
}
```

먼저 `strategy_params`를 적용하고 종목의 `pair_params`가 그 위를 덮는다. 이어서
문서의 `parameter_schedule`을 backtest와 같은 interval 의미로 모든 해석된 종목
instance에 적용한다.

종목별 override는 backtest identity에 포함된다. live 주문·안전 설정은 backtest spec에서
빠집니다. instruments를 생략하면 instrument_universe는 historical selector로 보존하고
그 정책을 해석된 run identity에 포함합니다.

`live doctor`, 거래소 지원 여부 검사, 주문 실행, 배포 버전 식별에 모두 같은 정책을 적용합니다.

고정 목록(`instruments`)과 자동 선택 조건(`live.instrument_universe`) 중 하나 이상을 지정하세요.
고정 목록은 과거 데이터를 다시 검증할 때 사용합니다.



`live.instrument_universe`는 초기화된 exchange connector가 발행한 catalog에서 해석되고 선언된
주기로 갱신되며, 결정론적인 `sha256:` snapshot identity를 남긴다. Selector에서 빠진
종목은 이 전략이 소유한 포지션이나 pending order가 있을 때만 유지한다. 외부·수동
포지션과 주문은 관찰만 하며 adopt·cancel·flatten하거나 전역 거래 중단 근거로 쓰지
않는다.

명시적 instruments가 있으면 backtest는 고정 snapshot을 실행합니다. selector-only
backtest는 로컬 봉과 보존한 상품 metadata에서 같은 universe 정책을 해석합니다.
Live는 거래소 catalog의 현재 거래 가능 종목을 해석하며 검증한 historical run을
다시 쓰지 않습니다. selector-only 전략은 첫 catalog 조회 전까지 콘솔에 종목이 비어 보입니다.

`live.instrument_universe.asset_classes`는 선택 항목이며 기본값은 `["crypto"]`입니다.
허용값은 `crypto`, `equity`, `commodity`이며 비어 있지 않은 모든 조합을 지원합니다.
equity만 또는 commodity만 선택할 수도 있습니다.

배열은 중복 없는 정확한 문자열로
구성해야 합니다. 빈 배열·null·문자열·bool·중복·unknown 값은 config 오류입니다.
배열 순서는 선정 결과를 바꾸지 않습니다. 별도 자산군 CLI flag는 없습니다.
예를 들어 selector 값은 다음과 같습니다.

```json
{
  "source": "exchange", "quote": "USDT", "contract": "perpetual",
  "status": "trading", "refresh_interval_seconds": 300,
  "asset_classes": ["crypto", "equity", "commodity"]
}
```

Binance의 `contract: perpetual`은 perpetual family를 뜻합니다. `PERPETUAL`의
COIN/INDEX 상품은 crypto, `TRADIFI_PERPETUAL`의 EQUITY·HK_EQUITY·KR_EQUITY·CN_EQUITY·
PREMARKET(ETF/pre-IPO 포함)은 equity, COMMODITY는 commodity입니다. FX·지원되지 않는
TradFi subtype·만기 계약은 지원하는 모든 조합에서 제외합니다.

불명확한 crypto
metadata는 미분류로 남깁니다. PAXG/XAUT 계열 token은 거래소의 crypto 분류를 유지하며
commodity opt-in이 이 token을 재분류하지 않습니다. Historical은 보존한 상품 증거를
사용하며 현재 TRADING 목록과 교집합을 취하지 않습니다. Live는 여전히 TRADING을
요구합니다. 명시적 historical instruments는 고정 cohort를 유지합니다.

선택한 TradFi 상품도 canonical perpetual InstrumentSpec을 사용하지만 계좌 권한은
별도의 거래소 요건입니다. Binance는 서명된
[TradFi 약정 endpoint](https://developers.binance.info/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/rest-api/trade)를
문서화합니다.

주문 활성화 전 운영자가 거래소 약정과 계좌·상품 거래 자격을 준비해야
합니다. 이 selector는 약정을 서명하거나 계좌를 활성화하지 않습니다. 가격·수량
increment와 거래 상태는 계속 거래소 정보를 사용합니다.

### 거래소 주문 유효 조건

설정에서 `LIMIT`을 선택하면 거래소의 주문 유효 조건(`time_in_force`)을 지정해야 합니다.
엔진은 이 값을 주문 요청과 체크포인트에 기록하고 거래소에 그대로 전달합니다.
거래소가 지원하지 않는 조합은 `live doctor`가 연결을 초기화하기 전에 거부합니다.
`timeout_seconds`가 지나면 취소를 요청하며 재주문하거나 시장가로 전환하지 않습니다.
`MARKET`에는 `time_in_force`를 지정하지 마세요.

## 백테스트한 전략 사용하기

[전략 작성](writing-a-strategy.md)에서 백테스트에 사용한 `IStrategy` 클래스를 그대로 사용합니다.

```python
from ohlryn.strategy import IStrategy


class MomentumStrategy(IStrategy):
    can_short = False
    lookback: int = 20
    stake_amount: float = 100.0

    async def calculate_indicators(self, pair, dataframe):
        dataframe["average"] = dataframe["close"].rolling(self.lookback).mean()
        dataframe["above"] = dataframe["close"] > dataframe["average"]
        return dataframe

    async def calculate_entry_trend(self, pair, dataframe):
        dataframe["enter_long"] = dataframe["above"].astype(int)
        return dataframe

    async def calculate_exit_trend(self, pair, dataframe):
        dataframe["exit_long"] = (~dataframe["above"]).astype(int)
        return dataframe

    async def custom_stake_amount(self, current_time, pair, current_rate, side):
        return self.stake_amount
```

driver가 봉 마감마다, 종목마다 그것으로 하는 일:

1. 이 실행이 이미 열어 둔 거래소에서 선언된 timeframe을 **갱신한다**.
2. 닫힌 캔들까지 **자른다**. 진행 중인 캔들은 두 모드 어디에서도 결정의
   입력이 아니다.
3. 그 prefix의 끝이 아직 분석하지 않은 캔들이면 **분석한다** — 백테스트가
   하는 것과 같은 단 한 번의 pass다. `calculate_indicators`, 이어서 네 개의
   신호 컬럼을 0으로 놓고, `calculate_entry_trend`와 `calculate_exit_trend`.
4. 마지막으로 닫힌 행을 **읽는다**. 그 행이 결정이다. 백테스트가 직전 캔들의
   신호를 읽어 이번 캔들에 행동하는 것과 정확히 같다.
5. Ohlryn이 소유한 주문의 체결만으로 만든 귀속 원장에서 **이 전략의 포지션을
   읽는다**.
6. 백테스트가 캔들을 푸는 순서로 **결정한다.** 포지션이 있으면
   `custom_stop_loss`로 손절선을 갱신하고, `adjust_trade_position`에 크기를
   조절할 기회를 준 뒤 — 양수 stake는 더하고 음수는 덜어낸다 — 행이 나가고
   싶어 하는지, 그다음 `custom_exit`이 나가고 싶어 하는지 묻는다. 포지션이 없고
   행이 진입이라 말하면 어디서 들어가고 싶은지 묻는다. 시장가보다 위의
   `long_entry_target`은 돌파이며, 지금 들어가는 대신 그 레벨에서 기다린다 —
   백테스트가 캔들에게 묻는 바로 그 트리거다. 시장이 이미 지나친 목표가는
   시장가로 들어간다. 그다음 `confirm_trade_entry`를 묻고 `custom_stake_amount`로
   크기를 정한다. 관리 콜백은 봉마다 한 번, 방금 시작한 봉의 시가로 묻는다 —
   그 답이 실행되는 가격이고, 백테스트의 시점과 가격이다.
7. 그 전부를 넘긴 포지션에 대해 마지막으로 **take profit**. 끝난 왕복은 다음
   봉 마감이 무엇을 결정하기 전에 `after_close_position`으로 알린다.

봉 마감 사이에는 전략에 아무것도 묻지 않는다. 전략이 등록한 손절선·목표가와
`local` 돌파 레벨을 거래소가 미는 가격마다(가격을 밀지 않는 거래소에서는 5초마다
읽은 가격과) 대조하고, 닿으면 백테스트가 체결했을 시장가 주문이 된다.
`entry_lead_seconds`가 있는 전략은 마감 정확히 그만큼 전에, 아직 형성 중인
봉으로 진입만 한 번 더 묻는다. 마감은 나머지를 판단하고 선진입이 이미 낸 진입은
건너뛴다.

주문에는 전략, 종목, 어떤 결정인지, 그리고 그 결정을 만든 캔들에서 파생된
client order id가 붙는다. 세는 것도 시계를 읽는 것도 없으므로 재시작한
프로세스는 같은 id를 계산하고, 두 번째 주문 대신 자기 주문을 찾아낸다. 거래소가
거절한 진입은 예외다. 아무것도 들어가지 않았으므로 같은 캔들이 새 id로 다시
내며, 대기는 1분에서 시작해 두 배씩 최대 30분까지 늘고, 거래소가 받거나 다음
캔들이 닫힐 때까지 계속한다. 재시작해도 같은 대기를 지킨다.

## 진입 순위와 그리드, 돌파 주문

전략이 진입 후보를 정렬하면 엔진은 봉마다 한 번 모든 종목의 후보를 모아
전략이 반환한 순서대로 진입합니다. 전략 장부에서 보유 종목 수를 확인하고 상한에 도달하면
멈춥니다. 아직 목표가에 닿지 않은 돌파 주문은 즉시 진입할 후보에서 제외합니다.

그리드 전략에서는 빠진 가격대에 주문을 걸고 목록에서 사라진 주문을 취소합니다.
가격대를 옮기면 기존 주문을 취소하고 새 주문을 냅니다. 백테스트에서는 봉이 해당 가격에
닿으면 체결되지만 실거래에서는 거래소에 걸린 주문이 실제로 체결돼야 합니다.

**돌파 진입 주문은 해당 봉이 끝나면 만료됩니다.** 백테스트는 그 봉의 고가나 저가로
돌파 여부를 판단합니다. 실거래에서는 봉이 끝날 때까지 발동하지 않은 돌파 주문을 취소합니다.
[지정가 진입](writing-a-strategy.md#지정가-진입)의 대기 시간은 별도로 설정합니다.

## 지원하는 콜백

실행 전에 `live doctor`가 지원하지 않는 콜백을 이름으로 알려 주고 시작을 차단합니다.
요청한 기능을 모두 지원하면 `refuses nothing it is asked`를 표시합니다.

| 작업 | 콜백과 설정 |
|---|---|
| 신호 계산 | `calculate_indicators`, `calculate_entry_trend`, `calculate_exit_trend` |
| 시작·종료와 그리드 | `bot_start`, `bot_end`, `grid_entries` |
| 손절과 익절 | `custom_stop_loss`, `custom_take_profit` |
| 보유 수량 조절 | `adjust_trade_position`, `position_adjustment_enable` |
| 진입 | `confirm_trade_entry`, `long_entry_target`, `short_entry_target` |
| 종목 선택 | `rank_candidates`, `max_open_trades` |
| 자본과 파라미터 | `custom_stake_amount`, `param_schedule` |
| 주문 방식 | `get_entry_order`, `get_exit_order`, `get_adjust_order` |
| 청산 | `custom_exit`, `after_close_position` |
| 거래 규칙 | `can_short`, `exit_profit_only`, 설정한 레버리지 |

**backtest는 `bot_start`만 호출하고 `bot_end`는 호출하지 않으며, live는 둘 다
호출한다.** 주문 선택을 포함한 거래 콜백 그룹은 두 모드 모두 실행하지만 체결
시점은 다르다. live 거부 열이 비었다고 두 모드의 시계나 리소스 정리 동작까지
같은 것은 아니다. 일반 capability preflight는 legacy filter 같은 미지원 요청을
여전히 거부한다.

parameter schedule은 백테스트와 같은 builder로 해석한다. 봉 마감마다 그 시점을
덮는 구간을 적용하며, 선언 구간이 끝난 뒤에는 base 값으로 돌아가지 않고 마지막으로
시작한 구간 값을 유지한다. scheduled key는 전략이 runtime-only라고 선언하지
않으면 분석을 다시 수행한다.

`custom_leverage`는 schedule할 수 없다. 주문 활성
실행은 첫 판단 전에 계좌 leverage를 한 번 적용하므로 이후 sizing leverage가
움직이면 계좌 상태와 전략 산술이 갈리기 때문이다.
