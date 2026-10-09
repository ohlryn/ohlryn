# 시간별 참조 백테스트

참조는 설정된 전략 하나의 과거 시뮬레이션이다. 실시간 RiskManager 상태와는 별개다.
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
  실주문 활성화, 검증 영수증 경로, RiskManager 정책은 제외한다.
  동적 registry의 구성 종목은 근거 자료이며 live selector의 식별 정보가 아니다.
- `data_start`와 `data_end`는 실제 사용한 캔들 범위다. `data_end`는 완전히 확보한
  마지막 주 timeframe 봉의 UTC **종료 경계**이며 마지막 거래 시각이 아니다.
  보조 timeframe을 포함한 각 시계열의 범위 기록은 거래소·종목·timeframe·마지막
  시작/종료 시각·완전성을 포함한다.
- `generated_at`은 발행 시각이다. `coverage`는 획득/검증 근거와 요청 기준 시각을
  기록한다. 거래 목록으로 이를 추론하지 않는다.
- `trades`, `equity_curve`, `trade_mdd`, 선택적인 `risk_managed_trades`는 기존 형식을
  유지한다. 데이터가 완전하면 거래가 없는 평탄한 결과도 유효하다.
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
실패로 남긴다. Funding은 실제 원천 조회 근거를 사용하며 고정 정산 주기를 만들어
가정하지 않는다. 파일 해시에 연결된 별도 메타데이터가 성공적으로 조회한 구간을
기록한다. 검증 없는 레거시 파일은 빈 임시 저장소에서 필요한 전체 구간을 재조회한다.
이후에는 검증된 구간을 재사용하고 뒤의 누락 구간만 조회한다. 실패한 조회는 관측 범위를
늘리지 않으며 파일 내용이 바뀌면 근거가 무효가 된다. 유료 데이터 획득은 이 변경의 범위가 아니다.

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
warmup(`max(1000, required_history_bars)`)을 먼저 읽는다. 무포지션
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
데이터 범위와 생성 시각을 실시간 위험 상태/낙폭과 구별한다. Bot Detail은 기존 참조
거래 overlay를 유지하고 인증된 기존 `/risk_status` 조회로 거래를 제공한다.
제거한 백테스트 실행 라우트는 복원하지 않는다. RiskManager가 비활성이어도 참조는 보인다.
거부된 참조는 이유와 시각을 표시하며 정상 성적이나 거래 overlay에 기여하지 않는다.

## 합성 이관 회귀 근거

`tests/fixtures/reference/synthetic-22-instances.json`은 중립적인 합성 봇 10개와
전략 인스턴스 22개로 공개 비교 형식만 검증한다. 그중 7개는 거래소·파라미터 또는
역사적 universe 증명을 의도적으로 다르게 둔다. 비공개 프로젝트의 전략 이름,
파라미터, 경로, 호스트, 관측값은 이를 소유하는 전략 프로젝트에만 남긴다.

최근 거래가 없는 경우와 실제 캔들 지연은 별도 테스트로 검증한다.
