# 데이터 준비

Ohlryn은 선택한 저장 루트에서 시장 데이터를 읽습니다. `[paths].root`를 선언한
프로젝트는 별도 `[paths].data`가 없으면 `<root>/data`를 사용합니다. 기존 로컬
기본값은 `~/.local/share/ohlryn/data`, 서버 기본값은 `/var/lib/ohlryn/data`입니다.
절대 경로인 `OHLRYN_ROOT`는 루트를, `--data`는 한 명령의 데이터 경로를
덮어씁니다. 종목과 시간 단위마다 파일 하나를 사용합니다. 암호화폐는
**feather**, 주식은 **parquet** 형식입니다.

전체 로컬 디렉터리 구조는 [프로젝트 경로](project-layout.md#프로젝트-경로)에
정리되어 있습니다. 현재 서버 구조는 서버 루트에서 `runtime/`, `reference/`,
공유 `data/`를 유도합니다. Config 파일은 생성 디렉터리 밖에 있는 작성
입력으로 남습니다.

Ohlryn은 파일 경로로 어떤 데이터인지 알아냅니다. 행만으로는 종목을 구분할 수 없습니다.
경로는 `data.exchange`, 등록된 종목 ID, 전략의 시간 단위를 합쳐 만듭니다.

| 종목 | data root 아래의 경로 |
|---|---|
| 현물 `DEMO/USDT` | `demo-venue/DEMO_USDT-1d.feather` |
| 무기한 계약 `DEMOPERP/USDT:USDT` | `demo-venue/futures/DEMOPERP_USDT_USDT-1d-futures.feather` |
| 주식 `AAPL` | `stocks/{exchange}/1d/AAPL.parquet` |

파일 이름을 만들 때 종목 ID의 `/`와 `:`를 각각 `_`로 바꾸세요.
Ohlryn은 설정에 등록된 종목과 맞는 파일만 엽니다. 폴더의 다른 파일에서 종목을
자동으로 찾아 추가하지 않습니다.

## 데이터는 어디서 오는가

`ohlryn download`로 거래소의 공개 캔들을 필요한 폴더에 저장할 수 있습니다.
다운로드 후 형식을 바꿀 필요가 없습니다.

```bash
uv sync --extra download
ohlryn download --pair BTC/USDT:USDT --timeframe 1h --start 2024-01-01 --data ./data
```

pip로 설치했다면 해당 저장소에 다운로드용 추가 패키지를 설치하세요.

```bash
python -m pip install -e '.[download]'
```

종목 표기로 시장을 고릅니다. `BTC/USDT`는 현물, `BTC/USDT:USDT`는 USD 증거금
선물입니다. `--source`로 `binance`, `bybit`, `okx`, `hyperliquid` 중 거래소를 고릅니다.
실행 설정에도 그 거래소의 폴더 이름을 쓰세요. 공개 주소만 사용하므로 API 키를
읽거나 요구하거나 입력받지 않습니다.

다운로드한 데이터를 쓰기 전에 다음을 확인하세요.

- **네트워크용 추가 패키지를 설치하세요.** Ohlryn의 나머지 기능은 이 패키지 없이도
  동작하므로 `doctor`는 검사하지 않습니다. 설치하지 않고 다운로드하면 설치할 항목을 알려줍니다.
- **중단한 다운로드를 이어갈 수 있습니다.** 다시 실행하면 마지막으로 저장한 캔들부터
  시작하고 기존 데이터에 새 데이터를 합칩니다.
- **종료 코드로 누락 여부를 확인하세요.** `0`은 요청한 구간이 모두 있다는 뜻입니다.
  `1`은 파일을 저장했지만 빠진 구간이 있다는 뜻이고, `2`는 쓸 수 있는 데이터를 받지
  못했다는 뜻입니다. 빠진 캔들을 임의로 채우지 않고 보고합니다.

## 함께 기록하는 것

다운로드는 `{venue}/{instrument}-instrument.jsonl`에 주문 규칙도 저장합니다.
가격·수량의 증분, 최솟값, 거래소가 공개한 정산 통화가 들어갑니다.
이 값들을 설정 파일에 직접 적을 필요는 없습니다.

이 부가 정보를 읽을 때는 다음 한계를 기억하세요.

- **시각은 Ohlryn이 그 내용을 처음 본 때입니다.** 거래소가 규칙을 시행한 날짜가
  아닙니다. 그보다 오래된 캔들에 적용하지 마세요. 현재 백테스트는 이 부가 정보의
  규칙을 적용하지 않습니다.
- **규칙이 같으면 새 줄을 쓰지 않습니다.** 바뀌면 한 줄을 추가하고 이전 기록도 남깁니다.
- **값이 없다는 것은 0이라는 뜻이 아닙니다.** Binance 현물은 정산 통화를 공개하지 않고,
  지원 시장 중 계약 승수를 공개하는 곳은 없습니다. 빠진 값마다 이유를 기록합니다.

부가 정보는 `binance`와 `bybit`에서 수집합니다. 다른 소스는 지원하지 않음을 알리고
계속합니다. 종목마다 요청 한 번이 필요하며 `--no-instrument-metadata`로 건너뛸 수 있습니다.
읽기에 실패하면 캔들은 저장하고, stderr에 종목 이름을 남긴 뒤 `1`로 종료합니다.
거래소별 규칙은 [시장 데이터 수집](../market-data-acquisition.md)을 보세요.

pandas로 feather 파일을 직접 만들어도 됩니다. 위 경로와 아래 열을 사용하세요.
`examples/guide-walkthrough/make_data.py`가 예제입니다. 가격은 합성 데이터지만
실제 데이터를 저장하는 방식도 같습니다.

## 컬럼

시간대가 있는 `date`와 `open`, `high`, `low`, `close`, `volume`을 넣으세요.
나머지 열은 무시합니다. 예제에서는 다음과 같이 저장합니다.

```python
pd.DataFrame({
    "date": pd.date_range("2026-01-01", periods=180, freq="1D", tz="UTC"),
    "open": opens, "high": highs, "low": lows, "close": closes, "volume": volumes,
}).to_feather(path)
```

주식 파일에는 `adjusted_close`도 넣을 수 있습니다.
이 열이 있으면 Ohlryn은 분할과 배당을 반영해 OHLC 가격을 조정합니다.

## 실행 구간

일부 날짜만 쓰려면 `data.start`와 `data.end`를 정하세요.
생략하면 파일에 있는 날짜를 사용합니다. 종목이 여러 개면 가장 늦은 시작일부터
가장 이른 종료일까지 실행합니다. 모든 종목에 데이터가 있는 공통 구간입니다.

## 캘린더

Ohlryn은 파일을 불러올 때 캔들을 한 번 걸러냅니다.
캔들의 구간 `[open_time, open_time + timeframe)`에 주문 가능한 시간이 조금이라도
겹치면 남깁니다. 시작 시각은 포함하고 끝 시각은 제외합니다.
제외된 캔들에서는 가치 평가, 체결, 청산 검사를 하지 않습니다.

시각 하나가 아니라 **시간 구간**을 본다는 점에 주의하세요.
일봉은 하루 전체를 덮습니다. 따라서 24시간 데이터에 `nyse_rth`를 적용해도
일봉 단위에서는 걸러지는 것이 없습니다. 장 시간을 거르려면 장 시간보다 짧은
단위의 데이터를 쓰세요. 다섯 가지 프로필과 정확한 시간 경계는
[거래 캘린더 계약](../trading-calendar.md)에 있습니다.

## 가격 외 시리즈 (OI · taker volume · 관측 funding)

전략은 미결제약정(OI), 시장가 방향별 거래량(taker volume), 기록된 펀딩 정산도
읽을 수 있습니다. 캔들과 **같은 거래소**의 `futures/` 폴더에 두세요.
종목 표기와 feather 형식은 같고, 이름은 `{instrument}-{timeframe}-oi`,
`{instrument}-{timeframe}-taker_volume`, `{instrument}-8h-funding_rate`입니다.
예제는 `DEMOPERP_USDT_USDT-8h-funding_rate.feather`를 씁니다.

수집 라이브러리의 `download_binance_funding_rate`, `download_binance_open_interest`,
`download_binance_taker_volume`, `download_bybit_funding_rate`,
`download_okx_funding_rate`로 이 파일들을 바로 저장할 수 있습니다.
CLI는 `--funding` 또는 config의 funding 비용 설정으로 실제 funding 정산도 다운로드합니다.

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

이 호출도 **실행 구간 전체를 한 번에** 반환합니다. 날짜로 결합하고 각 행에서
알 수 있는 값만 쓰세요. 미래 행까지 포함한 전체 평균이나 최댓값을 이전 행의 판단에
쓰면 미래 정보를 사용하게 됩니다. 행별 `rolling`·`shift` 계산은 전체 데이터를
한 번에 처리해도 됩니다.

파일이 없으면 실행을 거부합니다.

```
backtest error: oi series for DEMOPERP/USDT:USDT 1d was asked for and this run has
no file for it: .../data/demo-venue/futures/DEMOPERP_USDT_USDT-1d-oi.feather
```

빈 데이터는 유효할 수 있습니다. 시리즈는 있지만 아직 끝난 구간이 없다는 뜻입니다.
파일 자체가 없으면 그런 판단을 할 수 없습니다.

> **참고**: `cost_model.funding`(`true`/`false`)은 회계 계산에 기록된 펀딩 시리즈를 쓸지 정합니다.
> 전략도 같은 파일을 읽을 수 있습니다. 빈 파일이 있으면 해당 구간에 정산이 없다는 뜻입니다.
> 파일이 없는데 펀딩비를 활성화하면 실행을 거부합니다.

---

## 설정으로 다운로드하기

Vector의 config 다운로드처럼 Ohlryn 전략 설정에서도 종목, 기본·보조 timeframe,
source, 기간과 funding 비용 설정을 읽습니다. 전략 클래스를 import하거나 기존
candle 파일을 요구하지 않으므로 빈 데이터 폴더에서도 준비할 수 있습니다.

```sh
ohlryn download --config configs/sampletrend.json --start 2019-09-01
ohlryn download --config configs/sampletrend.json --all --start 2019-09-01
```

첫 명령은 설정의 종목 목록을 받고, 두 번째는 같은 source/상품/quote의 전종목을
받습니다. `live.instrument_universe`만 선언한 설정은 공개 historical 목록으로
자동 bootstrap합니다. 여러 `--config` 입력도 받으며 각 전략의 필요한 timeframe만
요청하고 중복 요청은 합칩니다. 명시적인 CLI pair/timeframe/source/venue/기간/data는
해당 설정값을 덮어씁니다. 기본 저장 경로는 config의 project/Ohlryn root입니다.
`data.start/end`를 생략하면 시작은 2017-01-01, 종료는 현재입니다. 준비할 이력 범위는
`--start`로 지정할 수 있습니다.

## sampletrend용 전종목 다운로드

```sh
ohlryn download --all --source binance --market-type perpetual --quote USDT \
  --timeframe 1d --start 2019-09-01 --funding
ohlryn download --all --source binance --market-type spot --quote USDT \
  --timeframe 1h --start 2024-01-01
```

현재 `--all`은 Binance를 지원합니다. 기본 상품은 perpetual, quote는 USDT이며
config가 있으면 그 상품·quote를 사용합니다. 일간·월간 공개 archive를 페이지 끝까지
읽고 현재 신규 종목을 더하므로 현재 상장 목록에 없는 과거 종목도 포함합니다.
현재 metadata에서 다른 계약 상품으로 확인된 종목(예: TRADIFI_PERPETUAL)은
ordinary perpetual 목록에서 제외합니다. 이는 과거 모든 종목의 경제적 분류를
증명하는 crypto 전용 catalog는 아닙니다. 다른 거래소의 명시적 종목 다운로드는
기존대로 지원하며 해당 source의 `--all`은 명시적으로 거부합니다.

funding 비용이 켜진 config는 필요한 perpetual의 실제 funding 정산을 함께 받습니다.
`--funding`/`--no-funding`으로 덮어쓸 수 있고, 현물에는 funding을 요청하지 않습니다.
일부 종목/구간을 못 받으면 나머지는 계속하고 기존 0(완전)/1(부분)/2(실패) 종료 코드를
유지합니다. OI/taker-volume 다운로드는 여전히 라이브러리 경로를 사용합니다.
백테스트는 준비된 로컬 데이터만 읽으며 다운로드를 자동으로 실행하지 않습니다.
공개 목록과 source 가용성이 변하면 다음 다운로드 후보도 달라질 수 있습니다.
