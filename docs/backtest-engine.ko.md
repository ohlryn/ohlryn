# 백테스트 엔진

`ohlryn backtest --config <path>`가 이벤트 기반 엔진을 돌립니다. 실행 가능한
백테스트 경로는 이것 하나입니다 — 설정이 그 런이 무엇인지 진술하고, 엔진이 그것을
실행하고, 그것이 한 일에서 canonical 런 아티팩트가 발행됩니다.

루프는 모든 종목 캔들의 합집합 타임라인을 걷습니다. 캔들마다 고정된 순서로
funding 누적, 청산, 손절, 진입, 포지션 조정, 청산 시그널, 그리드 레벨, 익절을
해석하므로, **계좌 전역 효과가 어떤 종목이 노출을 만들거나 늘리기 전에**
결정됩니다. 체결가와 청산가는 발행된 resolver에서, 자본과 포지션은 계좌 원장에서
옵니다.

여기서 `bar-event`는 각 OHLCV 캔들이 인과적 실행 한 걸음을 전진시킨다는 뜻입니다.
이벤트 버스, 임의의 이벤트 타입, 프로덕션 주문 이벤트 아키텍처를 함의하지
않습니다.

## 전략이 진술하는 것과 설정이 진술하는 것

실행 동작은 전략 코드입니다. 스톱, 목표가, 대기 사다리, 열린 포지션에 대한
증량은 그것을 소유하는 콜백 — `custom_stop_loss`, `custom_take_profit`,
`grid_entries`, `adjust_trade_position` — 을 통해 표현되지 설정의 값으로 표현되지
않습니다. 이 런타임이 읽지 않는 필드를 지목한 문서는 도는 대신 거부됩니다.
**아무것도 적용하지 않는 선언된 스톱은 스톱이 아예 없는 것보다 나쁘기**
때문입니다.

설정이 진술하는 것은 런입니다 — 계좌와 그 마진 권한, 비용, 종목, 각 종목이
거래하는 캘린더 프로필, 캔들과 전략 소스가 있는 곳, 각 전략의 파라미터. 그
파라미터는 전략 클래스가 진술한 것에 묶입니다 — 진술하지 않은 이름이나 진술하지
않은 타입의 값은 거부됩니다. 같은 규칙이 종목별 override와 파라미터 스케줄의 각
구간에도 적용됩니다.

## 로컬 데이터와 시그널 모양

캔들은 로컬 tabular 파일에서 읽습니다 — 암호화폐 venue는 feather, 주식은
parquet입니다. 파일 하나가 종목 하나와 timeframe 하나를 담으므로, 런은
`data.dir`를 파일이 아니라 디렉터리에 겨눕니다.

tabular 파일은 행만 저장하므로 종목도 timeframe도 진술하지 않습니다. **경로가
그 선언이고**, 그 경로는 런 자신의 값들이 정합니다 — `data.exchange`가 venue
디렉터리를, instrument 등록부가 종목을, 그것을 거래하는 전략이 timeframe을
지목합니다. `data.dir` 아래 배치는 다음과 같습니다.

| 종목 | 경로 |
|---|---|
| spot `EXAMPLE/USDT` | `{exchange}/EXAMPLE_USDT-{timeframe}.feather` |
| perpetual `EXAMPLE/USDT:USDT` | `{exchange}/futures/EXAMPLE_USDT_USDT-{timeframe}-futures.feather` |
| 주식 `AAPL` | `stocks/{exchange}/{timeframe}/AAPL.parquet` |

종목 id는 시장의 표기이지 파일명이 아닙니다 — `/`와 `:`는 각각 `_`가 됩니다.
반대 방향으로 파일명에서 종목을 추론하는 것은 없으므로, 선언된 종목이 가리키지
않는 파일은 아예 열리지 않습니다.

모든 파일은 aware `date` 컬럼과 `open`·`high`·`low`·`close`·`volume`을 지녀야
합니다. 나머지 컬럼은 무시됩니다. 주식 파일은 `adjusted_close`를 함께 실을 수
있고, 그 경우 OHLC가 그 계수로 분할·배당 보정됩니다. 장중 주식 파일은 그 계수를
옆의 일간 시리즈에서 가져옵니다.

`data.start`와 `data.end`가 런 구간을 한정합니다. 진술하지 않으면 구간은 파일
자신의 범위입니다 — 런의 종목들 중 가장 늦은 시작과 가장 이른 끝이라, 어떤 종목도
자기 데이터 밖을 걷지 않습니다.

전략은 캔들과 함께 가격이 아닌 시리즈 셋을 읽을 수 있습니다 — open interest,
taker volume, 관측 funding 시리즈. 캔들과 **같은 venue** 아래 `{exchange}/futures/`에
놓이며, 이름은 `{instrument}-{timeframe}-oi`,
`{instrument}-{timeframe}-taker_volume`, `{instrument}-8h-funding_rate`이고,
같은 `_` 표기와 같은 feather 형식을 씁니다. 각각은 시작 시점에 한 번 읽혀
캐시되므로 파일 I/O가 루프 밖에 남습니다.

런에 파일이 없는 시리즈를 요청한 전략은 거부되며, 거부는 찾으려 한 경로를
지목합니다. Funding을 활성화하면 전략이 시리즈를 읽지 않아도 모든 perpetual에
같은 사전 검사를 적용합니다. 빈 프레임은 시리즈가 존재하지만 그 구간에 정산이
없었다는 정당한 답이고, 파일 부재는 거부됩니다.

manifest는 런이 **실제로 연** 시리즈마다 `series_fingerprints` 항목 하나를
`{instrument}:{kind}:{timeframe}` 키로 기록합니다. 하나도 열지 않은 런에서는 이
필드가 통째로 생략되므로, 시리즈를 읽지 않은 런은 그 축이 생기기 전의 같은 런과
바이트 동일하게 남습니다. 관측 funding은 `{instrument}:funding:8h`로 기록됩니다.
부호 있는 행은 정산 이벤트입니다. `8h`는 reader 경로의 정체성을 보존하지만 실제
정산 간격으로 강제되지 않습니다. 존재하는 빈 funding 파일은 지문을 받고, 파일
부재는 시작 preflight에서 거부됩니다.

그 관측 시리즈가 funding 회계의 유일한 출처입니다. 루프는 캔들 구간마다
`(이전 캔들 시각, 현재 캔들 시각]`에 들어온 정산을 합쳐 열린 perpetual
포지션에 적용합니다. 설정은 funding 활성 여부만 정하며 model이나 rate를
공급하지 않습니다.

설정된 캘린더가 그 캔들들을 로드 시점에 **한 번** 좁힙니다 — 봉의 반열린 구간
`[open_time, open_time + timeframe)`이 주문 가능한 시점과 겹치면 살아남으며,
이는 이관된 과거 경로가 같은 프로필로 하는 것과 같습니다. 공개 프로필 다섯 종이
전부 실행됩니다. `always_open`은 모든 캔들을 받아들이고 필터를 아예 건너뛰므로
기존 경로는 손대지 않습니다. 세션 판단이 실행 루프에 들어가는 일이 없으므로,
제외된 캔들은 런에서 통째로 부재합니다 — 콜백 prefix도, 자본 마크도, 체결도,
청산 평가도 없습니다. 세션 중단 직전 마지막 캔들의 시그널은 그 공백이 얼마나
길든 다음 세션의 첫 캔들에서 체결됩니다. 설정된 세션 밖에 통째로 놓인 데이터는
fail-close합니다. `is_order_eligible`은 라이브 거래 판정으로 남으며 여기서는
쓰이지 않습니다.

수치 입력 경계는 그 좁히기 **이전에** 검사되므로 공급된 모든 행을 여전히
덮습니다. 다만 manifest의 data 지문은 **실제로 돈 캔들**에서 취합니다 —
`always_open`이 아닌 캘린더에서는 입력 파일 전체가 아니라 실행된 프레임을
식별합니다.

시그널 콜백은 vector-backtester의 Python 콜백 모양을 유지하며, 그 종목의 실행된
타임라인 **전체**에 대한 엔진 소유 canonical 프레임의 변경 가능한 shallow
Copy-on-Write working frame을 받습니다. 이 pass는 캔들마다가 아니라 **런당 한 번**
돌고, 스케줄된 파라미터 변경이 발행된 컬럼을 낡게 만든 자리에서만 다시 돕니다.
그래서 시그널은 콜백이 몇 행을 건네받았는지의 함수가 아니라 **자기 행의 함수**여야
합니다. `calculate_indicators`·`calculate_entry_trend`·
`calculate_exit_trend`는 각각 `pandas.DataFrame`을 돌려줘야 하며, `list[dict]`
같은 호환 모양은 거부됩니다. canonical 비교 스냅샷은 전략 코드에 결코 전달되지
않으므로, 콜백의 제자리 변경이 검증 소스를 오염시킬 수 없습니다. 최신 행은 불리언
`enter_long`·`exit_long` 컬럼을 담을 수 있습니다.
캔들 N의 시그널은 캔들 N+1 시가에 시장가로 체결되며 N에서는 결코 체결되지
않습니다. 마지막 캔들의 시그널은 다음 시가 체결이 없으므로 실패합니다.

엔진은 기존 `TradeExecutor`·`DataProvider`·`Repository` 프로토콜의 최소
인메모리 구현을 주입합니다. `bot_start`는 한 번 돌고, 이 런타임은 `bot_end`를
호출하지 않으므로 그것을 구현한 전략은 콜백을 받지 못합니다. 진입 제어, 리스크
청산, 포지션 조정, 그리드 사다리, 종목 간 랭킹은 그것을 선언한 콜백을 통해
실행됩니다. 어떤 콜백도 이름 붙은 시그널 필터를 실행하지 않습니다 — 필터 이름을
함수로 해석하는 것은 이 계약의 일부가 아닙니다. 비어 있지 않은 필터 목록을
진술한 런은 그 이름들이 무시된 채 도는 대신 조립 시점에 거부되며, 계약이 예전에
지녔던 필터 콜백을 여전히 정의하는 전략도 마찬가지입니다. 필터링하는 전략은 이미
소유한 시그널 콜백 안에서 그렇게 합니다.
`DataProvider`는 `bot_start` 동안 시장 타임스탬프도 데이터도 갖지 않으며, raw와
analyzed 메서드가 빈 DataFrame을 돌려줍니다. 콜백 pass가 도는 동안에는 실행된
타임라인 전체를 노출합니다 — pass의 대상 종목뿐 아니라 **모든 종목**을, 시계
하나가 그것들을 전부 한정하기 때문입니다 — 그리고 analyzed 프레임이 raw
프레임으로 시작하므로 pass의 첫 콜백이 발행된 프레임을 읽습니다. pass 밖에서는
모든 읽기가 루프가 도달한 캔들로 한정되고, 명시적 `current_time`은 어디서든
읽기를 한정합니다. 각 전략 인스턴스가 자기 analyzed 상태를 소유하므로, 같은
종목·timeframe의 두 전략이 서로를 덮어 publish할 수 없습니다 — 시뮬레이션 시계
하나는 공유합니다. Provider DataFrame은 정확한 pair와 timeframe으로 키가 매겨진
변경 격리된 Copy-on-Write snapshot입니다.
`bot_start`는 전략 인스턴스가 런에 참여하는 구간을 엽니다. 이 런타임은
`bot_end`를 호출하지 않습니다.
analysis pass마다 엔진은 shallow Copy-on-Write working frame 하나를 만들고
`indicators → entry → exit` 순서로 전달합니다. 콜백은 컬럼을 제자리에서 추가하거나
수정하고 같은 frame을 반환할 수 있으며, 새 frame을 반환하는 방식도 지원합니다.
서로 다른 parameter schedule variant는 별도 working frame을 받되 변경되지 않은 raw
buffer를 공유합니다.
모든 콜백은 파생 컬럼과 시그널 컬럼을 더하거나 갱신하는 데 벡터화된 pandas 연산을
쓸 수 있지만, 반환하는 인덱스·행 수/순서·`date`·OHLCV 값·canonical dtype은
건네받은 엔진 소유 `CandleFrame`을 **정확히 보존**해야 합니다. 변경은 아티팩트
발행 이전에 실패합니다.

지표와 시그널 컬럼은 전체 DataFrame에 대해 한 번 계산되어 불변 컬럼 버퍼로
투영되고, 이벤트 루프는 체결·회계·리스크를 위해 현재 위치만 읽습니다. 이것이
O(n) 런입니다 — 캔들 천 개의 비용은 행 읽기 천 번에 pass 한 번이지, 자라나는
prefix를 천 번 재계산하는 것이 아닙니다. 미래 행을 콜백 인자에서 빼두는 것은 더
이상 인과성을 강제하는 방법이 아닙니다. 이제 콜백이 그것들을 받기 때문입니다.
대신 두 가지가 강제합니다. 루프 자신의 읽기와 pass 밖의 모든 provider 읽기가
시뮬레이션이 도달한 캔들로 한정되고,
`tests/test_indicator_pipeline_causality.py`가 발행된 각 행을 그 캔들에서
한정된 재계산의 결과에 대해 고정합니다 — 그 대조에서 반드시 실패해야 하는
비인과적 전략까지 함께 고정합니다. 그래서 인자 전체를 리듀스하는 전략은 자기
미래로 조용히 거래하는 대신 **스스로를 신고하게** 됩니다.
런타임 의존성은 `pandas>=3,<4,!=3.0.4`입니다. yank된 3.0.4 빌드는 보고된
datetime 관련 segfault 위험이 이 콜백 계약과 교차하므로 제외됩니다. 3.x 전용
범위는 Copy-on-Write 의미를 지원 런타임 계약의 일부로 만듭니다. 이것은 콜백
인터페이스가 아니라 의존성 기준선을 바꿉니다 — 기존 vector-backtester 런타임은
두 패키지가 한 환경을 공유하기 전에 따로 업그레이드되어야 합니다. 이 계약은
2026-07-21에 공식 pandas 3.0 문서와 배포 메타데이터에 대해 확인했습니다.

```python
async def calculate_indicators(self, pair, dataframe):
    dataframe["sma_20"] = dataframe["close"].rolling(20).mean()
    return dataframe

async def calculate_entry_trend(self, pair, dataframe):
    dataframe["enter_long"] = dataframe["close"] > dataframe["sma_20"]
    return dataframe
```

실행에 영향을 주는 클래스 메타데이터와 생성된 인스턴스 메타데이터는 같은 중립
값을 유지해야 합니다 — 레버리지 `1`, 비활성 exit-profit-only 동작, warmup 봉 0,
빈 contracts/legacy 키/charts, 빈 파라미터 스케줄.

## capability 목록 정렬

아래의 굵직한 패키지 capability들은 다음 단서와 **함께만** `supported`입니다.
번들된 manifest note가 기계 판독 권위로 남으며, 이 표는 "supported"가 엔진이
실제로 하는 주장보다 넓게 읽히는 것을 막습니다.

| Capability | manifest 상태 | 정확한 공개 단서 |
|---|---|---|
| `strategy.callback.lifecycle` | `supported` | `bot_start`만 |
| `margin.cash` | `unsupported` | 현금 계좌 청산을 해석하는 실행 경로가 없음 |
| `margin.isolated` | `supported` | 해석된 가격에서 포지션별 청산 |
| `margin.cross` | `supported` | 담보 공유. breach가 자본을 지우고 런을 멈춤 |
| `calendar.trading` | `supported` | 프로필 5종, 로드 시점 구간 겹침 필터링 |
| `cost.model` | `supported` | 시장가 진입·청산 체결만 |

## 전략 소스

manifest의 전략 지문은 선택된 클래스의 추이적 폐포를 주장하는 것이 아니라
**보수적인 소스 집합 영수증**입니다. `workspace/strategies` 기준의 정렬된 UTF-8
논리 경로와, 지원되는 모든 물리 `.py` 소스의 정확한 바이트를 해시합니다. 루트
아래에서 Python 소스를 담은 모든 디렉터리는 물리적 `__init__.py`를 가진 일반
패키지여야 합니다. `build`·`dist`·`.venv` 같은 디렉터리 이름이 유효한 일반 패키지
소스를 배제하지는 않습니다. 평범한 `__pycache__` 내용, JSON 메타데이터, wheel
같은 비Python 산출물은 참여하지 않습니다. 한정된 workspace import 트랜잭션은
지원되는 로컬 Python 소스를 직접 컴파일하므로, 기존의 타임스탬프 기반 바이트코드
캐시는 실행되지도 삭제되지도 않습니다.

명시된 workspace 디렉터리와 그 `strategies` 자식은 물리 디렉터리여야 하고 어느
경로 항목도 그 자체가 심볼릭 링크여서는 안 됩니다. 로더는 스캔과 import 봉쇄
이전에 그 물리 루트를 해석합니다. namespace 패키지, 파일·디렉터리·헬퍼·
workspace 루트 심볼릭 링크, 소스 없는 바이트코드, 확장 모듈·출처 없는 로더·커스텀
로컬 로더, 트리 밖 로컬 해석은 전략 콜백과 아티팩트 발행 이전에 실패합니다.
충돌하는 미지원 로컬 후보가 주변 `sys.path`로 흘러가는 일은 없습니다. 충돌하는
로컬 루트 후보가 없으면 표준 라이브러리와 설치된 import는 계속 사용
가능합니다. 순회·검사·소스 읽기 실패도 fail-close합니다.
이 결정적 경계는 **협조적인 신뢰 전략 코드를 전제하며 샌드박스가 아닙니다.**
모듈 import 중 전략이 의도적으로 `sys.meta_path`를 변경하는 것은 Phase 2.1 밖에
남으며 프로세스 격리를 요구합니다. 그 결과로 `workspace/strategies` 아래 어디에
있는 무관한 신뢰 Python 소스도 지문을 보수적으로 바꿀 수 있습니다.

## 미지원 범위

이름 붙은 시그널 필터, 주문 집행, 재집계 입력, 워크포워드 오케스트레이션,
live/paper/deploy 실행은 이 경로 밖이며 해당되는 곳에서 fail-close합니다. 그중
하나에 손을 뻗는 런은 그 동작 일부가 조용히 빠진 채 도는 대신, 어떤 콜백도
호출되기 전 조립 시점에 거부됩니다 — 주문 집행은 그것을 결정하는 콜백을
오버라이드한 전략에서, 이름 붙은 필터는 비어 있지 않은 필터 목록을 진술한 런이나
퇴역한 필터 콜백을 여전히 지닌 전략에서, 나머지는 그 capability를 대놓고 진술한
전략에서 판정됩니다. 현금 마진 계좌는 청산 규칙 없이 도는 대신 생성 시점에
거부됩니다.
