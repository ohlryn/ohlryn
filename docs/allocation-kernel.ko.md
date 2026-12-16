---
title: "목표 비중과 주문 수량"
section: "엔진 동작 원리"
purpose: "계좌 상태와 목표 비중에서 정수 주문 수량을 계산합니다."
---

# 읽기 전용 자산배분 커널

`ohlryn.allocation`은 포트폴리오 자산배분을 캔들 중심의
`ohlryn.strategy.IStrategy` 계약과 분리합니다. 임의 전략 코드가 반환한 목표
비중을 검증하고, 읽기 전용 계좌 snapshot을 정수 주문 intent로 바꿉니다. 이
package에는 주문을 제출할 수 있는 기능이 없습니다.

## 전략과 완료 기간 context

전체 전략 계약은 `IAllocationStrategy.compute_weights(context)`입니다. 구조적
계약이므로 ordinary Python class가 framework base class를 상속하거나 scorer,
recipe, DSL을 선언하지 않고도 이 메서드를 구현할 수 있습니다.

```python
from decimal import Decimal

from ohlryn.allocation import AllocationContext, compute_allocation_signal


class BalancedRotation:
    def compute_weights(self, context: AllocationContext):
        return {"ALPHA": Decimal("0.6"), "BETA": Decimal("0.4")}


signal = compute_allocation_signal(
    strategy=BalancedRotation(),
    price_data=price_frames,
    as_of=request_time,
)
```

signal 경계는 `as_of`를 UTC로 변환하고 모든 가격 frame에 latest completed
business month-end가 존재할 것을 요구합니다. 현재의 partial month는 존재할 수
있고 `data_cutoff`으로 보고되지만, 전략에 전달되는 context는 완료된
`signal_date`보다 never exposes later rows. 완료 기간 데이터가 missing,
incomplete, stale이면 이전 판단으로 fallback하지 않고
`AllocationValidationError`를 발생시킵니다.

목표 symbol은 공백 없이 안정적으로 직렬화할 수 있어야 합니다. 목표 비중은
`Decimal`로 변환하며 finite, non-negative이고 `0.000001` 이내에서 합이 1이어야
합니다. 계좌 planning 전에 검증합니다.

## 순수 planning policy

`build_dry_run_plan`은 값만 소비합니다. 검증된 목표 비중, `AccountSnapshot`,
현재 가격, 허용 universe, 두 percentage가 입력입니다.

- `capital_utilization_pct`는 목표 notional 계산에 쓰는 계좌 NAV 비율입니다.
  `99`는 NAV의 99%를 뜻하고 각 수량은 whole share로 내림합니다.
- `rebalance_tolerance_pct`는 각 목표의 운용 비중을 기준으로 한 absolute
  percentage-point band입니다. `2`는 상대 오차 2%가 아니라 2%p입니다. 현재와
  목표 symbol 집합도 같을 때만 no-trade 결과가 됩니다.
- rebalance는 sell intents before buy intents 순서로 내보낸 다음 symbol을
  정렬합니다. 따라서 같은 입력은 언제나 같은 목표 수량, 주문 tuple, 잔여 USD
  추정치를 반환합니다.

planner는 bad NAV, 잘못된 policy 또는 target, missing price, unmanaged holding,
existing open order, short/fractional holding quantity에 대해 ordered reason과 주문
intent가 없는 `BLOCKED`를 반환합니다. long-only, unlevered, whole-share planning만
지원합니다.

## 결정론적 증거이며 execution은 아님

모든 결과는 versioned canonical payload의 SHA-256 `intent_hash`를 가집니다.
payload에는 계좌 fingerprint와 snapshot, policy, universe, target, price, target
quantity가 포함됩니다. mapping과 set의 삽입 순서는 hash에 영향을 주지 않습니다.
이 hash는 동일 입력을 확인하는 review evidence이며 not an execution idempotency
key이고 write를 승인하지 않습니다.

시간을 걷는 일도 이 커널의 몫이 아닙니다. 세션을 가로질러 포트폴리오를
리밸런싱하는 백테스트는 상태를 들고, 비용을 지불하고, 런을 끝낼 수 있으므로
[자산배분 백테스트 루프](allocation-backtest.md)에 있으며 같은
`compute_weights(context)` 계약을 바깥에서 소비합니다.

KIS transport, credential, account read, live runner wiring, order submission,
order state machine, reconciliation, partial fill은 이 커널 밖입니다. application이
나중에 이 관심사를 adapt할 수 있지만 public allocation strategy 또는 planner
계약에는 속하지 않습니다.

## 실계좌에 대고 한 번 돌리기

`ohlryn live allocation-dry-run --config <문서>` 가 이 커널의 바깥을 채우는
애플리케이션입니다. KIS 계좌를 읽고, 문서가 지명한 전략을 일봉 위에서 돌리고,
리밸런스가 요구할 정수 주문을 찍습니다. **아무것도 제출하지 않으며**, 주문
경로는 런타임 거절이 아니라 **이름 부를 수 있는 것**으로 닫혀 있습니다 —
실행은 `KisAllocationClient`(계획에 필요한 거래소 호출 넷)를 쥐고, 그것이
만드는 reader 는 더 좁은 `KisAccountReadClient` 를 쥡니다. 둘 다 `create_order`
가 scope 에 없으므로 제출을 더하는 것은 리뷰에서 물을 일이 아니라 타입 오류입니다.

```jsonc
{
  "account": {
    "credentials": {
      "app_key_env": "KIS_APP_KEY",
      "app_secret_env": "KIS_APP_SECRET",
      "account_no_env": "KIS_ACCOUNT_NO"
    },
    // Recorded once from a run you trust, and compared before anything is read.
    "expected_account_fingerprint": "…64 hex characters…",
    "state_directory": "~/.ohlryn/allocation",
    "testnet": false
  },
  "strategy": {
    "workspace": "./workspace",
    "name": "BalancedRotation",
    "universe": ["SPY", "QQQ", "IEF"],
    "lookback_days": 730
  },
  "plan": {
    "capital_utilization_pct": 95,
    "rebalance_tolerance_pct": 1
  }
}
```

credential 은 이름만 적고 값은 적지 않습니다. 문서는 환경변수 **이름**을 말하고
실행이 그것을 풉니다. `testnet` 은 KIS 모의투자 gateway 를 고르며, 문서를
실계좌에 대기 전에 리허설하는 방법입니다.

`expected_account_fingerprint` 는 필수입니다. 없으면 실행이 어느 계좌에 붙었는지
스스로 가릴 수 없고, 엉뚱한 계좌로 세운 계획은 모양도 숫자도 그럴듯합니다.
**거래소에 접속하기 전에** 상수시간으로 대조합니다 — fingerprint 는 실행이 들고
생성된 계좌번호의 digest 라 확인에 접속이 필요 없는 반면, 접속은 OAuth 토큰을
발급하고 디스크에 저장하기 때문입니다.

`state_directory` 에는 둘이 들어가고 둘 다 그 계좌의 fingerprint 아래입니다.
그 계좌의 두 번째 실행을 거절하는 non-blocking `flock`, 그리고 거래소 토큰
캐시입니다. 락은 읽기 직전이 아니라 **접속 직전**에 잡습니다 — 아니면 두 실행이
각자 토큰을 발급하고 같은 캐시 파일을 덮어쓰고 나서야 서로를 발견합니다.

### 실제로 제출하기

`ohlryn live allocation-submit --config <문서> --confirm <intent hash>` 는
dry-run 과 똑같이 계획한 뒤 그 계획이 요구한 주문을 냅니다. 플래그가 아니라 별도
명령인 이유가 둘 있습니다.

**확인 값이 계획 자신의 해시입니다.** `intent_hash` 는 계좌 fingerprint, 현금,
보유, 그리고 계획을 만든 정책을 digest 합니다. 그래서 해시가 여전히 맞는다는 것은
읽은 뒤로 계좌가 움직이지 않았다는 뜻입니다. 다르면 아무것도 보내기 전에 거절하고
두 해시를 모두 보여줍니다. 사람이 "지금 계산한 것이 아니라 그 계획" 이라고 말하는
방법입니다.

**`plan.limit_offset_pct` 는 필수이고 여기서만 씁니다.** 주문이 체결을 위해
기준가에서 얼마나 양보할지를 말합니다 — 매수는 위로, 매도는 아래로. 기준가 그대로
내는 지정가는 계획이 *마킹된* 가격이고, 거기 내면 리밸런스가 체결되기보다 호가에
남는 일이 잦습니다. 실행 비용을 얼마나 받아들일지는 정책이므로 커넥터가 고르지 않고
문서가 말합니다.

범위가 있습니다 — planner 가 이미 검사하는 자매 퍼센트 둘과 같이, 0 이상 5 미만입니다.
문서가 말해야 한다는 것이 아무 값이나 돼도 된다는 뜻은 아닙니다. 이 값이 실제 주문의
가격을 정합니다. `0.5` 를 `5` 로 잘못 적으면 리밸런스 전체가 시장을 5% 통과해
체결되고, 음수면 모든 주문이 시장 반대편에 걸려 아무것도 안 붙으며, `100` 이면
매도가 0 원이 됩니다.

제출은 **체결 대기열에 올라가지 못한 첫 주문에서 멈춥니다.** 전체 취소와 정반대입니다.
취소는 서로 독립이지만 주문은 아닙니다 — 각 주문이 현금을 쓰거나 만들고, 뒤 주문은
앞 주문이 만들었어야 할 계좌에 맞춰 크기가 정해졌습니다. 실패를 지나 계속하면 한
계획의 일부를 다른 계획의 가정 위에서 실행하는 것입니다. 이미 들어간 것은 거절
메시지가 이름으로 말합니다.

**무엇을 보냈는지 기록을 남기지 않습니다.** 계좌가 원장입니다. 다음 실행이 계좌를
새로 읽고, 미체결이나 관리 밖 보유가 있으면 planner 가 아예 거절합니다. 체결된
주문은 보유로, 남은 주문은 차단으로 보입니다 — 둘 다 파일이 아니라 거래소에서
옵니다. `ohlryn.live.execution` 에 영속 주문 원장이 있지만 여기서는 못 씁니다.
모든 주문을 client order id 로 식별하는데 KIS 에 그 필드가 없습니다.

`BLOCKED` 로 돌아온 계획은 커널이 제대로 동작한 것입니다. 관리 밖 보유나 미체결
주문이 있다는 것은 이 planner 가 다룰 수 없는 상태라는 뜻이고, 그 거절이
우회할 장애물이 아니라 요점입니다.
