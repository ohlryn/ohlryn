---
title: "데이터 출처 선택"
section: "전략 연구"
purpose: "시장별로 사용할 수 있는 원천과 필요한 입력을 확인합니다."
---

# 데이터 원천

이 페이지는 Ohlryn이 데이터를 받는 원천마다 무엇을 주는지, 어떻게 연결하는지, 전략에서
어떻게 쓰는지 정리합니다. 원천들이 함께 따르는 저장 규칙은
[데이터 준비](data.md#출처별-저장과-하나로-합친-읽기)에 있습니다. 원천마다 층을 따로 두고, 실행은 그 층들을 합친
view 하나를 읽으며, 조정 가격은 기업행동에서 다시 계산한다는 규칙입니다. 정확한 수집
규칙은 [수집 계약](../market-data-acquisition.md)에 있습니다.

| 원천 | 주는 데이터 | 키 | 받는 방법 | 저장 위치 |
|---|---|---|---|---|
| [거래소](#거래소) (`binance`, `bybit`, `okx`, `hyperliquid`) | 암호화폐 캔들, funding, OI, taker volume | 없음 | `ohlryn download --source <venue>` | `{venue}/...feather` |
| [EODHD](#eodhd) | 미국 주식 일봉·분할·배당 | `EODHD_API_KEY` | `ohlryn download --source eodhd` | `eodhd/us/{1d,splits,dividends}/` |
| [Massive](#massive) | 미국 주식 배당·분할, 요청하면 분·시간·일봉 | `MASSIVE_API_KEY` | `ohlryn download --source massive` | `massive/us/{tf,splits,dividends}/` |
| [FRED](#fred) | 공표 macro 시리즈(실업률, 금리차 등) | `FRED_API_KEY` | `ohlryn download --source fred`, 또는 전략의 `macro` 선언 | `fred/macro/` |
| [KIS](#kis) | KIS 봇이 받는 최근 미국 주식 세션과 배당 | 봇의 KIS 키 | 봇의 reference 갱신에서만 | `kis/us/{1d,dividends}/` |

## 어떤 원천을 쓸까

- **백테스트용 긴 일봉 이력:** EODHD를 씁니다. 유료 플랜은 수십 년을, 무료 플랜은 1년을
  줍니다.
- **분봉·시간봉:** Massive를 씁니다. 무료 플랜은 2년을 줍니다. EODHD 분봉은 지원하지
  않습니다.
- **배당:** 어느 쪽이든 됩니다. 둘 다 그때 실제로 지급한 주당 금액(이후 분할 반영 전)을
  줍니다. Massive 무료 플랜도 배당·분할은 전체 이력을 줍니다.
- **macro 시리즈:** FRED를 씁니다.
- **KIS 봇의 최근 세션:** 고를 것이 없습니다. main 출처가 아직 올리지 않은 세션을 봇의 KIS
  층이 채웁니다.

흔한 조합은 일봉과 기업행동을 EODHD에서, 분봉을 Massive에서 받는 것입니다.

```jsonc
"data": {
  "exchange": "us",
  "sources": {"bars": {"1d": "eodhd", "1m": "massive"}, "splits": "eodhd", "dividends": "eodhd"}
}
```

## 키 설정

키가 필요한 원천은 각각 정해진 변수 하나만 읽습니다. `EODHD_API_KEY`, `MASSIVE_API_KEY`,
`FRED_API_KEY`입니다. config에는 키를 적지 않고, 키를 받는 플래그도 없습니다. Ohlryn은 다음
순서로 찾습니다.

1. 프로세스 환경변수
2. `~/.config/ohlryn/.env`(`$XDG_CONFIG_HOME/ohlryn/.env`). 한 줄에 `KEY=VALUE` 하나씩 적습니다.

```bash
mkdir -p ~/.config/ohlryn
cat >> ~/.config/ohlryn/.env <<'EOF'
EODHD_API_KEY=...
MASSIVE_API_KEY=...
FRED_API_KEY=...
EOF
chmod 600 ~/.config/ohlryn/.env
```

소유자 말고 다른 사용자도 읽을 수 있는 파일은 거부합니다.

```
download error: ~/.config/ohlryn/.env can be read by other users; restrict it with: chmod 600 ~/.config/ohlryn/.env
```

키가 없으면 요청을 보내기 전에 멈춥니다. 오류에는 변수 이름과 찾아본 파일만 나오고 값은
나오지 않습니다.

```
download error: eodhd needs EODHD_API_KEY; set it in the environment or add EODHD_API_KEY=... to ~/.config/ohlryn/.env (mode 600)
```

`ohlryn doctor --config <config>`는 config가 선언한 원천마다 키를 찾았는지와 어디서
찾았는지 보여 줍니다.

```
  key     eodhd: EODHD_API_KEY from environment
  key     massive: MASSIVE_API_KEY not found (downloads need it)
```

서버에서는 봇의 환경 파일에 같은 이름으로 키를 넣습니다([배포](deploying.md)). 선언한
원천의 키가 없으면 deploy check가 알려 줍니다. 키는 출력·오류·요청 URL·HTTP 클라이언트
로그 어디에도 남지 않습니다.

## EODHD

[EODHD](https://eodhd.com)는 미국 주식 일봉·분할·배당을 줍니다.

**플랜.** 2026-10 기준 무료 플랜은 하루 20회 요청과 1년 이력을, EOD Historical Data 플랜은
하루 100,000회와 30년 이상 이력을 줍니다. 종목 하나에 요청 세 번(봉, 분할, 배당)이 들어
무료 플랜으로는 하루에 약 여섯 종목을 갱신할 수 있습니다. 가입한 뒤 계정 페이지에서 키를
받습니다.

**다운로드.**

```bash
ohlryn download --source eodhd --pair SPY AAPL --data ./data
ohlryn download --source eodhd --pair SPY --full --data ./data
```

- 처음 실행하면 전체 이력을 받습니다. 그다음부터는 저장된 마지막 다섯 세션부터 다시
  받습니다. 그 세션들은 벤더가 새로 준 값으로 바꾸고, 바뀐 세션은 모두 보고합니다.
- 분할·배당은 매번 전체를 받습니다. 오래된 사건의 정정을 알아챌 방법이 그것뿐이기
  때문입니다. 저장된 버전과 다르게 말한 사건은 관측 시각과 함께 새 버전으로 쌓습니다.
  다시 받은 세션보다 앞선 사건이 바뀌었으면 전체 이력을 받아 다시 대조합니다.
- `--full`은 전체 이력을 다시 받아 그것을 이력으로 삼습니다. 벤더 정정을 전체에 반영하고
  싶을 때 씁니다.
- `--start`, `--end`, `--timeframe`은 거부합니다. EODHD는 저장된 이력 전체를 갱신합니다.

종목마다 한 줄을 보고합니다.

```
eodhd: 2 symbols into ./data (key from environment)
  eodhd SPY: 8495 bars 1993-01-29..2026-10-14, 0 split and 135 dividend versions, adjustment checked on 8495 rows (largest gap 0.0011%)
```

**대조.** 분할·배당으로 `adjusted_close`를 다시 계산해 봉마다 EODHD의 조정 종가와
비교합니다. EODHD의 소수 넷째 자리 반올림을 빼고 0.05%까지 차이를 허용합니다. 그보다 크면
분할이나 배당이 빠졌거나 틀린 것이므로 그 종목은 쓰지 않습니다.

```
eodhd SPY: failed -- the adjustment rebuilt from the splits and dividends differs from the vendor's adjusted close by 0.4100% (allowed 0.0500%, on 2020-08-31); a split or dividend is missing or wrong, so nothing is written
```

종목의 세 파일은 함께 쓰이거나 하나도 쓰이지 않습니다. 모든 종목을 썼으면 `0`, 일부만
썼으면 `1`, 하나도 못 썼으면 `2`로 끝납니다. 실패한 종목의 기존 파일은 그대로 남습니다.

**받은 그대로 두는 것.** 가격은 거래된 그대로입니다. EODHD 거래량은 이미 이후 분할을
반영해 오며, 그대로 둡니다. 금액이 없는 배당은 빼고 보고합니다. 가격이 하나뿐이고
거래량이 없는 봉은 고치지 않고 보고만 합니다.

## Massive

[Massive](https://massive.com)는 미국 주식 배당·분할을 주고, 요청하면 분·시간·일 단위
봉도 줍니다.

**플랜.** 2026-10 기준 무료 Basic 플랜은 분당 5회 요청, 2년 이력, 일 마감 데이터를 주며
분봉과 기업행동을 포함합니다. 유료 플랜은 이력이 더 깁니다. Ohlryn은 플랜과 관계없이
분당 5회를 지킵니다.

**배당과 분할.**

```bash
ohlryn download --source massive --pair SPY --data ./data
```

둘 다 매번 전체를 받습니다. 금액은 `cash_amount`(이후 분할 반영 전, 그때 지급한 주당
금액)를 씁니다. 지급 유형은 종류로 두고, `recurring`은 `regular`로 기록합니다. Massive가
지급 유형을 바꿔 말할 때가 있는데, 그러면 이전 버전은 철회하고 새 버전을 씁니다. 두
엔드포인트가 모두 아무것도 주지 않은 종목은 Massive의 종목 목록에서 확인합니다. 그래서
모르는 종목을 배당이 한 번도 없던 종목으로 쓰지 않고 거부합니다.

**봉.**

```bash
ohlryn download --source massive --pair SPY --timeframe 1d 1m --start 2024-10-16 --data ./data
```

- timeframe은 분·시간·`1d`(`1m`, `15m`, `1h`, `1d` 등)만 됩니다. `2d`, `1w`는 거부합니다.
  봉을 받을 때도 배당·분할은 매번 함께 갱신합니다.
- 이력이 짧은 플랜에서는 `--start`가 필요합니다. 없으면 첫 실행이 Massive 전체 이력을
  요청하고, 무료 플랜은 이를 거부합니다.

  ```
  Massive refused SPY 1m bars from 2003-09-10 (HTTP 403); the plan may hold less history than that -- pass a later --start
  ```

  `--start`는 `--timeframe`과 함께일 때만 받습니다. `--start` 이전에 저장된 봉은 남깁니다.
- 그다음부터는 저장된 마지막 다섯 세션부터 다시 받습니다. 마감된 봉만 저장합니다.
- 일봉에는 원장에서 다시 계산한 `adjusted_close`를 둡니다. Massive의 조정 종가는 분할만
  반영하므로, 조정 계수 중 분할 부분을 그 값과 대조합니다. 어긋나면 그 종목은 쓰지
  않습니다.
- 분봉·시간봉에는 장 전·후 거래가 들어 있습니다. 실행은 거래소 캘린더를 거쳐 읽으므로
  정규장만 남습니다. 분봉은 같은 날짜 일봉의 조정 계수로 조정하므로, 분봉을 읽는 전략에는
  일봉도 필요합니다. `download --config`가 일봉도 함께 계획합니다.
- 1분봉 2년치는 요청 약 20번, 무료 플랜에서 4분쯤 걸립니다.

## FRED

[FRED](https://fred.stlouisfed.org)는 macro 시리즈를 공표합니다. API 키는 무료입니다.
[fredaccount.stlouisfed.org](https://fredaccount.stlouisfed.org)에 가입한 뒤 API keys
페이지에서 받습니다.

**전략이 선언하는 방법.** 전략이 읽을 시리즈를 적으면 `download --config`와 봇의 reference
갱신이 `FRED_API_KEY`로 받습니다.

```jsonc
{"id": "income", "timeframe": "1d", "instruments": ["TQQQ"], "macro": ["FRED:UNRATE:1mo"]}
```

```python
series = self.dp.load_macro_series("FRED:UNRATE:1mo")
series.visible_through(t)   # the values public by moment t
```

**직접 받는 방법.** `--pair`에 FRED 코드나 `CODE:CADENCE`로 시리즈를 지정합니다. 엔진이 아는
시리즈(`UNRATE`, `T10Y2Y`, `T10Y3M`)는 주기를 스스로 알고, 그 밖의 시리즈는 FRED에 묻습니다.

```bash
ohlryn download --source fred --pair UNRATE T10Y2Y --start 2000-01-01 --data ./data
ohlryn download --source fred --pair CPIAUCSL:1mo --data ./data
```

- `--start`가 없으면 전체 이력을 요청합니다. 그다음부터는 저장된 가장 최근 관측부터 다시
  받습니다. FRED가 그 값을 정정했을 수 있기 때문입니다.
- `--full`은 저장된 이력보다 이른 `--start`를 따릅니다.
- 모든 시리즈를 받아 합친 뒤에야 씁니다. 하나라도 실패하면 아무것도 쓰지 않고 `2`로
  끝납니다.
- `--end`, `--timeframe`은 거부합니다.

시리즈는 `fred/macro/{CODE}-{cadence}.parquet`(`fred/macro/UNRATE-1mo.parquet`)에
씁니다. 행마다 그 값이 공표된 날(`released_date`)이 들어 있으며, ALFRED의 공표 이력에서
가져옵니다. 이력의 상당 부분은 그 기록보다 오래되었습니다. 그런 행은 `release_attested`가
false이고, `visible_through`는 요청할 때만 돌려줍니다. 자세한 내용은
[수집 계약](../market-data-acquisition.md#발표된-매크로-시리즈는-모든-venue-밖에서-온다)에 있습니다.

## KIS

KIS는 다운로드 원천이 아니라 증권사입니다. KIS 봇의 reference 갱신이 받은 최근 세션과
배당을 거래된 그대로 `kis/us/1d/`, `kis/us/dividends/` 층에 씁니다. 이 층은 main 출처가
아직 올리지 않은 날만 채우고, 조정은 main 출처의 원장으로 다시 계산합니다. `kis`는
`download --config`의 main 출처가 될 수 없습니다.
[KIS 봇이 잇는 미국 주식 이력](data.md#kis-봇이-잇는-미국-주식-이력)을 보세요.

## 거래소

Binance, Bybit, OKX, Hyperliquid는 공개 엔드포인트로 받으며 키가 필요 없습니다. 시장은
pair로(`BTC/USDT`는 현물, `BTC/USDT:USDT`는 선물), 거래소는 `--source`로 고릅니다.

```bash
ohlryn download --source binance --pair BTC/USDT:USDT --timeframe 1h --start 2024-01-01 --data ./data
```

이어 받기, 종료 코드, 병렬 작업, 가격 외 시리즈는 [데이터 준비](data.md)에 있습니다.

## 한 번에 쓰기

주식 전략은 원천과 입력을 한 번 선언합니다. 그러면 명령 하나로 모두 받습니다.

```jsonc
{
  "data": {
    "exchange": "us",
    "sources": {"bars": "eodhd", "splits": "eodhd", "dividends": "massive"}
  },
  "strategies": [
    {"id": "income", "timeframe": "1d", "instruments": ["TQQQ", "IEF"],
     "dividends": ["SPY"], "macro": ["FRED:UNRATE:1mo"]}
  ]
}
```

```bash
ohlryn doctor --config configs/income.json        # every declared source has a key
ohlryn download --config configs/income.json      # bars, corporate actions, macro
ohlryn backtest --config configs/income.json
```

- `download --config`는 모두 받아 확인한 뒤에야 씁니다. 하나라도 실패하면 아무것도 쓰지
  않고 `2`로 끝나므로, 전략의 입력이 반쯤만 갱신되는 일이 없습니다.
- run manifest의 `input_sources`에 행마다 어느 원천에서 왔는지와 읽은 파일의 digest가
  남습니다([실행 기록](data.md#실행-기록)).
- 이 config로 만든 봇은 reference 갱신 때 환경 파일의 키로 같은 입력을 갱신합니다.

`data.sources`가 없는 config는 이전 `stocks/us/...` 파일을 예전과 똑같이 읽습니다. 기존
data root를 출처 층으로 옮기려면 [기존 데이터에서 옮기기](data.md#기존-데이터에서-옮기기)를 보세요.
