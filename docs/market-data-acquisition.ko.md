# 시장 데이터 수집 계약

`ohlryn.acquisition`은 공개 거래소 소스 — Binance, Bybit, OKX, Hyperliquid —
에서 캔들과 파생 시리즈를 받아와, 백테스트 로더가 이미 읽는 그 레이아웃에 씁니다. 전송,
소스 포맷, 그리고 무엇을 저장해도 안전한지에 대한 판단을 소유합니다. 캔들 값
또는 시리즈 값 계약도, 저장 레이아웃도, 어떤 자격증명도 소유하지 않습니다. 이 패키지가 쓰는
모든 것은 [시장 데이터 계약](market-data.md)의 canonical 검증을 거치며, 어디에
쓰는지는 여기서 다시 진술하지 않고 `resolve_data_file` 또는
`resolve_series_file`이 답합니다.

Ohlryn에서 네트워크 연결을 여는 유일한 부분입니다. 필요한 클라이언트는 선택
extra입니다.

```bash
pip install 'ohlryn[download]'
ohlryn download --pair BTC/USDT:USDT --timeframe 1h --start 2024-01-01 --data ./data
ohlryn download --source okx --pair BTC/USDT:USDT --timeframe 1d --start 2024-01-01
```

`--source`는 어느 거래소에서 읽을지, 그리고 `--venue`가 달리 말하지 않는 한
런이 자기 exchange로 선언할 디렉터리를 지정합니다.

`ohlryn.acquisition`을 import하는 것만으로는 그 extra가 필요하지 않습니다 —
URL 계획, 아카이브 디코딩, 프레임 검증은 순수합니다 — 네트워크에 닿는 모듈이
무엇을 설치해야 하는지 이름을 담아 `AcquisitionDependencyError`를 냅니다.
`doctor`는 이것을 검사하지 않는데, 로컬 캔들만 읽는 런에는 결코 필요하지 않기
때문입니다.

공개된 비인증 엔드포인트만 사용합니다. 어떤 API 키도 읽지 않고, 요구하지 않고,
받지도 않습니다.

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
전체를 무효로 만들지 않으므로 도착한 캔들은 그대로 쓰이고,
`unavailable_segments`와 `remaining_gaps`가 무엇이 빠졌는지 말합니다.
`complete`는 모든 소스가 답했고 요청 구간 안에 구멍이 남지 않았을 때만
참입니다. `download` 명령은 그것을 종료 코드로 바꿉니다 — 0은 완전, 1은 썼지만
불완전, 2는 쓸 만한 것 없음.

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
- <https://www.okx.com/docs-v5/en/#public-data-rest-api-get-funding-rate-history>와
  공식 <https://www.okx.com/docs-v5/log_en/> — 실제 `realizedRate`, 3개월 이력,
  반대 방향 `after` 페이지네이션, 2025-06-19 적용 400행 상한, 가변 funding 주기.

라이브 엔드포인트가 문서와 어긋난 지점은 위에 실측으로 기록했고,
`tests/fixtures/binance_archive`와 `tests/fixtures/binance_rest`의 포착된 응답이
그것을 고정합니다. 이 fixture들이 이 패키지의 대체 oracle입니다 — 다운로드에는
golden output이 없으므로, 포착된 응답만이 포맷 변경과 파서 변경을 구별할 수
있습니다.
