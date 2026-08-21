# 고급 설정 — 기본값으로 충분하지 않을 때

가이드 본문을 따라 런을 돌리는 데는 이 장이 필요하지 않습니다. 예제 값을 그대로
쓰면 됩니다. Run에 제약·override·다른 policy가 필요해질 때 이 장으로 오세요.

허용값과 수치 규칙 자체는 계약 문서가 소유합니다. 이 장이 더하는 것은 **왜
어떤 필요에 어떤 제어를 추가하는지**, 그리고 policy 선택이 결과를 바꾸는 이유입니다.
정확한 타입·범위·runtime 지원은
[field reference](../backtest-config-reference.md)를 참고하세요.

## 필요한 제어만 추가하기

| 기본값으로 충분하지 않은 상황 | 추가할 설정 | 다음 문서 |
|---|---|---|
| Strategy leverage를 계좌 경계에서 제한 | `account.margin.max_leverage` | [Account와 margin field](../backtest-config-reference.md) |
| 계좌 경계에서 short fill을 거부 | `account.margin.short_enabled: false` | [Account와 margin field](../backtest-config-reference.md) |
| Quantity를 base 단위가 아니라 venue contract 단위로 셈 | `instruments[].multiplier` | [Instrument field](../backtest-config-reference.md) |
| Strategy class default를 변경 | `strategies[].strategy_params` | [전략 작성](writing-a-strategy.md) |
| Instrument 하나의 parameter만 override | `strategies[].pair_params` | [Strategy payload field](../backtest-config-reference.md) |
| Strategy마다 다른 account capital 지분을 배정 | `strategies[].capital_weight` | [Strategy payload field](../backtest-config-reference.md) |
| Run 도중 parameter를 변경 | `strategies[].parameter_schedule` | [파라미터 스케줄](parameter-schedule.md) |
| Data 구간을 제한하거나 입력 위치를 이동 | `data.start`, `data.end`, `data.dir`, `workspace.path` | [Data와 Workspace field](../backtest-config-reference.md) |

이 중 필요한 것이 없다면 field를 추가하지 말고
[config가 진술하는 것](configuration.md)의 기본값을 유지하세요.

## `mark_policy` — 열린 포지션을 어느 가격으로 평가하는가

자본 곡선과 청산 판정을 **동시에** 움직입니다. 포지션이 살아 있는 동안 그것을
얼마로 칠지가 곧 계좌의 자본이고, 그 자본이 유지증거금 아래로 내려가면 청산이기
때문입니다.

| 값 | 평가 방식 |
|---|---|
| `position_worst` | 롱은 캔들 **저가**, 숏은 **고가** |
| `underlying_netting` | 같은 기초자산끼리 상계한 뒤 그 방향으로 평가 (cross 전용) |

`position_worst`가 보수적인 이유는 **캔들 안의 경로를 모르기 때문**입니다. 시가와
종가 사이에 가격이 어떤 순서로 움직였는지는 캔들이 말해주지 않으므로, 가장
불리한 지점을 지나갔다고 가정합니다. 오차를 전략에 불리한 쪽으로 두는 것이
배포를 가르는 연구 결과의 올바른 기본값입니다.

`underlying_netting`은 그 보수성을 **헤지에 한해** 풉니다. 같은 기초자산의 현물
롱과 무기한 숏은 서로를 상쇄하므로, 각각을 최악으로 평가하면 실제로는 존재하지
않는 손실이 생기고 델타 중립 포지션이 청산됩니다. 상계는 그것을 막습니다.

**종목 하나만 거래하면 두 값의 결과가 같습니다.** 자기 자신과 상계하면 보수적
마크와 같아지기 때문입니다. 그래서 단일 종목 런에서는 무엇을 골라도 숫자가
움직이지 않습니다.

자세한 규칙은 [docs/index.md](../index.md)의 "Mark and Liquidation Risk Kernel"에
있습니다.

## `execution_policy` — 한 캔들 안에서 무엇이 먼저인가

현재 공개 식별자는 `candle_event_order_v1` 하나입니다. 그 순서는

```
funding → liquidation → stop_loss → entry → position_adjustment → exit → grid → ranking_entry → take_profit
```

**청산이 스톱보다 먼저**인 것이 직관과 어긋나 보입니다. 롱의 스톱은 보통 청산가
위에 있으니 실제 경로에서는 스톱이 먼저 걸릴 텐데요. 그럼에도 청산을 먼저 두는
이유는 셋입니다.

- **캔들 안의 경로를 모릅니다.** 저가가 스톱과 청산가를 둘 다 뚫은 캔들에서
  "스톱이 먼저 체결됐다"고 가정하는 것은 최악의 캔들을 가장 낙관적으로
  재구성하는 것입니다.
- **스톱은 체결 보장이 없지만 청산 엔진은 기다리지 않습니다.** 폭락이나 wick에서
  스톱 시장가는 트리거를 한참 지나 체결되거나 아예 밀립니다. 거래소 청산 엔진은
  mark 기준으로 무조건 작동합니다.
- **오차는 전략에 불리한 쪽으로 둡니다.** 청산가를 스친 캔들을 청산으로 처리하면
  성과가 과대평가가 아니라 과소평가되고, 그것이 실제 배포를 가르는 연구 결과의
  올바른 기본값입니다.

경로를 아는 변형(시가가 스톱 위면 스톱 선체결, gap-through만 청산 우선)은 타당한
모델로 인정되지만 `candle_event_order_v1`에 넣지 않습니다. 채택하면 이 식별자의
동작을 바꾸는 것이 아니라 **새 버전 식별자로** 나갑니다 — 같은 이름이 다른 순서를
뜻하게 되면 과거 런의 attestation이 거짓이 됩니다.

## `liquidation_policy` — 유지증거금률

`maintenance_margin_rate`는 `[0, 1)` 범위의 소수입니다. 마진 정책마다 허용 범위가
다릅니다.

- `cash`는 `0`을 요구합니다 — 현금 계좌는 청산되지 않습니다. 다만 이 실행 경로는
  cash 계좌 자체를 거부합니다.
- `cross`와 `isolated`는 `0`보다 크고 `1`보다 작아야 합니다.

**cross와 isolated는 breach의 의미가 다릅니다.** cross는 담보가 공유되므로 한
포지션의 자본이 다른 포지션을 떠받칩니다. breach가 나면 **전 포지션이 종료되고
자본이 0이 되며 런이 멈춥니다.** isolated는 포지션마다 독립이라 breach된 것만
종료되고 나머지 계좌는 계속 돕니다.

## 회계 기준 — gross와 net

리포트 definition의 이름이 채점 기준을 말합니다. `trade-quality`는 비용 차감 후
(`net_pnl`), `gross-` 접두 definition은 차감 전(`gross_pnl`)입니다.

**어느 쪽도 다른 쪽의 교정이 아닙니다.** "포지션이 돈을 벌었나"와 "비용 후에도
벌었나"는 다른 질문이고, 수수료가 승패를 뒤집는 거래에서 둘이 갈립니다. 하나만
답하는 엔진은 호출자 몫인 판단을 대신 하는 셈이라 둘 다 둡니다.

기준이 이름에 없으면 **잘못된 쪽을 집어도 오류 없이 다른 수치가 나옵니다.** 그래서
definition ID에 드러냅니다.

## 슬리피지는 두 번 물리지 않습니다

`costs` 데이터셋에 슬리피지 항목이 있지만, **그 금액을 현금에서 다시 빼면 안
됩니다.** 슬리피지는 이미 체결가에 반영되어 있고 포지션 손익이 그 체결가로
계산되기 때문입니다. `costs`의 슬리피지는 "얼마나 물었는지" 보고용입니다.

현금 증감에 실제로 영향을 주는 것은 수수료와 funding뿐입니다.
