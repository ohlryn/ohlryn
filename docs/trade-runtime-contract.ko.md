---
title: "거래 데이터 형식"
section: "설정과 데이터 규격"
purpose: "전략 함수가 주고받는 포지션과 거래 데이터의 형식을 확인합니다."
---

# 거래 런타임 계약

전략 콜백이 주고받는 도메인 타입과, 각각이 정확히 무엇을 하는지.

`ohlryn.models.trade`가 콜백에 보이는 타입 11종을 소유합니다: `PositionSide`,
`OrderType`, `StopLossTakeProfitContext`, `PositionEffect`, `EntryTargetContext`,
`OrderSpec`, `TakeProfitRequest`, `Order`, `Trade`, `EntryCandidate`, `GridEntry`.
전략은 자기 콜백을 통해 이것들을 만납니다 — 진입 목표 콜백은 `EntryTargetContext`를
받고, 진입 콜백은 `OrderSpec`으로 답하고, 리스크
콜백은 `Trade`를 건네받고, 그리드 콜백은 `GridEntry` 값을 돌려줍니다. 그
객체들이 무엇을 담고 어떻게 동작하는지가 이 문서입니다.

## 공개 런타임 계약

- `OrderSpec.market(price)`와 `OrderSpec.limit(price, time_in_force_seconds=60)`가
  공개 팩토리 헬퍼로 남습니다.
- `TakeProfitRequest.to_dict()`·`from_dict()`·`from_result()`는 스칼라 또는
  구조화 take-profit 요청에 대해 legacy 소비자 모양을 보존합니다.
- `Order.__post_init__()`는 `order_id`가 falsey면 UUID를 생성합니다.
- `Order.to_dict()`는 legacy write 페이로드를 내보내며 `id`와 `order_type`을
  **의도적으로 생략**합니다. `Order.from_dict()`는 빠진 `order_type`을
  `MARKET`으로 채웁니다.
- `Trade.add_order()`는 `OPEN`·`ADD`·`REDUCE`·`CLOSE` 주문에 대해 포지션 뷰를
  변경합니다 — 가중평균 갱신, 실현 손익, 성공한 진입/청산 카운터, custom 태그,
  청산 상태 전이를 포함합니다.
- `ADD`·`REDUCE`·`CLOSE` 이후 `current_stake_amount`는 잔여 진입 원가인
  `current_average_price * current_amount * multiplier / leverage`입니다.
  청산 시 저장된 평균가가 양수가 아니면 실현 손익과 동일하게 진입가를 사용합니다.
  청산 대금은 이 원가에서 차감하지 않으며, 수량이 소진되면 원가는 0입니다.
  `max_stake_amount`는 보유했던 진입 원가의 최댓값이고 실현 손익·수수료는 별개입니다.
- `Order.stake_amount`는 기존 생성 경로별 의미를 유지합니다. live 체결과 backtest
  부분 축소는 체결 명목 금액을 레버리지로 나눈 값이고, backtest 전량 종료는
  반환되는 진입 원가입니다. 공통 원가 증감량으로 해석하지 않습니다. backtest 축소
  요청은 체결가 기준 요청 수량이 보유 수량에 도달할 때만 전량 종료로 승격합니다.
- 기존 거래를 읽을 때는 불일치하는 과거 값도 포함해 저장된 원가를 보존합니다.
  이 체결 규칙은 저장된 거래를 이관하지 않습니다. 기존 포지션도 이후 추가 진입·축소·
  종료 체결을 적용할 때만 재계산되며, 기존 저장 데이터 정정은 별도 작업입니다.
- `Trade.to_dict()` / `Trade.from_dict()`는 legacy 코덱 필드를 보존하고,
  `take_profit_request`가 없을 때 스칼라 `take_profit` 읽기 fallback을
  받아들입니다.
- `initial_stop_loss`와 `stop_loss`, 그리고
  `initial_take_profit_request`/`initial_take_profit`과
  `take_profit_request`/`take_profit`은 서로 다른 공개 값입니다. initial 값은 첫
  managed entry fill에서 한 번 잡히고, 이후 fill이나 update가 current 값을 바꿔도
  움직이지 않습니다.
- live stop-loss/take-profit callback은 새 managed entry fill에 `INITIAL_ENTRY`를 한
  번, managed add 또는 reduction fill마다 `POSITION_ADJUSTMENT`를 한 번 받고,
  나머지는 `UPDATE`를 받습니다. 처리한 fill marker가 durable하므로 restart가 initial
  또는 adjustment context를 다시 재생하지 않습니다.
- `Trade.from_dict()`는 공개 생성자 경로로 dataclass를 재구성한 뒤 직렬화된
  동적 포지션 필드를 복원합니다. 그래서 legacy 페이로드가 여전히 `id`를
  생략하더라도 라이브 포지션 상태가 승인된 코덱 필드 안에서 무손실
  왕복합니다.
- `Trade.multiplier`는 `amount` 한 계약이 나타내는 base 단위 수다. 이 포지션이
  뜻하는 notional은 언제나 `price * amount * multiplier`다. 기본값은 `1.0`이고,
  이 필드가 없는 payload는 `Trade.from_dict()`가 `1.0`으로 읽는다 — 수량을
  base asset 단위로 직접 센 포지션이다.
- `Trade.calculate_unrealized_pnl()`은 `current_average_price <= 0`일 때
  `entry_price`로 되돌아갑니다.
- `Trade.calculate_unrealized_pnl_pct()`는 `current_average_price <= 0`일 때
  `ValueError("current_average_price must be greater than 0")`로 fail-close
  합니다.
- `Trade.get_entry_orders()`·`get_filled_orders()`·`get_exit_orders()`·
  `duration_str`·`__str__`는 런타임을 향한 동작의 일부로 남습니다.
- `GridEntry.to_dict()` / `from_dict()`는 그리드 전략 소비자가 쓰는 그리드
  레벨 직렬화 모양을 보존합니다.

## Legacy 호환 사항

아래 legacy 읽기/쓰기 동작은 이관 패리티(migration parity)를 위해 유지됩니다.

- `Trade.from_dict()`는 스칼라 `take_profit` fallback을 받아들이고, 구조화된
  요청이 없을 때 그것을 `TakeProfitRequest(price=...)`로 변환합니다.
- `initial_take_profit_request`가 없는 payload나 schema-one live trade는 이를
  `None`으로 읽습니다. migration은 current target을 historical initial field로
  복사하지 않습니다.
- `Trade.to_dict()`는 여전히 `take_profit_request`와 스칼라 `take_profit` 호환
  필드를 **둘 다** 씁니다.
- `Trade.from_dict()`는 생성자 초기화 이후 직렬화된 페이로드에서
  `current_amount`·`current_stake_amount`·`current_average_price`·
  `max_stake_amount`·`nr_of_successful_entries`·`nr_of_successful_exits`·
  `orders`·`custom_data`를 복원합니다.
- `Trade.from_dict()`는 빠진 `funding_fee`를 `0.0`으로 받아들입니다.
- `Order.from_dict()`는 빠진 `fees`·`slippage`·`is_filled`·`tag`·
  `realized_pnl`을 legacy 기본값으로 받아들입니다.

이 호환 선택들은 **쓰기 쪽 생략과 읽기 쪽 fallback뿐**입니다. 더 넓은 공개
이관 어댑터나, 패키지 루트의 호환 모듈이나, 소비자 전용 DTO 표면을 뜻하지
않습니다.

## 명시적으로 제외되는 범위

이 계약은 다음을 추가하지도 함의하지도 않습니다.

- `EntryTarget`·`OrderStatus`·`MarketType`·`MarginMode`·`PendingOrder`·
  `get_order_position_effect`
- 시뮬레이터·라이브·WFA·리포팅·거래소·배포 동작
- 외부 패키지 import 호환 모듈이나 서브클래스 어댑터
- 위의 정확한 공개 생성자·코덱·변경 헬퍼를 넘어서는 런타임 의미

canonical 런타임 소유자는 `ohlryn.models.trade`입니다.
기존 DB 이관은 해당 소비자 애플리케이션이 맡습니다.
