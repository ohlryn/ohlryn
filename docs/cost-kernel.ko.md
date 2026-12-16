---
title: "비용 계산"
section: "엔진 동작 원리"
purpose: "수수료와 펀딩 비용이 기록되는 과정을 추적합니다."
---

# 비용 회계 커널

비례 수수료와 슬리피지, funding, 그리고 체결을 이중으로 물리지 않으면서 그것들을 기록하는 원장.

`ohlryn.backtest.calculate_fill_cost`는 엔진이나 저장 어댑터에 의존하지 않고
비례 수수료와 슬리피지를 해석합니다. 롱 진입/증량과 숏 청산/축소는 매수이고,
롱 청산/축소와 숏 진입/증량은 매도입니다. `impact = abs(reference_price) *
slippage_rate`일 때 매수는 `reference_price + impact`에, 매도는
`reference_price - impact`에 체결됩니다. 체결 명목금액은 언제나
`abs(execution_price) * quantity * multiplier`입니다. 수수료는 그 절대
명목금액에 부호 있는 수수료율을 곱한 값이므로 음수 요율은 리베이트로
남습니다. 슬리피지는 비음수 절대 가격차에 수량과 승수를 곱한 값으로 **따로**
기록됩니다. 비활성 성분은 0을 기여하고 어떤 결과도 반올림하지 않습니다.
불리한 `execution_price`가 슬리피지의 유일한 경제적 소유자입니다 — 포지션
손익이 그 가격을 쓰고, 슬리피지 `CostEvent`는 같은 영향을 보고할 뿐 **두 번째로
차감되어서는 안 됩니다.**

`ohlryn.backtest.calculate_funding_cost`는 양의 절대 명목금액을 받습니다. 양의
funding 요율에서 롱은 양의 비용을 받고(지불하고) 숏은 음의 비용을
받습니다(수취합니다). 음의 요율은 그 부호를 뒤집습니다. 호출자가 관측 정산
요율을 명시적으로 공급하며, 0은 그 구간에 정산이 없다는 뜻입니다. funding 활성
여부는 엔진 정책이고 이 순수 계산 안의 fallback 요율로 표현되지 않습니다.

각 `CostEvent`는 aware UTC 타임스탬프, 비어 있지 않은 application ID,
`commission`·`slippage`·`funding` 중 정확히 하나의 성분, 그리고 유한한 금액을
갖습니다. 수수료와 funding은 부호를 유지하고 슬리피지는 비음수여야 합니다.
`CostLedger.record`는 정확한 `CostEvent`를 검증하고 분리해 보관하며, 하나의
application ID를 한 번만 받아들이고, 정렬이나 집계를 하지 않으므로 기록은
상수 시간입니다. 타입·성분·중복 실패는 변경 이전에 발생합니다. 결과 전용
불변 스냅샷은 새 이벤트 사본을 다시 검증하고, application ID 순으로 정렬하고,
성분별 합계를 분리해 유지하며, 그 총합을 경제적 보고용 `total_cost`로
노출합니다. 오래된 스냅샷의 이벤트를 변경해도 원장이나 이후 스냅샷에 영향을
줄 수 없습니다. `cash_delta`는 `-(commission_total + funding_total)`이며,
**슬리피지는 의도적으로 제외됩니다** — 체결가가 이미 그것을 실현했기
때문입니다. 스냅샷 집계는 결정적이고, 혼합 수치 합이 유한하지 않으면
`SpecValidationError`를 낼 수 있습니다. 그런 실패가 기록된 이벤트를 바꾸지는
않습니다. 순수 커널은 엔진 비의존으로 남습니다. 이벤트 기반 엔진이 시장
진입/청산의 적용 시점을 소유하므로, `cost.model`은 그 좁은 비례 체결 경로에
대해서만 지원됩니다. Funding 정산은 관측 시리즈가 별도로 구동합니다.
