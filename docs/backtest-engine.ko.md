---
title: "백테스트 엔진"
section: "엔진 동작 원리"
purpose: "가격 데이터가 전략 신호와 체결 기록으로 이어지는 순서를 확인합니다."
---

# 백테스트 엔진

`ohlryn backtest --config <path>`가 이벤트 기반 엔진을 돌립니다. 실행 가능한
백테스트 경로는 이것 하나입니다 — 설정이 그 런이 무엇인지 진술하고, 엔진이 그것을
실행하고, 그것이 한 일에서 canonical 런 아티팩트가 발행됩니다.

기본 runtime은 Python입니다. 설정을 바꾸지 않고 `--engine NAME`으로 설치된
[실행 provider](backtest-backends.md)를 선택할 수 있습니다.

모든 종목 봉의 합집합에서 펀딩·청산·손절·진입·포지션 조정·청산 신호·그리드·익절 순으로 처리합니다. 계좌 전역 효과가 노출 증가보다 앞섭니다. 가격 계산기는
체결가·청산가를 정하고 원장은 자본·포지션을 기록합니다.

부분 익절 후 전략은 `POSITION_ADJUSTMENT`에서 손절가를 갱신할 수 있습니다.
새 손절가에 같은 캔들 안에서 도달하면 Python과 Rust 모두 남은 포지션을
새 손절가로 청산하고 설정된 체결 비용을 적용합니다. 일반 손절 주문에서
시가가 손절가를 넘어선 경우에는 기존처럼 캔들 시가에 체결하며, 전체 익절도
기존 목표가 또는 시가 체결 정책을 유지합니다.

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
parquet입니다. CLI 런은 checkout들이 캔들 저장소 하나를 공유하도록
`<OHLRYN_ROOT>/data`(로컬 기본값 `~/.local/share/ohlryn/data`)를 사용하며, 한 번의
실행은 `--data`로 덮어쓸 수 있습니다.

tabular 파일은 행만 저장하므로 종목도 timeframe도 진술하지 않습니다. **경로가
그 선언이고**, 그 경로는 런 자신의 값들이 정합니다 — `data.exchange`가 venue
디렉터리를, instrument 등록부가 종목을, 그것을 거래하는 전략이 timeframe을
지목합니다. 그 data root 아래 배치는 다음과 같습니다.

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
자신의 범위이고, 런의 묶음들의 합집합입니다. 같은 venue·market type·timeframe으로
읽는 종목들이 한 묶음입니다. 런은 가장 이른 첫 캔들에서 시작해 가장 늦은 묶음
끝에서 끝나므로, 늦게 상장된 종목 하나가 다른 전략들의 이력을 자르지 않습니다.
각 종목은 자기 캔들에서만 거래합니다 — 첫 캔들 전에도, 마지막 캔들 뒤에도
거래하지 않습니다.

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
바이트 동일하게 남습니다.

관측 funding은 `{instrument}:funding:8h`로 기록됩니다.
부호 있는 행은 정산 이벤트입니다. `8h`는 reader 경로의 정체성을 보존하지만 실제
정산 간격으로 강제되지 않습니다. 존재하는 빈 funding 파일은 지문을 받고, 파일
부재는 시작 preflight에서 거부됩니다.

그 관측 시리즈가 funding 회계의 유일한 출처입니다. 루프는 캔들 구간마다
`(이전 캔들 시각, 현재 캔들 시각]`에 들어온 정산을 합쳐 열린 perpetual
포지션에 적용합니다. 설정은 funding 활성 여부만 정하며 model이나 rate를
공급하지 않습니다.

불러올 때 `[open_time, open_time + timeframe)`이 주문 가능 시간과 겹치는 봉만 남깁니다. 다섯 달력을 모두 지원하며 `always_open`은 필터를 건너뜁니다. 전부 제외되면 실행을 거부합니다.

제외한 봉은 콜백·자산 평가·체결·청산에 쓰지 않습니다. 휴장 직전 신호는 다음 세션 첫 봉에서 체결합니다. 실거래용 `is_order_eligible`은 호출하지 않습니다.

수치 입력 경계는 그 좁히기 **이전에** 검사되므로 공급된 모든 행을 여전히
덮습니다. 다만 manifest의 data 지문은 **실제로 돈 캔들**에서 취합니다 —
`always_open`이 아닌 캘린더에서는 입력 파일 전체가 아니라 실행된 프레임을
식별합니다.

시그널 콜백은 legacy backtester의 Python 콜백 모양을 유지하며, 그 종목의 실행된
타임라인 **전체**에 대한 엔진 소유 canonical 프레임의 변경 가능한 shallow
Copy-on-Write working frame을 받습니다. 이 pass는 캔들마다가 아니라 **런당 한 번**
돌고, 스케줄된 파라미터 변경이 발행된 컬럼을 낡게 만든 자리에서만 다시 돕니다.

그래서 시그널은 콜백이 몇 행을 건네받았는지의 함수가 아니라 **자기 행의 함수**여야
합니다. `calculate_indicators`·`calculate_entry_trend`·
`calculate_exit_trend`는 각각 `pandas.DataFrame`을 돌려줘야 하며, `list[dict]`
같은 호환 모양은 거부됩니다. canonical 비교 스냅샷은 전략 코드에 결코 전달되지
않으므로, 콜백의 제자리 변경이 검증 소스를 오염시킬 수 없습니다.

최신 행은 불리언
`enter_long`·`exit_long` 컬럼을 담을 수 있습니다.
캔들 N의 시그널은 캔들 N+1 시가에 시장가로 체결되며 N에서는 결코 체결되지
않습니다. 마지막 캔들의 시그널은 다음 시가 체결이 없으므로 실패합니다.

엔진은 메모리에서 동작하는 `TradeExecutor`, `DataProvider`, `Repository`를 제공합니다. `bot_start`는 한 번 호출하고 `bot_end`는 호출하지 않습니다.

| 시점 | `DataProvider`에서 읽을 수 있는 데이터 |
| --- | --- |
| 시작 (`bot_start`) | 시각 없음. 원본과 분석 결과 모두 빈 DataFrame |
| 신호 분석 중 | 모든 종목의 전체 실행 구간. 최초 분석 프레임은 원본과 동일 |
| 그 밖의 시점 | 현재 봉까지 |

명시한 `current_time`은 항상 읽기 범위를 제한합니다. 전략마다 분석 상태를 분리하고 시뮬레이션 시계만 공유합니다. 종목과 주기가 일치하는 Copy-on-Write 스냅샷을 반환합니다.

- 진입·위험 청산·포지션 조정·그리드·랭킹은 해당 콜백에서 처리합니다. 필터는 신호 콜백에 구현하세요. 이름 목록이나 이전 필터 콜백은 시작 전에 거부합니다.
- 분석은 `indicators → entry → exit` 순서로 같은 작업 프레임을 사용합니다. 새 프레임을 반환해도 됩니다. 스케줄별 프레임은 변경 전 버퍼만 공유합니다.
- 파생·신호 열만 바꾸세요. 인덱스·행 수와 순서·`date`·OHLCV·자료형이 `CandleFrame`과 다르면 결과를 저장하기 전에 실패합니다.

지표와 시그널 컬럼은 전체 DataFrame에 대해 한 번 계산되어 불변 컬럼 버퍼로
투영되고, 이벤트 루프는 체결·회계·리스크를 위해 현재 위치만 읽습니다. 이것이
O(n) 런입니다 — 캔들 천 개의 비용은 행 읽기 천 번에 pass 한 번이지, 자라나는
prefix를 천 번 재계산하는 것이 아닙니다. 미래 행을 콜백 인자에서 빼두는 것은 더
이상 인과성을 강제하는 방법이 아닙니다.

이제 콜백이 그것들을 받기 때문입니다.
대신 두 가지가 강제합니다. 루프 자신의 읽기와 pass 밖의 모든 provider 읽기가
시뮬레이션이 도달한 캔들로 한정되고,
`tests/test_indicator_pipeline_causality.py`가 발행된 각 행을 그 캔들에서
한정된 재계산의 결과에 대해 고정합니다 — 그 대조에서 반드시 실패해야 하는
비인과적 전략까지 함께 고정합니다.

그래서 인자 전체를 리듀스하는 전략은 자기
미래로 조용히 거래하는 대신 **스스로를 신고하게** 됩니다.
런타임 의존성은 `pandas>=3,<4,!=3.0.4`입니다. yank된 3.0.4 빌드는 보고된
datetime 관련 segfault 위험이 이 콜백 계약과 교차하므로 제외됩니다. 3.x 전용
범위는 Copy-on-Write 의미를 지원 런타임 계약의 일부로 만듭니다.

이것은 콜백
인터페이스가 아니라 의존성 기준선을 바꿉니다 — 기존 legacy backtester 런타임은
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
| `margin.cash` | `supported` | 레버리지 1, 숏 없음, 청산 없음, 펀딩 없음 |
| `margin.isolated` | `supported` | 해석된 가격에서 포지션별 청산 |
| `margin.cross` | `supported` | 담보 공유. breach가 자본을 지우고 런을 멈춤 |
| `calendar.trading` | `supported` | 프로필 5종, 로드 시점 구간 겹침 필터링 |
| `cost.model` | `supported` | 시장가 진입·청산 체결만 |

## 전략 소스

manifest의 전략 지문은 선택된 클래스의 추이적 폐포를 주장하는 것이 아니라
**보수적인 소스 집합 영수증**입니다. `workspace/strategies` 기준의 정렬된 UTF-8
논리 경로와, 지원되는 모든 물리 `.py` 소스의 정확한 바이트를 해시합니다. 루트
아래에서 Python 소스를 담은 모든 디렉터리는 물리적 `__init__.py`를 가진 일반
패키지여야 합니다.

`build`·`dist`·`.venv` 같은 디렉터리 이름이 유효한 일반 패키지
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
live/paper/deploy 실행은 이 경로 밖이며 해당되는 곳에서 fail-close합니다.

그중
하나에 손을 뻗는 런은 그 동작 일부가 조용히 빠진 채 도는 대신, 어떤 콜백도
호출되기 전 조립 시점에 거부됩니다 — 주문 집행은 그것을 결정하는 콜백을
오버라이드한 전략에서, 이름 붙은 필터는 비어 있지 않은 필터 목록을 진술한 런이나
퇴역한 필터 콜백을 여전히 지닌 전략에서, 나머지는 그 capability를 대놓고 진술한
전략에서 판정됩니다. 현금 마진 계좌는 청산 규칙 없이 도는 대신 생성 시점에
거부됩니다.

## Checkpoint 재개 (Python 엔진)

`engine.run_checkpointed(...)`와 비동기 `run_checkpointed_async(...)`는 완전한
`trades`·`equity`, 선택적 `BacktestCheckpoint`, `mode`(`full`, `resume`,
`fallback_full`), 사유, active/Warmup event 수, series별 Warmup 증거와 실행 시간을 반환한다.
매번 새 engine을 만들고 동일한 시작·설정·과거 데이터에서 end/as-of만 연장한다.

```python
result = engine.run_checkpointed(
    producer_fingerprint=producer_fingerprint,
    generation_id=new_generation,
    checkpoint=previous_checkpoint,       # None for the first full run
    expected_generation_id=published_generation,
    source_gaps=venue_gaps,               # optional; see below
)
checkpoint_document = result.checkpoint.to_dict() if result.checkpoint else None
```

Native snapshot은 immutable private 임시 MessagePack 파일이다. 엔진 상태에서
chunk 단위로 직접 기록하며 SHA-256을 계산해 전체 encoded tree·JSON checksum 문자열·
메모리 바이너리 buffer를 만들지 않는다.

공개 JSON constructor,
`payload_json`, `to_dict()`·`from_dict()`는 호환하며 요청할 때만 projection한다.
`capture_checkpoint=False`는 새 snapshot을 생략하고 거래·equity·실행 metrics는
유지한다. 기본은 `True`다.

양수 `timedelta`인 `intermediate_checkpoint_lead`를 주면
full 실행(fallback 포함)이 끝에서 그만큼 앞선 마지막 event의 checkpoint도 만들어
`intermediate_checkpoint`로 돌려준다. 같은 입력에서 그 지점부터 resume하면 full
실행과 정확히 같은 곳에서 끝나야 하며, 후보 빌드가 둘을 비교한다(아래 참고).
resume이나 그런 event가 없을 만큼 짧은 실행은 만들지 않는다.

Reference 발행은 versioned binary `msgpack_v2`를
사용하며 기존 binary/JSON checkpoint도 읽는다. 복사본은 마지막
owner가 해제될 때까지 임시 파일을 공유한다. 공개 JSON projection을 요청하면
기존 logical checksum을 계산한다.

`BacktestCheckpoint.to_dict()` / `from_dict()`로 JSON을 저장·복원한다. runner에 raw
mapping을 전달할 수도 있다.

`producer_fingerprint`는 checkpoint를 만든 엔진과
전략 코드를 가리켜야 하며, 다른 producer가 만든 checkpoint는 전체 실행으로 돌아간다. cursor는
union timeline의 ordinal·timestamp·정렬된 `(pair, strategy_id, timeframe)` 목록과
`after_equity_before_terminal_valuation` phase를 기록한다. 같은 봉의 funding·risk·주문·
equity 단계가 모두 끝나야 저장하며, 봉 내부의 부분 단계 재개는 지원하지 않는다.

Checkpoint는 **결과용 가상 청산 전 열린 상태**다. 반환 결과는 기존 `run()`과 같이
`end_of_data` 청산 거래·비용으로 종료 시점을 평가한다. 이 가상 청산의 callback 변화,
거래·비용과 최종 equity 교체는 checkpoint에 섞이지 않는다.

동일 target 재개는 active
simulation을 0회 수행하고, 연장된 target은 cursor 다음 event부터 실행한다. 같은
`generation_id`로 묶인 checkpoint와 결과는 이 종료 평가 때문에 상태가 의도적으로 다르다.

**봉 사이에 유지할 상태**는 저장소(`set_kv`)나 포트폴리오 결정의 `state`에 두세요. 체크포인트는 전략 객체를 저장하지 않습니다. 전체 실행과 재개 모두 `bot_start()`를 호출합니다.

- **속성 변경** (`strategy_state_mutated:<strategy_id>.<attribute>,...`) — 시작 후 전략 속성이 바뀌어 저장하지 않습니다. 스케줄 파라미터는 적용된 값과 비교합니다.
- **지문 생성 실패** (`checkpoint_declined:strategy_state_undigestible:...`) — 클라이언트나 함수처럼 지문을 만들 수 없는 속성이 있습니다.
- **시작 상태 불일치** (`strategy_start_revision:...`) — 재개 시 시작 지문이 달라 전체 실행으로 돌아갑니다.
- **저장 불가** (`checkpoint_unavailable:CheckpointError:unsupported_engine_state:numpy.datetime64`) — 지원하지 않는 상태 형식입니다.

**검증 범위**

- 인스턴스와 클래스의 일반 데이터 속성을 비교합니다. 엔진이 주입한 값은 제외합니다. 모듈 전역 상태로 결과가 바뀌는지는 `ohlryn candidate-resume-check`로 검사하세요.
- `checkpoint_state_version`, `export_backtest_state()`, `restore_backtest_state()` 선언은 시작 전에 거부합니다. 지표·추세 계산은 미래 데이터나 외부 부작용에 의존하면 안 됩니다. 재개 준비 중에는 실행기·저장소 접근을 막습니다.
- 그리드, 시계, 저장소, 포지션, 거래·주문 순번, 원장, 자산, 포트폴리오 주기는 따로 복원합니다. NumPy 스칼라는 원래 자료형을 유지하고 유한하지 않은 값은 저장하지 않습니다.
- v1은 미선언 봉이나 OI·taker volume 등 보조 시리즈를 쓰면 저장하지 않습니다. WFA는 미리 계산한 `parameter_schedule`만 지원하며 재개 위치에서 다시 선택합니다. 과거 거래 콜백은 재실행하지 않습니다. 온라인 WFA와 실거래 상태 복원은 지원하지 않습니다.

`resolve_warmup_budget()`를 full/live/resume이 공유한다. 목표는 timeframe별로 선언한
`required_history_bars` 그대로다. 설정에 `required_history_bars`가 없는 전략은 설정을
읽는 시점에 `ohlryn.warmup.DEFAULT_WARMUP_BARS = 1000`을 받으므로 모든 소비처가 같은
값을 본다.

적은 값은 그대로 쓴다. 일봉 80개를 선언한 전략은 80개를 요청하고, 0은 시작
전 이력을 요청하지 않는다. full backtest는
전략·timeframe 중 가장 깊은 시작점부터 공유 source 하나를 읽으므로 series가 선언보다
많은 이력을 받을 수 있다. live 조회와 resume 준비는 timeframe별 선언값만큼이다.

입력은
전략 설정 하나뿐이다. 퇴역한 `warmup_bars`를 선언한 전략 클래스는 거부한다. Rust crate의
`Backtester::history_start`도 같은 resolver를 쓴다.

실행의 이력 시작점은
`ohlryn.backtest.engine.sessions.strategy_history_start` 하나가 정하며, loop·native
provider·report prices가 모두 이것을 쓴다. walk-forward 윈도우도 평범한 실행이라 같은 방식으로 이력을 불러온다. scalar 요구량은
모든 선언 timeframe에 적용한다. live는 미완료
봉 슬롯을 하나 더 유지한다.

세션 기반 backtest는 휴장 구간을 넘어 실제 거래 봉을 요청한다.
정상적인 series 시작점의 부족은 허용하고 target/available·첫/마지막 봉·`leading_shortfall`을
증거로 남긴다.

Resume은
checkpoint까지의 timeframe별 `required_history_bars`(선언이 없으면 1000) 실제 관측 봉
(0이어도 checkpoint 시점 봉 하나는 남긴다)과 이후 새 데이터만 전략 calendar에 맞춰 준비한다. Source를 공유해도 전략별로 자신의
budget을 받는다. 기존 row label과 전역 event ordinal을 유지하며 warmup은 지표에만
쓰고 매매 callback은 checkpoint 이후 event만 실행한다.

지수이동평균이나 반올림 오차가
시작점을 따라가는 rolling 합처럼 시작 위치에 따라 값이 달라지는 지표는, 창이 지표의
기억보다 짧으면 cursor에서 full 실행과 값이 달라진다. rolling 합은 끝자리만, 선언한
이력이 닿지 않는 평균은 그보다 크게 달라진다. Resume은 전략이 계산한 값을 비교하지
않으므로 앞의 경우는 full로 떨어지지 않고, 뒤의 경우도 그대로 이어 가 거래가 달라질 수
있다.

지표가 읽는 만큼의 이력을 선언하는 것은 전략의 몫이다.
`ohlryn candidate-resume-check`는 문서의 모든 전략에서 이를 검사한다. 전략마다 주어진
데이터로 full 실행하며 하루 전 checkpoint를 남기고, 거기서 resume한
거래·equity·continuation이 정확히 같아야 하며 다르면 검사가 실패한다. checkpoint를
만들지 않는 전략은 건너뛴 것으로 보고한다.

`ohlryn build-candidate`는 이 검사를
실행하지 않는다. 전략 프로젝트가 자기 테스트에서 checkpoint를 쓰는 전략마다 고정
데이터로 실행하므로 resume을 깨는 변경은 거기서 실패한다. 공백이나 지표 끝자리처럼
실제 데이터에서만 드러나는 차이는 배포 전에 검사하지 않는다.

Raw prefix 검증은 별도다. Series를 하나씩 읽어 기존 raw 전체 digest를 검증한 뒤
runtime에 필요한 window만 남긴다. calendar·공백 검사는 resume이 읽는 window에만
한다. 이 window는 prefix 마지막 봉 이전에서 시작한다. digest가 맞으면 checkpoint를
만든 실행이 검증한 prefix 그대로이고, 그 안에 생긴 공백은 digest 변경으로 잡힌다.

검증 때 읽은 window를 재사용해
source 재로드를 피한다. Funding은 기존 검증 범위를 유지한다. Native source loader는
검증 scan 중 Feather/Parquet 파일 전체를 읽을 수 있으며 storage partition catalog는
아니다. 검증한 raw hash state에 새 행만 더해 capture하므로 과거 raw frame을 보관하지
않아도 full과 같은 전체 raw digest를 유지한다.

근거는 입력뿐이다. 여기서 설명한 raw 봉·funding·전략 시작 상태만 비교한다. Analyzed
frame은 보관하지도 digest하지도 않는다. 이를 digest하던 때 만든 checkpoint(근거에
`analyzed`가 있는 것)는 한 번 full로 실행하고(`analyzed_evidence_retired`) 현재 근거를
캡처한다.

첫 봉과 마지막 봉 사이에 빠진 봉이 있는 series는 실행은
되지만 checkpoint를 만들지 않는다(`checkpoint_declined:internal_candle_gap`, 재개는 full로
fallback). 예외는 caller가 `source_gaps`로 밝힌 공백이다.

형식은
`{(pair, timeframe): [(first_open, last_open), ...]}`이고, 거래소가 봉을 내지 않았다고
확인된 시작 시각 구간(양 끝 포함)이다. 이 구간만 비어 있어도 되며, reference 생성기는 자기가 기록한 공백을
넘긴다.

이 구간은 checkpoint와 그 identity에 들어가지 않는다. checkpoint를 만들어도
되는지만 정하고, 데이터는 증거 hash가 고정하므로 나중에 공백이 채워지면 full로 돌아간다.
cursor 전에 종료된 series가 다시 나타나면 과거 `pair_inactive` 판단이 달라질 수 있어
full로 되돌린다.

세션 봉(`session_bars_from`) 전략은 세션 봉을 만드는 더 짧은 원천 봉도 checkpoint에
넣는다. 원천 봉이 상품의 24시간 가격이므로 증거이고, 빠진 봉도 원천 봉에서 판정한다
(`source_gaps`도 그 timeframe으로 적는다).

봉이 없는 세션은 따로 빠진 봉으로 보지
않는다. 재개는 warmup 첫 세션의 개장부터 원천 봉을 읽는다. 세션 안에서 만든
checkpoint는 그 실행에 그 세션 봉이 아직 없었으므로, 세션이 닫힌 뒤에는 cursor 아래
봉이 증거와 달라져 재개하지 않고 full로 실행한다.

identity·producer·schema·compatibility·checksum·generation·cursor·과거 데이터·복원 검증
실패는 시도한 상태를 버리고 새 엔진에서 full로 fallback한다. full도 completeness나 실행에
실패하면 예외를 전달한다. checksum은 우발적 손상 검사이며 서명이 아니다. caller가 producer와
발행 generation을 제공하고, 실패 시 이전 성공 reference 보존·원자적 발행을 책임진다.

스케줄·composite fingerprint·reference 발행·알림은 이 API 밖의 책임이다. 엔진은 private
임시 snapshot을 기록하지만 artifact를 발행하거나 외부 메시지를 보내지 않는다.
