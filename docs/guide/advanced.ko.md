# 고급 설정 — 기본값으로 충분하지 않을 때

계좌에 제한을 두거나, 전략 설정값 또는 계산 방식을 바꿀 때 읽는 장입니다.
첫 예제는 기본값으로 충분합니다. 아래에서 필요한 설정을 고른 뒤,
[필드 설명](../backtest-config-reference.md)에서 정확한 자료형, 범위, 지원 여부를 확인하세요.

## 필요한 제어만 추가하기

| 필요한 것 | 설정 | 다음 설명 |
|---|---|---|
| 계좌 전체에 전략 레버리지 상한 두기 | `account.margin.max_leverage` | [계좌·마진 필드](../backtest-config-reference.md) |
| 계좌 전체에서 공매도 체결 거부하기 | `account.margin.short_enabled: false` | [계좌·마진 필드](../backtest-config-reference.md) |
| 거래소의 계약 단위로 수량 세기 | `instruments[].multiplier` | [종목 필드](../backtest-config-reference.md) |
| 전략 클래스의 기본값 바꾸기 | `strategies[].strategy_params` | [전략 작성](writing-a-strategy.md) |
| 특정 종목의 설정값 바꾸기 | `strategies[].pair_params` | [전략 필드](../backtest-config-reference.md) |
| 전략마다 다른 자본 비중 주기 | `strategies[].capital_weight` | [전략 필드](../backtest-config-reference.md) |
| 지정한 날짜에 설정값 바꾸기 | `strategies[].parameter_schedule` | [파라미터 스케줄](parameter-schedule.md) |
| 날짜를 제한하거나 입력 폴더 바꾸기 | `data.start`, `data.end`, `--data`, `workspace.path` | [데이터·작업 폴더 필드](../backtest-config-reference.md) |

해당하는 필요가 없으면 [백테스트 설정하기](configuration.md)의 기본값을 유지하세요.

## `mark_policy` — 열린 포지션을 어느 가격으로 평가하는가

이 설정은 계좌 가치의 변화와 청산 판단에 모두 영향을 줍니다.
계좌 가치에는 보유 포지션의 가치가 포함됩니다.
그 값이 필요한 유지증거금보다 낮아지면 강제 청산합니다.

| 값 | 평가에 쓸 가격 |
|---|---|
| `position_worst` | 롱은 캔들의 **저가**, 숏은 **고가** |
| `underlying_netting` | 같은 기초 자산의 포지션을 상쇄한 뒤 남은 방향으로 평가. cross에서만 사용 |

캔들만으로는 그 안에서 가격이 어떤 순서로 움직였는지 알 수 없습니다.
`position_worst`는 가장 불리한 가격을 지났다고 가정합니다.
운영 투입을 검토할 때 전략이 실제보다 안전해 보일 위험을 줄입니다.

`underlying_netting`은 **헤지**의 계산을 바꿉니다.
예를 들어 같은 자산의 현물 롱과 무기한 계약 숏은 서로 상쇄됩니다.
둘을 각각 가장 불리한 가격으로 평가하면 없는 손실이 생겨 방향 위험을 상쇄한
포지션이 청산될 수 있습니다. 상쇄 계산은 이를 막습니다.

**종목이 하나면** 두 정책의 결과는 같습니다.
정확한 규칙은 [docs/index.md](../index.md)의 “Mark and Liquidation Risk Kernel”을 보세요.

## `execution_policy` — 캔들 안에서 무엇이 먼저인가

현재 공개된 값은 `candle_event_order_v1`입니다. 다음 순서를 사용합니다.

```
funding → liquidation → stop_loss → entry → position_adjustment → exit → grid → ranking_entry → take_profit
```

손절보다 강제 청산을 먼저 검사합니다. 롱의 손절 가격은 보통 청산 가격보다 높지만,
캔들 하나가 두 가격을 모두 지날 수 있습니다. Ohlryn이 더 보수적인 순서를 쓰는
이유는 세 가지입니다.

- **캔들 안의 이동 순서를 모릅니다.** 손절이 먼저 체결됐다고 가정하면 나쁜 캔들에서
  가장 유리한 경로를 골라 계산하게 됩니다.
- **손절은 체결을 보장하지 않습니다.** 가격이 급변하면 발동 가격을 지나 체결되거나
  거래소의 강제 청산보다 늦을 수 있습니다.
- **기본값이 성과를 부풀리지 않아야 합니다.** 청산 가격에 닿은 캔들을 청산으로
  처리하면 운영 투입을 지나치게 낙관적으로 판단할 위험을 줄입니다.

다른 유효한 모델도 가능합니다. 캔들이 손절 가격 위에서 열리면 손절을 먼저 처리하고,
시가가 그 가격을 건너뛴 경우에만 강제 청산을 먼저 처리하는 방식입니다.
이 방식은 `candle_event_order_v1`에 포함되지 않습니다. 추가한다면 새로운 버전 이름을
써야 이전 실행의 의미가 바뀌지 않습니다.

## `liquidation_policy` — 유지증거금률

유지증거금률은 `[0, 1)` 범위의 소수 하나로 적습니다. 예: `"liquidation_policy": 0.005`.

- `cash`는 강제 청산이 없으므로 `0`이어야 합니다. 다만 이 실행 경로는 현금 계좌를 거부합니다.
- `cross`와 `isolated`는 `0`보다 크고 `1`보다 작아야 합니다.

유지증거금이 부족할 때의 동작도 확인하세요. **Cross**는 여러 포지션이 담보를
공유합니다. 한도를 위반하면 모든 포지션을 닫고 계좌 가치를 0으로 만든 뒤 실행을
끝냅니다. **Isolated**는 포지션별로 검사합니다. 위반한 포지션만 닫고 나머지는 계속합니다.

## 회계 기준 — gross와 net

답을 알고 싶은 질문에 맞춰 보고서를 고르세요.
`trade-quality`는 비용을 뺀 손익인 `net_pnl`을 씁니다.
`gross-`로 시작하는 지표 정의는 비용 전 손익인 `gross_pnl`을 씁니다.

수수료 때문에 수익 거래가 손실로 바뀔 수 있습니다. 두 관점은 서로 다른 질문에
답하므로 모두 쓸모가 있습니다. 지표 정의 ID를 확인하세요.
기준을 잘못 골라도 오류 없이 다른 숫자가 나올 수 있습니다.

## 슬리피지를 두 번 내지 않는다

슬리피지는 이미 포지션 손익 계산에 쓰는 체결 가격에 들어 있습니다.
`costs`는 보고서에서 보여주기 위해 그 금액을 기록합니다.
**현금에서 다시 빼지 마세요.** 현금을 움직이는 비용은 수수료와 펀딩비입니다.

---
