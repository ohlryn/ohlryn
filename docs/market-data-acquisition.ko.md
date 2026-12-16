---
title: "데이터 수집 규칙"
section: "설정과 데이터 규격"
purpose: "원천별 수집 범위와 누락 구간 처리 방식을 확인합니다."
---

# 시장 데이터 수집 계약

`ohlryn.acquisition`은 공개 거래소 소스 — Binance, Bybit, OKX, Hyperliquid —
에서 캔들과 파생 시리즈를 받아와, 백테스트 로더가 이미 읽는 그 레이아웃에 씁니다. 전송,
소스 포맷, 그리고 무엇을 저장해도 안전한지에 대한 판단을 소유합니다. 캔들 값
또는 시리즈 값 계약도, 저장 레이아웃도, 어떤 자격증명도 소유하지 않습니다. 이 패키지가 쓰는
모든 것은 [시장 데이터 계약](market-data.md)의 canonical 검증을 거치며, 어디에
쓰는지는 여기서 다시 진술하지 않고 `resolve_data_file` 또는
`resolve_series_file`이 답합니다.

공개 HTTP 클라이언트는 Ohlryn 기본 설치에 포함됩니다.

```bash
uv sync
ohlryn download --pair BTC/USDT:USDT --timeframe 1h --start 2024-01-01 --data ./data
ohlryn download --source okx --pair BTC/USDT:USDT --timeframe 1d --start 2024-01-01
```

`--source`는 어느 거래소에서 읽을지, 그리고 `--venue`가 달리 말하지 않는 한
런이 자기 exchange로 선언할 디렉터리를 지정합니다.

`ohlryn.acquisition`을 import하는 것만으로는 HTTP 클라이언트를 로드하지 않습니다 —
URL 계획, 아카이브 디코딩, 프레임 검증은 순수합니다 — 네트워크에 닿는 모듈이
설치가 불완전하면 의존성 이름과 복구 안내를 담아 `AcquisitionDependencyError`를 냅니다.
`doctor`는 이것을 검사하지 않는데, 로컬 캔들만 읽는 런에는 결코 필요하지 않기
때문입니다.

모든 거래소 소스는 공개된 비인증 엔드포인트를 쓰고 API 키를 읽지 않습니다. 예외는
미국 주식 벤더([아래](#미국-주식은-키가-필요한-벤더에서-온다))와 FRED입니다. FRED는
시장 데이터가 아니라 발표된 매크로 시리즈의 소스입니다
([아래](#발표된-매크로-시리즈는-모든-venue-밖에서-온다)).

## 미국 주식은 키가 필요한 벤더에서 온다

미국 주식 이력은 [저장 계약](guide/data.md#출처별-저장과-하나로-합친-읽기)에 따라
원천 자신의 층에 씁니다. 원가격 일봉은 `eodhd/us/1d/SPY.parquet`, 기업행동은
`eodhd/us/splits/`와 `eodhd/us/dividends/`입니다. 한 벤더가 쓰는 파일은 다른
원천의 파일을 건드리지 않습니다. 키 발급·플랜 제약·사용 순서는
[데이터 원천](guide/data-sources.md) 가이드에 있습니다.

```bash
ohlryn download --source eodhd --pair SPY AAPL --data ./data
ohlryn download --source eodhd --pair SPY --full --data ./data
```

**키 이름은 정해져 있습니다.** 키가 필요한 원천은 변수 하나씩을 읽습니다.
`EODHD_API_KEY`, `MASSIVE_API_KEY`, `FRED_API_KEY`이며, 서버에서 봇 환경 파일이 쓰는
이름과 같습니다. 그래서 설정에 비밀값의 이름을 적을 필요가 없습니다. 값은 환경변수에서
먼저 찾고, 없으면 `$XDG_CONFIG_HOME/ohlryn/.env`(기본 `~/.config/ohlryn/.env`,
`KEY=VALUE` 줄)에서 찾습니다. 이 파일은 소유자만 읽을 수 있어야 하며(`chmod 600`),
아니면 거부합니다. 키는 query parameter로 보내므로 전송 계층이 오류에 적는 URL에 들어가지
않습니다. 오류는 변수 이름과 찾아본 파일만 말하고 값은 말하지 않습니다.

**봉은 이어 붙이고, 기업행동은 버전으로 쌓습니다.** 갱신은 저장된 마지막 다섯 세션과
그 뒤를 다시 받습니다. 그 세션들은 벤더의 답으로 바꾸고, 값이 바뀐 세션은 모두
보고합니다. `--full`은 전체 이력을 받아 그것을 이력으로 삼습니다. 분할과 배당은 매번
전체를 받습니다. 요청이 하나씩이고, 오래된 사건의 정정을 볼 수 있는 유일한 방법입니다.
최신 저장 버전과 다르게 말한 사건은 관측 시각과 함께 새 버전이 되며, 지우는 것은
없습니다.

**조정가는 다시 계산해 대조합니다.** `adjusted_close`는 분할·배당에서 다시 계산한 값으로
쓰고, 벤더가 답한 모든 봉에서 EODHD 자신의 조정 종가와 대조합니다. 소수 넷째 자리
반올림을 뺀 차이는 최대 0.05%까지 허용하고, 벤더가 999999.9999로 잘라 둔 행은 뺍니다.
차이가 더 크면 분할이나 배당이 빠졌거나 틀린 것이므로 그 종목은 아무것도 쓰지 않습니다.
종목마다 세 파일을 먼저 모두 만든 뒤에야 제자리로 옮깁니다.

**말한 그대로 두는 것.** 가격은 거래된 그대로입니다. EODHD는 거래량을 이후 분할로 이미
환산해 주며, 그대로 둡니다. 배당 금액은 `unadjustedValue`, 즉 그때 주당 지급액을
씁니다. 금액이 없는 배당은 빼고 보고합니다. 한 가격에 거래량이 0인 봉은 보고만 하고
고치지 않습니다.

모든 종목을 썼으면 `0`, 일부만 썼으면 `1`, 하나도 못 썼으면 `2`로 끝납니다. 실패한
종목의 저장된 층은 그대로 남습니다.

**Massive는 기업행동을 주고, 요청하면 봉도 줍니다.** `--source massive`는
`massive/us/dividends/`와 `massive/us/splits/`를 씁니다. 매번 `next_url`을 따라 전체를
받습니다. `cash_amount`는 그때 주당 지급액이며 이후 분할로 환산되지 않은 값입니다.
`distribution_type`은 종류로 남깁니다. `recurring`은 `regular`로 적고, `special`·
`supplemental`·`irregular`·`unknown`(종류가 비어 있을 때 포함)은 말한 그대로 둡니다.
Massive는 같은 지급의 종류를 바꿔 말하기도 합니다. 그러면 옛 종류는 철회되고 새 종류가
남습니다. 한 응답이 같은 날짜에 같은 금액을 두 종류로 말하면 거부합니다. 분할에는 역분할과
주식배당도 들어갑니다. 두 엔드포인트가 모두 아무것도 답하지 않은 종목은 티커 참조로 확인합니다.
그래서 Massive가 모르는 종목은, 한 번도 배당하지 않은 종목으로 기록되지 않고 거부됩니다.

`--timeframe`을 주면 원가격 봉도 `massive/us/{timeframe}/SYM.parquet`에 씁니다. 분·시간·일
단위 timeframe(`1d`, `1h`, `15m`, `1m` 등)을 모두 받습니다.

- 일봉은 세션의 UTC 자정으로 찍습니다. Massive는 뉴욕 자정으로 찍습니다. 일봉에는 원장에서
  다시 계산한 `adjusted_close`가 들어가며, 그 값을 Massive 자신의 조정 종가와 대조합니다.
  Massive의 조정은 분할만 반영하므로 계수의 분할 부분을 대조합니다. 어긋나면 그 종목은 쓰지
  않습니다.
- 그보다 짧은 봉은 열린 UTC 시각으로 찍고, 장 전·장 후 거래를 포함합니다. 주식 실행은 거래소
  달력으로 읽으므로 정규장만 남습니다. 조정은 같은 날짜의 일봉 계수를 씁니다. 그래서 분봉을
  읽는 실행에는 일봉도 필요하며, `download --config`가 함께 계획합니다.
- 마감된 봉만 저장합니다. 일봉은 마지막으로 마감된 세션까지, 짧은 봉은 형성 중인 구간을
  빼고 씁니다. 갱신은 저장된 마지막 다섯 세션부터 다시 받고, 분봉 이력은 요청 한 번이 담을 수
  있는 구간으로 나눠 받습니다.
- 플랜마다 이력이 제한됩니다(무료 플랜 2년). 그보다 이전을 요청하면 Massive가 거부하며, 더 늦은
  `--start`를 주라고 안내합니다.

요청은 무료 플랜의 분당 5회를 지키므로, 긴 분봉 이력은 시간이 걸립니다.

```bash
ohlryn download --source massive --pair SPY --data ./data
ohlryn download --source massive --pair SPY --timeframe 1d 1m --start 2024-10-16 --data ./data
```

## 발표된 매크로 시리즈는 모든 venue 밖에서 온다

금리 스프레드에는 pair 도 exchange 도 없으므로 시장 시리즈가 쓰이는 곳에 쓰지
않습니다. 갱신은 원천 자신의 디렉터리인
`data/<source>/macro/<CODE>-<cadence>.parquet`(`fred/macro/UNRATE-1mo.parquet`)에 쓰고,
reader도 그곳을 먼저 봅니다. `resolve_macro_series_file`이 답하는 이전 경로
`data/macro/<SOURCE>_<CODE>-<cadence>.feather`는 원천 디렉터리에 파일이 없을 때 계속
읽으며, 갱신이 그 내용을 새 파일로 이어 씁니다. 둘 다 `resolve_series_file`의 모드가
아니라 형제입니다. 그래서 어느 해석기도 "어떤 종류의 시리즈를 받았는가"를 먼저 묻지 않아도
되고, 시장 레이아웃은 이전과 완전히 같은 코드로 도달합니다.

```bash
ohlryn download --source fred --pair unemployment T10Y2Y ECBASSETSW \
  --start 2000-01-01 --data ./data
```

**cadence 는 라벨입니다.** 파일 이름을 짓고 소스가 자신을 어떻게 설명하는지
말할 뿐, 아무것도 그것으로 계산하지 않습니다. 그래서 `1mo`가 존재할 수 있습니다
— 한 달은 고정 길이가 아니고, 시장 시리즈에 적용되는 간격 규칙은 주말을
건너뛴다는 이유로 발표 달력을 거부할 것입니다.

**시리즈는 두 값이 아니라 한 값입니다.** `MacroSeries`가 코드와 cadence 를
묶습니다. 페어가 자기 시장을 진술하는 것과 같은 이유입니다 — 둘은 독립된
사실이 아니고, 월간 시리즈가 일간 라벨로 철되면 하류의 누구도 의심할 수 없는
다른 시리즈로 읽힙니다.

그런데 보통은 아무도 cadence 를 적지 않습니다. `FRED_SERIES`가 이 엔진이
이름 짓는 소수에 답하고 — `T10Y2Y`, `T10Y3M`, `UNRATE`, 각각 호출자들이 쓰던
읽기 쉬운 이름으로도 — 못 박을 이유가 있는 호출자에게는 명시적
`CODE:CADENCE`가 답하며, 나머지 전부는 FRED 에 묻습니다. 이미 답을 진술하고
있으니까요. FRED 가 시리즈에 붙이는 일곱 빈도는 cadence `1d`, `1w`, `2w`,
`1mo`, `1q`, `6mo`, `1y` 로 대응하며, 일곱 전부 문서가 아니라 실제 시리즈로
2026-09-20 에 확인했습니다(문서는 이 값들을 열거하지 않습니다). 변종
문구 — "Weekly, Ending Thursday", "Monthly, End of Period" — 는 라벨에
들어오지 않습니다. 라벨은 파일을 식별할 뿐 행이 무슨 요일에 앉는지 약속하지
않습니다.

그래서 등록부는 gate 도 아니고 cadence 의 출처도 아닙니다. FRED 가 모르는
읽기 쉬운 이름을 위한 편의일 뿐이며, 아무도 적지 않는 cadence 는 옆에 있는
코드와 어긋날 수 없습니다.

**행은 공개된 날을 함께 들고 있습니다.** 시장 시리즈는 "언제 알 수 있었나"를
타임스탬프에서 답합니다 — interval 행은 구간이 닫힐 때, funding 은 자기 시각에.
1월로 찍히고 2월에 발표되며 그 지연이 상수가 아닌 수치에는 둘 다 통하지
않습니다 — `UNRATE`의 발표 지연은 중앙값 34일, 최대 80일입니다. 그래서
`released_date`가 required 컬럼이고, `visible_through`가 인덱스 대신 그것을
읽으며, `fingerprint`가 그것을 덮습니다: 숫자가 언제 공개됐는지만 다른 두 런은
서로 다른 입력을 읽은 것입니다.

**행은 발표일이 시작될 때가 아니라 끝날 때 공개됩니다.** 소스는 발표에 날짜를
붙이지 시각을 붙이지 않습니다. BLS 는 뉴욕 08:30 에 찍으므로 2월 2일로 찍힌
행은 그날 대략 13:30 UTC 가 되어야 공개되고, 00:00 에 들여보내면 시계가
intraday 인 런에 아직 발표되지 않은 숫자를 13시간 반 동안 쥐여 줍니다. 날이
닫히기를 기다리면 당일 발표 시리즈에서 최대 하루의 신선도를 잃지만 결코 이르지
않습니다.

**realtime 창은 달력이 아니라 ALFRED 의 것입니다.** 발표일은 `output_type=4`
(Initial Release Only)에서 오는데, 이것은 **요청한 realtime 기간 안에서의**
최초 vintage 를 답합니다. 그 기간을 어떻게 고르는지는 두 거절이 결정하며 둘 다
2026-09-19 실측입니다.

- ALFRED 커버리지 밖의 기간은 그대로 거절됩니다. `T10Y2Y`는 관측이 1976년부터
  있지만 vintage 는 2014-01-27부터라서, 1976년을 물으면 "the series does not
  exist in ALFRED"가 돌아옵니다.
- vintage 2000개를 넘는 기간은 너무 넓다고 거절되는데 `T10Y2Y`는 3124개입니다.

그래서 `fred/series/vintagedates`를 먼저 읽고 그 목록에서 기간을 잘라내며,
상한보다 충분히 작게 나눕니다. 조각들은 겹치지 않고 역사를 분할합니다 — 어떤
관측의 초판보다 늦게 시작하는 기간으로 물으면 FRED 는 더 늦은 vintage 를 초판
이라고 답하는 대신 그 관측을 **빼버립니다.** 그래서 각 관측은 자기 진짜 발표일을
들고 정확히 한 조각에만 나타납니다. ALFRED 가 버전을 남긴 적 없는 시리즈는
거절하지 않고 전부 증언되지 않은 것으로 읽습니다.

**대부분의 행은 하한만 진술합니다.** ALFRED 는 FRED 가 발행하는 것보다 적게
버전을 남기고, 차이가 작지 않습니다. 이 엔진이 향했던 13개 시리즈 중 12개가
첫 vintage 보다 오래된 관측을 갖고 있습니다 — `MMMFFAQ027S` 는 68년,
`ECBASSETSW` 는 21년, `T10Y2Y` 는 38년. 발표일이 증언된 것만 남기면 모든
시리즈의 역사 대부분을 버리게 되므로, 값은 남기고 차이를 기록합니다. 증언된
행은 그 수치가 발표된 날을 들고 있습니다. 증언되지 않은 행은 자기 관측일을
드는데, 이는 측정이 아니라 진짜 하한이며 `release_attested` 가 false 입니다.

그 행은 두 번 약합니다. 발표일이 하한이고, 값이 처음 발표된 판이 아니라 현재
vintage 입니다. 그래서 `visible_through` 는 호출자가 요구하지 않는 한 증언되지
않은 행을 내주지 않고, `fingerprint` 가 그 플래그를 덮습니다 — 거기에 기댄 런은
자기 영수증에 그렇게 적습니다. 발표로 판단하지 않는 소비자, 예컨대 긴 z-score
를 만드는 피드는 요구하며, 받은 것에도 하한은 그대로 적용됩니다.

그래서 한 시리즈를 받는 데 읽기가 둘 필요합니다. ALFRED 창에 대한
`output_type=4` 가 증언된 행을 주고, 일반 읽기가 현재 vintage 의 전체 역사를
줍니다. 일반 읽기는 모든 행에 조회한 날을 찍는데 그것은 버립니다 — 발표일로
읽으면 전체 역사가 오늘 아침 공개됐다고 말하게 되고, 그것은 모든 형태 검사를
통과하면서 그보다 이른 as-of 읽기를 전부 빈 값으로 만듭니다.

**키는 credential 입니다.** 키가 필요한 다른 원천과 같이
([위](#미국-주식은-키가-필요한-벤더에서-온다)) 정해진 이름 `FRED_API_KEY`로 읽습니다.
그래서 명령줄에서 지정한 시리즈, 전략이 선언한 시리즈, 봇의 reference 갱신이 지키는
시리즈가 모두 같은 키를 찾습니다. 키 자체를 받는 플래그는 없습니다 — `argv`의 비밀은
그 기계의 모든 process listing 에 남습니다. 키는 URL 이 아니라 요청 파라미터로 가므로,
전송 계층이 내는 에러에 들어가지 않습니다.

**직접 지정하든 선언하든 같은 갱신입니다.** `--source fred`는 `--pair`로 지정한
시리즈를, `download --config`가 전략이 선언한 시리즈를 갱신하는 것과 같은 경로로
갱신합니다. 모든 시리즈를 받아 합친 뒤에야 쓰고, 하나라도 실패하면 아무것도 쓰지
않습니다. 갱신은 저장된 가장 최근 관측부터 다시 받습니다. `--full`은 저장된 이력보다
이른 `--start`를 따르고, `--start`가 없으면 전체 이력을 요청합니다.

**개정이 이기고, gap 은 추론하지 않습니다.** 재진술된 관측은 같은 date 와 더
늦은 released_date 로 도착해 저장된 행을 대체합니다 — 두 컬럼이 함께.
간격으로부터 부족분을 보고하는 것은 아무것도 없습니다. 주말, 공휴일, 불규칙한
개정 일정 때문에 발표 달력은 본래 불규칙하고, 소스가 `.`으로 적는 관측은
채우는 대신 빼놓습니다.

## 페어가 시장을 진술한다

`BTC/USDT`는 spot이고 `BTC/USDT:USDT`는 USD 마진 선물입니다. 페어와 어긋날 수
있는 두 번째 `market_type` 인자는 없습니다. 이것은 두 값을 따로 받던 이관 대상
구현과의 divergence입니다. COIN-M 정산은 USD 마진으로 읽는 대신 거부합니다.

timeframe은 canonical Ohlryn 표기이며, Binance가 발행하는 interval로
번역됩니다. `60m`과 `1h`는 같은 길이라 둘 다 `1h`를 요청하고, `7d`는 `1w`를
요청합니다. Binance가 발행하지 않는 길이는 사용 가능한 목록과 함께 거부됩니다.

## 소스 둘, 시리즈 하나

`data.binance.vision`은 월 단위·일 단위 zip CSV를 발행하며 전체 이력을 싸게
담습니다. 한 달이 통째로 들어가는 곳은 월 파일을, 가장자리는 일 파일을 씁니다.
klines REST 엔드포인트(`api.binance.com/api/v3/klines`,
`fapi.binance.com/fapi/v1/klines`)는 아카이브가 아직 발행하지 않은 최근 며칠을
담당하고, 저장된 두 캔들 사이에 빠진 구간에 대해 다시 질의됩니다.

REST 단계는 계획이 추측한 경계가 아니라 **아카이브가 실제로 전달한 마지막
open time**에서 재개하므로, 벌크 파일이 이미 담은 것을 다시 받지 않습니다.
따라서 아카이브의 발행 지연은 벌크 계획이 어디까지 묻는지만 결정합니다. 그것을
틀리게 추측해도 비용은 캔들이 아니라 요청입니다 — 계획보다 적게 전달한
아카이브는 REST 시작점을 앞당길 뿐이고, 전달한 것 안의 구멍은 gap 단계가
메웁니다.

같은 다운로드를 반복하면 마지막으로 저장된 캔들에서 재개합니다. 저장된 무엇보다
더 과거로 닿는 요청은 자기 시작점에서 이행되므로, 백필이 실제로 백필합니다.
겹치는 부분은 다시 받아 병합으로 지워집니다.

## 소스 증거에 근거한 availability

종목은 요청 구간보다 늦게 생겼을 수 있습니다. Ohlryn은 venue의 공개 instrument
endpoint가 launch boundary를 직접 진술할 때만 그 상장 전 prefix를 제외합니다.
venue adapter는 자기 필드를 venue-neutral `AvailabilityBoundary`로 바꾸며, 공용
pipeline은 venue payload를 보지 않습니다. `CandleAcquisitionResult.availability`와
`SeriesAcquisitionResult.availability`가 그 증거를 호출자에게 돌려줍니다.

| venue / 시장 | 공개 증거 | 증거 부재 시 동작 |
| --- | --- | --- |
| Binance USDⓈ-M | [`exchangeInfo.onboardDate`](https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Exchange-Information) | fail-closed |
| Binance spot | `exchangeInfo`에 listing timestamp 없음 | fail-closed |
| Bybit linear | [`instruments-info.launchTime`](https://bybit-exchange.github.io/docs/v5/market/instrument) | fail-closed |
| Bybit spot | 공개 spot 응답에 `launchTime` 없음 | fail-closed |
| OKX spot / swap | [`public/instruments.listTime`](https://www.okx.com/docs-v5/en/#public-data-rest-api-get-instruments) | fail-closed |
| Hyperliquid | 공개 `meta` 계약에 listing timestamp 없음 | fail-closed |

증거가 있으면 candle과 funding의 요청·resume은
`max(requested_start, available_from)`에서 시작하고 candle completeness도 같은
source-available window에서 판단합니다. boundary 전 prefix는 면제됩니다. 소스가 그
window에 정상 응답하고 boundary보다 늦은 마감 candle을 하나 이상 제공하면, 관측된 빈
prefix는 `CandleAcquisitionResult.leading_shortfall`로 보존합니다. 이는 경고 evidence이며
그 밖에 완전한 candle acquisition을 incomplete로 만들지 않습니다. 첫 제공 candle이 관측된
데이터 시작 경계가 되므로 caller가 `remaining_gaps` tuple 위치로 이 판정을 추론하지 않습니다.

이 관측도 fail-closed입니다. REST-only 소스는 요청 window에 정상 응답해야 합니다.
bulk-backed 소스는 뒤쪽 archive anchor와 leading range 재질의 성공도 필요합니다. 빈 candle
응답에는 첫 제공 candle이 없으므로 계속 incomplete입니다. 이 증거가 없는 retention floor,
HTTP 또는 metadata failure, unavailable source segment, 첫 candle 뒤 gap도 계속
incomplete입니다. availability 증거가 없거나 malformed이거나 endpoint에 닿지 못하면
boundary를 제공하지 않고 원래 leading gap을 `remaining_gaps`에 보존합니다. 빈 시장 성공으로
바꾸지 않습니다.

첫 수신 candle은 listing evidence로 쓰지 않습니다. `availability`가 source-published launch
boundary를 별도로 계속 보존합니다. Funding의 기존 event 계약도 유지합니다. boundary는 상장
전 fetch를 막지만 `8h` 파일명이 고정 정산 cadence나 관측 이벤트 사이 gap을 발명하지는 않습니다.

Binance USDⓈ-M archive가 boundary보다 늦게 시작할 때는 source-specific 보정을 하나
더 적용합니다. 뒤쪽에서 정상 decode된 archive frame이 시리즈를 anchor하면 Ohlryn은
문서화된
[`/fapi/v1/klines`](https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Kline-Candlestick-Data)
endpoint에 leading range 전체를 다시 묻습니다. 돌아온 candle은 병합하고, 성공한
응답 범위 안에서 끝까지 비어 있는 prefix만 source-confirmed empty prefix로
`leading_shortfall`에 보존합니다. 첫 stored candle만으로는 이 구간을 닫지 않습니다. archive anchor,
유효한 availability boundary, 성공한 REST 응답 중 하나라도 없으면 leading
shortfall은 incomplete로 남습니다. interior gap과 실패한 archive segment의 판정도
바뀌지 않습니다.

## 파생 시리즈도 일급 파일이다

수집 라이브러리는 funding·open interest·taker volume의 읽기/쓰기 비대칭도
닫습니다. 공개 진입점과 소스는 다음과 같습니다.

| 시리즈 | Binance | Bybit | OKX | Hyperliquid |
| --- | --- | --- | --- | --- |
| funding | 월 `fundingRate` 아카이브 + `/fapi/v1/fundingRate` | `/v5/market/funding/history` | `/api/v5/public/funding-rate-history` | 여기서는 미발행 |
| open interest | 일 `metrics` 아카이브 + 최근 `/futures/data/openInterestHist` 꼬리 | — | — | — |
| taker volume | kline 아카이브 + `/fapi/v1/klines`, base·quote taker-buy 합계 보존 | — | — | — |

`download_binance_open_interest`와 `download_binance_taker_volume`은 시리즈
timeframe을 받습니다. `download_binance_funding_rate`,
`download_bybit_funding_rate`, `download_okx_funding_rate`는 관측된 funding
이벤트를 씁니다. 이들은 라이브러리 진입점입니다. `ohlryn download`의 시리즈 CLI
표면은 별도 변경이며 여기서 지원한다고 주장하지 않습니다.

다섯 writer 모두 리더가 이미 `{venue}/futures/` 아래에서 푸는 경로를 따릅니다:
`{instrument}-{timeframe}-oi`, `{instrument}-{timeframe}-taker_volume`,
`{instrument}-8h-funding_rate`. 파일은 feather이고 타임스탬프는 aware UTC입니다.
소스가 실제로 주는 동반 값 — open-interest value, 전체 base volume,
taker-buy quote volume — 도 파일에 남습니다. 이 변경은 manifest 증언을 만들지
않습니다. 후속 fingerprint 계약이 식별할 안정된 경로와 canonical 내용만 남깁니다.
legacy 파일에 동반 column이 없으면 새로 받은 값으로 과거를 지어내지 않습니다.
그 optional field의 과거 행은 null로 남습니다.

`SeriesAcquisitionResult`는 캔들 결과와 같은 증거 구분을 담습니다. 실패한 소스
구간은 `unavailable_segments`, 고정 간격 관측의 실제 마감 누락 구간은
`remaining_gaps`에 있고, 어느 쪽도 숫자로 렌더되지 않습니다. 소스가 정상적으로
답했지만 관측이 없으면 0행 feather 파일을 의도적으로 발행합니다. 그래서
"시리즈는 있고 이 구간에는 정산/마감 관측이 없음"과 "파일이 없음"이 갈립니다.
실패한 소스나 마감 구간 gap은 새 0행 파일을 만들지 않습니다. 같은 바이트를 쓰면
나중 reader가 실패를 정상적인 빈 답으로 오인하기 때문입니다.

OI와 taker volume은 interval 시리즈입니다. `date + timeframe <= as_of`일 때만
행을 저장하고, 빠진 내부 구간은 보간·이월하지 않고 보고합니다. Funding은 정산
이벤트 시리즈라 `fundingTime <= as_of`에 확정됩니다. Bybit는 심볼마다 정산 주기가
다를 수 있다고 하고, OKX는 변동성 큰 계약이 8시간에서 6·4·2·1시간으로 바뀔 수
있다고 합니다. 기존 reader 경로 이름은 여전히 `8h`지만 수집은 그 표기를 gap
규칙으로 쓰지 않습니다. 16시간 떨어진 정산 둘은 발행된 이벤트 둘이지, 사이에
지어낸 누락 이벤트가 아닙니다.

Binance REST open-interest 통계는 timestamp를 **period end**로 붙이지만 canonical
reader는 interval open time을 씁니다. 수집기는 검증·저장 전에 요청 period를
빼서 변환합니다. 그러지 않으면 같은 관측이 한 interval 늦게 보입니다. 어떤
pagination cursor든 전진하지 않으면 부분 성공이 아니라 소스 실패입니다. 문서에
없는 archive는 반대로 `create_time`이 interval open입니다. 2026-08-08 동시점
capture에서 archive `00:00` 값과 REST `00:05` 값이 정확히 같음을 고정했으므로,
두 소스는 같은 canonical slot으로 normalize·dedupe됩니다.

이관원의 필드 하나는 승계하지 않았습니다. 현재 OKX 계약에서 `fundingRate`는
예측값이고 `realizedRate`가 실제 정산값입니다. writer는 `realizedRate`를 저장하며
그 필드가 없으면 fail-closed합니다. 예측값을 저장하면 실제로 정산되지 않은
숫자를 백테스트가 물리게 됩니다. 이 엔드포인트는 최대 3개월 이력을 반환하므로,
그보다 오래된 요청 prefix는 빈 시장으로 답하지 않고 소스 부재로 이름 붙입니다.
기존 row-only 파일에는 아직 소스 coverage provenance가 없으므로 과거 행은
보존하되 보수적인 incomplete 판정을 조용히 지우지는 않습니다. 그 증거 경계는
후속 manifest 증언 변경이 소유합니다.

Binance public-data README는 kline 컬럼과 checksum을 문서화하지만 `fundingRate`와
`metrics` CSV 테이블은 문서화하지 않습니다. 그래서 2026-08-10 라이브 헤더·행과
REST 응답 세 형태를 포착했습니다. 가정 대신 fixture로 고정했고, 모든 아카이브는
여전히 행을 쓰기 전에 발행 checksum을 통과합니다.

## execution metadata snapshot은 관측이지, 시작일 있는 규칙이 아니다

이 절은 위의 source-published launch field와 별개입니다. 거래소는 주문이 지켜야 할
가격·수량 increment를 공개합니다. 그것은 사용자가
config에 옮겨 적을 선택지가 아니라 venue에 관한 사실이므로, `ohlryn download`가
이미 쓰고 있는 캔들 옆에 함께 기록합니다. 페어당 파일 하나입니다 — increment는
timeframe이 아니라 종목에 속하기 때문입니다.

```text
{venue}/{instrument}-instrument.jsonl
{venue}/futures/{instrument}-instrument.jsonl
```

프레임이 아니라 줄 단위 JSON입니다. venue마다 공개하는 것이 다르고, venue 자신의
entry를 읽은 값 옆에 원문 그대로 보존하며, 이 파일은 무엇이 주장됐는지 사람이
확인하라고 있는 파일이기 때문입니다.

각 줄은 식별된 종목, 관측 시각, 그리고 여섯 값을 기록합니다 — 가격 increment,
수량 increment, 최소 수량, 최소 주문 금액, settlement 통화, contract multiplier.
**값은 거래소가 발행한 decimal 문자열 그대로 저장합니다.** `0.00001`은 float으로
정확히 표현되지 않고 아직 숫자를 필요로 하는 소비자도 없으므로, 여기서 반올림하면
나중에 quantization이 신뢰해야 할 기록에 오차를 미리 구워 넣는 일밖에 되지
않습니다. `float`이 아니라 `Decimal`로 파싱하십시오.

**venue가 발행하지 않는 값은 부재로 남습니다.** contract multiplier에 `1`을,
최소값에 `0`을 채우면 거래소가 그렇게 선언한 것과 구별되지 않습니다. 부재 필드는
저마다 `unavailable_fields`에 부재 사유를 적으므로, "이 venue는 발행하지 않는다"와
"아무도 조회하지 않았다"가 계속 다른 답으로 남습니다.

**이 변경은 수집하고 증언할 뿐, 적용하지 않습니다.** 백테스트는 이 파일들을 읽지
않고, 어떤 주문도 이 값으로 quantize되지 않으며, 기존 캔들·funding·open
interest·taker 파일의 경로도 바이트도 변하지 않습니다. increment를 sizing이나
체결에 적용하는 것은 먼저 답해야 할 질문이 따로 있는 별개의 계약이고, 그것이 다음
차례입니다.

### `observed_at`은 `effective_from`이 아니다

snapshot은 *우리가* 이 내용을 처음 본 시각을 말합니다. 그것은 규칙의 시작을 한쪽
방향으로만 한정하고 반대쪽에 대해서는 아무 말도 하지 않으므로, 오늘 찍은
snapshot을 작년 캔들에 적용할 수 없습니다. 저장 방식 자체가 그 사실을 문장이
아니라 구조로 유지합니다.

- **파일은 요청이 아니라 내용의 함수입니다.** 바뀌지 않은 종목을 다시 관측하면
  아무것도 쓰지 않습니다 — 같은 바이트, 같은 수정 시각입니다. 재관측은 여전히 런이
  아는 사실이며, 같은 내용을 더 새로운 timestamp로 다시 쓰는 대신
  `InstrumentAcquisitionResult`가 전달합니다.
- **파일은 append-only입니다.** 규칙이 바뀌면 줄을 덧붙이고 이전 관측을 그대로
  둡니다. 덮어쓰면 규칙이 달랐다는 유일한 증거가 사라지기 때문입니다. 바뀌었다가
  되돌아온 규칙은 세 번 기록됩니다 — 그것은 관측 세 건이고, 합치면 규칙이 움직인
  적 없다고 주장하는 셈입니다.

두 digest가 그 역할을 갈라 둡니다. `fingerprint`는 식별된 종목과 여섯 값을 덮고,
줄을 덧붙일지 결정하는 **유일한** 기준입니다 — 부재 사유는 거래소의 진술이 아니라
우리 산문이고, 이 snapshot이 모델링하지 않는 거래소 필드는 이 파일이 주장하는
내용이 아닙니다. `payload_fingerprint`는 venue의 entry 원문을 덮는 **증거**로,
기록된 값이 어느 응답에서 나왔는지 말합니다. 그래서 Bybit이 리스크 상한을 옮기면
둘째만 바뀌고 첫째는 그대로이며, 기록된 줄은 자기 값이 나온 응답을 계속
가리킵니다.

파일을 다시 읽을 때 둘 다 재계산하고, 어느 쪽과도 맞지 않는 줄은 거래소가 한 말로
읽히지 않고 거부됩니다. 무엇이 덮이는지는 정확히 말해 둡니다 — 식별된 종목, 여섯
값, venue의 entry입니다. `observed_at`과 부재 사유는 **덮지 않습니다.** 둘은 런이
일어났다는 이유로, 또는 우리가 문장을 고쳤다는 이유로 관측이 덧붙지 않도록 일부러
`fingerprint` 밖에 두었고, 그 대가로 어느 쪽도 증명되지 않습니다. 이 digest들은
손상되거나 손으로 고친 줄을 잡을 뿐, 파일을 편집할 수 있는 사람에 대한 변조
증거는 아닙니다 — 그 사람은 우리만큼 쉽게 digest도 다시 계산할 수 있습니다.

### 네 시장은 모든 필드에서 어긋난다

2026-08-13 라이브 엔드포인트 실측입니다. 여기 있는 차이는 전부 예외가 아니라
`None`으로 조용히 실패합니다.

| | Binance spot | Binance USDⓈ-M | Bybit spot | Bybit linear |
| --- | --- | --- | --- | --- |
| 엔드포인트 | `/api/v3/exchangeInfo` | `/fapi/v1/exchangeInfo` | `/v5/market/instruments-info` | 같은 곳, `category=linear` |
| `symbol` 반영 | 함 | **안 함 — 865개 전량 1.07 MB로 답함** | 함 | 함 |
| 가격 increment | `PRICE_FILTER.tickSize` | `PRICE_FILTER.tickSize` | `priceFilter.tickSize` | `priceFilter.tickSize` |
| 수량 increment | `LOT_SIZE.stepSize` | `LOT_SIZE.stepSize` | **`lotSizeFilter.basePrecision`** | `lotSizeFilter.qtyStep` |
| 최소 수량 | `LOT_SIZE.minQty` | `LOT_SIZE.minQty` | `lotSizeFilter.minOrderQty` | `lotSizeFilter.minOrderQty` |
| 최소 주문 금액 | **`NOTIONAL.minNotional`** | **`MIN_NOTIONAL.notional`** | `lotSizeFilter.minOrderAmt` | `lotSizeFilter.minNotionalValue` |
| settlement 통화 | 발행 안 함 | `marginAsset` | 발행 안 함 | `settleCoin` |
| contract multiplier | 발행 안 함 | 발행 안 함 | 발행 안 함 | 발행 안 함 |

셋은 온전히 말해 둘 필요가 있습니다.

**Binance는 자기 두 시장에서 최소 주문 금액을 서로 다르게 씁니다.** spot은
`NOTIONAL` filter에 `minNotional`을, USDⓈ-M은 `MIN_NOTIONAL` filter에 `notional`을
담습니다. 한쪽 표기로 양쪽을 읽으면 반대쪽 값이 사라지고, 그 결과는 최소값을 아예
발행하지 않는 venue와 구별되지 않습니다. spot의 구형 `MIN_NOTIONAL` filter도 여전히
문서에 있고 여전히 읽습니다.

**precision은 increment가 아닙니다.** 공식 USDⓈ-M 문서는 `pricePrecision`에 대해
"please do not use it as tickSize"라고 못박습니다. 포착본이 그 이유를 보여줍니다 —
선언된 소수 두 자리 대 `0.10` tick. filter만 읽습니다.

**Bybit spot은 step을 아예 발행하지 않습니다.** 수량 increment는 `basePrecision`,
최소 주문 금액은 `minOrderAmt`이고, linear는 `qtyStep`과 `minNotionalValue`입니다.
두 spot 시장 모두 settlement 통화를 발행하지 않고, 넷 중 어느 것도 contract
multiplier를 발행하지 않으므로 그 필드는 채우지 않고 부재로 이름 붙여 남깁니다.
그리고 그 자리는 실제로 multiplier가 있는 시장 — 옵션, 가격 구간 tick을 쓰는 주식 —
이 봉투를 새로 만들지 않고 값을 넣을 자리이기도 합니다.

### 무엇을 묻고, 실패하면 어떻게 되는가

USDⓈ-M 응답은 런당 **한 번** 가져와 모든 선물 페어가 공유합니다. 페어마다 다시
묻는 것은 아무 이득 없이 1 MB를 쓰는 일이기 때문입니다. spot과 Bybit은 이름으로
묻습니다. 그래야 목록에 없는 심볼 하나가 전체를 거부하지 못합니다 — 잘못된 심볼이
하나 섞인 `symbols=[...]` 묶음 요청은 전체에 HTTP 400으로 답합니다.

실패한 관측은 결코 파일이 되지 않습니다. 닿지 않는 엔드포인트, 200 본문 안에 담겨
온 거부, 응답에 없는 심볼, `retCode: 0`과 빈 목록으로 답하는 상장폐지 심볼, 빠진
`PRICE_FILTER`, 양수가 아닌 increment — 모두 아무것도 쓰지 않고
`InstrumentAcquisitionResult.unavailable_reason`으로 보고됩니다. 길이 0이거나 반만
찬 파일은 나중에 venue의 답으로 읽히기 때문입니다.

두 수집은 서로 독립적으로 실패하고, 보고도 그렇게 합니다.
`CandleAcquisitionResult.complete`는 계속 캔들에 대해서만 답합니다. metadata 실패를
캔들 미완성으로 번역하면 멀쩡한 캔들을 캔들 소비자가 의심하게 됩니다. 명령은 둘을
각자의 줄에 출력하고 종료 코드는 그 둘의 논리곱이므로, metadata 실패는 캔들을 쓴 채
1로 끝납니다. `--no-instrument-metadata`는 이 단계를 통째로 거절하고, 이 패키지가
아직 종목 정보를 읽지 않는 소스는 조용히 넘어가는 대신 그렇다고 말합니다.

## 소스가 진술하지 않는 것

아카이브의 두 속성이 선언되지 않은 채 둘 다 바뀌었습니다. 2026-08-09 실측:

| 파일 | 헤더 행 | open-time 단위 |
| --- | --- | --- |
| `futures/um` 2021 | 없음 | 밀리초 |
| `futures/um` 2023 이후 | 있음 | 밀리초 |
| `spot` 2024-12까지 | 없음 | 밀리초 |
| `spot` 2025-01 이후 | 없음 | **마이크로초** |

둘 다 시장의 함수가 아니라 그 파일이 언제 발행됐는지의 함수입니다. 공식 문서는
두 번째만 진술하고("The timestamp for SPOT Data from January 1st 2025 onwards
will be in microseconds") 헤더 행에 대해서는 아무 말도 하지 않습니다.

그래서 둘 다 파일마다 판단합니다. 헤더는 첫 줄의 첫 필드를 읽어 판정합니다.
epoch 단위는 **임계값이 아니라 확인으로** 결정합니다. 아카이브는 자기가 덮는
구간을 이름에 담고 있고, 후보 단위는 그 단위로 파싱했을 때 모든 행이 그 구간
안에 들어올 때만 채택됩니다. 후보들은 1000배씩 차이 나므로 잘못된 파싱은 1970년
아니면 57,000년에 떨어지고 결코 구간 안에 들어오지 않습니다. 따라서 답이
존재할 때 그 선택은 유일하고, 존재하지 않으면 hard failure입니다. 향후 단위
변경은 후보 목록에 한 줄입니다.

REST 엔드포인트는 **두 시장 모두** 밀리초로 보고합니다. 아카이브가 마이크로초로
옮겨간 spot 시장도 마찬가지입니다. 그래서 각 소스가 병합 이전에 스스로
정규화합니다. 단위를 끝에서 한 번만 결정하는 파이프라인은 1000배 어긋난 두 spot
시리즈를 이어 붙이게 됩니다.

## venue마다 다르게 하는 것

네 소스는 캔들에 open time 하나와 가격 넷이 있다는 것 말고는 거의 아무것도
합의하지 않습니다. 아래의 모든 차이는 2026-08-09에 실측했고, 하나같이 요란하게가
아니라 조용히 실패합니다.

| | Binance | Bybit | OKX | Hyperliquid |
| --- | --- | --- | --- | --- |
| 벌크 아카이브 | 있음 | 없음 | 없음 | 없음 |
| 행 순서 | 오래된 것 먼저 | **최신 먼저** | **최신 먼저** | 오래된 것 먼저 |
| 오류 도달 방식 | HTTP status | **HTTP 200 + `retCode`** | **HTTP 200 + `code`** | HTTP status |
| 행 모양 | 12개 배열 | 7개 배열 | 9개 배열 | **객체** |
| 캔들 마감 여부 진술 | 안 함 | 안 함 | **`confirm`** | 안 함 |
| 기초자산 거래량 컬럼 | 하나뿐 | 하나뿐 | **종목에 따라 다름** | 하나뿐 |
| rate limit 도달 방식 | HTTP 429/418 | **200 + `retCode`** | **200 + `code`** | HTTP status |
| 과대 구간 잘림 | **오래된 쪽 유지** | **최신 쪽 유지** | 해당 없음 (양끝 지정) | 자르지 않음 |
| 페이지 상한 | 1000 / 1500 | 1000 | 300 | 관측되지 않음 |
| 이력 깊이 | 전체 | 전체 | 전체 | **약 5000 캔들** |

이 중 넷은 전문을 말할 값어치가 있습니다.

**과대 구간은 서로 반대쪽에서 잘립니다.** Binance는 `startTime`을 지켜 가능한
한 오래된 캔들을 돌려주고, Bybit는 최신을 돌려주며 나머지를 버립니다. 실측:
정확히 1000개짜리 1시간 캔들 구간은 Bybit에서 온전히 돌아오고 가장 오래된 행이
정확히 요청한 그 행입니다. 그런데 한 캔들 더 넓은 구간은 같은 크기로 돌아오되
**그 가장 오래된 행이 사라진 채** 옵니다. 받은 만큼 커서를 전진시키는 방식은
Binance에는 맞고 Bybit에는 치명적입니다 — 페이지가 이미 "지금"에서 끝나므로,
루프는 요청한 이력을 건너뛴 채 끝납니다. 어느 venue가 어느 쪽인지 코드에 새기는
대신, 모든 호출자가 자기 엔드포인트가 온전히 답하는 최대 구간을 선언하고 그보다
큰 것은 절대 요청하지 않습니다.

**OKX는 따로 요청하지 않으면 홍콩 자정에 바를 정렬합니다.** `bar=1D`는 16:00
UTC에, `bar=12H`는 04:00/16:00에 엽니다. 길이 L인 바가 UTC 격자에 떨어지는 것은
16시간이 L의 정수배일 때뿐이라, 1H·2H·4H에서는 성립하고 6H·12H와 일 단위 이상
전부에서 깨집니다. OKX는 정확히 그것들에 대해 `utc` 접미 변형을 발행하고, 이
패키지는 그것을 요청합니다. 이름이 `1d`인 파일은 다른 모든 venue가 그날이라고
부르는 그날을 덮어야 합니다. 그렇지 않으면 OKX 종목과 Binance 종목을 함께 든
런이 16시간 어긋난 바를 비교하면서도 간격·순서를 비롯한 다른 모든 불변식은
그대로 통과합니다.

**OKX의 `after`와 `before`는 그 단어의 반대입니다.** `after=T`는 `T`보다
*오래된* 캔들을, `before=T`는 *더 새로운* 캔들을 돌려줍니다. 구간은 양쪽에서
묶어 요청하며, 둘을 바꿔 쓰면 뒤집힌 범위를 요청하게 되고 그 답은 오류 없는 빈
목록입니다.

**완결성을 진술하는 것은 OKX뿐입니다.** `confirm` 필드가 마감된 캔들에 `"1"`,
아직 형성 중인 캔들에 `"0"`입니다. 이것은 가시성 컷을 대신하는 것이 아니라
더해서 쓰입니다. 컷은 open time을 우리 시계와 비교하고 `confirm`은 그쪽 시계를
반영하므로, 둘 중 어느 쪽이든 더 엄격할 수 있습니다. 나머지 셋은 형성 중인
캔들을 마감된 것과 구별할 수 없게 발행하므로, 거기서는 컷이 유일한 판단자입니다.

**OKX는 종목에 따라 기초자산 거래량을 다른 컬럼에 둡니다.** swap은 `vol`을
*계약 수*로 표시하고 기초자산을 `volCcy`에 담습니다. spot은 그 반대로, `volCcy`가
호가 통화를 담습니다. BTC-USDT-SWAP 실측에서 `vol`은 정확히 `volCcy`의 100배이고
— 1계약이 0.01 BTC입니다 — 같은 날 Bybit는 66,059 BTC를 보고하는데 이는 `vol`이
아니라 `volCcy`와 일치합니다. 한 컬럼을 양쪽에 쓰면 swap 거래량이 계약 승수만큼
부풀려져 저장됩니다. 유한하고, 음수가 아니고, 유효한 캔들이면서, 다른 모든
venue와 두 자릿수 어긋난 채로 말입니다. 이 표에서 모양이 아니라 *값*을 바꾸는
유일한 차이이고, 그래서 백테스트가 직접 체감하는 유일한 항목입니다.

**rate limit이 언제나 status로 오지는 않습니다.** Bybit와 OKX는 200 본문 안에서
`retCode`·`code`로 보고합니다. 재시도 정책은 어떤 envelope 코드가 "나중에"를
뜻하는지 전달받아 그것들에도 back-off가 돌게 합니다. 나머지 envelope 코드는
재시도로 고칠 수 없는 거부이므로 즉시 raise합니다. 이 구분이 없으면 정책은 두
venue 모두에서 죽은 코드이고, 긴 백필 도중의 일시적 제한 하나가 이미 받은 것
전부를 버리게 합니다.

작은 함정 둘. Bybit는 자기가 발행하지 않는 interval에 대해 `retCode: 0`,
`retMsg: "OK"`, 행 0개로 답하므로 timeframe 어휘를 묻고 나서가 아니라 묻기 전에
검사합니다. 그리고 Hyperliquid의 캔들 객체는 `t, T, s, i, o, c, h, l, v, n`으로
키가 매겨져 close가 high보다 먼저 오므로 이름으로 읽습니다.

**Hyperliquid는 interval마다 최근 5000개 남짓만 보관합니다.** 1분 캔들로 약
3일 반, 1시간 캔들로 208일, 일 캔들로는 전체 이력입니다. 이것은 페이지 상한이
아니라 보관 하한이고, 둘은 구분할 값어치가 있습니다. 보관 범위 안의 요청은
아무리 커도 온전히 돌아오는 반면 — 1시간 캔들 5001개가 한 응답으로
도착했습니다 — 5500·6000·8000·20000 요청은 모두 같은 시각에서 시작하는 같은
행들로 답했습니다. 그래서 `startTime`은 무시되는 대신 데이터가 시작하는 곳으로
clamp되고, 그보다 완전히 이전인 요청은 오류가 아니라 빈 목록으로 답합니다 —
이는 정말로 조용한 시장과 같은 모양입니다.

## 아카이브는 발행된 digest로 검증한다

모든 아카이브 zip은 SHA256을 담은 `.CHECKSUM` 파일과 함께 발행되며, 발행자는
"Archived files may be updated at a later date as a result of recently
discovered issues"라고 진술합니다. 런의 `data_fingerprints`는 어떤 바이트가
입력이었다는 것을 attest할 뿐 그 바이트가 옳은 것이었다는 것까지 attest하지
않으므로, 여기가 손상되었거나 이후 정정된 파일을 잡을 수 있는 마지막 지점입니다.

따라서 검증은 fail-closed입니다. digest를 읽을 수 없는 아카이브는 digest가 맞지
않는 아카이브와 정확히 같이 거부됩니다. 검증을 거부하는 것은 가능하고
명시적이며(`verify_checksums=False`, `--no-verify-checksums`), 다운로드가 스스로
택하는 fallback이 아닙니다.

## 부재·실패·구멍은 서로 다른 세 가지 답이다

아카이브의 404는 평범한 답입니다. 그 심볼이 아직 상장되지 않았거나, 그날이 애초에
발행되지 않았다는 뜻입니다. 재시도 예산 소진이나 digest 실패는 그렇지 않습니다 —
거기에 무엇이 있는지 우리가 모른다는 뜻입니다. 저장된 두 캔들 사이의 구멍은 또
다른 세 번째입니다.

`CandleAcquisitionResult`와 `SeriesAcquisitionResult`가 셋 다 담습니다. 읽을 수 없는 구간 하나가 긴 다운로드
전체를 무효로 만들지 않으므로 도착한 캔들은 그대로 쓰입니다.
`unavailable_segments`는 실패한 source range를, `remaining_gaps`는 result를 incomplete로
남기는 gap을 말합니다. `UnavailableSegment.unlisted=True`는 source가 종목 자체가 없다고
직접 답했을 때만 켜집니다(Binance klines HTTP 400 `-1121 Invalid symbol`이며 더는 예외로
전파되지 않음). 요청 실패는 이를 켜지 않고, 그 밖의 HTTP 오류는 계속 전파됩니다.
`CandleAcquisitionResult.source_answered_gaps`는 `remaining_gaps`의 모든 구간을 개별로
요청했고 source가 캔들 없이 답했을 때(이후 어떤 실행도 채울 수 없는 구멍)만 켜집니다.
gap pass나 `ensure_candle_coverage`가 요청하는 50개를 넘는 구간, 거부된 행, 모든 캔들보다
앞선 leading 구멍은 켜지 않습니다. candle result는 비치명 관측 prefix를 `leading_shortfall`로 추가
노출하며 이를 `remaining_gaps`에 섞지 않습니다. candle result는 frame이 비어 있지 않고,
모든 source가 답했고, interior gap이 없을 때만 `complete`입니다.
`SeriesAcquisitionResult`의 기존 empty-observation·event-series 의미는 바뀌지 않습니다.

`download` 명령은 `leading_shortfall`을 경고로 출력하고 completeness를 종료 코드로
바꿉니다 — 0은 완전, 1은 썼지만 불완전, 2는 쓸 만한 것 없음. 소스가 거부한
종목(예: 그 뒤로 상장폐지된 종목)은 보고하고 건너뛰며 나머지는 계속 받습니다. 이때
종료 코드는 1이고, 모든 종목이 거부되면 2입니다.

CLI 작업 병렬 수는 `--jobs`(기본 4), Binance 작업별 archive 파일 병렬 수는
`--concurrency`(기본 8)로 구분합니다. 여러 config/batch의 정확한 중복을 합치고
실제 candle·funding·metadata destination은 하나씩 쓰며, 종목의 funding·metadata를
timeframe마다 반복하지 않습니다. 병렬 Binance 작업과 metadata는 futures 시장별 exchangeInfo
응답과 실패를 한 번만 획득해 공유하고 기존 거래소 요청 제한도 공유합니다.
Spot은 기존 종목별 조회와 실패 격리를 유지합니다.
CLI control scope 밖의 library 호출은 기존 동작을 유지합니다. 화면·취소·전송 timeout은
[병렬 작업과 진행 표시](guide/data.md#병렬-작업과-진행-표시)를 참고하세요.

구멍은 결코 지어내지 않습니다. 빠진 캔들은 캔들 계약이 요구하는 그대로 보간되지도
이월되지도 않고 보고됩니다.

구멍 메우기는 요청된 구간으로 한정됩니다. 파일은 무관한 이전 구간의 캔들도 함께
가질 수 있고, 그것과 이번 구간 사이의 거리는 산술적으로는 구멍이지만 의도상은
아닙니다 — 그것을 메우면 1분 캔들 한 시간 요청이 1년 넘는 요청으로 바뀌는데,
그것이 바로 IP 차단을 부르는 fan-out입니다. 그런 바깥 구멍은 메우지도 않고
`complete` 판정에 세지도 않습니다.

분명히 말해 둘 결과 셋:

- **진짜 부재는 계속 불완전으로 보고됩니다.** 거래소가 애초에 발행하지 않은
  구간 — 거래 정지, 점검 시간 — 은 캔들 계약상 적법한 구멍이고, 닫히지
  않습니다. 그래서 그 심볼에 대한 모든 런이 1로 종료하고 다시 묻는 데 요청
  하나를 씁니다. 구멍을 "없는 것으로 확인됨"이라 표시할 방법은 아직 없습니다.
- **거부된 아카이브 구간은 구멍이 닫힌 뒤에도 계속 보고됩니다.** digest가 맞지
  않았고 이후 REST가 같은 구간을 공급했다면 행은 거기 있지만 아카이브가 아닌 다른
  소스에서 온 것입니다. 아카이브가 재발행된다는 점을 생각하면 알아둘 값어치가
  있습니다.
- **이미 저장된 구간은 재검증하지 않습니다.** 파일이 이미 덮는 범위에 대한 반복
  요청은 그 범위에 대해 아무 요청도 내지 않으므로, 정정된 아카이브를 이미 가진
  캔들 위로 끌어올 수 없습니다. 진짜 구멍과 꼬리만 다시 묻습니다.

## 마감된 캔들과 관측만 저장한다

캔들은 `open_time + timeframe <= as_of`가 되면 쓰입니다 — 리더가 적용하는 바로
그 가시성 규칙을 한 단계 앞에서 적용해, 형성 중인 캔들이 애초에 저장되지 않게
합니다. 이관 대상 구현은 대신 마지막 행을 무조건 버렸는데, 그러면 소스가 마침
완전한 캔들에서 끝날 때 그것까지 버립니다.

쓰기는 원자적입니다. 프레임을 검증하고, 목적지 옆에 쓰고, rename합니다. 그래서
리더는 이전 파일 아니면 완성된 새 파일 중 하나만 봅니다. canonical하지 않은
저장 파일은 교체할 대상이 아니라 오류인데, 덮어쓰면 그것을 만든 것이 무엇인지에
대한 증거가 사라지기 때문입니다.

writer마다 자기 임시 이름을 쓰므로, 같은 시리즈를 동시에 두 번 다운로드해도 한
버퍼로 뒤섞이지 않습니다. 그래도 서로를 덮어쓸 수는 있습니다 — 나중 rename이
먼저 병합한 것을 버립니다. 시리즈 하나에는 한 번에 writer 하나가 맞습니다.

가시성 컷은 이번 런이 받은 모든 것에 적용되고 — 벌크 단계, 꼬리, gap 단계
똑같이 — 이미 저장된 것에는 적용되지 않습니다. 런은 저장된 캔들이 마감됐는지를
다시 판단하지 않습니다. 그 시각에 대해 묻고 있는 것이 아니기 때문입니다. 그래서
더 이른 구간을 수집해도 이후 캔들은 형성 중으로 읽혀 파일이 그 구간까지 잘리는
일 없이 그대로 남습니다. 다시 받는 것은 마지막으로 저장된 캔들이고, 마감 전에
쓰인 캔들은 그렇게 정정됩니다.

파생 writer도 이번 실행에서 받은 행에만 대응하는 규칙을 적용합니다. 고정 간격
OI·taker 행은 자기 interval 끝을 기다리고, funding은 정산 시각만 기다립니다.
더 이른 구간을 수집해도 이미 디스크에 있는 이후 행을 자르지 않습니다.

## rate limit과 재시도는 이 패키지의 것이다

`TransferPolicy`가 재시도 횟수·backoff·timeout·동시성을 기본값과 함께 담습니다.
이것들은 연구 정책이 아니라 전송 파라미터입니다. 바꿔도 호출자가 결국 갖게 되는
캔들이 *어느 것인지*는 달라지지 않고, 얼마나 빨리 얼마나 안정적으로 도착하는지만
달라집니다. 이것이 검증 게이트 임계값과 갈리는 지점입니다 — 그쪽은 값이 답을
바꾸기 때문에 정확히 그 이유로 필수 인자로 승격됩니다.

특히 rate limit은 이 패키지가 하는 선택이 아니라 거래소가 발행하는 사실입니다.
429나 418은 `Retry-After`를 초 단위로 담고 있고, 그것을 지킵니다.

페이지네이션은 커서가 더 나아가지 않을 때 멈추지, 페이지가 요청한 limit보다 짧게
왔을 때 멈추지 않습니다. spot 엔드포인트는 `limit`을 조용히 1000으로
clamp하고 — 실측: 1001·1500·5000이 모두 오류 없이 정확히 1000행을 돌려줍니다 —
futures 엔드포인트는 1500을 넘으면 `-1130`으로 거부합니다. 짧은 페이지를 끝으로
읽는 루프는 한 페이지 만에 멈춥니다.

요청 `limit`은 거래소 상한이 아니라 그 창에 들어갈 수 있는 최대 봉 수
`(end - start) // timeframe + 1`과 상한 중 작은 값입니다(Binance·Bybit 공통,
`window_candle_limit`). futures klines는 `limit` 크기로 가중치가 매겨져 — 실측: 2봉 1,
1500봉 10 — 매일 도는 갱신의 꼬리 1~2봉을 1500 페이지로 요청하면 같은 IP의 다른
봇이 쓸 한도를 먼저 소진합니다. 이 값은 창이 candle grid에 맞지 않아도 실제 봉 수보다
작아지지 않으므로, 큰 창을 최신 쪽부터 잘라 답하는 Bybit에서도 가장 오래된 봉이
빠지지 않습니다.

한 refresh의 Binance 캔들 획득은 HTTP client 하나와 futures `exchangeInfo` 응답
하나를 `BinanceCandleBatch`로 공유합니다. 종목마다 약 1MB의 `exchangeInfo`를 다시
받던 것이 종목 수와 무관한 1회가 됩니다. 후보 데이터 확인(`prepare_candidate_data`)도 Binance에서는
캔들과 funding download를 같은 batch(`download` · `download_funding`)로 흘려, 빌드 한 번의
`exchangeInfo`가 1회입니다. 동시성은 바뀌지 않아 Binance는 여전히 한 번에 한 종목입니다.

후보 데이터 확인은 funding을 `now - 5분`이 아니라 그 종목의 마지막 완료봉 종료(여러 timeframe이면
가장 늦은 것)까지만 받습니다. 백테스트는 마지막 봉 너머의 funding을 읽지 않고, 참조 갱신이 남긴
funding 근거도 그 시각까지 덮으므로 같은 UTC 날짜의 다음 빌드는 거래소에 funding을 묻지 않습니다.

## 출처

캔들 소스는 2026-08-09, 파생 시리즈 소스와 changelog는 2026-08-10에 라이브
엔드포인트와 공식 문서를 대조해 확인:

- <https://github.com/binance/binance-public-data> — 아카이브 레이아웃,
  `.CHECKSUM` 검증, 마이크로초 적용일, 정정 고지.
- <https://developers.binance.com/docs/binance-spot-api-docs/rest-api/market-data-endpoints>
  — `/api/v3/klines` 파라미터, 응답 순서, weight.
- <https://developers.binance.com/docs/binance-spot-api-docs/rest-api/general-api-information>
  — 429/418 처리와 `Retry-After` 헤더.
- <https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Kline-Candlestick-Data>
  — `/fapi/v1/klines`.
- <https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Get-Funding-Rate-History>,
  <https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Open-Interest-Statistics>,
  <https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Taker-BuySell-Volume>
  — USD-M funding·통계 파라미터, 페이지 상한, 통계의 최근 1개월 보존. 공식 connector
  changelog도 확인했고 이 엔드포인트를 대체하는 더 새 변경은 없었습니다.
- <https://bybit-exchange.github.io/docs/v5/market/history-fund-rate>와 공식
  <https://bybit-exchange.github.io/docs/changelog/v5> — 최신순 이력, 200행 페이지,
  심볼별 funding 주기.

종목 metadata 소스는 2026-08-13에 라이브 엔드포인트와 공식 문서로 확인했습니다.

- <https://developers.binance.com/docs/binance-spot-api-docs/rest-api/general-endpoints>
  — `/api/v3/exchangeInfo` 파라미터, `NOTIONAL`·`MIN_NOTIONAL` filter 타입, 그리고
  이 엔드포인트가 반영하는 `symbol`·`symbols` 필터링.
- <https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Exchange-Information>
  — `/fapi/v1/exchangeInfo`, `MIN_NOTIONAL.notional` 표기, `marginAsset`, 그리고
  `pricePrecision`에 달린 "please do not use it as tickSize" 주석.
- <https://bybit-exchange.github.io/docs/v5/market/instrument> — `category`별
  `lotSizeFilter` 형태, `settleCoin`, 그리고 상장폐지 심볼이 빈 목록으로 답하게
  만드는 `Trading` 기본값.

위 표의 근거가 된 포착 응답 네 건은 `tests/fixtures/instrument_metadata`에 있습니다.
- <https://www.okx.com/docs-v5/en/#public-data-rest-api-get-funding-rate-history>와
  공식 <https://www.okx.com/docs-v5/log_en/> — 실제 `realizedRate`, 3개월 이력,
  반대 방향 `after` 페이지네이션, 2025-06-19 적용 400행 상한, 가변 funding 주기.

미국 주식 벤더는 2026-10-15에 라이브 엔드포인트와 공식 문서로 확인했습니다.

- <https://eodhd.com/financial-apis/api-for-historical-data-and-volumes> -- 원가격
  `close`와 `adjusted_close`, 분할로 환산된 거래량, `from`/`to` 범위, 요청당 비용.
- <https://eodhd.com/financial-apis/api-splits-dividends> -- `new/old` 분할 문자열,
  `unadjustedValue`와 `value`의 차이, 비어 있을 수 있는 공시·기준·지급일, `period` 값.

- <https://massive.com/docs/rest/stocks/corporate-actions/dividends>,
  <https://massive.com/docs/rest/stocks/corporate-actions/splits> --
  `/stocks/v1/dividends`·`/stocks/v1/splits`: `cash_amount`와 `split_adjusted_cash_amount`,
  `distribution_type`, `adjustment_type`, 5000행 한도, `next_url` 페이지 넘김. 2026-10-15 실측: `cash_amount`는 그때 지급액이며
  (AAPL 2020-08-07: 4:1 분할 전 0.82), 무료 플랜에서 2년보다 오래된 일봉은 거부(403)됩니다.

라이브 엔드포인트가 문서와 어긋난 지점은 위에 실측으로 기록했고,
`tests/fixtures/binance_archive`와 `tests/fixtures/binance_rest`의 포착된 응답이
그것을 고정합니다. 이 fixture들이 이 패키지의 대체 oracle입니다 — 다운로드에는
golden output이 없으므로, 포착된 응답만이 포맷 변경과 파서 변경을 구별할 수
있습니다.
