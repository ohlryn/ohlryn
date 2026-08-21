# 결과 읽기

런은 `manifest.json` 하나와 `data/` 아래 데이터셋 4종을 발행합니다.

```
runs/walkthrough/manifest.json
runs/walkthrough/data/trades.jsonl
runs/walkthrough/data/orders.jsonl
runs/walkthrough/data/equity.jsonl
runs/walkthrough/data/costs.jsonl
runs/walkthrough/data/liquidations.jsonl
```

**계산된 리포트는 아티팩트에 들어가지 않습니다.** 아티팩트는 불변 원자료이고,
리포트는 그 위의 질의입니다. 언제든 다시 만들 수 있으므로 넣을 이유가 없습니다.

## 데이터셋 5종

```json
{
  "entry_execution_price": 116.113218,
  "entry_time": "2026-02-10T00:00:00.000000Z",
  "exit_reason": "signal",
  "exit_time": "2026-03-04T00:00:00.000000Z",
  "gross_pnl": -7.110439398897446,
  "initial_entry_price": 116.113218,
  "initial_quantity": 34.4491356703248,
  "initial_stop_loss": null,
  "instrument_id": "DEMO/USDT",
  "net_pnl": -11.906173135258108,
  "quantity": 34.4491356703248,
  "side": "long",
  "strategy_id": "crossover-spot",
  "trade_id": "walkthrough:trade:00000000"
}
```

`initial_*` 세 필드와 `entry_execution_price`는 **진입 시점에 고정**되고 청산이
덮지 않습니다. 반면 `quantity`와 `gross_pnl`은 라운드트립 전체를 서술합니다 — 증량하면 `quantity`가
커지고 부분청산하면 줄어듭니다. 진입 시점 리스크를 계산할 때는 `initial_*`을
쓰세요.

`exit_reason`은 청산 사유입니다. `signal`, `stop_loss`, `take_profit`,
`liquidation`, 그리고 **`end_of_data`** — 마지막은 전략이 낸 신호가 아니라
**캔들이 떨어져서 런이 포지션을 정리한 것**입니다. 청산 사유 통계를 낼 때 이
둘을 합치면 전략이 스스로 닫지 않은 포지션을 닫은 것으로 세게 됩니다.

`orders`는 **실제로 체결된 주문**입니다. `trades`가 라운드트립 하나를 한 행으로
요약한다면, `orders`는 그 라운드트립을 만든 체결들을 시간 순으로 폅니다.

```json
{
  "effect": "open",
  "event_id": "walkthrough:order:00000000",
  "fill_price": 116.113218,
  "quantity": 34.4491356703248,
  "realized_pnl": 0.0,
  "requested_price": 116.09,
  "timestamp": "2026-02-10T00:00:00.000000Z",
  "trade_id": "walkthrough:trade:00000000"
}
```

`requested_price`와 `fill_price`가 갈리는 폭이 **슬리피지가 실제로 물린
자리**입니다. `trade_id`로 `trades`와 이어지므로, 증량·부분청산이 섞인
포지션에서 "언제 얼마에 들어갔는가"를 라운드트립 요약이 아니라 체결 단위로
읽을 수 있습니다. 체결되지 않은 주문은 발행되지 않습니다 — 움직인 것이 없기
때문입니다.

`equity` 행은 `equity` 외에 `min_equity`(공급된 최악 마크 기준)와
`realized_equity`(미결제 마크를 전부 제거한 계좌)를 함께 담습니다.

`costs`는 `commission`·`slippage`·`funding` 성분별 이벤트입니다. **슬리피지는
체결가에 이미 반영돼 있으므로 현금에서 다시 차감하면 안 됩니다** — `costs`의
슬리피지 항목은 보고용입니다.

`liquidations`는 강제 청산입니다. **0행이어도 존재합니다.** 아무것도 청산되지
않은 런과 청산 원장을 적지 않은 런은 다른 사실이기 때문입니다.

## manifest가 기록하는 것

```json
{
  "artifact_content_fingerprint": "...",
  "created_at": "2026-07-01T00:00:00.000000Z",
  "data_fingerprints": {"DEMO/USDT": "...", "DEMOPERP/USDT:USDT": "..."},
  "schedule_fingerprints": {"crossover-spot": "..."},
  "series_fingerprints": {"DEMOPERP/USDT:USDT:funding:8h": "...", "DEMOPERP/USDT:USDT:open_interest:1d": "..."},
  "strategy_fingerprints": {"crossover-spot": "...", "crossover-perp": "..."},
  "spec": { ... },
  "spec_fingerprint": "...",
  "engine_version": "0.0.1a0",
  "run_id": "walkthrough"
}
```

**이 지문들이 "왜 결과가 달라졌지?"에 답합니다.** config를 고쳤으면
`spec_fingerprint`가, 전략 소스를 고쳤으면 `strategy_fingerprints`가, 캔들을
바꿨으면 `data_fingerprints`가 움직입니다. 관측 funding 정산을 바꾸면
`funding:8h` 시리즈 지문이 움직입니다.

`strategy_fingerprints`는 전략 **소스**를 증명합니다 — docstring 한 줄만 고쳐도
움직입니다. 동작이 같아도 attestation은 달라지며, 그게 의도된 동작입니다.

manifest는 seed와 build 버전을 기록하지 **않습니다.** 루프가 난수를 쓰지 않고,
릴리스 정체성은 이 계층이 아는 것이 아니기 때문입니다.

전체 규칙은 [run artifact reporting 계약](../run-artifact-reporting.md)이
소유합니다.

## 리포트 — 등록된 지표 묶음

요약 격자의 모든 라벨, 비용 부호, drawdown 기준과 등록된 definition 전체 지도는
[리포트 지표 레퍼런스](../report-metrics.md)를 확인하세요.

```bash
ohlryn report --list
```

```
annual-drawdown-profile
cost-breakdown
drawdown-profile
generic-summary
gross-annual-attribution
gross-attribution
gross-r-multiple
gross-running-capital-quality
gross-trade-quality
growth-profile
statistical-validation
trade-quality
```

```bash
ohlryn report runs/walkthrough --definition generic-summary
```

```json
[
  {
    "definition_id": "generic-summary",
    "definition_version": 1,
    "metrics": {
      "roi": {"reason": null, "state": "present", "unit": "percent", "value": 13.8374143677},
      "mtm_mdd": {"reason": null, "state": "present", "unit": "percent", "value": -1.0684561287},
      "trade_count": {"reason": null, "state": "present", "unit": "count", "value": 5},
      "cost_total": {"reason": null, "state": "present", "unit": "amount", "value": 151.6900356163}
    },
    "reporting_currency": "USDT",
    "run_id": "walkthrough"
  }
]
```

(지면을 위해 일부 지표만 실었습니다.)

**definition 이름이 회계 기준을 말합니다.** `trade-quality`는 비용 차감 후
(`net_pnl`)로, `gross-` 접두 definition은 차감 전(`gross_pnl`)으로 채점합니다.
수수료가 승패를 뒤집는 거래에서 둘이 갈리므로, 어느 쪽을 보고 있는지 이름으로
확인하세요. 왜 둘 다 두는지는 [회계 기준](advanced.md#회계-기준--gross와-net)에
있습니다.

값은 표시용으로 반올림하지 않고 10자리를 유지합니다. 반올림은 읽는 쪽의 일입니다.

## `unavailable`이 무슨 뜻인가

모든 지표는 `state`를 함께 답합니다. `present` · `not_applicable` ·
`unavailable` 셋입니다.

```json
"annualized_r_multiple": {
  "reason": "observation-window-spans-no-whole-day",
  "state": "unavailable",
  "unit": null,
  "value": null
}
```

**`unavailable`은 두 가지를 뜻하고, 어느 쪽인지는 `state`가 아니라 `reason`이
말합니다.** 하나는 "그 데이터셋이 없다", 다른 하나는 "값이 정의되지 않는다"
(손실 거래 0건의 profit factor, 하루가 안 되는 관측 창의 연환산 등).

**이걸 0으로 좁히지 마세요.** 낙폭 지표에서 0은 "손실이 없었다"라서, 결측이
건강한 수치로 둔갑합니다. 비율의 분모가 비면 `0`이 아니라 `unavailable`입니다.
반면 개수와 합계는 `present`인 `0`으로 남습니다 — **거래 0건은 측정 부재가
아니라 사실**이기 때문입니다.

---
