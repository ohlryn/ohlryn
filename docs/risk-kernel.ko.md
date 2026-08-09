# 마크·청산 리스크 커널

열린 포지션을 어떻게 마크하는지, 그리고 cash·cross·isolated 마진에서 breach를 어떻게 판정하는지.

모든 런은 `mark_policy`와 `liquidation_policy`를 **둘 다** 진술하며, 어느 쪽도
암묵적 기본값이 없습니다. 정확한 마크 식별자는 `position_worst`와
`underlying_netting`입니다. `maintenance_margin_rate`는 `[0, 1)` 범위의 유한한
소수입니다. cash는 `position_worst`와 요율 `0`을 요구합니다. cross와 isolated는
`0`보다 크고 `1`보다 작은 요율을 요구하며, `underlying_netting`은 cross만 쓸 수
있고 isolated는 `position_worst`를 요구합니다.

`ohlryn.backtest.evaluate_liquidation`은 순수하고 저장 방식에 무관한 리스크
커널입니다. 정확한 불변 `RiskPosition` 값들, 유일한 instrument 등록부, 그리고
활성 종목마다 정확히 하나의 키가 매겨진 `Candle`을 받습니다. 포지션 ID와
등록부 instrument ID는 유일해야 하고, 포지션 레버리지가 계좌 한도를 넘을 수
없으며, 캔들 키가 빠지거나 남으면 평가 전에 실패합니다. 모든 활성 캔들은 정확히
같은 `open_time`을 가져야 하므로, 한 판정이 평가 시점을 섞는 일은 없습니다.
`InstrumentCandle`은 timeframe을 지니지 않으므로, 호출자는 같은 timeframe과 같은
평가 구간의 활성 캔들을 모두 공급해야 합니다 — `open_time`이 같다는 것만으로는
그 조건이 증명되지 않습니다. 활성 종목은 계좌 정산 통화로 정산되어야 합니다.
FX 시리즈 선언만으로는 부족한데, 이 커널은 FX 환율 값을 받지 않기 때문입니다.
쓰이지 않는 등록부 종목은 이 preflight에 참여하지 않습니다. 반환값은 해석된
마크, 상세한 강제 청산 이벤트, 영향받은 포지션 ID, cross 계좌 요약 필드를 담은
불변 `LiquidationDecision`입니다. 이 판정은 **실행 영수증이 아니며** 현금이나
포지션을 변경하지 않습니다.

`position_worst`에서 롱은 캔들 저가에, 숏은 캔들 고가에 마크됩니다.
`underlying_netting`은 먼저 부호 있는 절대 종가 명목금액을 정확한
`InstrumentSpec.currency` 기준으로 묶습니다. 순매수 그룹은 모든 구성원을
저가에, 순매도 그룹은 고가에, flat 그룹은 종가에 마크합니다. 통화 별칭과
교차 통화 netting은 추론하지 않습니다. 각 원시 수치 노출 피연산자는 곱셈과
집계 이전에 정확한 유리수로 정규화되어, 이 부호만 결정하는 판정에서 이진 부동
소수점 드리프트와 언더플로를 피합니다. 종가 명목금액이 0이면 부호 있는 기초
노출이 방향을 정하고, 두 측도 모두에서 flat인 그룹만 종가에 마크됩니다.

cash는 마크를 해석하고 결코 청산하지 않습니다. cross는
`equity = current_cash + sum(unrealized_pnl)`와
`maintenance = sum(abs(mark * quantity * multiplier) * rate)`를 계산합니다.
따라서 담보를 공유하는 상황에서 한 포지션의 자본이 다른 포지션을 상쇄합니다.
breach는 `equity <= maintenance`에서 발생하며, 열린 모든 포지션이 해석된 마크에서
강제 청산 이벤트를 받고, 판정이 종단 자본 override를 `0`으로 설정하며, 런은
중단으로 표시됩니다. 열린 포지션이 없으면 maintenance는 0입니다 — 현금이 0
이상이면 계속되고, 음수 현금은 종단 지급불능이라 같은 zero-equity override로
중단되지만 강제 청산 이벤트는 없습니다.

isolated는 각 포지션을 독립적으로 평가합니다. 청산가는 롱이
`entry * (1 - 1 / leverage + rate)`, 숏이 `entry * (1 + 1 / leverage - rate)`
입니다. 캔들 저가 또는 고가에서의 등호도 breach입니다. breach된 포지션만
이벤트를 받고, 영향받지 않은 포지션은 활성으로 남으며 런은 멈추지 않습니다.
isolated 평가는 엄격히 양수인 진입가를 요구합니다. 이 보수적인 가격 공식을
지키기 위해 isolated 이벤트의 maintenance는 진입 명목금액
`abs(entry * quantity * multiplier) * rate`를 쓰고, cross의 maintenance는 위에
서술한 대로 현재 마크된 명목금액을 씁니다.

`ohlryn.backtest.calculate_maintenance_margin`은 그 포지션별 요구액을 단독으로
노출합니다. 그래서 자기 포지션 장부를 가진 호출자가 산술을 다시 진술하지 않고
같은 수치를 계산합니다. keyword-only `mark_price`·`quantity`·`multiplier`·
`rate`를 받아 `abs(mark_price * quantity * multiplier) * rate`를 반올림 없이
돌려주고, 유한하지 않은 마크·양수가 아닌 수량이나 승수·`[0, 1)` 밖의 요율을
거부합니다. 명목금액은 절대값이므로 음수 마크가 음수 요구액을 만드는 일은
없습니다. 어느 가격이 마크인지, 포지션별 요구액을 어떻게 집계할지는 호출자가
소유합니다. `evaluate_liquidation`은 cross 합계와 isolated 이벤트 maintenance를
**같은 하나의 산술 정의**에서 계산합니다. 검증은 커널의 캔들별 평가 루프가
아니라 공개 경계에 속하므로, 커널은 자기 spec이 이미 검증한 값에서 그 공유
산술에 직접 도달합니다.

`margin.cash`는 롱 현금 포지션 하나, 진입 충분성 검사, 이벤트별 현금 리스크
평가를 다룹니다. 다만 이벤트 기반 런타임은 현금 계좌를 **아예 거부**하는데,
현금 계좌 청산을 해석하지 않기 때문입니다. `margin.cross`와 `margin.isolated`는
그 런타임이 롱·숏 모두에 대해 각 전략이 선언한 레버리지로 적용합니다. 이 커널은
부분 청산이나 ADL을 구현하지 않으며, 각 런타임이 제공되는 것 중 무엇을
적용하는지는 capability 매니페스트가 진술합니다.
