---
title: "시장 데이터 형식"
section: "설정과 데이터 규격"
purpose: "전략이 요청한 데이터와 실제 입력의 일치 여부를 확인합니다."
---

# market data 계약

`ohlryn.data`는 구간이 한정된 과거 런과 점진적 라이브 소비자가 공유하는 공개
Python 캔들 메커니즘을 소유합니다. 거래소 자격증명, private 데이터 엔드포인트,
전략 설정, 서버 DTO, 실행 투영은 소유하지 않습니다.

## canonical 캔들 값

`CandleFrame`은 불변이고 소스 중립인 도메인 값입니다. 종목 하나의 캔들을 양의
`timedelta` 하나로, 캔들마다 객체를 두지 않고 읽기 전용 열로 보관합니다 — UTC
open 시각, 안정적으로 오름차순인 유일한 행, 유효한 OHLC 봉투, 비음수 거래량.
기존 `ohlryn.backtest` import는 같은 클래스를 재수출하며, **두 번째 캔들
정체성은 없습니다.**

전략 콜백 투영은 설계상 다릅니다.

- `date`·`open`·`high`·`low`·`close`·`volume`이 필수 컬럼입니다.
- `date`는 aware UTC이며 안정적으로 오름차순인 유일한 UTC `DatetimeIndex`와
  같습니다.
- 전략은 analyzed 컬럼을 더할 수 있지만, analyzed 프레임을 publish하려면 유일한
  정확 문자열 컬럼명과, 보관 중인 raw 캔들의 정확한 canonical date·OHLCV 부분이
  필요하며, 방어적 사본을 저장합니다. 캔들 구조 검증은 캔들이 `CandleReader`나
  `publish_raw`를 통해 뷰로 들어오는 그 한 자리에서 **한 번** 일어납니다. 이후
  `CandleFrame`이 그 값들을 불변으로 유지하므로, 그것과 여전히 일치하는 publish된
  analyzed 프레임은 publish마다 반복하는 대신 그 검증을 물려받습니다. 일치하지
  않는 것은 전부 다시 검증되고 거부되므로, 받아들여지는 집합은 어느 쪽이든
  같습니다.
  point-in-time analyzed 읽기는 pandas Copy-on-Write 스냅샷을 돌려줍니다 —
  버퍼는 읽기 전용인 동안 공유되고 pandas가 관리하는 쓰기에서 분리됩니다.
  object-dtype 확장 컬럼 안에 중첩된 변경 가능한 Python 객체는 재귀 복사되지
  않고 전략 소유로 남습니다. 호출자는 Copy-on-Write 스냅샷이 공유하는 저수준
  NumPy 버퍼에 강제로 써서는 안 됩니다.

이미 canonical 전략 DataFrame을 가진 어댑터는 테이블을 `CandleFrame`으로
왕복시키는 대신 `StrategyDataView.publish_raw`를 호출할 수 있습니다. 이 메서드는
같은 전략 프레임 불변식과 비겹침 구간 불변식을 강제하고, Copy-on-Write raw
스냅샷을 저장하며, `StrategyDataView` 시계를 써서 interval-complete하고 호출자
소유인 Copy-on-Write 뷰를 돌려줍니다. canonical pandas 모양을 아직 갖지 않은
소스 어댑터는 계속 `CandleReader`를 씁니다.

## point-in-time 읽기

`get_latest_bar`는 가장 최근의 interval-complete analyzed 행을 자족적인 불변
매핑으로 돌려줍니다. 보이는 analyzed 행이 없으면 `None`을 돌려줍니다.

`CandleReader.read_candles(instrument_id, timeframe, *, as_of, limit)`가 소스에
무관한 최소 읽기 계약입니다. `as_of`는 필수입니다 — 전체 스냅샷 획득과
point-in-time 읽기가 암묵적인 선택 인자로 갈리지 않습니다. 캔들은 다음일 때만
보입니다.

```text
candle.open_time + timeframe <= as_of
```

이 구간 종료 규칙은 방금 열렸거나 아직 형성 중인 캔들을 제외합니다. 데이터
없음은 도메인 경계에서 `None`으로, 콜백 경계에서 canonical 빈 전략
DataFrame으로 표현됩니다. 명시적 읽기와 analyzed 읽기는 같은 컷오프를 씁니다.
open interest, taker volume, funding rate는 최소 캔들 provider의 메서드가 아니라
**선택적 전략 capability**로 남습니다.

## 가격이 아닌 시장 시리즈

`MarketSeriesFrame`은 시간이 매겨지지만 가격이 아닌 관측의 canonical 값입니다.
구간 기반 open interest·taker volume과 이벤트 기반 funding을 함께 표현합니다.
종목 하나, kind 하나, 양의 timeframe 라벨 하나, 그리고 검증된 관측을 지닙니다.

taker volume은 여기서 **누가 스프레드를 건넜는지**를 기록하는 유일한 시리즈이고,
그래서 어떤 오더플로 판독이든 그 위에서 만들어집니다. 그것이 어디까지 닿고 어디부터
닿지 않는지는 [지표 레퍼런스](indicators.md)의 오더플로 절에 정리돼 있습니다.

값 계약은 캔들의 것이 아니라 자기 것입니다. 만족시켜야 할 OHLC 봉투가 없으므로
가격 봉투 규칙이 적용되지 않습니다. 모든 kind는 엄격히 오름차순인 유일 인덱스와
같은 aware UTC `date`, 이름을 딴 컬럼의 유한한 값을 요구합니다. Open interest와
taker volume은 추가로 시리즈 timeframe의 정수배 간격으로 놓인 행과 비음수
`open_interest` 또는 `taker_buy_volume`을 요구합니다. **0은 오류가 아니라
값입니다** — 스냅샷이 누락된 구간은 0으로 발행되고, 조용한 구간에는 실제로 taker
매수가 없습니다. Funding은 부호 있는 `funding_rate`를 요구하고 간격은 강제하지
않습니다. 행마다 정산 이벤트이며 거래소가 주기를 바꿀 수 있기 때문입니다. 소스가
함께 싣는 동반 컬럼은 버려지지 않고 보존됩니다.

공백은 `CandleFrame`이 빠진 캔들을 그대로 두는 것과 정확히 같이 그대로
둡니다. 어떤 구간에 관측이 없는 소스는 **부재를 보고하는 것**이고, 보간하거나
이전 값을 전진 충전하면 어떤 거래소도 발행한 적 없는 숫자를 전략에 건네게
됩니다.

`MarketSeriesReader.read_series(instrument_id, kind, timeframe, *, as_of)`는
캔들 리더가 적용하는 것과 같은 가시성 규칙을 적용합니다.

```text
observation.date + timeframe <= as_of
```

여기서 timeframe은 그것을 읽는 전략의 것이 아니라 **시리즈 자신의 것**입니다.
두 소스 모두 행에 그 구간의 시작 시각을 라벨로 붙이는데 값은 구간 전체를 덮기
때문입니다. 따라서 15m 캔들로 거래하면서 4h open interest를 읽는 전략은 4h로
묶입니다. `None`은 리더에 그 시리즈가 아예 없다는 보고이며, 이는 빈 프레임과
다른 답입니다 — 빈 프레임은 시리즈가 있고 아직 끝난 구간이 없다는 뜻입니다.

Funding은 대신 이벤트 가시성을 씁니다.

```text
settlement.date <= as_of
```

과거부터 쓰던 `8h` reader 라벨은 소스 정체성과 지문 키의 일부로 남지만 cadence
약속은 아닙니다. 정산은 자기 타임스탬프에 확정됩니다.

`load_local_tabular_market_series`는 로컬 feather 또는 parquet 파일 하나를 그
계약으로 읽어들입니다. 캔들 쪽 형제와 마찬가지로 tabular 파일은 행만 저장하므로,
종목·kind·timeframe은 그것을 선언한 호출자에게서 옵니다.
`MarketSeriesFrame.fingerprint()`는 정체성과 계약이 요구하는 값을 증명하며,
그것이 런의 provenance가 기록하는 것입니다.

## 소스와 생애주기 어댑터

- `LocalJsonCandleSource`는 엄격한 v1 로컬 fixture/저장 어댑터입니다.
- `DataFrameCandleSource`는 명시적 시간 컬럼과 OHLCV를 투영하고, aware
  타임스탬프를 UTC로 변환하고, 안정 정렬하고, 중복을 거부합니다.
- `load_local_tabular_candle_frame`은 그 어댑터를 통해 로컬 feather 또는
  parquet 파일 하나를 읽습니다. tabular 파일은 행만 저장하므로, 종목과 timeframe은
  파일 자신이 아니라 그 파일을 선언한 호출자에게서 옵니다.
- `HistoricalCandleProvider`는 불변이고 런 범위로 한정된 스냅샷을 위한 명시적
  생애주기 어댑터입니다.
- `LiveCandleProvider`는 `open_time` 기준 점진적 교체, 한정된 retention, 키별
  single-flight refresh를 소유합니다. 공통 point-in-time 읽기는 `as_of`를
  요구하고, `read_current_candles`는 주입된 시계를 쓰는 별도의 라이브 편의
  메서드입니다. provider 하나가 여러 reader를 맡을 수 있습니다. 성공한 refresh마다
  시각을 남기고(`refreshed_at`), 전체 reader의 진행 중 읽기 수를 묶을 수 있으며,
  시리즈 하나만 잊거나 다시 읽게 할 수 있습니다. 라이브 런의 전략들은 provider
  하나를 공유하고, 각자 읽기가 끝날 때 고정하는 `LiveCandleSnapshot`으로 읽습니다
  ([라이브 실행](live-execution.md) 참고).

라이브 소스 프로토콜은 검증된 `CandleFrame` 스냅샷을 돌려줍니다. 구체적인
거래소 클라이언트, 인증, 스트림 상태, mark 가격, 마감 전 평가 정책은 하위
어댑터의 몫입니다.

## 공유 변환과 애플리케이션 경계

`reaggregate_candles`는 정수배 목표 timeframe만 받습니다. epoch에 정렬된 완전한
윈도우를 내보내고, first/max/min/last/sum OHLCV 집계를 쓰고, 공백을 보존하며,
부분 윈도우를 합성하지 않습니다. 캘린더 겹침 필터링도 소스 중립 데이터
파이프라인이 소유합니다.
더 짧은 캔들로 NYSE 세션마다 캔들 하나를 만들고 원천 캔들이 하나라도 빠진 세션은
빼는 `session_candles`도 마찬가지입니다.
[세션 일봉](trading-calendar.md#세션-일봉과-마감-뒤-체결)을 참고하세요.

`CandleQueryService`는 전송 방식에 중립인 애플리케이션 seam입니다. 향후 서버가
그 결과를 버전이 매겨진 API DTO로 투영할 수 있고, monitor는 API 클라이언트로
남습니다. `CandleQuery`는 명시적 `as_of`를 요구합니다. 전략 조립이 자기 런타임
시계를 `StrategyDataView`에 공급하며, 뷰는 전략에 전달된 raw 스냅샷을 포착해
analyzed 데이터를 publish할 때 재사용합니다 — 시계가 캔들 경계를 넘더라도
그렇습니다. `ohlryn.data`는 서버나 monitor 코드에 의존하지 않습니다.
