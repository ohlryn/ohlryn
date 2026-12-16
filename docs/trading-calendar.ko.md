---
title: "거래일과 세션"
section: "설정과 데이터 규격"
purpose: "캘린더가 주문 가능 시간과 사용할 봉을 결정합니다."
---

# trading calendar 런타임

Ohlryn은 주문 가능성과 캔들 구간 필터링을 위한 작고 결정적인 trading-calendar
런타임을 소유합니다. 캘린더 선언은 **버전이 매겨진 정체성**입니다 — 호출자는
임의의 세션 규칙을 공급하는 대신 canonical 프로필을 선택합니다.

## 공개 import

프로필 해석과 시점 평가는 캘린더 모듈에서 직접 합니다.

```python
from datetime import UTC, datetime, timedelta

from ohlryn.calendar import (
    CalendarId,
    SessionBounds,
    TradingCalendar,
    get_calendar,
    intervals_overlap_open,
    is_order_eligible,
    next_open,
    session_bounds,
)

calendar = get_calendar(CalendarId.US_RTH)
instant = datetime(2026, 7, 23, 14, 0, tzinfo=UTC)

eligible = is_order_eligible(calendar, instant)
opening = next_open(calendar, instant)
```

canonical 캔들 필터링 import는 `ohlryn.data`가 소유합니다.

```python
from datetime import timedelta

from ohlryn.data import filter_calendar_overlaps

filtered = filter_calendar_overlaps(
    frame,
    calendar,
    timedelta(minutes=15),
)
```

`ohlryn.backtest.candle_adapter`는 기존 소비자를 위한 호환 전용 파사드로
남습니다. 캘린더 객체는 `ohlryn`·`ohlryn.backtest`·`ohlryn.config`에서 재수출되지
않습니다. 직접적인 `ohlryn.calendar` 경로와 canonical `ohlryn.data` 파이프라인이
안정적인 공개 경계입니다.

## canonical 프로필

모든 프로필은 `version="1"`입니다. `get_calendar`는 `CalendarId`, 그 문자열 값,
또는 `TradingCalendarSpec`을 받습니다. spec은 canonical 메타데이터 필드를 전부
일치시켜야 하며, 익숙한 ID라도 kind·version·timezone이 다르면 거부됩니다.

| ID | Kind | Timezone | 주문 가능한 현지 벽시계 시간 |
| --- | --- | --- | --- |
| `always_open` | `always_open` | `UTC` | 모든 시점 |
| `us_rth` | `exchange` | `America/New_York` | 월–금 09:30–16:00 |
| `nyse_rth` | `exchange` | `America/New_York` | NYSE 일정. 휴장과 조기 종료 포함 |
| `cme_globex` | `exchange` | `America/New_York` | 일 18:00–금 17:00. 매일 17:00–18:00 휴식과 금 17:00–일 18:00 주말 휴식 |
| `off_us_rth` | `custom_weekly` | `America/New_York` | 월–금 09:30–16:00 **밖의** 모든 시점 |

세션의 끝은 배제됩니다. 예를 들어 뉴욕 시간 16:00은 `us_rth`에서 닫혀 있고
`off_us_rth`에서 열려 있습니다. `us_rth`는 평일 기준 벽시계 프로필로 남으며,
NYSE 휴장이나 조기 종료 의미를 얻지 않습니다.

## NYSE 일정 경계

`nyse_rth`는 평일 기준 `us_rth`가 아니라 NYSE 정규 거래일이 필요한 전략을 위한
라이브러리 기반 프로필입니다. Ohlryn은 내부적으로 `pandas_market_calendars` 5.x와
그 `NYSE` 일정을 쓰지만, provider 객체나 DataFrame을 노출하지 않습니다. 현지
세션 날짜 하나에 대한 정규화된 `SessionBounds`를 얻으려면 `session_bounds`를
쓰세요.

```python
from datetime import date

calendar = get_calendar(CalendarId.NYSE_RTH)
bounds = session_bounds(calendar, date(2026, 11, 27))
assert bounds is not None
assert bounds.opens_at.tzinfo is not None
assert bounds.closes_at.tzinfo is not None
```

`SessionBounds.opens_at`과 `.closes_at`은 aware `America/New_York`
datetime입니다. `None`은 그 날짜가 닫혀 있다는 뜻이며 provider 휴장도
포함합니다. provider 일정은 조기 종료를 인식하고, 그 종료도 배제적으로
남습니다. `session_bounds`는 현재 `nyse_rth`만 지원하고, 다른 프로필은 주문
가능성만 다루는 계약을 유지합니다.

운영 호출자는 `session_bounds`·`is_order_eligible`·`next_open`·
`intervals_overlap_open`에 `closure_overrides={date(...)}`를 넘길 수 있습니다.
명시적 휴장이 provider가 열려 있다고 한 날짜를 이깁니다. 이것은 예외적인 비정기
휴장을 위한 seam입니다 — provider 휴장을 다시 열거나 커스텀 조기 종료를 지어낼
수는 없습니다.

## 시점 의미

`is_order_eligible`과 `next_open`은 timezone-aware `datetime` 값을 요구합니다.
가능성 판정은 현지 요일과 분을 평가하기 전에 시점을 프로필 타임존으로
변환합니다. 주문 가능한 분 안의 초는 계속 가능합니다.

`next_open`은 이미 주문 가능하면 입력 객체를 그대로 돌려줍니다. 아니면 입력
타임존으로 표현된 첫 번째 주문 가능한 벽시계 개장을 돌려줍니다. 개장은 프로필
타임존에서 구성되므로, DST 경계를 넘을 때 UTC 기간이 올바르게 바뀝니다.

`intervals_overlap_open`은 양의 반열린 구간으로 이루어진 aware
`DatetimeIndex`를 한 번의 벌크 연산으로 평가합니다. 캔들 필터링은 캘린더 구현
세부에 의존하는 대신 이 공개 캘린더 seam을 소비합니다.

`nyse_rth`를 제외하면 프로필은 거래소 휴장 데이터셋이 아니라 주간 일정입니다.
임시 세션 provider, 사용자 정의 캘린더 메타데이터, 커스텀 조기 종료 override는
이 버전 밖에 남습니다.

## 캔들 구간 겹침

`filter_calendar_overlaps`는 pandas `DataFrame`, 해석된 `TradingCalendar`,
양의 `timedelta` timeframe을 받습니다. 캔들의 반열린 구간
`[open_time, open_time + timeframe)`이 주문 가능한 시점을 하나 이상 포함하면 그
캔들을 남깁니다. 다음 개장에서 정확히 끝나는 캔들은 그것과 겹치지 않습니다.

기본적으로 aware 타임스탬프는 `open_time` 컬럼에서 옵니다. legacy 어댑터는
`open_time_column=...`으로 다른 이름을 명시할 수 있으며, **컬럼 추측은 공개
계약의 일부가 아닙니다.** 필터링이 필요한 비어 있지 않은 프로필은 naive
타임스탬프와 빠진 타임스탬프를 거부합니다. UTC offset이 다른 aware 값은 캘린더
변환 전에 UTC로 정규화됩니다. 모든 프로필은 양수가 아닌 timeframe을 거부합니다.
빈 프레임과 `always_open` 프레임은 그대로 반환되고, 걸러진 결과는 새 위치
인덱스를 가집니다.

파이프라인은 구간 판정을 공개 캘린더 겹침 술어에 위임하며, 그것이 봄·가을 DST
전환에서도 정확한 판정을 보존합니다. 캔들 파일을 읽지 않고, timeframe을 추론하지
않고, 봉을 합치지 않고, 공백을 메우지 않고, 입력 프레임을 변경하지 않습니다.

## 한 번도 주문을 받지 않는 판단 시각

전략은 자기 캔들이 열리는 시각에 판단합니다. 24시간 상품의 캔들은 timeframe의
UTC 격자에서 열리고, 주식 `1d` 캔들은 옮겨진 NYSE 정규장 개장 시각에 열립니다.
선언한 캘린더가 이 시각들 중 어느 것에서도 주문을 받지 않으면 그 전략은 판단할
기회가 없으므로, 백테스트(Python·Rust)와 라이브는 실행 전에 같은 함수
`require_order_eligible_decisions`로 그 설정을 거부합니다. 판정은 데이터 구간이
아니라 선언(캘린더·timeframe·주식 여부)으로 하므로 캔들 파일을 읽기 전에
끝납니다. 대표 예는 무기한선물 `1d` + `nyse_rth`(또는 `us_rth`)입니다: UTC 0시는
뉴욕 19~20시라 정규장 밖이고, 이전에는 Python이 거래 0건으로 조용히 성공했고
라이브는 다음 개장에 24시간 봉 신호로 거래했습니다. 24시간 상품의 일봉은 UTC
하루 봉이며 캘린더를 선언해도 정규장 일봉이 되지 않습니다(정규장 일봉은 아래
`session_bars_from`으로 만듭니다). 같은 이유로
무기한선물 `12h` + `nyse_rth`, 주식 `1d` + `off_us_rth`도 거부됩니다. 주식
`1d` + `us_rth`/`nyse_rth`와 `cme_globex` 일봉은 그대로 통과합니다. 분·시간봉은
[설정 읽기](#설정-읽기)에 적은 대로 세션 경계도 모두 나눠야 합니다.

## 세션 일봉과 마감 뒤 체결

24시간 상품의 저장된 일봉은 UTC 하루 봉입니다. 이런 상품에서 거래소 세션마다 봉
하나를 쓰려는 전략은 `timeframe: "1d"`, `calendar: "nyse_rth"` 옆에 더 짧은
원천 timeframe을 `session_bars_from`으로 선언합니다.

```json
{"timeframe": "1d", "calendar": "nyse_rth", "session_bars_from": "30m", "after_close_fill": "immediate"}
```

- NYSE 세션마다 봉 하나를 `ohlryn.data.session_candles`로 만듭니다. 조기 폐장도
  세션이고, 휴장일은 빠지며, 서머타임 전환도 따릅니다. 시가는 첫 원천 봉의 시가,
  고가·저가는 세션 안의 최대·최소, 종가는 마지막 원천 봉의 종가, 거래량은
  합입니다. `date`는 세션 개장 시각이고, 주식 일봉처럼 그 시각에 실행됩니다.
- 원천 봉이 하나라도 빠진 세션은 봉을 만들지 않습니다. 세션 일부로 읽은 범위는
  세션의 범위가 아니기 때문입니다. 실행 manifest의 `missing_sessions`에 상품별로
  그 세션을 남기고, 빠진 세션이 없으면 키 자체가 없습니다.
- 원천 봉이 상품의 시장 봉입니다. 상품은 그 봉마다 24시간 마크·펀딩·청산되고,
  손절·익절도 그 봉으로 판정합니다. 전략이 직접 감시하는 손절·익절은 세션
  안에서만 작동합니다.
- `required_history_bars`는 세션 봉 개수로 셉니다.
- 데이터를 준비하는 경로는 선언한 timeframe 옆에 원천 봉도 함께 다룹니다.
  `ohlryn download --config`, 후보 데이터 스냅샷, reference 갱신과 그 coverage
  검사, `ohlryn doctor`가 보여주는 파일 목록이 그렇습니다. 저장된 `1d` 봉도 목록에
  그대로 남습니다. `data.start`·`data.end`를 적지 않은 실행은 그 봉에서 구간을
  읽기 때문입니다.
- 실행 전에 거부하는 경우: 주식(일봉이 이미 세션 봉), `1d`가 아닌 timeframe,
  `nyse_rth`가 아닌 캘린더(세션 경계를 아는 프로필은 그것뿐), 뉴욕 시각 09:30·
  13:00·16:00을 나누지 못하는 원천 봉(예: `1h`. `30m`·`15m`·`5m`은 통과).

`after_close_fill`은 세션 마지막 봉의 판단이 언제 체결되는지 정하며, 모든
timeframe에 적용됩니다.

- `next_session_open`(기본값): 다음 봉, 즉 다음 세션 개장에 체결합니다. 주식
  일봉과 같습니다. 16:00에 끝나는 세션 봉은 다음 09:30에 체결됩니다.
- `immediate`: 마감 시각 이후 첫 시장 봉의 시가에 체결합니다. 세션 봉이면 16:00
  30분봉, `cme_globex` 15m 전략이면 뉴욕 17:00 봉입니다. 다음 세션의 첫 봉은 그
  판단을 다시 실행하지 않습니다. 보유 포지션의 관리도 그 체결 행에서 합니다.
  `custom_stop_loss`·`adjust_trade_position`·`custom_exit`·`custom_take_profit`을
  거기서 묻고, 같은 마감 봉을 읽는 다음 세션 첫 봉에서는 다시 묻지 않습니다. 걸어
  둔 손절·익절 수준의 가격 판정은 그대로 합니다. 주식(다음 개장까지 거래소가
  주문을 받지 않음)과 포트폴리오 목표(자기 일정으로 주문)는 거부합니다.

Python과 Rust 백테스트와 라이브가 두 필드를 똑같이 실행합니다. 라이브는 원천
봉을 거래소에서 읽어 같은 함수로 세션 봉을 만들고, 각 세션 봉을 세션 마감(조기
폐장 포함) + 기존 유예 시각에 판단합니다. `immediate`이면 세션 마지막 봉을 다음
세션 개장 전 아무 때나(재시작 포함) 판단하고, 그 개장까지 판단하지 못한 봉은
백테스트처럼 개장 시각에 판단하지 않습니다. 원천 봉이 불완전해 만들지 못한 세션은
신호가 없고 오류로 알립니다.

## 호환 경계

이관된 기준선은 닫힌 세션의 공백을 현지 벽시계 분으로 재고 그 수치를 절대 UTC
기간으로 취급했습니다. DST 전환 부근에서 그것은 실제 다음 개장을 한 시간
어긋나게 할 수 있습니다. Ohlryn은 이 동작을 **의도적으로 교정**하며, fixture
케이스는 그 divergence를 호환으로 보존하는 대신 `legacy-divergence`로 분류합니다.

## 시장 캔들과 전략 캘린더

이벤트 기반 엔진은 공개 프로필 다섯 종을 전부 실행하며 캔들을 두 겹으로
읽습니다. 상품의 시장 캔들은 주식이면 NYSE 정규장 캔들이고, 그 밖의 상품은
24시간 거래되므로 모든 캔들입니다. 상품의 마크·펀딩·청산은 이 캔들마다
평가되고, 거래소에 걸어 둔(`venue`) 손절·익절도 어느 캔들에서나 체결될 수
있습니다. 전략의 캘린더는 전략 자신이 무엇을 보고 언제 움직이는지를 정합니다.
전략은 캘린더와 구간이 겹치는 캔들만 읽고, 실행 루프는 이벤트마다
`is_order_eligible`로 그 캘린더가 주문을 받는지 확인해 받지 않으면 전략의 판단과
전략이 직접 감시하는(`local`) 손절·익절을 건너뜁니다. 그래서 `cme_globex` 전략이
거래하는 무기한선물은 주말과 일일 휴장에도 마크·청산되지만, 전략은 그때 판단하지
않고 local 손절도 발동하지 않습니다.

Rust provider는 같은 판정을 Python에서 받아(캘린더별 주문 가능 시각과 각 전략의
캘린더가 남기는 캔들) 그대로 따릅니다. 그래서 한 상품에 캘린더가 다른 전략과
venue 손절·익절도 두 엔진에서 같은 결과를 냅니다.


## 설정 읽기

설정이 무엇을 하는지는 세 가지로 정해집니다. 상품(주식은 NYSE 정규장에만, 그 밖의
상품은 24시간 거래), 전략의 `timeframe`과 `calendar`, 그리고 손절·익절을 어디서
집행하는지입니다. 손절·익절 위치는 `live.stop_loss`·`live.take_profit`에 적지만
백테스트도 이 값을 읽습니다. 기본값 `local`은 전략이 직접 감시하는 수준이라
캘린더가 주문을 받는 동안에만 작동하고, `venue`는 거래소에 걸려 있어 어느 시장
캔들에서나 체결됩니다.

| 설정 | 전략이 읽는 캔들 | 캔들 판단 | 세션 마지막 캔들의 체결 | `local` 손절·익절 | `venue` 손절·익절 | 마크·펀딩·청산 |
|---|---|---|---|---|---|---|
| 24시간 상품, `always_open` | 모든 캔들(UTC 격자) | 캔들 마감 | 세션 마감이 없어 모든 판단이 다음 캔들 시가에 체결 | 언제나 | 언제나 | 모든 캔들 |
| 24시간 상품, 세션 경계를 모두 나누는 분·시간봉: `nyse_rth`·`us_rth`·`off_us_rth`는 `30m`을 나누는 것, `cme_globex`는 `1h`을 나누는 것 | 캘린더와 겹치는 캔들 | 세션 안의 캔들 마감 | `next_session_open`: 다음 세션 첫 캔들. `immediate`: 마감 시각 이후 첫 시장 캔들 | 캘린더가 주문을 받는 동안 | 모든 시장 캔들 | 24시간 모든 캔들 |
| 24시간 상품, `1d` + `nyse_rth` + `session_bars_from` | 원천 캔들로 만든 NYSE 세션당 하나 | 세션 마감 | `next_session_open`: 다음 세션 개장. `immediate`: 마감 시각 | 세션 안 | 모든 원천 캔들 | 24시간 모든 원천 캔들 |
| 주식, `1d` + `us_rth` 또는 `nyse_rth` | 벤더 일봉(NYSE 세션당 하나) | 세션 마감 | 다음 세션 개장 | 세션 안 | 세션 안(주식은 세션 밖 캔들이 없음) | 세션 안 |

백테스트와 라이브가 똑같이 실행 전에 거부하는 조합입니다.

- **판단 시각이 한 번도 주문을 받지 않는다.** 24시간 상품의 `12h`·`1d` 이상
  캔들 + `nyse_rth` 또는 `us_rth`에 `session_bars_from`이 없는 경우, 주식 `1d` +
  `off_us_rth`, 주식의 하루보다 긴 캔들 + `nyse_rth` 또는 `us_rth`.
- **세션 봉을 만들 수 없다.** 주식, `1d`가 아닌 timeframe, `nyse_rth`가 아닌
  캘린더에 `session_bars_from`을 쓴 경우, 뉴욕 시각 09:30·13:00·16:00을 나누지
  못하는 원천 캔들.
- **아무도 받지 않는 체결.** 주식(개장까지 거래소가 주문을 받지 않음)과
  포트폴리오 목표(자기 일정으로 주문)의 `after_close_fill: immediate`.
- **세션 경계를 가로지르는 분·시간봉.** 24시간 상품의 하루보다 짧은 timeframe
  중 세션 개장·마감이 캔들 안에 떨어지는 것: `nyse_rth`·`us_rth`·`off_us_rth`의
  `1h` 이상(09:30 개장이 UTC로 매시 30분), `cme_globex`의 `2h` 이상. 이런 캔들은
  장외 가격을 담고, 서머타임이 바뀔 때마다 어느 캔들이 그런지도 달라집니다. 오류는
  그 경계와, 모든 경계를 나누는 가장 긴 timeframe을 알려 줍니다.
- **두 곳에 건 수준.** `stop_loss`·`take_profit`의 `both`.

라이브는 세션 봉을 쓰는 포트폴리오 목표도 거부합니다.

검사하지 않는 것이 두 가지 있습니다. 전략이 함께 읽는 informative timeframe은
참고용으로 읽으므로, 그중 `4h`·`1d` 캔들은 세션 경계를 가로지를 수 있습니다.
그리고 24시간 상품에는 세션 개장 09:30부터 자르는 정규장 시간봉이 없습니다.
그런 봉은 `session_bars_from`을 넓혀야 만들 수 있으며 별도 설계입니다.

`us_rth`는 월~금 뉴욕 09:30~16:00일 뿐이고 휴장일과 조기 폐장을 모릅니다. 주식
`1d`는 영향이 없습니다. 둘 중 무엇을 선언해도 캔들이 NYSE 세션이기 때문입니다.
반면 24시간 상품의 분·시간봉 전략이 `us_rth`를 쓰면, 추수감사절에도, 그다음
금요일 16:00까지도 평일처럼 판단하고 `local` 손절을 집행합니다. 거래소 일정을
따르려면 `nyse_rth`를 선언하세요.

### 설정별 한 주

2025년 추수감사절 주간입니다. 11월 27일 목요일은 NYSE 휴장, 금요일은 13:00 조기
폐장이고, 뉴욕은 UTC보다 5시간 늦습니다. 각 줄은 그 캔들 하나에서 진입하는
전략입니다. `tests/test_trading_calendar_timeline.py`가 체결 시각은 엔진으로
실행해 얻고 캔들과 판단 시각은 캘린더에서 얻으며, 여기 타임라인과 다르면
실패합니다.

24시간 상품의 세션 봉입니다. `next_session_open`이면 수요일 판단은 추수감사절을,
금요일 판단은 주말을 넘겨 체결되고, `immediate`이면 각각 마감 시각에 체결된 뒤
거래소가 닫혀 있는 동안 포지션을 보유합니다.

```text
24-hour market, 1d + nyse_rth + session_bars_from 30m, New York time
candle                  decided           next_session_open immediate
Mon 11-24 09:30-16:00   Mon 11-24 16:00   Tue 11-25 09:30   Mon 11-24 16:00
Wed 11-26 09:30-16:00   Wed 11-26 16:00   Fri 11-28 09:30   Wed 11-26 16:00
Thu 11-27               closed for Thanksgiving: no candle
Fri 11-28 09:30-13:00   Fri 11-28 13:00   Mon 12-01 09:30   Fri 11-28 13:00
```

같은 캔들을 2026년 3월 8일 서머타임 전환 전후로 UTC로 본 것입니다. 16:00 마감이
직전 금요일에는 UTC 21:00, 직후 월요일에는 UTC 20:00입니다.

```text
24-hour market, 1d + nyse_rth + session_bars_from 30m, UTC
candle                  decided           immediate
Fri 03-06 14:30-21:00   Fri 03-06 21:00   Fri 03-06 21:00
Mon 03-09 13:30-20:00   Mon 03-09 20:00   Mon 03-09 20:00
```

`cme_globex`는 매일 17:00~18:00과 금요일 17:00~일요일 18:00에 쉽니다. 그 직전
15분 캔들입니다. 상품은 휴식 중에도 거래되므로 `immediate`은 17:00에 체결됩니다.
이 프로필은 CME 휴장일을 몰라서 추수감사절도 평소 목요일처럼 돌아갑니다.

```text
24-hour market, 15m + cme_globex, New York time
candle                  decided           next_session_open immediate
Mon 11-24 16:45-17:00   Mon 11-24 17:00   Mon 11-24 18:00   Mon 11-24 17:00
Thu 11-27 16:45-17:00   Thu 11-27 17:00   Thu 11-27 18:00   Thu 11-27 17:00
Fri 11-28 16:45-17:00   Fri 11-28 17:00   Sun 11-30 18:00   Fri 11-28 17:00
```

주식 일봉은 벤더가 세션 날짜로 표시한 캔들을 세션 개장 시각으로 옮긴 것입니다.
모든 판단이 다음 세션 개장에 체결됩니다.

```text
stock, 1d + us_rth or nyse_rth, New York time
candle                  decided           fills
Mon 11-24 09:30-16:00   Mon 11-24 16:00   Tue 11-25 09:30
Wed 11-26 09:30-16:00   Wed 11-26 16:00   Fri 11-28 09:30
Thu 11-27               closed for Thanksgiving: no candle
Fri 11-28 09:30-13:00   Fri 11-28 13:00   Mon 12-01 09:30
```

24시간 상품의 일봉은 UTC 하루이고, UTC 자정(뉴욕 전날 19:00)에 판단해 바로
체결됩니다. 휴장일과 주말도 같습니다.

```text
24-hour market, 1d + always_open, UTC
candle                  decided           fills
Wed 11-26 00:00-24:00   Thu 11-27 00:00   Thu 11-27 00:00
Thu 11-27 00:00-24:00   Fri 11-28 00:00   Fri 11-28 00:00
Sat 11-29 00:00-24:00   Sun 11-30 00:00   Sun 11-30 00:00
```
