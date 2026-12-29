---
title: "포트폴리오 비중 조정"
section: "엔진 동작 원리"
purpose: "여러 종목의 비중을 함께 조정하는 전략에 사용하는 콜백을 확인합니다."
---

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

캔들 전략은 기존 request 콜백에서 `candle_portfolio_request(self, current_time,
instrument_ids, ...)`를 반환할 수 있다. `signal_at`, `data_through`,
`next_rebalance_at`, `history_bars`, `min_history_bars`, 슬롯 수와 deadband를
선언한다. source/공개 파라미터 지문·캔들 수치 정규화·요청 캐시는 공통 생성기가
맡는다.

전략은 랭킹과 그 계산에 필요한 입력 창을 선언하며 데이터 길이는 양의
정수다. 성공적으로 저장된 목표만 다음 경계까지 재사용하고, 실패하면 입력을 다시
읽는다. 재기동 시 새 전략 인스턴스는 입력을 다시 검증한다. 캔들 외의 별도 identity는
기존처럼 `PortfolioRequest`를 직접 반환할 수 있다.

자동 설정 지문은 클래스에
`str`·`bool`·`int`·`float`·`list`·`dict` 기본값으로 선언한 설정의 현재 값을 포함한다.
인스턴스에만 선언했거나 그 외 기본값 타입을 쓰는 전략은 직접 `PortfolioRequest`에
완전한 revision을 제공해야 한다.

`portfolio.target.v1:{strategy_id}`에 주문 전 불변 목표를 저장한다. 같은 request는
재랭킹하지 않고 저장된 weight를 복구한다. 같은 signal이거나 저장된
`next_rebalance_at` 이전에 request가 바뀌면 목표를 교체하지 않고 거부한다.
재기동에서는 code/config/universe/닫힌 signal 데이터를 다시 검증한다.
다음 cycle에서는 새 목표를 만들 수 있다.

`portfolio_snapshot`이 전략에 바인딩된다. 이 모드에서는 개별 signal entry/exit,
`rank_candidates`, `custom_exit`, `adjust_trade_position` 대신 portfolio가 diff를
실행한다. 손절, 익절, 강제 청산, safety-control은 계속 적용한다. target 검증이나
유니버스 분석 실패도 기존 포지션의 손절·익절을 중단하지 않는다.

`portfolio_rebalance_due(current_time)`를 구현해 새 transaction 시작일을 제한한다.
기본값은 기존 전략과 호환되는 `True`다. `False`이면 관측용 target은 준비하지만
새 청산·축소·진입·증액 transaction은 시작하지 않는다. 이미 시작된 같은 target의
transaction은 복구할 수 있고, 완료·보호 중단 target은 자동 보충하지 않는다.
수동 진입은 이 일정 판정과 별개로 기존 명시적 운영 제어를 사용한다.

같은 판정이 target을 시도하는 기간도 정한다. 지정가로 호가하는 거래소(아래)에서
세션이 끝날 때 끝나지 않은 target은 전략이 아직 시작할 수 있는 동안에만 다음 세션으로
이월한다. 더 이상 시작하지 않는 세션으로 넘어가면 멈춘다.

시작 구간이 그 target의
주기를 시작하지 못한 채 지나가면 — target을 만들지 못함(캔들·참조 데이터 누락),
시작 실패, 도중 중단 — 마지막으로 본 사유와 함께 `리밸런싱 건너뜀` 알림을 한 번 보낸다.
구간 밖에서 처음 만나 시작하지 않은 target도 같다: 구간 내내 run이 내려가 있었거나 구간
뒤에 배포한 경우다. 각각 재기동을 포함해 한 번만 알리고 그 target으로는 주문하지 않는다.

전략 `calendar` 밖의 포트폴리오 판단은 답하지 않고 보류하며, 다음 세션이 열릴 때 다시
묻는다. 일봉은 미국 세션이 닫혀 있는 UTC 자정에 마감하므로 미국 주식 포트폴리오는
개장 시각에 판단한다.

두 엔진의 예산은 전략 callback과 같은 기존
`get_capital(strategy_id, include_unrealized=...)` 경로로 계산한다.
`strategy_params.capital_basis`는 `account_equity`(잔고 + 모든 소유자의 미실현
손익에 weight 한 번 적용) 또는 `realized`(잔고 × weight)다.

`PortfolioStrategy` 기본값은 account_equity이며 하위 전략이 선언한 realized
기본값은 유지한다. 라이브는 증거금 사전 검사와 같은 최신 잔고·계좌 손익으로
executor를 갱신한다. 예산·기준은 사이클 동안 고정하며, 새 계좌 관측으로 예산을
늘려 재배정하지 않는다. 같은 고정 target의 자산 기준 변경은 거부한다.

`capital_weight`는 수량을 정할 때 쓰는 예산의 상한이며 그 뒤에는 쓰지 않는다.
주문하는 동안에는 두 가지를 확인한다. 종목의 보유량, 아직 끝나지 않은 주문, 이번
주문의 합이 정한 수량을 넘지 않는지와, 남은 주문을 가용 잔고로 살 수 있는지다.
보유분의 현재 평가액은 예산과 다시 견주지 않는다. 도중에 가격이 올라도 주문을
자르지 않고, 다 채운 목표를 미완료로 두지 않는다.

증액 주문을 보내기 전에, 보유량을 정한 수량보다 크게 만들 저장된 주문은 거둔다.
같은 종목을 전략 보유로 등록한 경우가 그렇다. 그래도 모자란 수량이 있으면
보유량을 기준으로 다시 계획한다.

가용 잔고가 남은 시장가 주문에 모자라면 수량을 줄이지 않고 `INCOMPLETE`로 멈춘다.
`reason`에 필요한 금액과 가용 금액을 적고 부족은 한 번만 알린다. 다시 시도할 때마다
그때의 잔고와 견준다. 재시도 사이에는 단계를 시작할 때의 잔고에서 이미 보낸 몫을
뺀 금액도 넘지 않는다. 거래소 잔고가 자기 체결보다 늦게 갱신돼도 같은 돈을 두 번
쓰지 않는다.

지정가 주문에는 축소 예외가 하나 있다. 매수·증액 전에 미체결 주문이 정리된
상태에서 최신 free가 남은 목표의 최대 지정가 비용보다 부족하면, 남은 매수 수량만
같은 비율로 줄이고 거래소 lot 단위로 내린다. 이미 체결된 보유량은
보존하며, 이 조정으로 보유 주식을 팔거나 자금 회복 후 목표를 다시 늘리지 않는다.

축소 후 최소 주문에 못 미친 신규 진입분은 현금으로 둔다. 가용 자금으로 남은 주문을
하나도 낼 수 없으면 기존 계획을 `INCOMPLETE`로 보류해 재시도한다. 시장가 주문은 줄이지 않으며, 반대 방향 소유자의 순증거금 계획은 기존 규칙을 유지한다.

예를 들어 저장된 RWM 47주 목표에 USD free가 672.36이고 현재가가 14.255라면,
최대 50bps 지정가를 소수 넷째 자리로 내린 비용은 673.3314다. 첫 호가는 47주를
감당하더라도 목표를 46주로 줄여 이어 산다.

새 주문을 반환하기 전에 축소 수량과
`funding_adjustment`(시각·free·기존 필요 비용·변경 전후 수량)를 checkpoint에 저장한다.
재시작해도 줄인 목표를 유지하고 체결된 청산을 반복하거나 빠진 1주를 다시 채우지 않는다.
이전 엔진이 저장한 목표와, 미체결 호가를 취소한 뒤 주문이 정리된 OPEN/INCREASE 단계에도
같은 규칙을 적용한다.

같은 방향 소유자에서는 기존 동일 비율 증거금 축소를 유지한다. 반대 소유자에서는
실제 계좌 순포지션을 기준으로 전체 목표의 CLOSE→REDUCE→OPEN→INCREASE 단계를
감당할 수 있는지 검사한다. 상쇄된 가상 소유량에 증거금을 비례 환급하지 않는다.
논리 청산·감축도 새 순포지션을 만들어 증거금이 필요할 수 있고, 신규 진입도
순위험을 줄이거나 0을 지나 다시 키울 수 있다. 부족하면 첫 주문 전에 중단하며,
현재 증거금의 선형성을 확인할 수 없으면 여력을 만들지 않고 명시적으로 실패한다.

계좌 공통 잠금으로 운영자 주문·보류 청산 재개까지 제출을 직렬화한다. 최신 검사에는
일반·보호·취소 요청 중·결과 불명 주문의 잔여량이 포함된다. 미체결 매수·매도를 각각
고려해 부분체결 순서에 의존하지 않고, 거래소 free에 이미 반영된 예약은 중복 차감하지
않는다. 이전 단계의 실제 반환 증거금은 다음 단계에 쓸 수 있지만 같은 단계의 다른
종목 체결을 미리 가정하지 않는다.

첫 주문 전에 수량 정밀도·최소치를 확인하고
전송마다 최신 계좌·소유권을 다시 확인한다. 비용·가격 변화·불명확한 전송 때문에
고정 목표가 미완료로 남을 수 있다. 보호 청산은 사전 검사와 무관하게 개입할 수 있으며
백테스트는 기존 현금·증거금 주문 허용과 최종 대조를 유지한다.

포트폴리오 수량은 `IExchange.round_amount_down`으로 거래소 lot step에 맞춰 내린다.
각 슬롯 배정 수량을 넘기지 않는다. Binance·Bybit 일반 `round_amount`와 실제 주문
전송(진입·증액·부분 축소·보호)도 내림하며 가격 tick 반올림은 유지한다.
주문 `params`로 수량을 덮어쓰면 거부한다.

내림 결과가 0이거나 최소수량·최소명목
미만이면 기존 skip/local rejection으로 처리하고 최소량으로 올리지 않는다.
전체 청산의 보유량 cap과 기존 reduce-only 정책은 유지한다. 가격 없는 시장가 주문의
최소명목 검사는 호출자의 가격/preflight 또는 거래소 거부에 의존한다.
내림 후 최소 수량과 최소 주문 금액을 검사한다. 가격 오류나 수량 내림을 지원하지
않는 커넥터는 기존처럼 사전 검사에서 거부한다.

시장가와 지정가 모두 최소 주문에 미달하는 신규 진입분은 현금으로 둔다. 같은 방향의
보유 종목은 목표 전체가 최소치에 못 미치면 기존 수량을 유지한다. 신규 진입이 모두
불가능해도 주문 가능한 청산은 진행한다.

목표에서 빠지거나 방향이 바뀐 보유분의 전량 청산은 감축 전용(reduce-only)으로 낼 수
있으면 최소 주문 금액을 적용하지 않는다. 거래소가 감축 전용 주문을 이 기준에서
제외하기 때문이다. 라이브에서는 계좌 순포지션이 같은 방향으로 그 수량 이상이어야 하며,
감축 접수 단계가 다시 확인하고 감축 전용으로 보낸다. 백테스트는 선물 종목에만 예외를
적용하고 현물 매도에는 최소 금액을 그대로 적용한다. 최소 수량과 거래 단위는 항상
지키며, 신규 진입·증액·부분 축소에는 최소 금액도 그대로 적용한다.

그래도 청산할 수 없으면 그 보유분을 유지하고 반대 방향으로도 진입하지 않는다.
라이브 회차는 이때 `COMPLETE`가 아니라 `INCOMPLETE`로 끝난다. `reason`과
`progress.unfinished_symbols`에 종목을 남기고 한 번 알린다. `completed_at`이 있으므로
더 주문하지 않고 완료된 회차처럼 변동만 감시하며, 다음 새 목표에서 청산을 다시 시도한다.

이 보유분의 증거금은 가용 잔고에 더하지
않고 평가액 기준으로 전략 예산에서 차감한다. 같은 방향의 보유를 유지할 때도
최소치 미달로 줄일 수 없는 보유분의 증거금을 새 주문에 쓰지 않는다.
가용액을 나누는 기준에는 건너뛴 종목의 원래 비중도 포함한다. 남은 예산이나 가용 잔고가 부족하면
나머지 목표를 같은 비율로 줄인다.

다른 종목의 배정액을 늘리지 않으므로
롱과 숏의 합계가 달라질 수 있다. 체크포인트의 `skipped_minimum`에는 종목별로
현금은 `null`, 기존 롱 유지는 `1`, 숏 유지는 `-1`을 기록한다. 완료 판정과 재시작에는
이 수량을 쓰고, 새 목표에서 최소 주문을 다시 검사한다.

라이브, Python 백테스트, Rust 백테스트는 새 목표의 수량을 같은 계산
(`ohlryn.strategy.rebalance.size_target`, Rust는 `crates/ohlryn-engine/src/rebalance.rs`)으로
정한다. 예산, 슬롯 수량, 거래 단위 내림, 최소 주문, 유지하는 보유분, 위의 자금 축소가
여기에 들어간다.

계좌는 각 경로가 읽고 가용액·해제 증거금·비용률을 입력으로 넘기며,
두 언어는 `tests/fixtures/portfolio-sizing.json`의 사례를 같은 값으로 재현해야 한다.
수수료율도 입력이다. 백테스트는 수수료와 슬리피지를 넘기고, 라이브는 수수료 없이
현재가(시장가) 또는 사다리의 마지막 지정가로 수량을 정한다.

같은 방향 보유분은 현재
평가 증거금만큼 목표에 포함하고, 줄이는 몫은 비용을 뺀 증거금을 비율만큼 돌려받는다.
신규 진입과 증가 주문은 목표 슬롯 순서대로 보낸다. 예산에는 회차가 끝난 뒤 남는
보유분이 모두 들어가며, 너무 작아 줄이지 못하는 초과분도 포함한다. 그래서 모든
슬롯을 채울 수 없으면 수량을 정할 때 앞 슬롯부터 채우고 뒤 슬롯은 남은 만큼으로
줄이거나 최소 주문 미달이면 건너뛴다(`headroom_quantity`).

종목에 아직 봉이 없어 여러 봉에 걸치는 백테스트 회차도 라이브와 같은 규칙을 쓴다.
정한 수량을 유지하고, 남은 진입·증액을 가용 잔고로 모두 낼 수 없는 봉에서는 하나도
내지 않고 `INCOMPLETE`로 두어 다음 봉에 다시 본다. 백테스트의 가용 잔고는 엔진의
다른 부분처럼 미실현 손익을 넣지 않고, 필요한 금액에는 설정한 수수료를 넣는다.
그래서 멈추는 가격은 라이브와 조금 다를 수 있다.

어떤 슬롯도 자기 목표보다 많이 받지 않는다.
슬롯 계산과 증감 수량의 뺄셈은 정규화 전에 십진수로 계산하며, 정규화한 슬롯별
금액과 합계가 배정액·포트폴리오 예산을 넘으면 거부한다. 라이브는 기존 상대 수량
허용 편차를 쓰지 않고 거래 가능한 증액·감액을 모두 실행한다. lot·최소수량·최소명목
조건 때문에 주문할 수 없는 잔여만 dust다.

완료와 같은 target 재기동에 같은 규칙을
적용하며 checkpoint의 `dust`에 방향·수량·명목금액·캡처 equity 대비 비율을 기록한다.
미보유·반대 방향은 dust로 처리하지 않는다. 최소 주문 미달로 건너뛴 종목이 있어도
실행 가능한 주문을 마치면 `COMPLETE`가 될 수 있다.

체결 이력의 이진 또는 십진 누적값이 원장 현재 수량과 정확히 일치하면 십진수
수량을 복원한다. legacy 기록의 차이가 해당 수량 근처 float 간격(ULP)의 4배
이내이면 기록된 현재 수량을 보존하며, 실제로 누락된 체결 이력은 거부한다.
새 부분 체결 증분은 같은 주문에서도 각각 저장한다. 거래소 체결 합산, 전략별
net 수량 합산과 외부 잔차는 십진수로 계산한다. 진입 체결 증거가 없으면 기록된
현재 수량을 보존한다.

선택적 `ExchangePosition.releasable_margin`은 청산 시 반환되는, 수량에 비례해
귀속할 수 있는 현재 증거금이다. Binance cross의 `positionInitialMargin`을 사용하며
원가 기준 `initial_margin`과 분리한다. isolated·미확인 담보 반환을 비례식으로 추정하지
않는다.

같은 방향의 전략 소유 수량 비율만 인정하고 반대 방향 owner가 섞이면
거부한다. 해당 증거가 없는 기존 connector는 보수적인 원가 추정을 유지한다.
이미 equity/free에 포함된 미실현손익은 다시 더하지 않으며 다른 전략·주문 점유분은
가용액에 포함하지 않는다.

CLOSE·REDUCE 뒤 SYNC에서는 fresh position/balance로
남은 전체 거래 가능 목표를 채울 수 있는지 확인한 뒤 OPEN으로 간다. 이후 주문도
fresh free를 검사한다. 수수료·슬리피지·가격 변동·동시 계좌 변경은 실행을 중단시킬
수 있으며, 수량 산정 시점 한도가 이후 평가금액까지 보장하는 것은 아니다.

실행 순서는 CLOSE → REDUCE → SYNC → OPEN → INCREASE → RECONCILE다.
같은 단계에서 실행 가능한 주문 전체를 첫 제출 회차에 계획·반환한다. runner는
기존 safety·risk·소유권·레버리지 admission을 거쳐 API 요청을 순차 제출하되,
주문 하나의 최종 체결이나 다음 예정 판단을 기다리며 다음 주문을 미루지 않는다.
거절·불명확 전송·admission 차단을 확인하면 나머지 미전송 주문을 보류한다.

단계 전환은 전체 주문 종료·영속 원장 반영·fresh venue position/balance 일치를
기다린다. CLOSE·REDUCE가 끝나기 전에 새 노출을 늘리지 않으며 같은 종목 방향
전환에도 적용한다. 모든 owner의 미체결 주문과 이 전략의 미전송 계획을 예약한다.
venue-used margin은 명시적으로 확인된 현재 해제 가능 증거금과 대조하며 진입
원가를 현재 증거금으로 쓰지 않는다.

현재 증거금이 미확인이면 저장된 단계 관측의
포지션·가격 fingerprint가 같을 때만 신규 used 증가를 예약 반영 근거로 인정한다.
확인한 예약 credit은 주문 ID별로 다른 정상 체결 뒤에도 보존하며 예약 해제 시
줄인다. 포지션·가격 변화로 새 credit을 만들지 않고 과거 미확인 예약은 유지한다.
이미 확인된 예약을 free에서 다시 차감하지 않는다.

`portfolio.execution.v2:{strategy_id}`에 단계 전체 계획·client ID·미전송/전송 시도/
접수/체결/실패 근거·주문별 예약을 전송 전에 저장한다. 부분 제출 뒤에는 저장된
미전송 identity만 재개한다. 불명확한 identity는 coordinator에서 대조하며,
종료 주문이 사라졌어도 영속 체결 근거 없이 새 ID로 대체하지 않는다.

구형 단일 pending 이관과 `portfolio.execution.v1:{strategy_id}`의 `MIGRATED_V2`
fence는 원자적으로 저장한다. 구형 엔진은 이 phase를 거부하므로 오래된 v1 상태를
읽어 재주문하지 않는다. downgrade에는 명시적인 이관이 필요하다.
리밸런싱 분할 체결의 개별 수량·손익 이력은 원장 반영과 같은 트랜잭션에 보존하며,
비용 대조에는 주문별 누적 수량 하나를 사용한다.

리밸런싱 회차(목표 identity 하나)는 시작 시점을 체크포인트와
`portfolio.result:{strategy_id}:{target_id}`에 남긴다. `slots`에는 목표 종목과 전략
보유 종목마다 시작 시점의 부호 있는 보유량(`held`), 산정 가격(`price`), `leverage`,
최초 산정 수량(`sized`, 현금으로 남긴 종목은 `0`)을 적는다. 첫 주문 전에 한 번 쓰고
체결·재시작·이후 축소로 바꾸지 않는다.

`adjustments`는 고정된 목표 수량이 `sized`와
다른 이유를 적는다. `below_minimum`(시작 때 최소 주문 미달로 현금 유지),
`kept_below_minimum`(거래량이 최소 주문 미달이라 보유 유지), `below_minimum_at_open`
(시작 뒤 가격 변동으로 미진입 종목이 최소 주문 미달), `funding_shortfall`(새로 읽은
자금에 맞춰 축소·제외)이다.

주문·체결·복구 동작은 바뀌지 않는다. 기존 `orders`,
`amounts`, 원장 체결과 함께 엔진 밖에서 회차를 목표부터 보유까지 대조할 수 있다.
분할은 그 종목의 `slots` 행을 새 단위로 바꾸고 `restated`로 표시한다. 그 회차의
이전 주문은 옛 단위로 남는다. 구형 엔진이 저장한 회차에는 두 키가 없고 전처럼 복구된다.

성공한 체결·종료 원장 반영은 포트폴리오 전용 재개 신호를 합쳐 남긴다.
runner 단일 실행 경로가 coordinator 잠금 해제 뒤 신호를 소비하고 admission을
다시 검사하며, 상태가 진전할 때만 이어 간다. 이벤트 전달 중 재진입하거나 일반·
랭킹 전략의 봉 마감 평가를 앞당기지 않는다.

누락 이벤트의 복구 경로는 스트림
재연결 대조와 재시작 복구이며, 주기 계좌 감사는 관측만 한다. 저장·전송 await 중 들어온 신호는 현재 진행 token이 같아도
다음 재개 회차에 남기며, 큐가 비면 wake Event도 함께 해제한다.

정상 ACK·부분 체결 대기는 RUNNING이며 Telegram 진행 알림을 보내지 않는다.
확정 거절·부분 체결 뒤 취소/만료·슬롯/방향/수량 불일치·조회 실패는 INCOMPLETE다.
진단 실패 뒤 최소 60초를 기다리고, 다음 봉이 아니라 그 시각에 target을 다시 이어 간다.
거래소의 포지션 조회가 원장에 이미 들어온 체결을 아직 반영하지 않았으면, 진행 중인 target은
알림 없이 5초마다 다시 조회한다.

처음 본 뒤 1분이 지나도 차이가 남으면 INCOMPLETE다.
새 target을 시작할 때나 이미 완료된 target에서 본 차이는 바로 알린다. 접수된 주문의 identity와 예약은 유지하고,
확정 실패의 미체결 예약만 해제하며 실제 보유에서 남은 차이를 계산한다.
완료는 ACK나 제출 건수가 아니라 종목·방향·정규화 수량·허용 dust로 대조한다.

[주문 방식](#주문-방식)은 전략의 `execution`으로 정합니다. 기본은 시장가입니다. KIS처럼 `MARKET_ORDERS_SUPPORTED = False`인 거래소에서는 `execution = LimitLadder(...)`가 없으면 `live doctor`와 기동 검사를 통과할 수 없습니다.

**지정가 사다리**

| 항목 | 동작 |
| --- | --- |
| 가격 | `offset_steps_bps` 기본값은 10·30·50bp입니다. 매번 현재가보다 매수는 높게, 매도는 낮게 냅니다. 시가 대비 체결가는 보장하지 않습니다. |
| 호가 단위 | 매수는 내림, 매도는 올림합니다. 차이가 한 틱보다 작으면 한 틱을 적용합니다. |
| 현금 계좌 | 목표·SYNC·증액 수량은 마지막 단계 지정가로 계산합니다. |
| 대기 | `requote_seconds` 기본값은 60초입니다. 마감까지 더 짧게 남으면 마지막 단계 가격으로 마감까지만 주문합니다. |

**미체결 처리**

1. 다른 주문을 기다리느라 보류한 가격·수량은 버립니다. 같은 단계의 응답이 모두 오면 최신 계좌와 가격으로 다시 계산하고, 최근 거절·차단 종목은 뒤로 보냅니다.
2. 취소·만료 시 체결분을 제외한 수량만 다음 가격에 냅니다. 운영자의 조기 취소도 한 단계입니다. 거절은 재호가하지 않고 시장가로 바꾸지도 않습니다.
3. 마지막 가격에서도 남으면 `INCOMPLETE` 알림에 종목·방향·수량·지정가를 표시합니다. 다음 세션에 같은 목표를 첫 가격 단계부터 다시 시도합니다. `always_open`은 00:00 UTC에 새 세션이 시작됩니다. 재시작 시에는 체크포인트의 단계를 이어갑니다.
4. `portfolio_rebalance_due`가 다음 시도를 허용하지 않으면 이월 없이 최종 `INCOMPLETE`로 중단합니다. 마감 뒤 체결이 반영돼 잔량이 없으면 완료합니다.

완료된 같은 목표는 재기동해도 주문하지 않는다. 보호 청산·risk 중단·완료 후 drift는
같은 목표를 중단한다. 대기 중인 소유 리밸런싱 진입은 취소하고 보호·정리는 계속하되
자동 보충하지 않는다. halt·retry 상태는 해당 target에만 적용한다. 이후 검증된 다른
주기 목표는 기존 pending 주문 종료와 fresh 계좌 admission 뒤 시작할 수 있으며
재시작 후에도 동일하다.

중단된 같은 목표의 복구는 운영자의 원인 확인이 필요하다.
checkpoint 수동 수정은 자동 복구 절차가 아니다. 원인을 확인한 뒤에는 운영자 명령
`resume_portfolio`로 멈춘 target — 중단됐거나 다음 세션을 기다리는 — 을 다시 진행한다. 그
전략의 주문이 아직 작동 중이면 거절한다.

전략 보유 기준으로 다시 계획하고 단계는 처음부터
시작하며, 이후에는 시작 구간이 지나도 완료될 때까지 세션마다 이월한다(운영자가 요청했으므로).
봇을 일시 정지하면 다시 멈추고, 다음 주기의 target이 오면 그것으로 교체된다. 대신 손으로 진입하려면 거래소 앱에서 사고 그 차이를 `strategy_id`를 붙인
`adopt_residual`로 전략 보유에 등록한다.

그러면 다음 재개나 주기가 그 보유를 기준으로
계획해 다시 사지 않는다(운영자 명령 가이드 참조). `selection.last_rebalance`에서 단계·주문 상태·
`progress` 건수·미완료 종목을 확인한다. 슬롯 수·투자 비율은 엔진 상수가 아니다.

초기 계약은 strategy별 단일 설정만 지원하며 pair override는 거부한다. 라이브는
위에서 선언한 주문 방식과 local 손절/익절만 지원한다. 모든 주문은 runner admission과 coordinator를
통과한다. Dry run은 목표 생성·사전 검사만 증명하고 체결 완료를 증명하지 않는다.
실제 운영 유니버스·설정·닫힌 데이터 구간을 검증한 뒤 별도 승인된 canary를 실행한다.
합성 fixture 동등성만으로 운영 동등성을 선언하지 않는다.

## 목표 중심 전략 작성

새 전략은 `PortfolioStrategy`를 상속하고 `data`, `schedule`, `execution`(선택),
`async compute_target(context)`를 구현한다. 기존 `IStrategy`와
`IAllocationStrategy.compute_weights(AllocationContext)`는 그대로 사용할 수 있다.
새 context는 AllocationContext의 시점·가격 데이터·설정 개념을 확장한다.
롱/숏·현금·목표 유지가 필요하므로 반환형은 단순 비중 dict와 구분한다.

`ohlryn.strategy.target_stages`(Rust는 `crates/ohlryn-engine/src/target_stages.rs`)는
판단을 교체할 수 있는 세 단계로 나눈다.

`rank(scores, long_count=, short_count=)`가
종목과 방향을 고르고(롱은 점수가 높은 순, 숏은 낮은 순, 같은 점수는 입력 순서),
`equal_weights` 또는 `inverse_volatility_weights`가 비중을 나누며,
`volatility_scale(realized, target)`가 노출을 정한다.

`staged_target`이 셋을 합치고
나머지를 현금으로 둔다. 점수, 변동성 추정치, 종목 수, 목표치는 전략의 파라미터로 남는다.
전략은 어느 한 단계를 자기 함수로 바꿀 수 있다. `staged_target`은 단계별 결과를
`diagnostics["stages"]`에 남기므로 두 판단이 처음 갈린 단계를 확인할 수 있다.

`tests/fixtures/portfolio-target-stages.json`의 롱숏 예제와 현금 보유 롱 예제를 두 언어가
한 단계씩 바꾼 경우까지 같은 값으로 재현해야 한다. `tests/fixtures/portfolio-decision-replay.json`은
같은 종류의 예제를 Python 백테스트, Rust 백테스트, 라이브로 실행해 세 경로가 같은 주문을 내는지 확인한다.

### 주문 방식

`execution`은 리밸런싱 차이 주문을 어떻게 낼지 정한다. 실행 설정이 아니라 선언인 이유는
백테스트도 같은 값을 읽고, target identity에도 들어가기 때문이다. 사다리를 바꾸면 같은
판단이라도 다른 target이 되어, 검증한 후보와 더 이상 맞지 않는다.

- `MarketOrders()` — 아무것도 선언하지 않았을 때의 기본값. 모든 주문을 시장가로 낸다.
  시장가가 없는 거래소(KIS)는 이를 아무도 고르지 않은 지정가로 바꾸지 않고 거부한다.
- `LimitLadder(offset_steps_bps=(10, 30, 50), requote_seconds=60)` — 모든 주문을 현재가를
  관통하는 지정가로 내고 단계마다 넓힌다(위 라이브 단계 설명과 같다). 단계는 커져야 하고
  10000bps 미만이며, `requote_seconds`는 양의 정수다. `always_open` 캘린더에서는 UTC 날짜
  하나가 한 세션이다.

`data`·`schedule`처럼 `execution`도 전략 파라미터에서 계산하는 프로퍼티로 둘 수 있다. 그러면
한 클래스를 어떤 봇 문서에서는 시장가로, 다른 봇 문서에서는 사다리로 돌릴 수 있다. 어디서든
설정이 반영된 인스턴스에서 읽는다. 다만 파라미터 스케줄로 바꿀 수는 없다. 실거래는 시작할 때의
주문 방식으로 모든 주기를 호가하므로, 주문 방식을 바꾸는 스케줄 창은 기동·백테스트·Rust
provider 모두에서 거부한다.

```python
from ohlryn.strategy import LimitLadder, MarketOrders, PortfolioStrategy

class Rotation(PortfolioStrategy):
    execution = LimitLadder(offset_steps_bps=(10, 30, 50), requote_seconds=60)
    ...

class Chosen(PortfolioStrategy):
    limit_ladder = False  # set per bot in strategy_params

    @property
    def execution(self):
        return LimitLadder() if self.limit_ladder else MarketOrders()
```

이벤트 백테스트는 봉에 호가창이 없으므로 사다리도 시장가와 같은 방식으로 체결한다. 가격을
관통하는 지정가는 시장가처럼 봉 가격과 모델 slippage로 체결된다. 사다리가 더하는 것은 상한이다.
지정가는 상한을 넘어 체결되지 않으므로, 모델 slippage가 마지막 단계보다 크면 그 주기의 주문은
하나도 체결되지 않는다. target은 INCOMPLETE로 남고(라이브에서 상한 미체결과 같다), 전략이
아직 시작할 수 있는 동안 다음 봉에서 다시 시도한다.

상한 안이면 결과는 시장가 실행과 같다.
Rust provider는 시장가만 실행하므로 사다리를 선언한 전략을 거부한다. 봇마다 사다리를 정하던
운영 설정 `runtime.portfolio_limit_orders`는 없어졌다. 봇 문서에 남아 있으면 이 절을 가리키는
오류로 거부한다.

native 보류 주문은 해당 전략 timeframe의 현재 종목 봉과 시장·전략의 거래 가능 세션을
기다린다. 다른 소유자의 더 짧은 봉, 일봉 종가 mark, 펀딩 전용 이벤트로는 해당 슬롯을
실행하지 않는다. 펀딩 정산은 계속하며, 기다리는 종목을 제거하지 않고 고정 target과
예산을 다음 유효 봉에서 이어간다.

```python
from datetime import UTC, datetime, timedelta
from ohlryn.models.trade import PositionSide
from ohlryn.strategy import (
    PortfolioStrategy, PortfolioData, IntervalSchedule,
    PortfolioWeight, TargetDecision,
)

class MomentumPortfolio(PortfolioStrategy):
    investment = 0.8
    data = PortfolioData(history_bars=61, min_history_bars=61)
    schedule = IntervalSchedule(datetime(2026, 1, 6, tzinfo=UTC), timedelta(days=14))

    async def compute_target(self, context):
        scores = {
            pair: float(frame.close.iloc[-1] / frame.close.iloc[0] - 1)
            for pair, frame in context.price_data.items()
            if len(frame) >= 61
        }
        positive = sorted((p for p in scores if scores[p] > 0),
                          key=scores.get, reverse=True)[:5]
        if not positive:
            return TargetDecision.cash()
        total = sum(scores[p] for p in positive)
        invested = context.params['investment']
        return TargetDecision.allocate(
            tuple(PortfolioWeight(p, PositionSide.LONG, invested * scores[p] / total)
                  for p in positive),
            cash_weight=1 - invested,
            diagnostics={'scores': scores},
        )
```

- 비중은 **전략에 배정된 자본 기준**이다. 롱/숏 모두 양수 비중이며 방향은
  `PositionSide`로 분리한다. 비중 합계+현금 비중은 1이다. 계좌의 95%를 배정하고
  전략이 80%를 투자하면 계좌 기준 투자 목표는 76%다. 레버리지는 기존 실행 설정이다.
- `allocate`는 새 목표, `keep`은 현재 목표 유지, `cash`는 전액 현금 전환,
  `unavailable(reason)`은 입력 부족 등의 계산 실패다. 빈 종목과 현금 0은 유효하지 않다.
- `IntervalSchedule`, `MonthEndSchedule`(달력상 월말), `DateSchedule`을 제공한다.
  일정은 실행 경계이고 입력은 그때까지 완료된 UTC 캔들이다. 거래소 휴장일 이동은
  실행 calendar 설정이 담당하며 월말을 자동으로 마지막 영업일로 바꾸지 않는다.
- `price_data`는 미래 봉을 제외한 독립 복사본이다. 설정·보유·상태는 중첩 값까지
  읽기 전용이다. `data.include_holdings=True`이면 종목별 `side/amount/entry_price/stake`를
  받는다. 최초 결정 입력을 저장하며 이후 체결로 바뀐 보유는 목표 재계산을 유발하지 않는다.
- 보조 캔들은 `PortfolioData(additional_data=((pair, timeframe), ...))`에 선언하고
  `context.additional_data[(pair, timeframe)]`에서 읽는다. runtime data provider에 해당
  입력이 준비돼 있어야 하며 없는 입력을 조용히 생략하지 않는다. 보조 데이터도 입력 지문에 포함한다.
- 전략 설정에 선언한 신호 입력(다른 시장 저장소에서 읽고 거래하지 않는 종목의 마감 봉)은
  `context.signal_data`로 받는다. 기준 시각은 `data_through`다. 엔진은 `compute_target` 전에
  선언한 모든 종목을 확인하고, 기대 세션이 없는 종목이 있으면 목표를 정하지 않는다. 신호 입력에
  비중을 주면 거부한다. [신호 입력](guide/data.md#신호-입력-거래소가-시세를-주지-않는-데이터로-판단하기)을 본다.
- 전략 고유의 누적 상태는 `context.state`로 받고 `TargetDecision.allocate(..., state=...)`로
  돌려준다. 상태·diagnostics는 유한한 JSON 값이어야 한다. DB·해시·재시작 코드는 엔진이 소유한다.
- 비리밸런싱 시점 시작은 이전 목표를 표시하고 리스크 관리만 수행한다. 이미 시작한
  transaction은 복구한다. 완료하거나 리스크로 중단한 목표를 자동 보충하지 않는다.
  이 버전은 cycle 보존 정책을 제공하며 매 틱 목표 추적 정책은 제공하지 않는다.

새 목표 metadata는 v2 문서로 저장하며 기존 v1 문서는 읽을 수 있다. 구버전으로 rollback할 때는
새 목표/transaction 상태를 구버전이 읽을 수 있다고 가정하면 안 된다.

백테스트의 portfolio 경로도 퍼센트 deadband를 완료 기준으로 사용하지 않는다.
거래소 단위로 정규화한 수량은 슬리피지 계산 뒤에도 유지하며, 비용은 체결 가격과 사용 자본에 반영한다.
완료와 재시작은 같은 최소주문 dust 판정을 사용하고 dust의 금액과 equity 비율을 기록한다.

백테스트 portfolio의 수량 제약은 종목 명세 `InstrumentSpec`와 JSON의
`quantity_step`, `min_quantity`, `min_notional`에 기록한다. 명세·결과 아티팩트·checkpoint가
이 값을 함께 보존한다. 생략하면 연속 수량 모의 실행이며 거래소 최소주문과의 일치 증거가 아니다.
라이브는 거래소 metadata를 사용한다. 가격 tick 정책과 기존 stake 기반 일반 신호 전략은 유지한다.

이 세 값은 고정 규격이다. 종목에 `rule_history`도 줄 수 있다. 각 항목은 `effective_from`(발효
시점), `observed_at`(관측 시점)과 같은 세 제약을 담고 `effective_from` 오름차순이어야 한다. 그러면
두 백테스트는 주문마다 그 봉 시각에 발효 중인 항목으로 수량을 정한다.

어느 항목을 쓸지는
`effective_from`만으로 정하고 `observed_at`은 기록만 한다. 첫 항목보다 이른 시점은 당시 규격을
알 수 없는 구간이다. 이때는 고정 규격을 대신 쓰고, 고정 규격도 없으면 연속 수량으로 계산한다.
실행 결과(run artifact)에서는 이력이 있는 종목의 포트폴리오 주문마다 `quantity_rule`이 붙는다.

Python과 Rust 백테스트가 같은 필드를 남기며, 내용은 `source`(`history`·`fixed`·`continuous`),
`missing`(이력에 발효 중인 항목이 없어 다른 규격으로 대체함), `effective_from`, `observed_at`과
적용한 세 값이다. 이력이 없으면 동작과 발행 기록 모두 기존과 같다.
