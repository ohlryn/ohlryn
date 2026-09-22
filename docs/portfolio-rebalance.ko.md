# 포트폴리오 목표

`IStrategy.portfolio_rebalance_enable = True`로 이벤트 기반 백테스트와 라이브의
포트폴리오 실행을 활성화한다. 기본값은 비활성이다. 동기 콜백
`portfolio_request(current_time, instrument_ids)`와 비동기 콜백
`portfolio_weights(request, instrument_ids)`를 구현한다. `PortfolioRequest`,
`PortfolioTarget`, `PortfolioWeight`는 `ohlryn.strategy`에서 import한다.

Request는 닫힌 signal bar, code/config revision, data fingerprint와 data-through,
필요한 long/short 개수, 상대 수량 deadband를 식별한다. 첫 signal 전에는 `None`을
반환한다. 양수 weight의 합은 1이며 중복 없이 정확한 슬롯 수를 채워야 한다.
전체 유니버스를 분석한 뒤 request를 계산하고, signal 이후 데이터는 identity에서
제외한다. 엔진은 capital allocation도 revision에 포함한다.

`portfolio.target.v1:{strategy_id}`에 주문 전 불변 목표를 저장한다. 같은 request는
재랭킹하지 않고 저장된 weight를 복구한다. signal/revision/data가 바뀌면 새 목표다.
`portfolio_snapshot`이 전략에 바인딩된다. 이 모드에서는 개별 signal entry/exit,
`rank_candidates`, `custom_exit`, `adjust_trade_position` 대신 portfolio가 diff를
실행한다. 손절, 익절, 강제 청산, 계좌 risk 정책은 계속 적용한다.

라이브 예산은 `account.total_equity * capital_weight`를 한 번 계산한다. 이미 포함된
미실현손익을 다시 더하지 않는다. 가용 증거금과 risk entry scale에 맞춰 모든 슬롯을
동일 비율로 축소한다. 목표 수량과 알려진 close/reduce delta의 최소주문·수량 정밀도를
첫 리밸런싱 주문 전에 검사한다. 보호 청산은 이 사전 검사와 무관하게 우선할 수 있다.
백테스트는 기존 계좌의 현금 기준 주문 허용 규칙을 유지한다. 유지 포지션의 미실현
이익을 현금으로 간주하지 않고 close/reduce로 실현할 손익과 반환 증거금을 반영한다.
비용·슬리피지로 목표가 어긋날 수 있으므로 최종 대조가 완료 여부를 결정한다.

실행 순서는 CLOSE → REDUCE → SYNC → OPEN → INCREASE → RECONCILE다.
라이브는 주문 종료, 영속 체결 반영, venue position/balance 일치를 확인한 뒤 전진한다.
신규 진입은 순차 실행한다. 전송 전 주문 identity를
`portfolio.execution.v1:{strategy_id}`에 저장하며, coordinator가 잊은 주문은 영속 체결
증거로 확인한다. 불명확한 identity는 추가 주문을 막는다. 운영 관측의
`selection.last_rebalance`에서 실행 상태를 확인할 수 있다.

거절·부분 체결·슬롯/방향/수량 불일치·조회 실패는 `INCOMPLETE`다. 확인된 실패 후에는
최소 60초 뒤 재시도한다. 완료된 같은 목표는 재기동해도 주문하지 않는다. 보호 청산,
risk 중단, 완료 후 drift는 같은 목표를 중단하며 자동으로 빈자리를 다시 채우지 않는다.
새 목표 또는 운영자의 원인 확인이 필요하다. checkpoint를 수동 변경하는 방식은
자동 복구 절차가 아니다.

초기 계약은 strategy별 단일 설정만 지원하며 pair override는 거부한다. 라이브는
MARKET 실행과 local 손절/익절만 지원한다. 모든 주문은 runner admission과 coordinator를
통과한다. Dry run은 목표 생성·사전 검사만 증명하고 체결 완료를 증명하지 않는다.
실제 운영 유니버스·설정·닫힌 데이터 구간을 검증한 뒤 별도 승인된 canary를 실행한다.
합성 fixture 동등성만으로 운영 동등성을 선언하지 않는다.
