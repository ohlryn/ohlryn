---
title: "가격 봉 입력"
section: "설정과 데이터 규격"
purpose: "캔들 한 행에 필요한 가격과 시간 정보를 확인합니다."
---

# 캔들 입력

모든 데이터 원천이 따르는 불변 봉·프레임 계약.

`ohlryn.data.candles`가 불변이고 저장 방식에 무관한 `CandleFrame` 계약을
소유합니다. 캔들은 프레임의 한 행으로, aware UTC `open_time`과 유한한 OHLCV
수치를 가집니다. 거래량은 음수일 수 없고, 고가/저가가 시가와 종가를 감싸야
합니다.

구간은 반열린 `[open_time, open_time + timeframe)`입니다. 캔들마다
객체를 두지 않습니다. 프레임은 캔들을 같은 길이의 읽기 전용 열로 보관합니다 —
`open_time`은 `datetime64[us]`(UTC 시각, NumPy 관례대로 naive),
`open`·`high`·`low`·`close`·`volume`은 float64입니다. `len(frame)`이 캔들 수이고
`frame.open_time_at(i)`가 open 시각 하나를 aware UTC `datetime`으로 돌려줍니다.

매핑 행이나 `CandleFrame.from_columns(instrument_id, timeframe, open_times, columns)`로 만듭니다. 두 방식 모두 가장 앞선 오류 행에서 첫 위반을 보고합니다.

| 항목 | 검증 규칙 |
| --- | --- |
| 종목·주기 | 비어 있지 않은 ID 하나, 양수 `timedelta` 하나 |
| 순서 | 중복·겹침 없이 오름차순인 반열린 구간. 이전 끝점에서 바로 시작할 수 있으며 공백은 유지합니다. 자동 정렬·보간·세션 필터·병합은 없습니다. |
| 시각 | 양 끝점은 Python `datetime` 범위 안이어야 합니다. `utcoffset()`을 한 번 확인합니다. 시간대 누락이나 0이 아닌 오프셋은 거부하며 실패 시 `SpecValidationError`를 냅니다. |
| 수치 | OHLCV는 float64입니다. 정확히 표현할 수 없는 정수는 거부합니다. |

UTC 정규화는 `astimezone()` 호출 없이 달력 필드와 `fold`를 보존하고 `datetime.UTC`를 붙입니다.

`CandleFrame.fingerprint()`와 `candle_columns_fingerprint`는 같은 SHA-256을 반환합니다. 입력 순서는 `ohlryn.candle-frame.columns.v1`, 종목 ID, 주기, 행 수, 시가 시각(마이크로초), OHLCV입니다. 시각과 float64는 리틀 엔디언이며 0은 양의 0으로 씁니다.

```python
from datetime import UTC, datetime, timedelta

from ohlryn.data import CandleFrame

frame = CandleFrame(
    instrument_id="BTC-USDT",
    timeframe=timedelta(minutes=5),
    candles=[
        {
            "open_time": datetime(2026, 1, 1, tzinfo=UTC),
            "open": 100,
            "high": 110,
            "low": 90,
            "close": 105,
            "volume": 12,
        }
    ],
)
```

소스 어댑터, point-in-time 읽기, 전략 DataFrame 투영, 재집계, historical/live
생애주기는 [market data 계약](market-data.md)이 명세합니다. 캘린더 기반 구간
필터링은 [trading calendar 런타임 계약](trading-calendar.md)에도 서술돼
있습니다. 실행 배열, 시그널, 파라미터 스케줄 투영은 데이터 코어 밖입니다.
