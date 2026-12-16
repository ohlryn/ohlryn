---
title: "평가 가격과 강제 청산"
section: "엔진 동작 원리"
purpose: "어떤 가격을 기준으로 포지션 가치를 계산하고 강제 청산을 판단하는지 확인합니다."
---

# 마크·청산 정책

열린 포지션을 어떻게 마크하는지, 그리고 cross·isolated 마진에서 breach를 어떻게 판정하는지.

모든 런은 `mark_policy`와 `liquidation_policy`를 **둘 다** 진술하며, 어느 쪽도
암묵적 기본값이 없습니다. 정확한 마크 식별자는 `position_worst`와
`underlying_netting`입니다. `maintenance_margin_rate`는 `[0, 1)` 범위의 유한한
소수입니다. cash는 `position_worst`와 요율 `0`을 요구합니다. cross와 isolated는
`0`보다 크고 `1`보다 작은 요율을 요구하며, `underlying_netting`은 cross만 쓸 수
있고 isolated는 `position_worst`를 요구합니다.

`position_worst`에서는 각 포지션을 자기 자신에 대해 마크합니다. 롱은 캔들 저가,
숏은 캔들 고가입니다. `underlying_netting`은 포지션을 종목이 선언한 `currency`로
묶고, 묶음의 순 노셔널 방향으로 구성원 전부를 마크합니다. 순 롱 묶음은 저가,
순 숏 묶음은 고가이고, 순 flat 묶음에는 캔들 안 충격을 주지 않습니다. 그래서 같은
코인의 롱 현물과 숏 무기한 선물은 둘 다 자기 자신에 대해 마크되지 않고 서로
상쇄됩니다. 자산 곡선과 청산 판정은 같은 마크를 쓰므로, 한 런이 한 장부를 두
가지로 보고하는 일은 없습니다.

cross는 그 마크에서의 계좌 자산을 그 마크에서의 유지증거금과 비교합니다.
유지증거금은 열린 포지션마다 `mark * quantity * multiplier * rate`를 정산
통화로 더한 값입니다. 공유 담보 아래에서 한 포지션의 자산이 다른 포지션의 손실을
상쇄합니다. `equity <= maintenance`이면 breach이며, 열린 포지션을 모두 각자의
마크에서 닫고 남은 포지션이 없으면 계좌 현금을 0으로 둡니다.

isolated는 포지션마다 따로 평가합니다. 청산가는 롱이
`entry * (1 - 1 / leverage + rate)`, 숏이 `entry * (1 + 1 / leverage - rate)`입니다.
롱의 청산가 이하인 캔들 저가, 숏의 청산가 이상인 캔들 고가가 breach이며, 그
포지션만 청산가에서 닫히고 나머지는 열린 채로 남습니다.
`ohlryn.backtest.resolve_isolated_liquidation_price`가 엔진이 이 가격을 계산하는
함수입니다. 자기 포지션을 들고 있는 호출자도 같은 값을 얻도록 공개되어 있으며,
양수 진입가와 `1` 이상의 레버리지를 요구하고 유한하지 않은 결과를 거부합니다.

`margin.cash`는 롱 현금 포지션 하나, 진입 충분성 검사, 이벤트별 현금 리스크
평가를 다룹니다. 이벤트 기반 런타임은 현금 계좌를 레버리지 1·숏 없이 실행하고
청산을 판정하지 않습니다. 이미 값을 치른 보유에 갚을 증거금이 없기 때문입니다.
`margin.cross`와 `margin.isolated`는 그 런타임이 롱·숏 모두에 대해 각 전략이
선언한 레버리지로 적용합니다. 둘 다
부분 청산이나 ADL을 구현하지 않으며, 각 런타임이 제공되는 것 중 무엇을
적용하는지는 capability 매니페스트가 진술합니다.
