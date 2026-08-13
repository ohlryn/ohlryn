# 데이터 준비

캔들은 `data.dir` 아래의 로컬 tabular 파일에서 읽습니다. **암호화폐는 feather,
주식은 parquet**입니다. 파일 하나가 종목 하나 × timeframe 하나를 담으므로,
`data.dir`는 파일이 아니라 디렉터리를 가리킵니다.

tabular 파일은 행만 저장하므로 자기가 어느 종목인지 말하지 않습니다. **경로가
그 선언입니다.** 그리고 그 경로는 config가 진술한 값으로 조립됩니다 —
`data.exchange`가 venue 디렉터리, instrument registry가 종목, 그 종목을 거래하는
전략이 timeframe.

| 종목 | 경로 (`data.dir` 아래) |
|---|---|
| spot `DEMO/USDT` | `demo-venue/DEMO_USDT-1d.feather` |
| perpetual `DEMOPERP/USDT:USDT` | `demo-venue/futures/DEMOPERP_USDT_USDT-1d-futures.feather` |
| 주식 `AAPL` | `stocks/{exchange}/1d/AAPL.parquet` |

**종목 id는 시장의 표기이지 파일명이 아닙니다.** `/`와 `:`는 각각 `_`가 됩니다.
반대 방향의 추론은 없습니다 — 선언된 종목이 가리키지 않는 파일은 아예 열리지
않습니다.

## 데이터를 어디서 얻는가

`ohlryn download`가 공개 거래소 캔들을 **위 경로 그대로** 받아옵니다. 그래서
받은 것을 런이 읽기 전에 따로 변환할 필요가 없습니다.

```bash
uv sync --extra download
ohlryn download --pair BTC/USDT:USDT --timeframe 1h --start 2024-01-01 --data ./data
```

설치할 때 pip 대안을 사용했다면 그 editable checkout에 extra를 설치하세요.

```bash
python -m pip install -e '.[download]'
```

페어가 시장을 진술합니다 — `BTC/USDT`는 spot, `BTC/USDT:USDT`는 USD 마진
선물입니다. `--source`가 거래소를 고르고(`binance`·`bybit`·`okx`·
`hyperliquid`), 런이 선언할 venue 디렉터리 이름이 됩니다. 공개 엔드포인트만
쓰며 **API 키를 읽지도, 요구하지도, 받지도 않습니다.**

의존하기 전에 알아둘 것 셋:

- **네트워크 클라이언트는 선택 의존성입니다.** 나머지 Ohlryn은 그것 없이
  돌아가므로 `doctor`도 검사하지 않습니다. 설치 없이 네트워크에 닿으면 무엇을
  깔아야 하는지 이름을 대며 멈춥니다.
- **다시 돌리면 이어받습니다.** 마지막으로 저장된 캔들부터 재개하고 덮어쓰지
  않고 병합하므로, 백필을 다시 실행해도 안전합니다.
- **답은 종료 코드에 있지, 오류가 없다는 데 있지 않습니다.** `0`은 요청한 구간이
  전부 있다는 뜻, `1`은 파일은 썼지만 구멍이 남았다는 뜻, `2`는 쓸 만한 것이
  없었다는 뜻입니다. 구멍은 보고될 뿐 결코 보간되지 않습니다.

## 함께 기록되는 것

캔들과 나란히, 각 페어가 공개한 실행 제약이
`{venue}/{instrument}-instrument.jsonl`에 기록됩니다 — 주문이 지켜야 할 가격·수량
increment, 최소값들, 그리고 venue가 선언하는 경우의 settlement 통화입니다. 이것들을
config에 적지 마십시오. 거래소가 이미 발행하고 있으므로 다운로드가 받아옵니다.

파일은 열어 읽어도 되고, 그것이 무엇을 말하고 무엇을 말하지 않는지는 알아둘
가치가 있습니다.

- **언제 봤는지를 말할 뿐, 규칙이 언제 시작됐는지는 말하지 않습니다.** 한 줄은 그
  내용을 처음 본 순간을 기록합니다. 시행일이 아니므로 그 이전 캔들에 적용할 수
  없고 — 애초에 백테스트가 아직 이것을 전혀 적용하지 않습니다.
- **거래소가 같은 말을 하면 다시 돌려도 아무것도 쓰지 않습니다.** 거래소가 무언가를
  바꾸면 줄이 덧붙고 이전 줄은 그대로 남습니다.
- **venue가 발행하지 않는 값은 0이 아니라 부재입니다.** Binance spot은 settlement
  통화를 선언하지 않고, 지원하는 네 시장 중 어느 것도 contract multiplier를
  선언하지 않습니다. 빈칸마다 왜 비었는지 적혀 있습니다.

`binance`와 `bybit`에서 수집합니다. 다른 소스는 그렇다고 말하고 넘어갑니다.
`--no-instrument-metadata`는 이 단계를 건너뜁니다 — 페어당 요청 하나가 듭니다.
metadata를 읽지 못한 페어가 있으면 캔들은 그대로 쓴 채 `1`로 끝나고, 오류
스트림에 그 페어 이름을 댑니다.

소스마다 무엇이 다른지는 — 그리고 넷 다 무언가가 다릅니다 —
[시장 데이터 수집](../market-data-acquisition.md)에 있습니다.

파일을 직접 마련해도 됩니다. 아래 컬럼을 가진 feather 파일을 위 표의 경로에
pandas로 저장하면 됩니다. `examples/guide-walkthrough/make_data.py`가 그 최소
형태입니다 — 합성 데이터를 쓰지만, **파일을 만들어 두는 방법 자체는 실제
데이터와 같습니다.**

## 컬럼

`date`(tz-aware) + `open`·`high`·`low`·`close`·`volume`. 나머지 컬럼은
무시됩니다. `examples/guide-walkthrough/make_data.py`가 실제로 쓰는 방법입니다:

```python
pd.DataFrame({
    "date": pd.date_range("2026-01-01", periods=180, freq="1D", tz="UTC"),
    "open": opens, "high": highs, "low": lows, "close": closes, "volume": volumes,
}).to_feather(path)
```

주식 파일은 `adjusted_close`를 함께 실을 수 있고, 그 경우 OHLC가 분할·배당
보정됩니다.

## 런 구간

`data.start`·`data.end`를 생략하면 **파일이 가진 만큼** 돕니다. 여러 종목이면
가장 늦은 시작과 가장 이른 끝을 취해, 어떤 종목도 자기 데이터 밖을 걷지
않습니다.

## 캘린더

`calendar`가 선언한 세션으로 **로드 시점에 한 번** 걸러집니다. 봉의 반열린 구간
`[open_time, open_time + timeframe)`이 주문 가능한 순간과 겹치면 남습니다.
세션 밖 캔들은 타임라인에 아예 없으므로 마크도 체결도 청산 평가도 일어나지
않습니다.

**함정 하나.** 이 판정은 구간 겹침이지 시점 판정이 아닙니다. 일봉의 구간은
하루 전체라 어떤 세션과도 겹칩니다. 그래서 24시간 데이터에 `nyse_rth`를 걸어도
**일봉에서는 아무것도 걸러지지 않습니다.** 세션 필터를 의도했다면 데이터가
세션보다 잔 해상도여야 합니다. 프로필 5종과 정확한 경계는
[trading calendar 계약](../trading-calendar.md)이 소유합니다.

## 가격이 아닌 시리즈 (OI · taker volume · 관측 funding)

전략은 캔들 외에 세 가지 시리즈를 읽을 수 있습니다. 캔들과 **같은 venue** 아래
`futures/`에 두고, 이름은 `{instrument}-{timeframe}-oi`,
`{instrument}-{timeframe}-taker_volume`, `{instrument}-8h-funding_rate`이며 종목 표기 규칙과
feather 형식은 같습니다.
walkthrough의 실제 파일은 `DEMOPERP_USDT_USDT-8h-funding_rate.feather`입니다.

수집 라이브러리는 이제 `download_binance_funding_rate`,
`download_binance_open_interest`, `download_binance_taker_volume`,
`download_bybit_funding_rate`, `download_okx_funding_rate`로 reader가 소유한 이
파일들을 직접 씁니다. 현재 CLI의 수집 표면은 여전히 캔들만 지원합니다.

```python
class OpenInterestCrossoverStrategy(CrossoverStrategy):
    async def calculate_indicators(self, pair, dataframe):
        rows = await super().calculate_indicators(pair, dataframe)
        series = self.dp.load_oi_data(pair, self.timeframe)
        rows = rows.merge(series[["date", "open_interest"]], on="date", how="left")
        rows.index = dataframe.index
        rows["oi_building"] = rows["open_interest"] > rows["open_interest"].shift(1)
        return rows
```

**시리즈도 런 구간 전체가 한 번에 옵니다.** 캔들 프레임과 같습니다. 그래서
날짜로 조인해 행 단위로 읽어야 하고, 시리즈 전체를 리듀스하면 자기 미래를
읽습니다.

**파일이 없으면 빈 프레임이 아니라 거부입니다.**

```
backtest error: oi series for DEMOPERP/USDT:USDT 1d was asked for and this run has
no file for it: .../data/demo-venue/futures/DEMOPERP_USDT_USDT-1d-oi.feather
```

빈 프레임은 "시리즈는 있는데 아직 끝난 구간이 없다"라는 정당한 답이라서,
없음을 그걸로 답하면 두 경우를 구분할 수 없게 됩니다.

> **주의**: `cost_model.funding.enabled`가 회계에서 관측 funding 시리즈를 소비할지
> 정합니다. 같은 파일을 전략도 읽을 수 있습니다. 존재하는 빈 파일은 그 구간에
> 정산이 없다는 뜻이고, 파일 부재는 funding이 활성화된 런을 거부합니다.

---
