---
title: "가격 봉 입력"
section: "설정과 데이터 규격"
purpose: "캔들 한 행에 필요한 가격과 시간 정보를 확인합니다."
---

# 캔들 입력

모든 데이터 소스가 정규화해 들어오는 불변 캔들·프레임 계약.

`ohlryn.data.candles`가 불변이고 저장 방식에 무관한 `CandleFrame` 계약을
소유합니다. 캔들은 프레임의 한 행으로, aware UTC `open_time`과 유한한 OHLCV
수치를 가집니다. 거래량은 음수일 수 없고, 고가/저가가 시가와 종가를 감싸야
합니다. 구간은 반열린 `[open_time, open_time + timeframe)`입니다. 캔들마다
객체를 두지 않습니다. 프레임은 캔들을 같은 길이의 읽기 전용 열로 보관합니다 —
`open_time`은 `datetime64[us]`(UTC 시각, NumPy 관례대로 naive),
`open`·`high`·`low`·`close`·`volume`은 float64입니다. `len(frame)`이 캔들 수이고
`frame.open_time_at(i)`가 open 시각 하나를 aware UTC `datetime`으로 돌려줍니다.

프레임은 비어 있지 않은 종목 ID 하나와 양의 `timedelta` 하나에 속합니다. 행은
반열린 구간 기준으로 **이미** 엄격히 오름차순이고 유일하며 겹치지 않아야
합니다. 다음 캔들은 이전 구간의 끝점에서 정확히 시작할 수 있고, 그보다 늦게
시작하면 공백이 보존됩니다. 생성은 정렬하지 않고, 공백을 메우지 않고, 세션을
거르지 않고, 봉을 합치지 않습니다. 모든 구간 끝점이 Python `datetime` 범위에
들어가야 합니다. 프레임은 매핑 행으로 만들거나 — 각 행은 정확한 OHLCV 모양에
대해 검증되고 프레임의 열로 복사됩니다 — 이미 열로 놓인 값을
`CandleFrame.from_columns(instrument_id, timeframe, open_times, columns)`로
만듭니다. 두 경로는 같은 규칙을 따르고, 규칙을 여러 개 어긴 프레임은 어느
쪽이든 가장 앞 행의 첫 위반으로 거부됩니다. 정수는 같은 값의 float64로
보관하므로, 정수 열은 전략 뷰에서 float64로 투영됩니다. offset이 0인
타임스탬프는 `datetime.UTC`로 정규화되고, naive 타임스탬프와 0이 아닌 offset은
거부됩니다. UTC 검증은 `utcoffset()`을 정확히
한 번 읽고, 실패는 `SpecValidationError`로 보고됩니다. 그 zero-offset 확인
이후 정규화는 원래의 달력 필드와 `fold`를 분리해 `datetime.UTC`를 가진 기본
`datetime`으로 만듭니다. 재정의 가능한 `astimezone()` 구현을 호출하지 않고,
상태를 가진 offset 조회를 반복하지도 않습니다. `CandleFrame.fingerprint()`는
결정적이며 정수형 정수와 실수를 같은 수치 값으로 취급합니다. 값은 프레임 열의
SHA-256입니다: 도메인 `ohlryn.candle-frame.columns.v1`, 종목 id, timeframe과 캔들 수,
little-endian 마이크로초 open 시각, little-endian float64 open·high·low·close·volume
(0은 양의 0으로 기록). float64로 정확히 담을 수 없는 정수는 반올림하지 않고 거절합니다.
`candle_columns_fingerprint`는 같은 행을 열로 받아 같은 캔들 계약으로 검증하고 같은
값을 내므로, 프레임을 보관하지 않고도 표를 증명합니다.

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
