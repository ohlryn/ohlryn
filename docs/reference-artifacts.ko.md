# 시간별 참조 백테스트

참조는 설정된 전략 하나의 과거 시뮬레이션이다.
Vector가 생성기를 소유하고, Ohlryn은 식별 정보·시장 데이터 범위·Console 조회를 소유한다.
배포해도 Console 프로세스 안에서 시뮬레이션을 시작하지 않는다.

## 버전 2 계약

배포 설정은 serving runtime마다 고유한 디렉터리(예: `data/references/redacted_7a6a475244eadee5/`)를
선언한다. 파일명은 `<strategy_id>.ref.json`이며 runtime·strategy ID는 안전한 단일
경로 구성요소여야 한다. 문서는 다음을 포함한다.

- `schema_version: 2`와
  `ohlryn.reference.build_reference_identity(bot_document, runtime_id, strategy_id)`로
  생성한 `identity`.
- 식별 정보에는 runtime ID, 거래소/시장, 전략 ID/클래스, timeframe, 파라미터
  (종목별 파라미터와 전체 변경 일정 포함), 거래 대상 또는 동적 유니버스 selector,
  시뮬레이션에 영향을 주는 봇/전략 설정의 SHA-256 fingerprint가 들어간다.
  계정·비용·자본 배분·체결·평가 가격·청산 설정도 포함한다. 자격증명, 물리 경로,
  실주문 활성화, 검증 영수증 경로는 제외한다.
  동적 registry의 구성 종목은 근거 자료이며 live selector의 식별 정보가 아니다.
- `data_start`와 `data_end`는 실제 사용한 캔들 범위다. `data_end`는 완전히 확보한
  마지막 주 timeframe 봉의 UTC **종료 경계**이며 마지막 거래 시각이 아니다.
  보조 timeframe을 포함한 각 시계열의 범위 기록은 거래소·종목·timeframe·마지막
  시작/종료 시각·완전성을 포함한다.
- `generated_at`은 발행 시각이다. `coverage`는 획득/검증 근거와 요청 기준 시각을
  기록한다. 거래 목록으로 이를 추론하지 않는다.
- `trades`, `equity_curve`, `trade_mdd`는 기존 형식을 유지한다. 데이터가 완전하면
  거래가 없는 평탄한 결과도 유효하다.
- 갱신 실패는 별도로 기록하고 0이 아닌 종료 코드를 반환한다. 오래된 데이터로 실행한
  결과를 성공으로 위장해 유효한 결과를 덮어쓰지 않는다. 발행은 원자적 파일 교체를 쓴다.

소비자는 성적·거래를 노출하기 전에 식별 정보를 확인한다. 식별 정보/범위 근거가 없는
레거시 파일은 `unverified`, 식별 정보가 다르면 `mismatch`, 필요한 경계에 못 미치면
`stale`, 획득이 불완전하거나 실패하면 이유와 함께 unavailable이다. 거부된 파일도
마지막 데이터 종료·생성 시각은 표시한다. 잘못된 파일은 해당 전략에만 영향을 준다.

## 시간별 최신성

생성기는 갱신마다 UTC 기준 시각 하나를 고정한다. 종료된 봉만 요청하고 사용한다.
최신성은 모든 필수 시계열의 예상 완료 경계와 비교한다. 생성 시각, 거래 수,
요청한 이력 길이를 대신 쓰지 않는다. Console은 시간별 생성기에 1시간 15분의 여유를
준다. `now - 75 minutes`를 각 timeframe 경계로 내림해 필요한 종료 경계를 계산한다.
미래 경계나 형성 중인 봉은 유효하지 않다. 그보다 긴 중단은 파일을 다시 써도 stale이다.

완료봉까지 데이터가 이미 완전하면 캔들을 다운로드하지 않는다. 끝부분 또는 내부의
누락 구간만 Ohlryn acquisition으로 요청한다. HTTP/API 실패와 해결되지 않은 공백은
실패로 남긴다. 예외는 거래소가 응답한 공백이다. 모든 원천이 응답했고 거래소가 낸 두 봉
사이에 있는 공백이다. 시계열 기록은 이를 `source_gaps`(양 끝을 포함한 시작 시각 구간)로
남기고, backtest는 checkpoint까지 포함해 이 공백을 건너뛴다. 그래서 일봉 갱신은 전체
이력을 다시 돌리지 않고 checkpoint에서 이어 계산한다. Funding은 실제 원천 조회 근거를 사용하며 고정 정산 주기를 만들어
가정하지 않는다. 파일 해시에 연결된 별도 메타데이터가 성공적으로 조회한 구간을
기록한다. 검증 없는 레거시 파일은 빈 임시 저장소에서 필요한 전체 구간을 재조회한다.
이후에는 검증된 구간을 재사용하고 뒤의 누락 구간만 조회한다. 실패한 조회는 관측 범위를
늘리지 않으며 파일 내용이 바뀌면 근거가 무효가 된다. 유료 데이터 획득은 이 변경의 범위가 아니다.

## Checkpoint fallback 메모리

복원이 실패하면 이유만 문자열로 보존한다. 실패한 예외 처리 블록과 session의
수명을 끝낸 뒤 새 전체 계산을 시작하고, 그 경계에서 순환 참조를 수거한다.
이전 raw/analyzed frame·candle cache·timeline이 예외 traceback을 통해 붙잡혀
있어서는 안 된다. Reference는 이전 checkpoint를 기존의 압축된
`BacktestCheckpoint` 표현으로 보관하고, 디코딩한 continuation은 엔진 session이
소유한다. 계획과 무포지션 시점 선택 뒤 producer는 이전 refresh metadata와
무포지션 재시작에 실제로 필요한 성능 prefix만 유지한다. Publication은 계속
checkpoint를 reference marker보다 먼저 쓰며, 계산 실패 시 이전 성공 generation을
보존한다. 저장 JSON과 결과 정밀도는 바뀌지 않는다.

2026-10-14 로컬 측정은 macOS의 CPython 3.12.6에서 합성 종목 3개 각각 2400개
시간봉·지표 컬럼 24개와 2300봉 checkpoint를 사용했다. 과거 close 하나를 수정했다.
각 행은 새 프로세스에서 순차 실행한 두 회차다. RSS/USS는 10 ms마다 표본을 수집하고,
tracemalloc은 Python 할당을 별도로 측정한다. Peak에는 adapter 실행과 checkpoint·성능
JSON의 원자적 직렬화가 포함된다. 아래 값의 단위는 모두 MiB다.

| 소스와 실행 방식 | RSS peak | USS peak | Python 추적 peak |
| --- | --- | --- | --- |
| Baseline full | 175.22–175.94 | 134.34–138.34 | 19.01 |
| Baseline fallback | 189.33–190.97 | 150.88–152.58 | 33.40 |
| Traceback/session 수정만, fallback | 157.61–190.34 | 120.19–145.42 | 29.79 |
| 전체 수정, full | 173.42–175.22 | 137.62–139.42 | 19.00 |
| 전체 수정, fallback | 176.42–182.33 | 126.83–134.39 | 21.51 |
| 전체 수정, resume | 181.38–182.45 | 137.44–144.55 | 30.38 |

Fallback 경계에서 baseline은 session 1개·raw frame 3개·analyzed frame 3개·source
frame 3개·candle cache 1개를 보관했고, 수정 후에는 모두 해제됐다. Frame 크기는
각각 345996 / 2016000 / 403200 bytes였다. 논리적 크기이며 할당을 공유할 수 있다.
이전 성능 보관을 끝내면 Python 추적 할당 약 1.64 MiB가 해제됐다. 저장된 checkpoint는
2610099 bytes, reference는 800327 bytes였다. 새로 디코딩한 continuation/이력·직렬화·
네이티브 할당기 부담은 남고, 정상 resume도 복원 중에는 이전 continuation이 필요하다.
Python 추적량이 같아도 RSS 변동은 컸다. 축소된 로컬 fixture만으로 운영 OOM 해결을
확정하거나 AWS의 메모리 상한을 예측하지 않는다.
위 #394 측정에는 weekly audit와 운영 규모 checkpoint peak를 포함하지 않았다.
아래 별도 후속 측정이 전략 경계와 더 큰 audit를 다룬다.

[측정 기록](measurements/reference-memory-2026-10-14.json)에 baseline과 모든 회차를
고정했다. 최종 profile은 `--drop-previous-performance`로 producer의 metadata-only
전달을 모델링하고, 실제 `refresh_bot` 회귀가 그 수명을 별도로 검증한다. 새로운 fixture
디렉터리로 재현하며, baseline은 고정한 소스 디렉터리를 `--source-root`에 전달한다.

```bash
uv run --all-extras --group test --with psutil==7.2.2 python scripts/profile_reference_memory.py --source-root . --fixture /tmp/ohlryn-memory-example --prepare
uv run --all-extras --group test --with psutil==7.2.2 python scripts/profile_reference_memory.py --source-root . --fixture /tmp/ohlryn-memory-example --mode full --output /tmp/ohlryn-memory-full.json
uv run --all-extras --group test --with psutil==7.2.2 python scripts/profile_reference_memory.py --source-root . --fixture /tmp/ohlryn-memory-example --mode fallback --drop-previous-performance --output /tmp/ohlryn-memory-fallback.json
uv run --all-extras --group test --with psutil==7.2.2 python scripts/profile_reference_memory.py --source-root . --fixture /tmp/ohlryn-memory-example --mode resume --drop-previous-performance --output /tmp/ohlryn-memory-resume.json
```

## 전략 수명과 바이너리 checkpoint

전략마다 계획·취득·계산·발행을 별도 함수에서 소유한다. 성공·skip·실패 모두 함수가
끝난 뒤 엔진/provider 순환 참조를 수거하고 다음 전략을 시작한다. Funding 캐시는
관측 또는 실패 metadata만 남겨 같은 범위는 한 번만 취득하며 frame을 붙잡지 않는다.
캔들 취득 frame도 엔진 실행 전에 해제한다.

Continuation은 계산 loop가 끝난 뒤 **결과 표시용 가상 청산 직전**에 한 번 캡처한다.
새 snapshot은 기존 tagged 상태를 private 임시 MessagePack 파일에 순차 기록한다.
쓰기 buffer는 1 MiB와 가장 큰 개별 값 record 크기이며, 엔진 상태를 두 번째 전체
딕셔너리·리스트 tree나 전체 메모리 바이너리 buffer로 만들지 않는다. 기록 중 SHA-256을
계산하므로 native `msgpack_v2`는 별도의 전체 JSON checksum 계산이 없다. 큰 정수와
float bit를 보존한다. 공개 `BacktestCheckpoint(payload_json)`, `payload_json`,
`to_dict()`·`from_dict()`는 기존 logical checksum을 포함한 JSON 동작을 유지하며
reference execution checkpoint dict의 변경 가능성도 유지한다. 호환 projection은
요청할 때만 계산한다. 복사본은 immutable 임시 파일의 수명을 공유하며 마지막 owner가
해제되면 파일도 정리된다. Capture/read 실패 시 미완성 파일을 닫는다. 임시 저장 공간은
snapshot 크기를 수용해야 하며 RSS 측정은 운영 cgroup의 filesystem cache를 포함하지 않는다.
이력은 삭제하지 않는다. 복원 후에는 다음 checkpoint에 필요한
funding 근거만 남기고 이전 decoded state를 해제한다.

Reference 결과는 `.ref.json`이다. 새 checkpoint는 generation별 `.bin` 파일이며
version header·generation metadata·SHA-256 integrity를 갖는다.
`refresh.checkpoint_format`으로 `msgpack_v2`/`msgpack_v1`/`json_v1`을 선택하며 기존
binary와 JSON도 읽는다. Native v2는 private 파일로 복사하며 SHA-256을 검증하므로
원본 파일 교체가 수락한 snapshot을 바꾸지 않는다. Producer·generation·cursor·입력
근거 검증도 유지한다.
손상·누락·generation 불일치는 full로 돌아간다. Checkpoint-first 발행을 유지하며
retention은 두 확장자를 모두 처리한다. 같은 generation의 형식을 바꾸면 reference
marker 발행 후 이전 형식을 정리한다. 정리 실패 시에도 marker가 올바른 파일을 선택한다.
기존 JSON writer callback과 선택적 binary writer를 호환한다.

`capture_checkpoint=True`가 엔진의 기존 기본 동작이다. Resume 금지 producer와
continuation을 발행할 수 없는 flat suffix는 `False`로 캡처와 저장을 생략한다.
Flat audit의 **full** 실행은 다음 refresh가 지원되는 resume으로 전환할 수 있으므로
checkpoint를 캡처한다.

Weekly/최초 flat audit는 resume의 전체 canonical JSON을 임시 파일에 기록하고 객체를
해제한 뒤 full을 실행한다. 거래·equity·MDD·continuation(flat은 flat point)의 모든
문자를 허용 오차 없이 비교한다. 원본 값 전체를 비교하고 파일 integrity도 검증하므로
파생값인 legacy checksum은 비교에서 제외한다. 빠른 C JSON encoder를 유지하므로
audit projection에는 전체 JSON 문자열 할당이 남아 있다. Native capture·발행은
이 projection을 사용하지 않는다. 불일치 latch는 발행 전에 기록하고, 새로 latch된 결과도
쓸 수 없는 continuation을 저장하지 않는다.

Resume의 지표 준비는 timeframe별 선언 budget `required_history_bars`(선언이 없으면 1000)와
새 봉만 사용한다. 기존 raw 입력 검증은 series별로 따로 scan하고 runtime에 필요한
window만 보관한다. 저장한 `warmup_boundary_v1` digest로 cursor의 마지막 지표·신호
행을 검증하고 불일치는 full로 돌아간다. 기존 analyzed 근거는 원래 전체 prefix 검증으로
한 번 호환 재개한 뒤 업그레이드한다. 경계 검증은 미래 모든 거래의 일치를 증명하지
않으므로 주간 exact full audit를 유지한다. 상세는
[엔진 계약](backtest-engine.md#checkpoint-재개-python-엔진)을 따른다.

[Warmup 범위 제한 측정](measurements/reference-checkpoint-warmup-2026-10-15.json)은
파일 capture baseline `0ba32bc`과 범위 제한 resume을 같은 16종목×12,000봉으로
비교한다. 구성별 fresh subprocess 3회씩 발행 포함 시간과 RSS/USS를 측정했다.
두 입력 checkpoint는 v2 binary이며 상태·raw 근거는 같고 analyzed 근거만 각 버전의
검증 계약을 따른다. Prefix 11,901봉 뒤 새 봉은 99개이므로 종목별 지표 입력은
12,000행에서 1,099행으로 줄었다.

| 경로 | 초, 전 → 후 | RSS MiB, 전 → 후 | USS MiB, 전 → 후 |
| --- | ---: | ---: | ---: |
| Full | 5.35 → 5.32 | 275.44 → 273.34 | 239.95 → 237.81 |
| Resume | 5.06 → 4.67 | 498.95 → 416.67 | 463.42 → 381.22 |
| Weekly audit | 11.76 → 11.66 | 629.41 → 621.97 | 462.39 → 426.50 |

표는 중앙값이며 큰 wall time 편차도 기록에 남겼다. 측정된 거래·equity·MDD와
continuation state hash는 모두 같았다. 회귀 테스트는 신규 형식의 full/resume
checkpoint 전체도 비교한다. 과거 raw 전체 prefix scan, tagged 이력 복원, 전체
funding 검증 비용은 남는다. 지표 입력 제한으로 이 비용까지 없어지는 것은 아니다.
먼저 실행한 진단 측정은 audit 시간 이상치를 포함해 별도 보존했다. 이후 prefix 복사를
최적화했으므로 최종 중앙값에 섞지 않는다. 프로세스 peak로 KS cgroup 상한을 확정하지 않는다.

[2026-10-15 후속 측정](measurements/reference-checkpoint-streaming-2026-10-15.json)은
buffer 방식 baseline `35a9dd3`과 파일 capture를 비교한다. 같은 원본 16종목×12,000봉을
구성별 fresh subprocess 3회씩 tracemalloc 없이 실행했다. Resume은 같은 logical
prefix를 측정 전에 준비한 native binary(v1 전/v2 후)에서 시작한다. 표는 wall time과
샘플링한 프로세스 RSS/USS peak의 중앙값이며 발행을 포함하고 parity는 측정 후 확인한다.

| 경로 | 초, 전 → 후 | RSS MiB, 전 → 후 | USS MiB, 전 → 후 |
| --- | ---: | ---: | ---: |
| Full | 6.01 → 5.26 | 502.09 → 275.53 | 466.72 → 240.05 |
| Resume | 6.35 → 5.12 | 680.81 → 495.00 | 587.98 → 459.58 |
| Weekly audit | 13.74 → 11.95 | 854.02 → 626.56 | 587.75 → 462.45 |

성능·continuation hash는 모두 일치했다. Checkpoint 없는 full은 4.21초·RSS274.50 MiB로,
capture의 메모리 peak는 이 경우에 가까워졌지만 capture·검증·발행 비용 약1.05초는 남는다.
Native resume에는 tagged 이력 decode와 객체 복원이, audit에는 canonical JSON
projection이 남아 있으므로 fresh full보다 peak가 높다. 이 프로세스 측정으로 운영 KS의
cgroup 상한 통과를 확정하지 않는다. 위 비교는 `--data-version original`을 사용하며,
`--mode full --no-checkpoint`로 생략한 경우를 측정한다.

이전 [측정 기록](measurements/reference-strategy-memory-2026-10-14.json)에 baseline
`9d7b431`(#394), source/input SHA-256과 fresh subprocess 결과를 고정했다. 동일
frozen 캔들과 초기 legacy JSON checkpoint를 사용해 migration 읽기 비용도 포함한다.
Refresh는 로컬 취득만 대체하고 약한 참조용으로 이력 list를 감싼다. Parity 검증은
측정 종료 후 수행한다.

6종목×4,000 시간봉, 입력 checkpoint 7,782,753 bytes에서 구성별 순차 실행 1회씩의
결과다.

| 경로 | RSS MiB, 전 → 후 | USS MiB, 전 → 후 | Python peak MiB, 전 → 후 |
| --- | ---: | ---: | ---: |
| Full | 245.53 → 190.12 | 185.11 → 146.20 | 52.84 → 46.64 |
| Resume | 310.52 → 237.42 | 273.02 → 182.06 | 87.62 → 61.51 |
| 입력 수정 fallback | 315.41 → 213.67 | 255.27 → 150.70 | 64.62 → 58.42 |
| Weekly audit | 341.08 → 250.62 | 276.00 → 178.30 | 99.65 → 61.50 |
| Public refresh, 1전략 | 209.41 → 187.75 | 162.03 → 145.17 | 52.90 → 46.67 |
| Public refresh, 3전략 | 238.95 → 199.84 | 165.06 → 148.25 | 56.64 → 46.71 |

여섯 구성 모두 성능·continuation hash가 일치했다. 둘째·셋째 전략 경계의 이전 이력
생존은 2개에서 0개가 됐다. 큰 16종목×12,000봉 weekly audit(legacy 입력
58,057,286 bytes)는 RSS **1256.34 → 855.23 MiB**, USS
**1164.02 → 653.89 MiB**, Python peak
**687.57 → 431.94 MiB**였고 hash가 일치했다.
새로 발행한 binary checkpoint는 43,650,642 bytes였다.

Tracemalloc을 끈 큰 audit의 순차 3회 반복은 **19.05–21.67 → 13.73–17.04초**,
중앙값 **19.36 → 14.37초**였다.
Sampled RSS 범위는 **1017.12–1029.67 → 622.23–668.75 MiB**였다.
이 회차들에서는 실행 시간 증가가 관측되지 않았다. 최초 Python token encoder는
시간이 늘어 최종안에서 제외했으며, 최종 수치는 C encoder와 직접 binary 발행을 쓴다.

단계별 RSS/USS는 경계 snapshot, Python peak는 구간 최대다. 추적·sampling 비용이
있어 시간 비교에서는 추적을 끈다. 원본 데이터·지표·timeline·전체 continuation 상태와
canonical checksum/audit JSON 비용은 남는다. 큰 traced 두 회차 모두 로컬 2 GiB
미만이었지만 macOS synthetic만으로 운영 KS Linux cgroup 통과를 보장하지 않는다.
#394 rollout acceptance는 열려 있으며 운영 데이터·서비스는 사용하거나 변경하지 않았다.

[MessagePack](https://msgpack-python.readthedocs.io/en/latest/api.html)은 중첩 형태가
다른 checkpoint 상태를 담는다. Feather/Parquet는 열 구조가 일정한 이력에 적합하며,
전체 checkpoint에 적용하려면 테이블 schema·재조립 설계가 필요해 이번 범위와 구별한다.

```bash
uv run --all-extras --group test --with psutil==7.2.2 python scripts/profile_reference_memory.py --source-root . --fixture /tmp/ohlryn-memory-followup --prepare --bars 4000 --pairs 6
uv run --all-extras --group test --with psutil==7.2.2 python scripts/profile_reference_memory.py --source-root . --fixture /tmp/ohlryn-memory-followup --mode refresh --strategies 3 --output /tmp/ohlryn-memory-refresh3.json
uv run --all-extras --group test --with psutil==7.2.2 python scripts/profile_reference_memory.py --source-root . --fixture /tmp/ohlryn-memory-followup --mode audit --no-tracemalloc --output /tmp/ohlryn-memory-audit-time.json
```

Refresh마다 다른 output stem으로 새 발행 디렉터리를 사용해 cadence skip을 막는다.
같은 harness·frozen fixture의 `--source-root`를 추출한 baseline으로 바꿔 비교한다.

## 무포지션 시점

`refresh.flat_point`는 이후 갱신이 전체 이력을 다시 돌리는 대신 재시작할 수 있는
지점을 기록한다. 모든 전략이 행동하는 봉 가운데, 그 봉 뒤에 포지션이 없었고 다음
그런 봉 뒤에도 없었으며 그사이 체결도 없었던 가장 최근 봉이다. 둘째 조건은 재시작
실행이 첫 봉의 신호를 읽지 않기 때문이다. 바로 다음 봉에서 아무 일도 없었어야 한다.
무포지션 동안 걸어 둔 grid 사다리는 열린 것으로 보지 않는다. 포지션이 없으면 엔진이
다음 봉에서 사다리를 다시 계산하기 때문이다.

기록에는 그 봉의 `timestamp`(봉 시작 시각), 그때의 계좌 `equity`(전부 실현), 그리고
그 지점에서 재시작할 때의 전제인 `producer_fingerprint`(엔진·runner·전략 소스),
`identity_fingerprint`(시뮬레이션 설정), `history_fingerprint`(`timestamp` 또는 그
이전에 시작한 저장 캔들·funding 행 전체의 digest)가 들어간다. `null`은 그런 봉이
없었다는 뜻이다. 예를 들어 둘째 봉부터 끝까지 포지션을 들고 있었거나, checkpoint
재개 구간 내내 포지션을 들고 있었던 경우다. 이 필드를 모르는 reader는 무시한다.

자체 checkpoint가 없는 전략은 새 데이터가 들어오면 이 지점에서 재시작한다. 새
엔진과 새 전략 인스턴스가 `timestamp`부터 `equity`를 현금으로 삼아 실행하고, 그 앞의
warmup(`required_history_bars`, 선언이 없으면 1000)을 먼저 읽는다. 무포지션
시점까지 발행한 결과는 그대로 두고 그 뒤에 이번 실행의 거래를 주문 번호를 이어서
붙이며, drawdown은 이어 붙인 곡선 전체로 다시 계산한다. 로그는
`FLAT_RESUME_SUCCESS reason=flat_point:<timestamp>`다. 무포지션 시점이 없거나
`null`이거나 형식이 잘못됐거나, 30일보다 오래됐거나, 다른 producer·설정에서
기록됐거나, 그 시점 또는 그 이전 저장 행이 바뀌었으면 전체를 다시 실행하고 사유를
남긴다.

producer마다 첫 재시작은 전체 실행도 함께 돌려 그 결과를 발행하고, 둘이 정확히
같을 때만 `refresh.flat_restart_verified`를 기록한다. 그 뒤로는 기존 주간 감사가
둘을 비교한다. 어느 쪽에서든 불일치하면 기존 resume-policy 잠금을 쓰고, 그 전략은
producer가 바뀔 때까지 전체를 다시 실행한다.

## 동적 역사 유니버스

selector-only 전략(고정 `instruments` 없이 `live.instrument_universe`만 선언)은 현재
전략 파라미터와 selector를 사용하고, 후보 검증에 쓴 역사적 후보 집합을 그대로 쓴다.
build가 로컬 봉과 분류 근거로 해석한 **활성·상장폐지** 종목이며, release가 bot 문서 옆
`payload/candidate/universe-membership.json`에 싣는다. refresh는 `--config` 문서의
디렉터리에서 이 파일을 읽으므로 data에 목록 파일이나 분류 metadata가 없는 서버도 같은
집합을 쓴다. 정렬한 종목, 해시, membership 출처(파일 bytes가 아니라 문서와 전략 id.
파일은 봇의 모든 selector-only 전략을 담는다)를 근거 이름
`candidate-membership-cohort-v1`로, 종목별 캔들 범위와 함께 기록한다. 기존 엔진은
시뮬레이션 시점에 유효한 봉만 보며 필요 이력 조건도 적용한다. 그 시점에 봉이 없으면
후보가 아니다. 오늘의 활성 registry나 호스트의 로컬 저장소로 후보 집합을 대체하지 않는다.
membership 파일이나 전략 항목이 없으면 둘을 밝히고 refresh가 실패한다. 상장폐지 여부는
refresh 시점에 고정 목록과 같은 규칙(저장 봉이 최신 종목보다 백테스트 상장폐지 기준 이상
뒤처지고 **그리고** 거래소가 더는 상장하지 않음)으로 정한다. 상장폐지 종목은 그 역사적
경계까지, 활성 종목은 요청한 완료봉까지 도달해야 한다. 후보 집합은 새 release에서만
바뀐다. build 이후 live selector가 새로 편입한 종목은 live에서 거래하지만 다음 후보 전까지
reference에는 들어가지 않는다.

## Console

Performance는 참조 거래 수, 실현 최대 낙폭(`trade_mdd`), 참조 자산/최고점,
데이터 범위와 생성 시각을 보여 준다. Bot Detail은 기존 참조
거래 overlay를 유지하고 인증된 기존 `/risk_status` 조회로 거래를 제공한다.
제거한 백테스트 실행 라우트는 복원하지 않는다.
거부된 참조는 이유와 시각을 표시하며 정상 성적이나 거래 overlay에 기여하지 않는다.

## 합성 이관 회귀 근거

`tests/fixtures/reference/synthetic-22-instances.json`은 중립적인 합성 봇 10개와
전략 인스턴스 22개로 공개 비교 형식만 검증한다. 그중 7개는 거래소·파라미터 또는
역사적 universe 증명을 의도적으로 다르게 둔다. 비공개 프로젝트의 전략 이름,
파라미터, 경로, 호스트, 관측값은 이를 소유하는 전략 프로젝트에만 남긴다.

최근 거래가 없는 경우와 실제 캔들 지연은 별도 테스트로 검증한다.
