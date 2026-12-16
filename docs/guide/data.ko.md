---
title: "데이터 저장과 불러오기"
section: "전략 연구"
open_sections: 1
guide_step: data
---

# 시세 파일 찾기 {#데이터-준비}

첫 백테스트가 읽는 `DEMO/USDT`의 일봉 파일입니다.

## 합성 예제의 시세 파일

```text
examples/guide-walkthrough/data/
└── demo-venue/
    └── DEMO_USDT-1d.feather
```

<details class="opt" markdown="1">
<summary>터미널에서 파일 확인하기</summary>

```bash
python -c "from pathlib import Path; print(Path('examples/guide-walkthrough/data/demo-venue/DEMO_USDT-1d.feather').is_file())"
```

저장소 폴더에서 실행하면 `True`가 표시됩니다.

</details>

| 확인할 값 | 예제 값 |
|---|---|
| 데이터 폴더 | `examples/guide-walkthrough/data` |
| 거래소 | `demo-venue` |
| 종목 · 주기 | `DEMO/USDT` · `1d` |

찾을 수 없다면 저장소 폴더에서 실행 중인지 먼저 확인하세요. 다른 프로젝트의 기본 저장 위치와 파일명 규칙은 아래에서 확인할 수 있습니다.

[시장 데이터 내려받기 →](market-data.md)
{ .guide-next }

## 저장 경로와 파일 이름

Ohlryn은 선택한 저장 루트에서 시장 데이터를 읽습니다. `[paths].root`를 선언한
프로젝트는 별도 `[paths].data`가 없으면 `<root>/data`를 사용합니다. 기존 로컬
기본값은 `~/.local/share/ohlryn/data`, 서버 기본값은 `/var/lib/ohlryn/data`입니다.
절대 경로인 `OHLRYN_ROOT`는 루트를, `--data`는 한 명령의 데이터 경로를
덮어씁니다. 종목과 시간 단위마다 파일 하나를 사용합니다. 암호화폐는
**feather**, 주식은 **parquet** 형식입니다. parquet 사본이 있으면 reader는 그것을 먼저
읽고, 주식 벤더 같은 원천은 자기 디렉터리를 가집니다([출처별 저장](#출처별-저장과-하나로-합친-읽기)).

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
ohlryn download --pair BTC/USDT:USDT --timeframe 1h --start 2024-01-01 --data ./data
```

[설치와 첫 실행](installation.md)의 기본 설치에 다운로드 의존성이 포함됩니다.

종목 표기로 시장을 고릅니다. `BTC/USDT`는 현물, `BTC/USDT:USDT`는 USD 증거금
선물입니다. `--source`로 `binance`, `bybit`, `okx`, `hyperliquid` 중 거래소를 고릅니다.
실행 설정에도 그 거래소의 폴더 이름을 쓰세요. 공개 주소만 사용하므로 API 키를
읽거나 요구하거나 입력받지 않습니다.

미국 주식은 `--source eodhd --pair SPY`처럼 받습니다. 이때는 키가 필요하며
`EODHD_API_KEY` 환경변수나 `~/.config/ohlryn/.env`에서 읽습니다. 원가격 일봉과
분할·배당을 [원천 자신의 층](#출처별-저장과-하나로-합친-읽기)에 씁니다. 자세한 규칙은
[시장 데이터 수집](../market-data-acquisition.md)을
보세요. 원천마다 키 발급, 플랜 제약, 명령, 대조 실패 대처는 [데이터 원천](data-sources.md)에
정리되어 있습니다.

다운로드한 데이터를 쓰기 전에 다음을 확인하세요.

- **Ohlryn을 의존성과 함께 설치하세요.** HTTP 클라이언트는 기본 설치에 포함됩니다.
  누락됐다면 다운로드가 의존성 이름과 package manager를 통한 복구·재설치 안내를 표시합니다.
- **중단한 다운로드를 이어갈 수 있습니다.** 다시 실행하면 마지막으로 저장한 캔들부터
  시작하고 기존 데이터에 새 데이터를 합칩니다.
- **종료 코드로 누락 여부를 확인하세요.** `0`은 요청한 구간이 모두 있다는 뜻입니다.
  `1`은 파일을 저장했지만 빠진 구간이 있다는 뜻이고, `2`는 쓸 수 있는 데이터를 받지
  못했다는 뜻입니다. 빠진 캔들을 임의로 채우지 않고 보고합니다.

## 병렬 작업과 진행 표시

`--jobs`는 동시에 실행할 다운로드 작업 수이며 기본값은 **4**입니다. 캔들 작업은
종목·timeframe·기간 하나이고, 펀딩과 종목 metadata는 별도 단계로 셉니다.
여러 config/batch를 하나의 계획으로 모아 정확한 중복은 합치고, 같은 파일을 쓰는
작업은 하나씩 실행합니다. 종료 시각을 생략하면 전체 계획에 같은 UTC 시각을 사용합니다.

`--concurrency`는 기존대로 **Binance 작업 하나에서 동시에 받는 archive 파일 수**이며
기본값은 **8**입니다. 종목 작업 수와는 별개입니다. 예를 들어 `--jobs 2 --concurrency 3`은
두 작업이 각각 archive 파일을 최대 세 개씩 받도록 합니다. REST 요청 제한은 같은
process 안에서 공유합니다.

TTY에서는 임시 Rich 화면에 완료/전체 수, 활성 종목·timeframe, 경과 시간과 최근 결과,
네트워크·재시도·요청 제한 대기를 표시합니다. 좁은 창과 resize는 실제 terminal cell
폭에 맞추고, 알 수 없는 page 진행률은 만들지 않습니다. Worker 로그도 하나의 terminal
writer를 거칩니다. 완료·취소 시 임시 화면을 복원한 뒤 결과와 최종 요약을 한 번 남깁니다.
Non-TTY에서는 cursor 제어 없이 계획·시작·대기·완료·오류를 flush하는 append-only 로그를 씁니다.

Ctrl+C는 새 작업·재시도·요청 제한 대기를 멈추고 응답 chunk 사이에서도 취소를 확인하며,
client를 닫은 뒤 **130**으로 종료합니다. 진행 중 socket read는 기존 전송 timeout을 유지하고,
이미 시작한 atomic 파일 쓰기는 끝까지 완료합니다. 다른 작업의 오류는 성공한 작업을
버리지 않으며 기존 completeness 종료 코드 0/1/2를 유지합니다.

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

## 출처별 저장과 하나로 합친 읽기

미국 주식처럼 같은 이력을 여러 원천이 말하는 데이터는 **원천마다 따로** 저장합니다.
한 원천이 다른 원천의 값을 덮어쓰지 않으므로, 어느 값이 어디서 왔는지와 같은 날을
다른 원천이 어떻게 말했는지가 남습니다. 경로는 원천 이름으로 시작합니다. 거래소
이름으로 시작하는 암호화폐 경로와 같은 규칙입니다.

| 데이터 | data root 아래의 경로 |
|---|---|
| 원가격 일봉(OHLCV) | `{source}/us/1d/{SYMBOL}.parquet` — 예: `eodhd/us/1d/SPY.parquet` |
| 분할 | `{source}/us/splits/{SYMBOL}.parquet` |
| 현금배당 | `{source}/us/dividends/{SYMBOL}.parquet` — 예: `massive/us/dividends/SPY.parquet` |
| macro 시리즈 | `{source}/macro/{CODE}-{cadence}.parquet` — 예: `fred/macro/UNRATE-1mo.parquet` |

원천 이름은 소문자 디렉터리 이름(`eodhd`, `kis`, `massive`, `fred` 등)이며 `stocks`와
`macro`는 쓸 수 없습니다. 이전 경로인 `stocks/us/...`도 계속 읽습니다. 이 경로는
**출처 미표시 층**(`unlabeled`)으로 취급합니다. macro 시리즈는 원천 경로에 파일이 없으면
이전 경로(`macro/FRED_UNRATE-1mo.feather`)를 읽습니다.

### main 출처와 빈 날짜 채우기

실행 설정의 `data.sources`가 데이터 종류마다 **main 출처**를 정합니다. 종류는
`bars`(봉), `splits`, `dividends`입니다. `symbols` 아래에서 종목마다 다른 main 출처를
지정할 수 있고, 종목 지정이 기본값보다 우선합니다. 봉은 timeframe마다 출처를 따로 정할 수도
있습니다. 예를 들어 `"bars": {"1d": "eodhd", "1m": "massive"}`라고 적으면 긴 일봉 이력은
EODHD에서, 분봉은 Massive에서 받습니다. 지정하지 않은 timeframe은 기본값을 따릅니다.

```jsonc
"data": {
  "exchange": "us",
  "sources": {
    "bars": "eodhd", "splits": "eodhd", "dividends": "massive",
    "symbols": {"SPY": {"dividends": "eodhd"}}
  }
}
```

백테스트는 종목마다 합친 하나의 view를 읽습니다. main 출처의 행이 기준이고, main에
없는 날짜만 다른 원천에서 채웁니다. 채우는 순서는 나머지 원천의 이름순이고, 출처 미표시
층이 마지막입니다. 예를 들어 EODHD가 아직 올리지 않은 최근 세션을 KIS 봇이 받았다면
그 세션만 `kis` 층에서 옵니다. 합친 view의 행마다 출처가 남습니다. main 출처에 그
종목 파일이 없으면 경고를 남기고 다른 층으로 읽습니다.

채우는 원천이 이미 view에 있는 날짜도 가지고 있으면 두 값을 대조합니다. 종가가 0.2%
넘게 다르면 경고합니다. 배당은 금액을, 분할은 비율을 대조합니다. 차이는 조용히
보정하지 않고 보고만 합니다. view는 앞 층의 값을 유지합니다.

`data.sources`가 없는 실행은 이전과 똑같이 `stocks/{exchange}/{tf}/{SYMBOL}.parquet`
파일 하나만 읽고, 배당도 `stocks/{exchange}/dividends/{SYMBOL}.parquet`에서만 읽습니다.
같은 데이터 루트에 다른 실행이 받아 둔 원천 디렉터리는 이 실행의 입력이 아닙니다.

### 조정 가격은 기업행동에서 다시 계산합니다

정본은 원가격과 기업행동 원장(분할·배당)입니다. `adjusted_close`는 읽을 때마다
합친 view 전체에서 다시 계산하는 파생값입니다.

```
f(t) = Π(1 / split ratio | split ex-date > t) × Π(1 − dividend / previous close | ex-date > t)
```

직전 종가는 배당락일 전 마지막 봉의 원가격 종가입니다. 따라서 배당락일이 휴장일이어도
적용됩니다. 금액이 아직 없는 배당(`pending`)과 첫 봉보다 앞선 배당은 조정하지 않습니다.
원천의 조정 열을 이어 붙이지 않으므로, 최근 세션을 붙여도 붙인 지점에서 조정 계수가
꺾이지 않습니다.

이 원장은 `splits`와 `dividends`의 main 출처가 **둘 다** 그 종목 파일을 가질 때
씁니다. 둘 다 없으면 이전처럼 봉 파일에 저장된 `adjusted_close`를 씁니다. 하나만 있으면
읽기를 거부합니다. 반쪽 원장으로는 분할만 반영되고 배당은 조용히 빠지기 때문입니다.
원장이 없는데 일부 행에만 `adjusted_close`가 있어도 거부합니다. 조정 가격과 원가격이
한 열에 섞이기 때문입니다. 1일보다 짧은 봉은 같은 날짜의 일봉 계수를 씁니다.

live 실행의 캔들 store는 같은 층 view를 **원가격으로** 읽습니다. 그 뒤에 venue가 붙이는 봉도
원가격이라, 실행 중에 배당락일이 지나도 단차가 생기지 않습니다. 단일 파일을 읽던 기존 live와
같은 기준입니다. 조정은 백테스트와 레퍼런스가 합니다. 따라서 조정 가격으로 계산하는 지표는
live와 백테스트의 값이 정확히 같다고 보장되지 않습니다.

### 실행 기록

`data.sources`를 쓴 실행은 run manifest의 `input_sources`에 무엇을 읽었는지 남깁니다.
키는 `SYMBOL:segment`(`AAPL:1d`, `SPY:dividends`)입니다. 층마다 출처, 경로, 파일
sha256, 그 층이 view에 넣은 행 수가 들어갑니다. 대조 결과와 조정 방식(`ledger`,
`stored`, `none`), 조정에 쓴 원장 파일도 함께 남습니다. 배당을 읽은 실행은
`data.sources`가 없어도 `SPY:dividends` 항목을 남깁니다. 둘 다 없는 실행의 manifest에는
이 키가 없습니다.

### 기업행동의 관측 시점

분할·배당 행은 `observed_at`을 가집니다. Ohlryn이 **그 값을 처음 본 시각**입니다.
정정은 기존 행을 바꾸지 않고, 더 늦은 `observed_at`을 가진 새 행으로 남습니다. 시점
기준으로 읽으면 사건마다 그 시점까지 관측된 가장 늦은 행을 씁니다. 금액이 있는 배당은
같은 배당락일의 `pending` 공지를 대신합니다. 전체 이력을 다시 받았는데 원천이 더는 말하지
않는 사건에는 `withdrawn` 행이 쌓이고, 최신 행이 철회인 사건은 읽지 않습니다. 원천이 같은
배당의 종류를 바꿔 말해도 원장에 두 번 들어가지 않습니다. 빈 응답은 아무것도 철회하지
않습니다.

나중에 한꺼번에 받은 과거 이력은 그 이전에 관측했다는 증거가 없습니다. 그래서 기본
읽기에서는 보이지 않습니다. 몇 년 치 벤더 이력으로 백테스트하려면
`include_unattested=True`를 지정하세요. 그러면 배당락일이 지나도록 아무도 관측하지
못한 배당은 첫 행을 그 배당락일부터 알려진 것으로 읽습니다. 그 뒤의 정정은 여전히
관측된 시각부터 알려집니다. macro 시리즈의 미검증 발표일과 같은 방식입니다.

전략은 `dividends`로 선언한 종목의 배당을 읽습니다. 선언하지 않은 종목은 읽을 수
없습니다. 선언한 종목만 live 레퍼런스 갱신이 최신으로 유지하기 때문입니다. 엔진이 봉
하나를 판단하는 중에 읽으면, 그 봉의 시각까지 알려진 행만 받습니다. 행마다 알려진 시각은
`known_at`에 있습니다. 전체 프레임을 한 번에 계산하는 분석 단계처럼 판단 중인 봉이 없을
때는 모든 행을 받습니다. 이때 `current()`는 거부되므로, 행마다 그 시점을 지정해
`visible_through(t)`로 읽어야 합니다. 그렇지 않으면 과거 행이 미래 배당을 보게 됩니다.

```python
history = self.dp.load_dividends("SPY", include_unattested=True)
history.visible_through(t)   # each dividend as known at moment t
history.current()            # as known at the candle being decided (refused outside one)
```

### 기존 데이터에서 옮기기

이전 경로의 파일은 옮기지 않아도 계속 읽힙니다. 출처 층으로 옮기는 절차는 다음과 같습니다.

1. 전략 config에 `data.sources`를 정합니다. 필요하면 `macro`도 선언합니다.
2. `ohlryn download --config <config> --full`로 main 출처의 층과 macro 시리즈를 처음부터 받습니다.
3. `ohlryn data legacy`로 이전 경로의 파일이 어떻게 됐는지 확인합니다. 판정은 넷 중 하나입니다.

| 판정 | 뜻 |
|---|---|
| `covered` | 출처 층이 모든 날짜를 가지고 있어, `data.sources`를 정한 실행은 이 파일에서 아무것도 읽지 않습니다. `data.sources`가 없는 실행에는 여전히 유일한 입력입니다 |
| `shadowed` | 이전 경로의 macro 파일입니다. 같은 시리즈의 원천 디렉터리 파일이 있어 지금의 reader는 그쪽을 엽니다 |
| `in-use` | 출처 층에 없는 날짜를 아직 채웁니다 |
| `unread` | Ohlryn reader가 열지 않는 파일입니다. 다른 도구의 부속 파일이나, reader가 해석하지 않는 이름의 macro 파일입니다. 전략이 경로로 직접 열 수 있습니다 |

```sh
ohlryn data legacy --data ~/.local/share/ohlryn/data
```

이 명령은 아무것도 바꾸지 않습니다. 파일을 지워도 되는지는 그 root를 읽는 모든 쪽에 달려 있기
때문입니다. 다른 config, 이전 엔진으로 만든 봇, 다른 도구가 그런 쪽입니다. 그것은 root의 목록만으로는
알 수 없으므로, 삭제는 그 소비자들을 확인한 사람이 정합니다. 다른 이름 규칙으로 저장된 macro 파일은
형식을 변환하지 않습니다. 발표일(`released_date`)을 지어내야 하기 때문입니다. 대신 `macro`로 선언해
FRED에서 다시 받습니다. 이전 경로의 FRED 파일만 있는 시리즈는 다음 갱신이 그 내용을 원천 디렉터리의
parquet으로 이어 씁니다. 그 뒤로 실행 기록과 배포 후보는 새 파일의 경로와 지문을 남깁니다.

### 형식: parquet 우선

새 원천은 parquet(zstd)으로 씁니다. reader는 parquet과 feather를 모두 읽습니다. 같은
데이터가 두 형식으로 있으면 parquet을 읽고, 내용이 다르면 경고합니다. 기존 feather는
강제로 변환하지 않습니다. 증분 갱신이 기존 feather 파일에 닿으면, 합친 결과를 parquet으로
원자적으로 쓴 뒤 feather를 지웁니다. 두 파일을 남겨 두면 다른 내용이 영구히 공존하기
때문입니다. 이 규칙은 거래소 캔들 다운로드가 parquet으로 바뀔 때 적용됩니다. 그 전까지
거래소 다운로드는 feather를 씁니다.

## 신호 입력: 거래소가 시세를 주지 않는 데이터로 판단하기

전략은 봇의 거래소가 시세를 주는 종목을 거래하고, 주문과 체결도 모두 그 거래소에서
일어납니다. 그런데 판단의 근거는 다른 시장의 저장소에서 가져올 수 있습니다. 예를 들어
펀드를 추종하는 코인 선물을 그 펀드의 일봉 종가로 리밸런싱할 수 있습니다. 이런
데이터는 전략에 `signal_inputs`로 선언합니다.

**현물과 선물.** Binance와 Bybit의 마감 봉은 각 입력에 고유한 ID를 지정합니다.
거래소와 시장이 달라도 같은 설정에 함께 선언할 수 있습니다. 아래 종목은 합성 예시입니다.

ID로 선언한 봉은 `kind`를 생략하면 `candles`가 되고, 기본으로 마감 봉 한 개를 요구합니다.
연속된 봉이 더 필요하면 `required_history_bars`에 개수를 적으세요.
FRED 지표에는 `kind`를 `series`로 적습니다. `cadence`는 지표의 관측 주기이며,
각 값을 읽을 수 있는 시점은 확인된 발표일로 결정합니다.

```jsonc
"signal_inputs": [
  {"id": "cash", "kind": "candles", "exchange": "bybit", "market_type": "spot",
   "symbol": "EXAMPLE/USDT", "timeframe": "15m", "required_history_bars": 32},
  {"id": "swap", "exchange": "binance", "market_type": "futures",
   "symbol": "EXAMPLE/USDT:USDT", "timeframe": "1h", "required_history_bars": 12}
]
```

```python
bars = self.dp.signal_data.candles(["cash", "swap"])
last_cash = bars["cash"]["close"].iloc[-1]
```

인덱스는 UTC 봉 시작 시각입니다. 판단 시각까지 마감된 최근 봉이 선언한 개수만큼 연속되지
않으면 `SignalInputUnavailable`이 발생합니다. 전체 이력을 한 번에 계산할 때는
`self.dp.signal_data.aligned_to(frame, "swap", "15m")`으로 각 행의 마감에 맞추세요.
`download --config`와 서버 참조 갱신이 해당 거래소의 저장소를 채우고 배포 후보는
입력 파일을 고정합니다. 서버가 갱신하기 전에는 방금 닫힌 봉이 아직 없을 수 있습니다.

**미국 주식과 거시 지표를 ID로 읽기.** 각 이름은 한 전략 안에서 고유해야 합니다.
미국 주식은 정규장 마감 일봉을, FRED는 발표일이 확인된 관측값을 제공합니다.

```jsonc
"signal_inputs": [
  {"id": "fund", "exchange": "us", "source": "eodhd", "symbol": "SPY", "timeframe": "1d"},
  {"id": "bond", "exchange": "us", "source": "kis", "symbol": "TLT", "timeframe": "1d"},
  {"id": "jobs", "kind": "series", "source": "fred", "code": "UNRATE", "cadence": "1mo"}
]
```

```python
signals = self.dp.signal_data.at(decision_time)
bars = signals.candles(["fund", "bond"])
rate = signals.series("jobs")
latest_value = rate["value"].iloc[-1]
latest_release = rate["released_date"].iloc[-1]
```

`decision_time`은 UTC 판단 시각입니다. 전체 이력을 한 번에 분석할 때는 각 판단 시각을
`at`으로 지정하세요. 실시간 판단에서는 현재 시각을 기본으로 쓰며 미래를 지정해도 현재까지만 읽습니다.
거시 지표는 관측일과 발표일이 다를 수 있습니다. 발표일이 UTC 기준으로 끝난 뒤부터 공개된
관측값만 읽습니다. 그때까지 확인된 값이 없으면 `SignalInputUnavailable`이 발생합니다.
마지막 공개값이 얼마나 오래됐는지는 `released_date`로 확인하세요.

`download --config`와 서버 참조 갱신은 EODHD와 FRED에 각각 `EODHD_API_KEY`,
`FRED_API_KEY`를 사용합니다. KIS는 같은 저장소를 사용하는 KIS 봇이 갱신합니다.
KIS에서 거래하지 않는 종목은 KIS 봇의 신호 입력과 `data.sources`에 맞춰 준비해야 합니다.
다른 거래소 봇은 그 저장소를 읽으며 KIS에 직접 접속하지 않습니다.
입력의 `source`가 주 출처이고 비어 있는 날짜는 기존 저장소 결합 규칙을 따릅니다.
기존 `macro` 배열은 그대로 쓸 수 있습니다.

**미국 주식.** 세션 기준 일봉은 기존 티커로 조회합니다.

```jsonc
"signal_inputs": [
  {"kind": "candles", "exchange": "us", "source": "eodhd", "delivery": "closed",
   "timeframe": "1d", "calendar": "nyse_rth", "symbols": ["SPY", "TLT", "GLD"]}
]
```

| 필드 | 뜻 |
|---|---|
| `kind` | 마감 봉은 `candles`, FRED 거시 지표는 `series` |
| `exchange` | 읽을 시장 저장소. `data.exchange`와 같은 이름입니다: `us` |
| `source` | 이 입력의 main 출처. 이 층을 먼저 읽고, 없는 날짜만 다른 층으로 채웁니다([출처별 저장](#출처별-저장과-하나로-합친-읽기)). 런의 `data.sources`는 신호 입력에 적용하지 않습니다 |
| `delivery` | `closed`: 세션이 끝난 뒤 저장소에서 읽는 값. `live`(실시간 스트림)는 예약돼 있으며 거부합니다 |
| `timeframe` | `1d`: 세션마다 봉 하나 |
| `calendar` | `nyse_rth`: 봉을 정렬하는 기준 세션 |
| `symbols` | 읽을 티커. 한 티커는 한 항목에만 둘 수 있습니다. 거래 종목(instrument)이 아니므로 여기에 목표 비중을 주면 거부합니다 |

백테스트, 후보 검증, `live doctor`, 실거래가 모두 같은 parser로 선언을 읽습니다.
그래서 지원하지 않는 선언은 어디서든 같은 메시지로 거부됩니다.

**세션 정렬.** 같은 일봉도 출처마다 시각 표기가 다릅니다. 연구용 벤더는 세션 날짜의
00:00 UTC, 브로커는 뉴욕 시각 00:00으로 적고, 출처별 층을 합친 view에는 둘이 함께
있을 수 있습니다. 엔진은 각 봉을 그 봉 구간과 겹치는 단 하나의 세션에 붙입니다.
전략은 세션 날짜의 00:00 UTC를 인덱스로 하는 `open`·`high`·`low`·`close`·`volume`·`raw_close`
프레임을 받습니다. 어느 세션과도 겹치지 않는 봉(주말 placeholder)은 빼고, 두 세션에
걸친 봉이나 한 세션에 두 봉이 있으면 거부합니다.

**조정 가격과 원가 종가.** `open`·`high`·`low`·`close`는 저장소에 있는 모든 분할·배당으로
[조정](#조정-가격은-기업행동에서-다시-계산합니다)한 값이고, 판단 시각 뒤의 배당도 들어갑니다.
그래서 두 종가의 비율은 언제 읽어도 같은 총수익률이지만, 종가의 수준은 그렇지 않습니다.
백테스트의 저장소에는 판단 뒤의 배당이 있고 실거래 저장소에는 아직 없으므로, `close`로
계산한 수준 값은 둘이 서로 다릅니다. 배당수익률이나 가격 임계값 같은 수준 값은 그 세션에
실제로 거래된 종가인 `raw_close`로 계산하세요.

**판단 시각에 보이는 것.** 마감값은 세션 마감 시각부터 알려진 것으로 봅니다. 판단
시각의 읽기는 그때까지 닫힌 세션만 보고, 캘린더상 마지막으로 닫힌 세션을 기대합니다.
저장소에 그 세션이 없으면 더 오래된 세션으로 답하지 않고 `SignalInputUnavailable`로
거부합니다.

- 포트폴리오 전략은 `compute_target`에서 `context.signal_data`를 읽습니다. 기준
  시각은 그 주기의 `data_through`입니다. 엔진은 `compute_target`을 부르기 전에
  선언한 모든 종목을 확인하고, 하나라도 뒤처져 있으면 목표를 정하지 않습니다.
  백테스트는 그 주기를 미완료로 기록하고, 실거래는 이유를 운영자에게 알린 뒤 다음
  판단에서 다시 묻습니다. 그래서 늦게 도착한 갱신은 그때 반영됩니다. 실거래가 다시
  만드는 request의 fingerprint에는 판단에 쓴 신호 봉이 들어갑니다.
- 모든 전략은 `self.dp.signal_data`로 읽을 수 있습니다. 백테스트의 전체 이력
  분석(`calculate_indicators`, 모든 봉에 한 번 실행)에서는 봉이 전체이듯 저장된 모든
  세션을 받고, 기대 세션 검사는 하지 않습니다. 값을 봉에 붙일 때는 미래를 보지 않도록
  `aligned_to`를 씁니다. 각 봉은 마감 시각에 볼 수 있었던 세션만 받고, 저장소에 그
  세션이 없으면 NaN을 받습니다. 저장소가 각 세션을 갖고 있다면, 실거래가 봉 하나씩
  계산할 때와 같은 행이 나옵니다.

```python
async def calculate_indicators(self, pair, dataframe):
    spy = self.dp.signal_data.aligned_to(dataframe, "SPY", self.timeframe)
    frame = dataframe.copy()
    frame["spy_close"] = spy["close"].to_numpy()
    return frame

async def compute_target(self, context):  # a PortfolioStrategy
    closes = context.signal_data.candles(["SPY", "TLT"])
    momentum = {symbol: frame["close"].iloc[-1] / frame["close"].iloc[-22] - 1
                for symbol, frame in closes.items()}
```

**어디서 읽는가.** 봇의 `data.exchange`와 관계없이 이 머신의 데이터 디렉터리
(`<OHLRYN_ROOT>/data`)에서 읽습니다. 선언한 종목의 봉이 어느 층에도 없으면 백테스트,
후보, 실거래 모두 시작 전에 거부합니다. 저장된 세션이 백테스트 구간 시작 전에
끝나도 거부합니다. 파일이 바뀌면 다시 읽으므로, 봇이 도는 중에 갱신된 저장소는 다음
판단에서 보입니다.

**어떻게 최신으로 유지하는가.** 전략의 다른 선언 데이터와 같이, 입력마다 그 입력의
`source`에서 받습니다.

- `ohlryn download --config`는 전략이 어느 시장을 거래하든 각 입력의 일봉과 그 일봉을
  조정할 분할·배당을 받습니다. 무기한 전략이 읽는 펀드 종가도 포함합니다.
- 봇의 reference 갱신은 그 원천에 갱신 주기당 한 번, 실패한 뒤에는 한 시간 뒤에 다시
  묻습니다. `data.sources`를 정한 KIS 봇은 자기 시장의 신호 종목도 거래 종목처럼 broker로
  이어 채웁니다. 정하지 않은 KIS 봇은 거래하거나 배당을 읽는 종목만 유지합니다. 그 밖의
  신호 종목은 유지할 길이 없으므로, 그 종목 이름을 밝혀 갱신을 실패시킵니다. 다른 거래소의 봇에는 채울 broker가 없습니다. 벤더가 답하지 않거나,
  판단에 필요한 세션 없이 답하면 저장된 세션을 그대로 두고 경고를 남깁니다. 세션 없이 답한
  경우는 다음 주기가 아니라 한 시간 뒤에 다시 묻습니다. 더 새 세션이 필요한 판단은 그
  세션이 들어올 때까지 기다립니다.
- 그 원천의 키(`EODHD_API_KEY`)는 `doctor`, `live doctor`, 배포 검사가 요구합니다.

백테스트는 세션 마감 시각부터 값을 봅니다. 실거래 저장소는 갱신이 도착한 뒤(수십 분~수
시간 뒤)에야 값을 가집니다. 그래서 마감 직후 판단하는 전략(마감 시각에 끝나는 1시간
봉, 마감 시각에 맞춘 일정)은 실거래에서 기다립니다. 포트폴리오 주기는 보류되고(갱신이
전략의 리밸런싱 창이 지난 뒤 도착하면 시작하지 않았다고 알립니다), `aligned_to`는 그
봉에 NaN을 줍니다. 다음 세션 개장처럼 저장소가 갱신된 뒤에 판단하면 두 모드가 같습니다.

**신호 입력 종목의 배당.** `signal_inputs`와 `dividends`에 함께 선언한 종목의 배당은 그
입력이 있는 곳, 즉 그 입력의 시장과 main 출처에서 읽습니다. 같은 `self.dp.load_dividends(symbol)`로
읽고, 판단 시각으로 제한되는 규칙도 같으며, 백테스트와 실거래가 똑같이 동작합니다. 그래서 코인
전략도 펀드 자신의 배당과 `raw_close`로 배당수익률을 계산할 수 있습니다. 그 밖의 배당 종목은 전처럼
전략 자신의 시장에서 읽으며, 코인 거래소에는 배당이 없습니다.

한 종목을 신호 입력으로도, `data.sources`로도 읽는 경우(같은 시장에서 거래하거나 배당을 선언한
종목, 또는 `data.sources.symbols`가 지정한 종목)에는 원천이 하나여야 합니다. `data.sources`가
그 종목의 봉·분할·배당을 다른 원천에서 읽게 하면 config를 거부합니다. 다운로드는 그 원천의 층을
채우는데 판단은 신호 입력의 층을 읽게 되기 때문입니다.

**기록되는 것.** run manifest의 `input_sources`에 종목마다
`signal:{exchange}:{source}:{SYMBOL}:{timeframe}`로 main 출처, 층 파일, sha256을 남깁니다. 신호 입력
종목의 배당은 `signal:{exchange}:{source}:{SYMBOL}:dividends`로 남깁니다.
후보는 같은 층 파일을 다른 입력과 함께 얼립니다. 선언은 release data fingerprint와
verified run 대조에 들어가므로, 선언을 바꾸면 백테스트를 다시 해야 합니다.

## KIS 봇이 잇는 미국 주식 이력

> `data.sources`를 정한 KIS 봇은 아래 방식 대신 출처별 층을 씁니다. 레퍼런스 갱신은 먼저
> main 출처(EODHD 등)의 층과 선언된 macro를 같은 다운로드 규칙으로 갱신합니다. 키는 봇
> 환경 파일의 고정 이름을 씁니다. 그다음 KIS 이력을 `kis/us/1d/`에 원가격으로,
> `kis/us/dividends/`에 배당으로 잇습니다. main 출처가 아직 올리지 않은 최근 세션만
> KIS 층에서 채워지고, 조정은 main 출처의 원장에서 다시 계산합니다.
>
> vendor는 갱신 slot(일봉 전략이면 하루)마다 많아야 한 번 부릅니다. 한 번 응답했으면 같은
> slot의 재시도(예: KIS가 아직 세션을 올리지 않은 경우)에서는 다시 부르지 않습니다. 예외는
> 저장된 원장에 없는 분할·배당을 KIS가 이미 반영해 거부된 경우입니다. 그것은 vendor만 올릴 수
> 있으므로 그 거부 뒤 한 시간이 지나면 다시 부릅니다. KIS 조정의 계단(직전 세션의 계수에서
> 1.5센트 또는 0.01% 넘게 벗어난 세션) 하나하나가 그 세션과 직전 세션 사이의 원장 행동과 짝을
> 이뤄야 하며, 다른 날의 행동으로는 설명되지 않습니다. KIS 종가는 센트 단위라, 어느 원천에도
> 없는 주당 1.5센트 이하의 배당은 이 방식으로 잡히지 않고 vendor가 올린 뒤에 조정됩니다.
>
> vendor 갱신이 실패해도 main 층에 이전 이력이 있으면 갱신을 이어 갑니다. KIS가 그 이력 뒤
> 세션을 원장으로 조정해 채웁니다. journal에 `WARNING vendor refresh: ...`를 남기고 레퍼런스의
> `refresh.warnings`에도 기록합니다. 실패한 vendor는 한 시간 동안 다시 부르지 않습니다. 다음
> 경우에는 여전히 갱신이 실패하고 그래서 알림이 납니다: 원장에 없는 행동을 KIS가 반영한 경우,
> 종목의 main 봉 원천에 아직 이력이 없거나 원천을 정하지 않은 경우, 그 이력이 받아야 할 최신
> 세션보다 다섯 세션 넘게 뒤처진 경우. 상태는
> `reference/<runtime-id>/<strategy-id>.vendor.json`에 남습니다. 선언된 macro 시리즈는 대체
> 원천이 없어 실패하면 지금처럼 갱신이 실패합니다. 아래는 `data.sources`가 없는 봇의
> 방식입니다.

KIS 봇의 레퍼런스 갱신은 봇의 키로 서명해 KIS 데이터로 연구 저장소를 잇습니다. 종목마다
연구 봉 옆에 파일 두 개가 있습니다.

- `stocks/us/1d/{SYMBOL}.parquet` — 일봉입니다. 연구 다운로드가 쓴 행은 가격과 모든 열을
  그대로 두고 `adjusted_close`만 다시 씁니다. 그 뒤 세션은 **거래된 가격으로**(`source`가
  `kis`) 붙입니다. 수정주가로 붙이지 않습니다.
  수정주가는 배당이 나올 때마다 과거 전체가 바뀌므로, 붙이면 서로 다른 날 기준으로 수정된
  가격이 한 열에 섞입니다. `adjusted_close`는 매 갱신 KIS 자신의 수정 계수 — 그 갱신 시점
  수정 종가를 거래된 가격으로 나눈 값 — 로 다시 씁니다. 연구 행의 원래 `adjusted_close`는
  `base_adjusted_close`에 한 번 고정하고 마지막 연구 세션의 계수를 곱하므로, 갱신을
  반복해도 누적되지 않습니다. 두 원천이 깨끗하게 만나지 않으면 — 마지막 연구 행이 이미
  수정돼 있거나, 그 종가가 KIS 종가와 0.2% 넘게 다르면 — 잇지 않고 거부합니다. 세션은
  마감 한 시간 뒤부터 붙이고, 거래 중에는 붙이지 않습니다.
- `stocks/us/dividends/{SYMBOL}.parquet` — 전략이 `dividends`로 선언한 종목(거래하지 않는
  종목이어도 되고, `/`가 든 티커는 선언할 수 없습니다)의 현금배당입니다. `ex_date`와 `kind`(`regular`, `special`)의
  버전마다 한 행이고, `currency` 기준 주당 `amount`, `record_date`, `pay_date`, `announced_date`,
  `confirmed`, `withdrawn`, `observed_at`을 담습니다.

KIS는 배당 금액을 지급 무렵에야 알려 줍니다. 배당락 몇 주 뒤입니다. 그때까지 그 배당은
`pending` 종류의 행입니다 — 날짜는 있고 `amount`는 없으며 `confirmed`가 아닙니다. 그래서
최근 1년 배당을 합하는 전략은 "배당 없음"과 "금액을 아직 모르는 배당"을 구분하고, 뒤의
경우를 어떻게 할지 정할 수 있습니다. 파일은 들은 버전을 모두 처음 본 시각(`observed_at`)과
함께 남깁니다. 금액이 확정되면 공지 옆에 새 버전이, 금액이 바뀌면 또 다른 버전이 생깁니다.
이후 조회가 더는 말하지 않는 공지는 행을 지우지 않고 `withdrawn` 버전을 남깁니다. 확정 배당은
이후 조회가 빠뜨려도 철회하지 않습니다. 시점 기준으로 읽는 쪽은 그 시각까지 본 최신 버전을
쓰므로, 배당락 전에 공지된 배당은 금액을 실제로 본 시각까지 `pending`으로 남습니다. 공지를
덮어썼다면 금액이 배당락일부터 알려진 것처럼 보였을 것입니다. 버전을 남기기 전에 쓴 파일은
그대로 읽습니다. 배당은 T+1 결제(2024-05-28)부터 읽습니다. 그때부터 KIS가 알려 주는
기준일이 배당락일과 같습니다.

```jsonc
{"id": "income", "timeframe": "1d", "instruments": ["AAPL"], "dividends": ["AAPL"]}
```

## 실행 구간

일부 날짜만 쓰려면 `data.start`와 `data.end`를 정하세요.
생략하면 파일에 있는 날짜를 사용합니다. 종목이 여러 개면 가장 이른 시작일부터
가장 새 데이터까지 실행하므로, 늦게 상장된 종목이 다른 종목의 이력을 줄이지
않습니다. 각 종목은 캔들이 있는 동안에만 거래합니다. 데이터가 일찍 끝난 종목의
처리는 [`data.end`](../backtest-config-reference.md)를 보세요.

## 캘린더

전략의 `calendar`는 전략이 어떤 캔들을 읽고 언제 움직이는지를 정합니다.
캔들의 구간 `[open_time, open_time + timeframe)`에 주문 가능한 시간이 조금이라도
겹치면 읽습니다. 시작 시각은 포함하고 끝 시각은 제외합니다. 상품 자체는 가진
모든 캔들에서 가치 평가·펀딩·청산됩니다. 주식은 정규장 캔들뿐이고, 그 밖의
상품은 24시간 거래됩니다.

시각 하나가 아니라 **시간 구간**을 본다는 점에 주의하세요. 24시간 상품의 일봉은
UTC 하루 전체를 덮으므로 정규장 일봉이 아닙니다. 그런 캔들에 `nyse_rth`를 쓰면
거부되고, 대신 `session_bars_from`이 더 짧은 캔들로 세션마다 봉을 만듭니다.
24시간 상품의 분·시간봉은 모든 세션 개장·마감을 나눠야 합니다. 다섯 가지 프로필, 정확한 시간
경계, 거부되는 설정은 [거래 캘린더 계약](../trading-calendar.md)에 있습니다.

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

Ohlryn은 전략 설정에서 종목, 기본·보조 timeframe(세션
봉을 만드는 원천 봉 포함), source, 기간과 funding 비용 설정을 읽습니다. 전략 클래스를 import하거나 기존
candle 파일을 요구하지 않으므로 빈 데이터 폴더에서도 준비할 수 있습니다.

```sh
ohlryn download --config configs/demo-rank.json --start 2019-09-01
ohlryn download --config configs/demo-rank.json --all --start 2019-09-01
```

첫 명령은 설정의 종목 목록을 받고, 두 번째는 같은 source/상품/quote의 전종목을
받습니다. `live.instrument_universe`만 선언한 설정은 공개 historical 목록으로
자동 bootstrap하되, 분류 증거(저장된 관측과 이번 download가 기록할 exchangeInfo,
`--no-universe-metadata`이면 저장된 관측만)로 class를 정할 수 없는 종목은 뺍니다. 그 봉은
다음 selector-only 백테스트를 미분류로 멈추게 하므로, 제외한 종목을
`left out N unclassified selector pairs: ...` 줄로 알리고 `0`으로 종료합니다. 고정 목록이나
`--pair`로 지정한 종목과 `--all`은 지정한 대로 받습니다. 여러 `--config` 입력도 받으며 각 전략의 필요한 timeframe만
요청하고 중복 요청은 합칩니다. 명시적인 CLI pair/timeframe/source/venue/기간/data는
해당 설정값을 덮어씁니다. 기본 저장 경로는 config의 project/Ohlryn root입니다.
`data.start/end`를 생략하면 시작은 2017-01-01, 종료는 현재입니다. 준비할 이력 범위는
`--start`로 지정할 수 있습니다.

### 주식 전략과 macro 시리즈

주식 전략(`data.exchange: us`)이 든 config는 `data.sources`가 정한 main 출처에서 받습니다.
종목별 재지정(`symbols`)도 따릅니다. 받는 것은 다음과 같습니다.

- 거래 종목과 `dividends`로 선언한 종목의 원가격 일봉
- 그 일봉을 조정하는 분할·배당
- 전략이 `macro`로 선언한 FRED 시리즈

```jsonc
{"id": "income", "timeframe": "1d", "instruments": ["TQQQ"],
 "dividends": ["SPY"], "macro": ["FRED:UNRATE:1mo"]}
```

```sh
ohlryn download --config configs/income.json
ohlryn download --config configs/income.json --full
```

모든 종목과 시리즈를 받아 확인한 뒤에야 씁니다. 하나라도 실패하면 아무것도 쓰지 않고
`2`로 끝납니다. 한 전략이 읽는 입력이 반만 갱신되지 않게 하기 위해서입니다. 이 점은
받은 것은 쓰고 `1`로 끝나는 거래소 캔들 다운로드와 다릅니다. 한 config에 거래소 전략도
있으면 그쪽은 거래소 캔들 다운로드 규칙을 따릅니다. 키는 원천마다 고정 이름
(`EODHD_API_KEY`·`MASSIVE_API_KEY`·`FRED_API_KEY`)으로 찾습니다. 하나라도 없으면 아무
요청도 보내기 전에 멈춥니다. main 출처를 정하지 않은 종목, 받을 수 없는 종류가 main인
경우(봇 reference가 맡는 `kis`, EODHD의 분봉 등), main 출처가 말하지 않는 timeframe은
요청 전에 거부합니다. 분봉을 읽는 전략은 그 분봉을 조정할 일봉도 함께 받습니다.
모든 전략의 신호 입력도, 그 전략이 어느 시장을 거래하든 입력의 `source`로 계획에
넣습니다.

전략은 백테스트와 live 모두 `self.dp.load_macro_series("FRED:UNRATE:1mo")`로 선언한
시리즈를 읽습니다. 결과는 `MacroSeriesFrame`입니다. 시점은 `visible_through(t)`로 정해
읽으세요. 선언하지 않은 시리즈는 읽을 수 없습니다. `ohlryn doctor`는 선언된 원천마다 키를
찾았는지와 어디서 찾았는지만 보여 줍니다.

포트폴리오 판단은 선언한 시리즈에 그 주기의 `data_through`까지 발표된 관측이 하나도 없으면
보류됩니다. 백테스트는 그 주기를 미완료로 기록하고, 실거래는 알린 뒤 다음 판단에서 다시
묻습니다. 마지막 관측이 얼마나 오래돼도 되는지는 시리즈의 발표 일정에 달려 있으므로,
전략이 `visible_through`로 판단합니다.

## 횡단면 전략용 전 종목 다운로드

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

## 과거 종목 분류 준비

selector-only 백테스트에는 봉 외에 로컬 분류 증거가 필요합니다. `ohlryn download`가
이를 함께 기록합니다. USDⓈ-M 무기한 선물이 포함된 Binance download(종목 지정,
`--config`, `--all`)는 봉 job이 이미 읽은 exchangeInfo를 데이터 디렉터리와 venue마다
한 번 저장합니다. 저장된 관측에 없는 종목 분류가 생길 때만 저장하므로, 반복
download가 이력을 키우거나 selector receipt가 기록하는 snapshot 목록을 바꾸지 않습니다.
이때는 `unchanged`로 표시합니다. 실패하거나 저장된 증거와 분류가 충돌하면 봉은 남기고
아무것도 쓰지 않은 채 `1`로 종료합니다. `--no-universe-metadata`로 건너뛸 수 있으며
`--no-instrument-metadata`와는 별개입니다.

봉 없이 관측만 저장하거나 보관한 응답을 가져오려면 전용 명령을 씁니다.

```sh
ohlryn download-universe-metadata --data /path/to/data
ohlryn download-universe-metadata --data /path/to/data --input old-exchange-info.json
```

`--venue`는 `data.exchange`가 쓰는 로컬 디렉터리 이름이며 기본값은 `binance`입니다.
현재 분류 adapter는 Binance만 지원합니다. 다른 거래소는 adapter를 제공하기 전까지
명시적 instruments를 사용합니다. 이 명령은 봉을 변경하거나 가격 이력을 받지 않습니다.
공개 API 실패는 exit 2로 보고하고 이전 증거를 보존합니다. 같은 내용의 재수입은
파일 내용과 수정 시각을 바꾸지 않습니다.

저장 위치는 `<data>/<venue>/futures/universe-metadata/<sha256>.json`입니다.
version 1 record는 `source: binance`, UTC `observed_at`, raw `payload`를 보존합니다.
파일명은 payload의 canonical JSON hash이며 reader가 다시 검증합니다. 재현하려면
봉과 이 파일들을 함께 보존합니다. 시각은 capture/import 시점이지 과거 거래 가능
시점이 아닙니다. 현재 체결 제약을 과거 봉에 적용하는 것도 아닙니다.

### 보관한 공식 공지

입력한 현재 exchangeInfo에 없는 과거 USDⓈ-M USDT 무기한 상품은 공식 Binance 공지에
대한 **운영자 판단**을 가져올 수 있습니다.

```sh
ohlryn download-universe-metadata --data /isolated/data --announcements assessment.json
```

`--announcements`와 `--input`은 함께 쓸 수 없습니다. 이 경로는 네트워크를 쓰지
않습니다. 현재 exchangeInfo 원문과 공지 원문 파일을 준비하고, 파일이 선언한 공식
URL에서 온 것인지 입력자가 확인해야 합니다. 상대 파일 경로는 manifest를 기준으로
해석하며 절대 경로도 지원합니다. 각 source는 `path`, 공개 `url`, 실제 요청한
`request_url`, UTC `retrieved_at`,
JSON/HTML 처리 전 **원본 바이트**의 소문자 SHA-256을 가집니다.
`current_exchange_info.url`은 `https://fapi.binance.com/fapi/v1/exchangeInfo`여야 합니다.
공지 URL은 HTTPS `binance.com` 또는 `www.binance.com`의 support announcement detail
주소만 허용합니다. CMS JSON은 대응하는 공개 공지를 `url`, 실제 요청한 CMS API
주소를 `request_url`로 선언합니다. 요청 URL은 공개 공지 자체 또는 같은 공지 코드의
공식 CMS `article/detail/query?articleCode=<article-code>` 주소여야 합니다.
현재 exchangeInfo의 두 URL은 모두 위 공식 endpoint여야 합니다.
importer는 URL을 다시 받거나 capture의 최신성을 확인하지 않습니다. hash는 무결성을
확인하며 출처의 진위나 판단의 정확성을 인증하지 않습니다.

manifest에는 `version: 1`, `current_exchange_info` source 하나와 비어 있지 않은
`instruments` 배열을 둡니다. 각 instrument는 로컬 `pair`(예: `DOTECO/USDT:USDT`),
공지 `sources` 배열, `assessment`만 가지며 그 밖의 instrument key는 거부합니다.
각 판단은 `value`, `basis`, `rationale`,
0부터 시작하는 source index 배열 `sources`로 구성합니다. 필드와 허용값은 다음과 같습니다.

| 필드 | 값 |
| --- | --- |
| `asset_class` | `crypto` |
| `product_type` | `perpetual` |
| `underlying` | `crypto_asset` 또는 `crypto_index` |
| `base_asset` | 로컬 base ticker. DOTECO는 독립 token이 아니라 basket입니다 |
| `quote_asset` | `USDT` |
| `settlement_asset` | `USDT` 또는 아래 방식의 명시적 unknown |
| `listed_at` | 현재 capture보다 늦지 않은 UTC 시각 |
| `delisted_at` (선택) | 상장 뒤, 현재 capture보다 늦지 않은 UTC 시각 |

공지에 명시된 사실은 `basis: stated`, 운영자의 매핑은 `basis: interpreted`로 표시하고
각각 이유와 source index를 하나 이상 남깁니다. DOTECO basket을 `crypto_index`로
판단하는 것은 해석이며 exchangeInfo `underlyingType: INDEX`를 확보했다는 뜻이 아닙니다.
보존한 원문에 결제자산이 명시되지 않았으면 빈틈을 그대로 보존합니다.
`{"value": null, "basis": "unknown", "rationale": "Not specified in retained sources.", "sources": []}`.
로컬 `:USDT` 파일명은 결제자산을 입증하는 공지 근거가 아닙니다.
폐지 시각을 모르면 `delisted_at`을 생략하며 endpoint나 wire field를 지어내지 않습니다.
이 판단은 경제적 상품 분류만 설명하며 거래 가능 시점·체결 제약·거래 권한은 정하지 않습니다.

다음 Python 예시는 현재 디렉터리의 원문 두 개로 완전한 입력을 만듭니다.
가져오기 전에 각 판단이 보존한 공지와 일치하는지 검토합니다.

```python
import hashlib
import json
from pathlib import Path


def source(path, url, request_url, retrieved_at):
    return {
        "path": path, "url": url, "request_url": request_url, "retrieved_at": retrieved_at,
        "sha256": hashlib.sha256(Path(path).read_bytes()).hexdigest(),
    }


def claim(value, basis, rationale):
    return {"value": value, "basis": basis, "rationale": rationale, "sources": [0]}


manifest = {
    "version": 1,
    "current_exchange_info": source(
        "current-exchange-info.json", "https://fapi.binance.com/fapi/v1/exchangeInfo",
        "https://fapi.binance.com/fapi/v1/exchangeInfo", "2026-10-31T17:42:23.364739+00:00",
    ),
    "instruments": [{
        "pair": "MBL/USDT:USDT",
        "sources": [source(
            "official-mbl-launch.json",
            "https://www.binance.com/en/support/announcement/detail/d7e84d0cbade4525bd55e61e7ee0f83a",
            "https://www.binance.com/bapi/composite/v1/public/cms/article/detail/query"
            "?articleCode=d7e84d0cbade4525bd55e61e7ee0f83a",
            "2026-10-31T17:43:56.650955+00:00",
        )],
        "assessment": {
            "asset_class": claim("crypto", "interpreted", "Crypto token perpetual."),
            "product_type": claim("perpetual", "stated", "Launch names a perpetual contract."),
            "underlying": claim("crypto_asset", "interpreted", "MBL token underlying."),
            "base_asset": claim("MBL", "stated", "Underlying Asset MBL in the launch table."),
            "quote_asset": claim("USDT", "interpreted", "USDT quote from MBLUSDT identity."),
            "settlement_asset": claim("USDT", "stated", "Settlement Asset USDT in the table."),
            "listed_at": claim("2023-11-14T15:00:00+00:00", "stated", "UTC launch time."),
        },
    }],
}
Path("assessment.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
```

전체 batch 검증 뒤 한 번 기록하므로, 현재 멤버·비공식 URL·원문 변조·일치하지 않는
pair·불완전한 판단이 있으면 일부 근거만 쓰지 않습니다. version-2 저장 record는
`evidence_kind: announcement`로 종류를 명시하고 공지 원문 바이트(base64), 공개/요청
URL, 취득 시각, hash, 판단을 자체 보존합니다. 현재 exchangeInfo 원문은
`universe-metadata/current-exchange-info/<sha256>.json`에 한 번만 저장하고 각 공지
record에는 hash·URL·취득 시각·metadata 폴더 기준 상대 `reference`만 남깁니다.
이 capture는 부재 확인용이며 종목 분류 근거로 승격하지 않습니다.
파일명은 canonical payload hash입니다. 읽을 때 파일명과 원문 hash 및 참조한 capture
hash를 재검증합니다. 참조가 없거나 변조됐으면 실패하며 재수입으로 손상 파일을
덮어쓰지 않습니다. 같은 유효 내용의 재수입은 모든 시각과 바이트를 유지합니다.
candidate data snapshot은 record와 참조 capture를 함께 담으므로 원래 입력 디렉터리나
네트워크 없이 같은 멤버를 해석할 수 있습니다. 둘 다 봉과 함께 보존합니다.

같은 pair의 raw version-1 exchangeInfo가 있으면 import 순서와 무관하게 우선합니다.
공지 판단과 다르거나 원본이 미분류여도 원본을 따릅니다. raw 관측끼리의 충돌은 계속
거부합니다. 현재 라이브 exchange row를 분류하는 규칙은 바꾸지 않습니다.

### 분류 규칙

historical/live의 공통 분류는 Binance `PERPETUAL`과 `COIN`/`INDEX` underlying을
암호화폐로 인정합니다. 오래된 응답의 underlying 생략도 지원합니다.
`TRADIFI_PERPETUAL`은 기본 제외하며 asset_classes로 equity/commodity를 명시적으로
포함할 수 있습니다. 만기 계약은 계속 제외합니다. INDEX는 BTCDOM뿐 아니라 과거 DEFI처럼
Crypto subtype이 없던 암호화폐 지수도 포함합니다. 낯설거나 충돌하는 분류는 미분류로
남깁니다. PAXG/XAUT 계열 crypto token은 이 계약상 암호화폐이며 원자재 기반 token의
추가 제외 정책은 별도 결정입니다.

`download --all`이나 기존 체결제약 metadata로 준비한 캐시도 첫 selector-only 실행
전에 bootstrap해야 합니다. 현재 응답에서 사라진 과거 종목은 authentic 과거
exchangeInfo 또는 위 공식 공지 판단을 import해야 합니다. 이름이나 archive 존재로
crypto를 추정하지 않습니다.
loader는 미분류 후보 전체를 보고하고 실행을 멈추며 조용히 cohort를 줄이지 않습니다.
이전 crypto 증거는 새 snapshot에서 사라져도 보존하고 현재 non-TRADING 상태도 과거
후보 제외에 쓰지 않습니다. 분류 충돌과 손상된 snapshot은 오류입니다.
명시적 instruments를 쓰는 주식·원자재 연구나 검토된 고정 cohort는 자동 발견을
우회해 계속 실행할 수 있습니다.

새 receipt는 `local-asset-class-candle-files-v3`와 classification basis
`binance-asset-class-v2`를 사용하며 선택 정책·상품 class·증거 hash·snapshot 경로·시각과
제외 후보를 기록합니다. 기존 v1/v2 discovery receipt는 고정 registry로 계속 읽습니다.
v2의 `other`는 other 그대로 보존하며 equity/commodity로 재해석하지 않습니다.
legacy receipt에 새 non-default 자산군 정책을 붙이면 거부하며 보존한 입력에서
selector를 다시 해석해야 합니다.
저장된 raw metadata record는 version 1을 유지하고 다시 쓸 필요가 없습니다.
새 자산군 정책은 보존한 입력에서 selector를 다시 해석해야 적용됩니다.

`live.instrument_universe.asset_classes`는 선택 항목이며 기본값은 `["crypto"]`입니다.
허용값은 `crypto`, `equity`, `commodity`이며 비어 있지 않은 모든 조합을 지원합니다.
equity만 또는 commodity만 선택할 수도 있습니다. 배열은 중복 없는 정확한 문자열로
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
TradFi subtype·만기 계약은 지원하는 모든 조합에서 제외합니다. 불명확한 crypto
metadata는 미분류로 남깁니다. PAXG/XAUT 계열 token은 거래소의 crypto 분류를 유지하며
commodity opt-in이 이 token을 재분류하지 않습니다. Historical은 보존한 상품 증거를
사용하며 현재 TRADING 목록과 교집합을 취하지 않습니다. Live는 여전히 TRADING을
요구합니다. 명시적 historical instruments는 고정 cohort를 유지합니다.
