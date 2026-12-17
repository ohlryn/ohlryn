---
title: 올린의 설계
---

# 올린의 설계

올린은 전략 신호부터 체결까지의 과정을 기록합니다. 백테스트와 실거래의 결과가 다르면 어느 단계에서 차이가 생겼는지 거래별로 좁혀 볼 수 있습니다.

## 여러 전략이 한 계좌를 공유합니다

여러 전략의 주문을 시간순으로 처리하고, 각 시점에 남은 자금을 다음 주문에 반영합니다.

<figure class="funds"><figcaption>공유 자금 100</figcaption><div><b>먼저 사용한 금액 70</b><span>잔여 30</span></div></figure>

**예를 들어** 현금 100을 두 전략이 함께 쓰고 첫 주문에 70을 썼다면, 두 번째 전략이 쓸 수 있는 현금은 30입니다. 두 전략에 각각 100을 주고 따로 실행하면 드러나지 않는 제약입니다. 이 예시는 차입과 비용을 제외한 설명입니다.

[여러 설정을 한 계좌에서 실행하기](guide/backtesting.md) · [자금과 계좌 설정](config-and-account.md)

## 한 봉 안의 체결 순서를 정합니다

올린은 한 봉에 손절가와 목표가가 모두 들어오면 손절 조건을 먼저 확인합니다. 진입하거나 보유량을 늘린 뒤에는 같은 봉에서 위험을 다시 평가합니다.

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

**왜 필요한가요?** 시가·고가·저가·종가만으로는 두 가격 중 어디에 먼저 닿았는지 알 수 없습니다. 처리 순서를 명시하면 결과에 어떤 가정이 들어갔는지 검토할 수 있습니다. 실제 가격 경로까지 복원할 수는 없습니다.

[체결 순서와 강제 청산 규칙](execution-policy.md)

## 같은 전략 코드를 백테스트와 실거래에 씁니다

Python 전략은 진입과 청산 조건을 계산합니다. 올린은 실행 환경에 맞게 가격 데이터를 전달하고 주문과 체결을 처리합니다.

<div class="flow"><b>전략 신호</b><span>→</span><b>주문 전송</b><span>→</span><b>체결 기록</b></div>

**어떤 차이를 줄이나요?** 실거래용으로 조건을 다시 작성할 때 비교 연산자 하나만 달라져도 신호가 바뀔 수 있습니다. 같은 코드를 쓰면 이 차이를 줄이고, 실제 데이터가 들어온 시각과 체결 가격은 별도로 대조할 수 있습니다.

[Python 전략 작성](guide/writing-a-strategy.md) · [지원하는 전략 동작](guide/live-trading.md)

## 재시작해도 주문을 이어서 추적합니다

올린은 주문을 식별하는 값과 이미 체결된 수량을 기록하고, 재시작할 때 거래소 기록과 대조합니다.

<div class="flow"><b>연결 복구</b><span>→</span><b>주문 ID 대조</b><span>→</span><b>잔량 확인</b></div>

**예를 들어** 주문을 보낸 직후 연결이 끊겨도 응답이 없다는 사실만으로 주문 실패를 단정할 수 없습니다. 기존 주문을 먼저 확인하면 같은 주문을 다시 보내거나 이미 체결된 수량을 중복 집계할 위험을 줄입니다.

[주문 추적과 복구](live-execution.md) · [거래소별 지원 범위](live-exchange.md)

## 거래별로 비용 전후의 손익을 비교합니다

올린은 거래와 체결, 자산 변화, 비용, 강제 청산을 각각 저장합니다. 보고서를 다시 계산할 때도 원래 기록을 그대로 사용할 수 있습니다.

<figure class="loss"><figcaption>DEMO/USDT &nbsp; · &nbsp; USDT</figcaption><div><span>비용 전 손익</span><i style="width:59.7%"></i><b>−7.11</b></div><div><span>비용 반영 후</span><i style="width:100%"></i><b>−11.91</b></div></figure>

**첫 예제의 한 거래**에서 비용 전 손익은 −7.11 USDT, 비용을 반영한 손익은 −11.91 USDT입니다. 두 값의 차이는 약 4.80 USDT입니다. 이 숫자는 저장소에 포함된 합성 데이터에서 나왔습니다.

[첫 거래의 기록 확인하기](guide/reading-results.md)
