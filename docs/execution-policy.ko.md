---
title: "한 봉 안의 체결 순서"
section: "엔진 동작 원리"
---

# 한 봉 안의 체결 순서 {#실행-정책과-단계-순서}

예를 들어 손절가는 95, 목표가는 105인데 한 봉의 저가는 94, 고가는 106입니다. 두 가격에 모두 닿았지만 어느 쪽이 먼저였는지는 알 수 없습니다. 올린은 이때 손절 조건을 먼저 검사합니다.

<figure class="candle"><figcaption>같은 봉에서 가능한 두 경로 · 고가 106, 저가 94인 가상 사례</figcaption>
<svg role="img" aria-label="목표가에 먼저 도달 / 손절가에 먼저 도달" viewBox="0 0 510 206">
<path d="M15 43H390M15 163H390" stroke="currentColor" stroke-opacity=".4" stroke-dasharray="4 4"/>
<text x="409" y="48">목표가 105</text><text x="409" y="168">손절가 95</text>
<path d="M24 103L141 31L270 175L386 91" fill="none" stroke-width="3.5" stroke="#078266" stroke-linejoin="round"/>
<path d="M24 103L141 175L270 31L386 91" fill="none" stroke-width="3.5" stroke="#c46a3c" stroke-linejoin="round" stroke-dasharray="7 5"/>
<circle cx="24" cy="103" r="4" fill="currentColor"/><circle cx="386" cy="91" r="4" fill="currentColor"/>
<text x="12" y="76">시가 100</text><text x="400" y="98">종가 101</text>
</svg>
<div class="legend"><span>목표가에 먼저 도달</span><span>손절가에 먼저 도달</span></div></figure>

<div class="flow"><b>1 · 강제 청산</b><span>→</span><b>2 · 손절</b><span>→</span><b>3 · 익절</b></div>

위 그림은 세 조건 사이의 상대적 우선순위입니다. 전체 처리 순서는 아래와 같습니다.

모든 런은 `execution_policy.event_order`를 반드시 진술해야 하며 암묵적 기본값은
없습니다. 현재 공개 식별자는 `candle_event_order_v1` 하나뿐이고, 불변
`ExecutionPolicySpec`으로 해석됩니다. 빠진 필드, 남는 필드, 알 수 없는 정책
식별자는 실행 전에 실패합니다.

Live bot은 bot-level `execution_policy.orders`를 기본값으로 선언할 수 있습니다. 각
`strategies[]` entry는 자체 `execution_policy.orders` override를 선언할 수 있습니다.
Primary order의 effective policy는 strategy override, bot default, 둘 다 없으면 기존
driver의 `OrderSpec` 동작 순서로 결정됩니다. `order_type`은 `MARKET` 또는 `LIMIT`이고
`timeout_seconds`는 양수여야 합니다. `LIMIT`에는 connector가 지원하는
`time_in_force`도 필수이며 `MARKET`에는 TIF를 쓸 수 없습니다. Backtest는 bot default와
strategy override를 resolved spec과 fingerprint에 보존하지만 queue 시간을 모사하지
않습니다. Live는 effective TIF를 그대로 전송하고 timeout에 cancel하며, 해당 LIMIT를
MARKET으로 바꾸거나 semantic retry를 만들지 않습니다.

`ohlryn.backtest.resolve_execution_stage_order`가 이후 엔진이 쓸 결정적 단계
우선순위를 노출합니다. 전체 순서는 다음과 같습니다.

1. `funding`
2. `liquidation`
3. `stop_loss`
4. `entry`
5. `position_adjustment`
6. `exit`
7. `grid`
8. `ranking_entry`
9. `take_profit`

리졸버는 단계 식별자의 list 또는 tuple만 받습니다. 중복을 보존하고 동일 단계에
대해 Python의 안정 정렬 상대 순서를 유지하며, 알 수 없는 식별자는 거부합니다.
funding은 가격 이벤트 해석 이전의 계좌 누적 단계이고, 가격 이벤트 해석은
청산에서 익절까지 **리스크 우선**입니다. 리스크 단계가 진입과 포지션 조정보다
앞서므로, 런타임은 노출을 열거나 늘린 뒤 **같은 캔들에서 리스크를 다시
평가해야 합니다** — 리스크 콜백 하나를 진입 앞으로 옮기는 것으로는 충분하지
않습니다. 리졸버는 단계 선언의 순서만 정합니다. 콜백 실행, 포지션 회계, 비용
적용, funding 정산, 청산 적용은 리졸버 밖에 남습니다. 마크와 청산 계산은 별도의
순수 커널 계약입니다.

### 왜 청산이 선언된 스톱보다 먼저인가

직관적으로 롱의 손절가는 청산가보다 위에 있으므로 실제 경로에서는 보통 스톱이
먼저 걸립니다. 그럼에도 `candle_event_order_v1`은 `stop_loss`보다 `liquidation`을
먼저 해석하며, 이는 캔들 해상도 연구를 위한 의도적이고 보수적인 모델링
선택입니다.

- **캔들 안의 경로를 모릅니다.** 한 캔들의 저가가 스톱과 청산가를 둘 다 뚫었을
  때 "스톱이 선언된 가격에 먼저 체결됐다"고 가정하는 것은 최악의 캔들을 가장
  낙관적으로 재구성하는 것입니다.
- **스톱은 체결 보장이 없지만 청산 엔진은 기다리지 않습니다.** 폭락이나 wick
  캔들에서 스톱 시장가 주문은 트리거를 한참 지나 체결되거나 아예 경쟁에서
  밀립니다. 반면 거래소 청산 엔진은 mark 가격에 대해 무조건 작동합니다.
- **오차를 전략에 불리한 쪽으로 둡니다.** 청산가를 건드린 캔들을 청산으로
  처리하면 성과가 과대평가가 아니라 과소평가되고, 그것이 실제 배포를 가르는
  연구 결과의 올바른 기본값입니다.

과거 시뮬레이터는 다른 이유로 청산을 캔들 마지막에 두었습니다. 그리드 체결 같은
후반 단계가 캔들 중간에 노출을 늘리는데, 캔들 말미의 단일 검사가 그것을 전부
보는 유일한 자리였기 때문입니다. `candle_event_order_v1`은 그 설계를 위의
재적용 규칙으로 대체합니다 — 노출을 열거나 늘리는 모든 체결(진입, 포지션 조정,
그리드)이 **같은 캔들의 청산 판정을 즉시 다시
적용**하므로, 후반 단계 노출은 캔들 말미 검사가 제공하던 커버리지를 그대로
유지하고, 이월된 노출은 어떤 청산도 더 좋은 가격에 구해내기 전에 판정됩니다.

같은 이유로, 포지션에 더 안전한 선언된 스톱이 있다는 이유로 청산 판정을 건너뛰는
일은 없습니다. 과거 시뮬레이터의 stop-safer 생략은 이 계약을 채택할 때 의도적으로
제거됐습니다. 경로를 아는 변형 — 캔들이 스톱 위에서 열리면 단조 경로가 청산가에
닿기 전에 반드시 스톱을 지나므로 스톱을 먼저 체결하고, gap으로 뛰어넘은 시가에만
청산 우선을 유지하는 것 — 은 타당한 대안으로 인정됩니다. 다만 의도적으로
`candle_event_order_v1`의 일부가 아니며, 채택된다면 이 식별자의 동작 변경이
아니라 **새 버전 정책 식별자로** 출시됩니다.
