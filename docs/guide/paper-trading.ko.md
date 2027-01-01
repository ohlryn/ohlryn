---
title: "모의 거래"
section: "실거래와 운영"
purpose: "거래소 시세를 사용해 별도 모의 계좌에서 체결과 수수료, 펀딩비를 확인합니다."
---

# 모의 거래

## 새 프로젝트에서 한 번 실행하기

[수정한 전략을 백테스트](writing-a-strategy.md)한 뒤 `my-project`에서
`configs/my-strategy.jsonc`를 복사하세요.

```bash
cp configs/my-strategy.jsonc configs/paper.jsonc
```

`configs/paper.jsonc`의 첫 번째 전략(`strategies[0]`)에서
`"timeframe": "1h"` 줄 끝에 쉼표를 붙이고 바로 아래에 이 줄을 넣으세요.

```jsonc
"live": {"verified_run": "runs/revised-strategy"}
```

상대 경로로 적은 `verified_run`은 봇 파일이 든 폴더보다 한 단계 위에서 찾습니다.
`configs/paper.jsonc`에서는 프로젝트 최상위 폴더가 기준이므로
`runs/revised-strategy`가 저장한 백테스트를 가리킵니다. 백테스트에 다른
실행 이름을 썼다면 여기도 그 이름을 적으세요.

`configs/paper.jsonc`의 최상위 객체에서 `"strategies"` 앞에 아래 세 항목을
추가하세요. 기존 계좌, 전략, 비용 설정은 그대로 둡니다.

```jsonc
"workspace": {"source": "external", "path": "../strategies", "layout": "direct"},
"venue": {
  "exchange": "binance",
  "market": "futures",
  "position_mode": "one-way",
  "paper": {}
},
"runtime": {"directory": "../.ohlryn/paper", "orders": "enabled"},
```

전략 폴더와 실행 폴더의 상대 경로는 `configs/`가 기준입니다.
`layout: "direct"`는 `strategies/` 바로 아래에서 Python 파일을 불러옵니다.
`venue.paper`를 빈 객체로 두면 백테스트 설정을 초기 잔고와 거래 비용에 사용합니다.

```bash
ohlryn live doctor --config configs/paper.jsonc
ohlryn live safety re-arm --config configs/paper.jsonc --incident-id uninitialized
ohlryn live run --config configs/paper.jsonc --rounds 1
```

`doctor` 출력에서 `orders: paper`를 확인하세요. 안전 상태 초기화 명령은
새 로컬 장부에서 모의 주문을 허용합니다. 실행 명령은 바이낸스 공개 시세를
읽고 한 차례 처리한 뒤 종료합니다. 신호가 없으면 주문 0건으로 끝날 수
있습니다. `trades.db`와 `paper_venue.db`는 `.ohlryn/paper/`에 저장됩니다.

## 모의 계좌 설정

공개 시세를 쓰는 거래소라면 `venue.credentials` 대신 `venue.paper`를 지정하고
`runtime.orders`를 `"enabled"`로 설정합니다. 거래소에서 봉·가격·종목 규칙·확정 펀딩비를
읽고, 주문은 로컬 모의 장부에서 체결합니다. 모의 계좌마다 별도의 `runtime.directory`를 사용하세요.

모의 거래에서는 거래소 연결 객체만 바뀝니다. 주문 처리, 전략별 원장(`trades.db`),
손절·익절, 안전 제어, 모니터 API, 콘솔, 텔레그램 알림은 실거래와 같은 코드를 사용합니다.

```jsonc
{
  "venue": {
    "exchange": "binance",
    "market": "futures",
    "position_mode": "one-way",
    "paper": {"starting_balance": 10000, "slippage_bps": 2}
  },
  "runtime": {"directory": "runtime", "orders": "enabled"}
}
```

<div class="field-list" markdown="1">

| 필드 | 뜻 |
|---|---|
| `venue.paper.starting_balance` | **새** 장부가 시작하는 정산 통화 잔고. 기본값은 검증한 백테스트의 시작 현금인 `account.initial_cash`. 이미 있는 장부는 자기 잔고를 유지한다 |
| `venue.paper.maker_fee` / `taker_fee` | 거래 금액 대비 비율입니다. 기본값은 `cost_model.commission`이고, `maker_commission`이 있으면 maker에 적용합니다. 전략마다 다르면 각 요율 중 가장 높은 값을 사용합니다. |
| `venue.paper.slippage_bps` | taker 체결이 본 가격보다 불리하게 치르는 폭(basis point). 기본값은 백테스트의 `cost_model.slippage`(`0.0002`는 2), 전략마다 다르면 가장 높은 값이다 |

</div>

모든 기본값을 쓰려면 `"paper": {}`로 설정하세요. `venue.testnet`이나
`runtime.orders: "disabled"`를 함께 지정하면 설정 검증에 실패합니다.

`venue.credentials`에는 커넥터가 시세 조회용으로 선언한 키(`MARKET_DATA_CREDENTIALS`)만
넣을 수 있습니다. Binance와 Bybit는 키가 필요 없고, KIS는 앱 키와 앱 시크릿이 필요합니다.
계좌번호나 주문 서명 키를 넣으면 봇이 시작되지 않습니다.

## 주문 전 검증

각 전략이 `verified_run`과 일치해야 모의 주문을 보낼 수 있습니다. 모의 거래 권한으로는
로컬 모의 장부만 변경할 수 있습니다.

`live doctor`를 실행하면 `orders: paper`, 장부 경로, 수수료와 슬리피지를 확인할 수 있습니다.
시세 조회에 필요한 키만 설정하면 됩니다. 새 `trades.db`는 모의 거래에서도 신규 진입이
차단된 상태(`entry-halted`)로 시작합니다. [실행 중 안전 제어](live-safety.md#실행-중-안전-제어)에서
진입을 허용하는 절차를 확인하세요.

## 모의 체결과 비용

- 시장가는 실행이 본 가격에서 `slippage_bps`만큼 불리하게 즉시 체결되고 taker
  수수료를 낸다. 백테스트와 같은 부호 규칙이다.
- 교차하는 지정가는 즉시 taker로 체결되되 지정가보다 나쁘지 않다. 교차하지 않으면
  대기하다가 가격이 닿을 때 자기 가격에 maker로 체결된다. 교차할 post-only는
  만료되고, 대기하게 될 IOC·FOK도 만료된다.
- `STOP_MARKET`·`TAKE_PROFIT_MARKET`은 가격이 트리거를 넘을 때까지 대기하다가
  트리거됐음을 보고하고 시장가로 체결된다. 놓자마자 트리거될 주문은 거래소처럼
  거부한다.
- `reduce_only`는 포지션 기준으로 지키고, 장부가 증거금을 댈 수 없는 노출 증가
  주문은 거부한다. 레버리지는 실행이 설정한 값이다.
- 펀딩은 포지션을 들고 있던 동안 거래소가 공표한 모든 정산 시각에, 그 순간의
  포지션에 대해, 정산된 비율과 가격으로 매긴다. 자금 실행의 거래소 원장과 같은
  비용 원장을 거쳐 `trades.db`에 들어간다.
- 거래소가 받지 않는 주문은 장부도 받지 않는다. 시장가·조건부 주문·클라이언트 주문
  ID가 없다고 선언한 거래소에서는 그 주문을 거래소처럼 거부한다.

**현금 주식 거래소에서는**(KIS처럼 마진이 없다고 선언한 거래소):

- 장부는 현금 계좌다. 매수는 현금, 즉 잔고에서 보유 주식 원가와 대기 매수가 묶어 둔
  금액을 뺀 값으로 치르고 평가익은 쓰지 않으며 레버리지는 1이다. 매도는 보유 주식 중
  대기 매도가 이미 내놓지 않은 만큼만 가능해서 어떤 주문도 숏을 열지 않는다.
- 거래소 시간(`nyse_rth`, 백테스트가 주식을 체결하는 달력)을 지킨다. 거래소가 닫힌
  동안은 아무것도 체결하지 않고 시장가는 거부하며, 교차할 지정가는 다음 세션 안의
  가격이 닿을 때까지 대기한다. 주문은 브로커가 취소하듯 낸 세션의 마감에 만료된다.
- 배당락일을 들고 넘긴 주식(배당락일 전에 산 주식)의 현금 배당은 거래소가 금액을 처음
  밝힐 때(KIS는 지급 무렵) 세전 금액으로 한 번 현금에 들어온다. 입금이 아니므로 현금
  흐름으로 보고하지 않고, 자금 계좌의 배당처럼 현금으로 보인다.

대기 주문은 실행의 가격 스트림이 밀어 주는 가격마다, 주문을 내거나 조회하기
직전마다, 그리고 최근에 밀려온 가격이 없으면 REST로 읽은 가격에 대해 1초마다
검사한다. 그 사이에 넘었다가 되돌아온 가격은 보지 못한다. 계좌 조회는 아무것도
체결하지 않고 장부를 그대로 보고한다. 장부가 스스로 체결한 것은 그 순간 프로세스
내부 주문 스트림으로 실행에 전달된다. 자금 실행이 거래소 스트림이 연결된 동안
체결을 듣는 방식과 같다.

## 주문과 포지션 저장

`runtime/paper_venue.db`가 모든 주문·체결·포지션·레버리지 설정·펀딩
정산·받은 배당과 잔고를 가진다. 재시작하면 이것을 다시 읽고, 원장 대 거래소 대조까지 자금
실행이 거래소에서 복구하는 것과 똑같이 복구한다. 지우면 새 계좌로 시작한다.
`trades.db`와 서로를 설명하므로 둘을 함께 보관하라.

paper 실행과 계좌 실행은 `runtime.directory`를 함께 쓰지 않는다. `trades.db` 원장은
자기가 어느 계좌를 설명하는지 모르므로, 조립 단계에서 paper 장부가 있는 디렉터리는
계좌 실행(`disabled` 포함)에 대해 거부하고, 계좌 실행이 주문이나 거래를 기록한
디렉터리는 paper 실행에 대해 거부한다. 전략을 paper에서 계좌로 옮기는 것은 새
디렉터리이고, safety state도 다시 초기화한다.

## 거래 모드 비교

모의 거래 중에는 모니터 API의 `process`에 `orders_enabled: true`와
`order_mode: "paper"`가 함께 표시됩니다. 콘솔에서는 **Paper** 배지로,
텔레그램에서는 메시지마다 붙는 서버 이름 `<이름> · PAPER`로 구분할 수 있습니다.

작은 화면에서는 표를 좌우로 밀어 네 가지 모드를 비교하세요.

| 항목 | `disabled` | `paper` | testnet | `enabled` |
|---|---|---|---|---|
| 시세 | 실시간 시장 | 실시간 시장 | 테스트넷 | 실시간 시장 |
| 주문 처리 | 주문 없음 | 로컬 모의 장부 | 테스트넷 | 실계좌 |
| 원장·보호 주문·복구 | 미사용 | 사용 | 사용 | 사용 |
| 인증 키 | 필요 | 시세 조회에 필요한 경우만 | 테스트넷 키 | 필요 |
| `verified_run` | 선택 | 필수 | 필수 | 필수 |

### 결과를 해석할 때

모의 거래로 실제 시세에 대한 전략의 반응과 엔진의 주문 처리를 확인할 수 있습니다.
호가별 잔량, 주문 대기 순서, 부분 체결, 강제 청산, 자동 디레버리징(ADL)은
시뮬레이션하지 않으므로 실제 체결 가격과 손익은 달라질 수 있습니다.

한 모의 계좌에서는 모든 전략에 같은 수수료율과 슬리피지를 적용합니다. 주문이 모의 장부에
전달될 때 전략 정보가 빠지기 때문입니다. `venue.paper`에서 생략한 항목은 전략별
`cost_model` 값 중 가장 높은 값을 사용합니다. 비용을 낮게 가정한 전략은 백테스트보다
비용이 더 들 수 있습니다. 공통 비용은 `venue.paper`에 직접 지정하세요. 전략마다 다른
백테스트 비용을 그대로 적용하려면 모의 봇을 분리하세요.
