# Ohlryn

Ohlryn(올린)은 외부 전략을 위한 research-to-live 트레이딩 프레임워크입니다.

처음이시라면 [백테스트 가이드](guide/index.md)가 전략 하나를 설치부터 결과
해석까지 데려갑니다. 아래 문서들은 그 가이드가 링크하는 계약입니다 — 무엇이
참인지를 규범으로 진술하며, 정확한 규칙이 필요할 때 보시면 됩니다.

## 전략 작성과 실행

- [전략 소스 계약](strategy-contract.md) — canonical import, 콜백, 주입되는
  서비스, 호환성 목록, capability 상태.
- [외부 전략 로더](strategy-loader.md) — 신뢰 workspace 소스, 결정적 카탈로그
  진단, 명시적 클래스 선택.
- [지표 레퍼런스](indicators.md) — 공개 callable 55종 전체, 필요한 OHLCV 입력,
  파라미터, 반환값, 인과적 warm-up 동작.
- [백테스트 엔진](backtest-engine.md) — 실행 가능한 백테스트. 캔들당 고정 단계
  순서, pandas DataFrame 전략 콜백, point-in-time 시그널, 다음 시가 체결,
  결정적 아티팩트, fail-closed 미지원 범위.

## 런 설정

- [설정·계좌·비용](config-and-account.md) — 해석된 설정 하나가 무엇을
  진술하는지, 그리고 어떤 어휘로 진술하는지.
- [백테스트 config JSON Schema](backtest-config-schema.md) — 버전이 매겨진
  Complete config·Profile config·Strategy config 리소스와 스키마/런타임 경계.

## 엔진이 정하는 것

- [실행 정책과 단계 순서](execution-policy.md) — 한 캔들 안에서 단계가 풀리는
  순서, 그리고 왜 청산이 선언된 스톱보다 먼저인지.
- [마크·청산 리스크 커널](risk-kernel.md) — 마킹 정책, 유지증거금, 각 마진
  정책에서 breach가 뜻하는 것.
- [비용 회계 커널](cost-kernel.md) — 비례 수수료와 슬리피지, funding, 비용 원장.
- [거래 런타임 계약](trade-runtime-contract.md) — canonical 런타임 모델 패리티,
  legacy 코덱 fallback, 제외된 vector 전용 동작.
- [읽기 전용 자산배분 커널](allocation-kernel.md) — 임의 Python 목표 전략,
  완료 기간 context, 결정론적 정수 dry-run intent.
- [자산배분 백테스트 루프](allocation-backtest.md) — 리밸런싱 포트폴리오가 걷는
  달력, 익일 시가 체결, 선언된 강제 방어, 회전 비용, 런이 멈추는 경우.

## 데이터와 아티팩트

- [캔들 입력](candles.md) — 모든 데이터 소스가 정규화해 들어오는 불변 캔들·
  프레임 계약.
- [market data 계약](market-data.md) — canonical CandleFrame 정체성,
  interval-complete 읽기, 전략 DataFrame 투영, 소스 어댑터, historical/live
  생애주기, 애플리케이션 질의 경계.
- [시장 데이터 수집](market-data-acquisition.md) — 공개 거래소 캔들과 파생
  시리즈를 바로 그 레이아웃으로 받아오기: 검증된 아카이브, 현재 REST 계약,
  그리고 부재·실패·구멍을 어떻게 갈라 두는지.
- [trading calendar 런타임](trading-calendar.md) — canonical 프로필,
  주문 가능성과 다음 개장 의미, 캔들 겹침 필터링, 라이브러리 기반 NYSE 휴장·
  조기 종료 경계.
- [런 아티팩트와 난수](run-artifacts.md) — 발행된 런이 무엇을 증명하는지, 어떻게
  저장되는지, seed 계약.
- [런 아티팩트 리포팅](run-artifact-reporting.md) — 엄격한 v1 아티팩트 읽기,
  불변 canonical 리포트 입력, 스칼라와 구조화 metric 값, 그 위에 등록되는
  query-time 지표 묶음 definition.

## 라이브 거래

- [라이브 거래소 접속](live-exchange.md) — 인증된 connector transport, 정규화된
  venue 관측, reconnect 동작.
- [라이브 실행 생명주기](live-execution.md) — canonical 주문 identity, 단조 누적
  체결, fail-closed cancel, checkpoint recovery, stateless query/command 경계.

## 파라미터 선택

- [워크포워드 윈도우](wfa-windows.md) — 윈도우 계획이 어떤 입력의 함수인지, 첫
  윈도우가 지나서 여는 warm-up 예산, 자정 경계, 잘린 후미를 거부 대신 무엇으로
  표시하는지.

- [워크포워드 탐색](wfa-search.md) — 무엇을 시도할 수 있는지, 승자가 어떻게
  정해지는지, 네 잣대와 그 숫자가 말해 주지 않는 것, 그리고 나오는 스케줄과 증언.

## 검증

- [범용 검증 도구](validation-tools.md) — 몬테카를로 거래 재표본추출과 캔들
  섭동, 리스크 컷오프를 패키지 밖에 두는 메커니즘/정책 경계, seed 계약.
