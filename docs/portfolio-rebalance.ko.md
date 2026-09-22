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
제외한다. 엔진은 capital allocation과 instrument universe도 revision에 포함한다.
일정 변경에도 cycle 경계를 보존하려면 선택적 `next_rebalance_at`을 지정한다.

`portfolio.target.v1:{strategy_id}`에 주문 전 불변 목표를 저장한다. 같은 request는
재랭킹하지 않고 저장된 weight를 복구한다. 같은 signal이거나 저장된
`next_rebalance_at` 이전에 request가 바뀌면 목표를 교체하지 않고 거부한다.
재기동에서는 code/config/universe/닫힌 signal 데이터를 다시 검증한다.
다음 cycle에서는 새 목표를 만들 수 있다.
`portfolio_snapshot`이 전략에 바인딩된다. 이 모드에서는 개별 signal entry/exit,
`rank_candidates`, `custom_exit`, `adjust_trade_position` 대신 portfolio가 diff를
실행한다. 손절, 익절, 강제 청산, 계좌 risk 정책은 계속 적용한다. target 검증이나
유니버스 분석 실패도 기존 포지션의 손절·익절을 중단하지 않는다.

`portfolio_rebalance_due(current_time)`를 구현해 새 transaction 시작일을 제한한다.
기본값은 기존 전략과 호환되는 `True`다. `False`이면 관측용 target은 준비하지만
새 청산·축소·진입·증액 transaction은 시작하지 않는다. 이미 시작된 같은 target의
transaction은 복구할 수 있고, 완료·보호 중단 target은 자동 보충하지 않는다.
수동 진입은 이 일정 판정과 별개로 기존 명시적 운영 제어를 사용한다.

라이브 예산은 `account.total_equity * capital_weight`를 한 번 계산한다. 이미 포함된
미실현손익을 다시 더하지 않는다. 가용 증거금과 risk entry scale에 맞춰 모든 슬롯을
동일 비율로 축소한다. 목표 수량과 알려진 close/reduce delta의 최소주문·수량 정밀도를
첫 리밸런싱 주문 전에 검사한다. 보호 청산은 이 사전 검사와 무관하게 우선할 수 있다.
백테스트는 기존 계좌의 현금 기준 주문 허용 규칙을 유지한다. 유지 포지션의 미실현
이익을 현금으로 간주하지 않고 close/reduce로 실현할 손익과 반환 증거금을 반영한다.
비용·슬리피지로 목표가 어긋날 수 있으므로 최종 대조가 완료 여부를 결정한다.

포트폴리오 수량은 `IExchange.round_amount_down`으로 거래소 lot step에 맞춰 내린다.
각 슬롯 배정 수량을 넘기지 않는다. Binance·Bybit 일반 `round_amount`와 실제 주문
전송(진입·증액·부분 축소·보호)도 내림하며 가격 tick 반올림은 유지한다.
주문 `params`로 수량을 덮어쓰면 거부한다. 내림 결과가 0이거나 최소수량·최소명목
미만이면 기존 skip/local rejection으로 처리하고 최소량으로 올리지 않는다.
전체 청산의 보유량 cap과 기존 reduce-only 정책은 유지한다. 가격 없는 시장가 주문의
최소명목 검사는 호출자의 가격/preflight 또는 거래소 거부에 의존한다.
내림 후에도 최소수량·최소명목을 검사하고, 한 슬롯이라도 거래 불가능하면 전체
사전 검사를 중단한다. 내림 정규화를 지원하지 않는 connector도 명시적으로 거부한다.
슬롯 계산과 증감 수량의 뺄셈은 정규화 전에 십진수로 계산하며, 정규화한 슬롯별
금액과 합계가 배정액·포트폴리오 예산을 넘으면 거부한다. 라이브는 기존 상대 수량
허용 편차를 쓰지 않고 거래 가능한 증액·감액을 모두 실행한다. lot·최소수량·최소명목
조건 때문에 주문할 수 없는 잔여만 dust다. 완료와 같은 target 재기동에 같은 규칙을
적용하며 checkpoint의 `dust`에 방향·수량·명목금액·캡처 equity 대비 비율을 기록한다.
누락·반대 방향 슬롯은 dust가 아니며, 목표 슬롯 자체가 최소주문 미만이면 첫 청산 전에
사전 검사를 중단한다.

체결 이력을 기존 이진 연산으로 재생한 값이 원장 현재 수량과 정확히 일치할 때만
십진수 수량을 복원한다. 같은 주문의 부분체결 행 덮어쓰기 등 불완전한 이력은
거부한다. 진입 체결 증거가 없으면 기록된 현재 수량을 보존한다. 원장과 공유 Trade
모델 자체는 바꾸지 않는다.

선택적 `ExchangePosition.releasable_margin`은 청산 시 반환되는, 수량에 비례해
귀속할 수 있는 현재 증거금이다. Binance cross의 `positionInitialMargin`을 사용하며
원가 기준 `initial_margin`과 분리한다. isolated·미확인 담보 반환을 비례식으로 추정하지
않는다. 같은 방향의 전략 소유 수량 비율만 인정하고 반대 방향 owner가 섞이면
거부한다. 해당 증거가 없는 기존 connector는 보수적인 원가 추정을 유지한다.
이미 equity/free에 포함된 미실현손익은 다시 더하지 않으며 다른 전략·주문 점유분은
가용액에 포함하지 않는다. CLOSE·REDUCE 뒤 SYNC에서는 fresh position/balance로
남은 전체 거래 가능 목표를 채울 수 있는지 확인한 뒤 OPEN으로 간다. 이후 주문도
fresh free를 검사한다. 수수료·슬리피지·가격 변동·동시 계좌 변경은 실행을 중단시킬
수 있으며, 수량 산정 시점 한도가 이후 평가금액까지 보장하는 것은 아니다.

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
