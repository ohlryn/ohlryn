---
title: "비용 계산"
section: "엔진 동작 원리"
purpose: "수수료와 펀딩 비용이 기록되는 과정을 추적합니다."
---

# 비용 회계 커널

비용 원장은 비례 수수료·슬리피지·펀딩을 중복 없이 기록합니다.

`ohlryn.backtest.calculate_fill_cost`는 엔진이나 저장 어댑터에 의존하지 않고
비례 수수료와 슬리피지를 해석합니다. 롱 진입/증량과 숏 청산/축소는 매수이고,
롱 청산/축소와 숏 진입/증량은 매도입니다.

`impact = abs(reference_price) *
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

`CostLedger.record`는 시간대가 있는 UTC 시각, 고유하고 비어 있지 않은 application ID, 유한한 금액을 가진 `CostEvent`만 받습니다. 이벤트마다 성분 하나를 지정합니다.

| 성분 | 금액 | 현금 반영 |
| --- | --- | --- |
| `commission`, `funding` | 부호 유지 | `cash_delta = -(commission_total + funding_total)` |
| `slippage` | 0 이상 | 체결가에 이미 반영 |

기록 시에는 타입·성분·중복을 먼저 검증하고 사본을 상수 시간에 저장합니다. 스냅샷은 사본을 다시 검증하고 ID순으로 정렬해 성분별 합과 `total_cost`를 계산합니다. 합이 유한하지 않아 `SpecValidationError`가 나도 원장은 그대로입니다.

엔진이 시장가 진입·청산의 비례 비용(`cost.model`)을 적용합니다. 펀딩은 실제 정산 시리즈를 따릅니다.
