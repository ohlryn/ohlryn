---
title: "결과 읽기"
section: "처음 시작하기"
open_sections: 2
guide_step: reading-results
---

# 첫 거래에 든 비용 확인하기 {#결과-읽기}

합성 데이터로 실행한 첫 거래는 비용을 반영하면 손실이 약 **4.80 USDT** 늘어납니다.

## 첫 거래의 손익 {#첫-거래를-따라가세요}

<figure class="loss"><figcaption>DEMO/USDT · 2월 10일 → 3월 4일 · USDT</figcaption><div><span>비용 전 손익</span><i style="width:59.7%"></i><b>−7.11</b></div><div><span>비용 반영 후</span><i style="width:100%"></i><b>−11.91</b></div></figure>

슬리피지(예상 가격과 체결 가격의 차이)는 체결가에 이미 반영돼 있으므로 한 번 더 빼지 마세요.

<details class="opt" markdown="1">
<summary>어느 파일에서 확인하나요?</summary>

`runs/walkthrough/data/trades.parquet`에서 첫 거래의 `gross_pnl`과 `net_pnl`을 비교하세요.

</details>

## 계좌 전체의 결과 {#실행-전체와-비교하세요}

| 지표 | 예제 값 | 읽는 법 |
|---|---:|---|
| 거래 수 | 5건 | 위에서 본 거래를 포함한 전체 건수 |
| 수익률 | 13.84% | 시작 자산 대비 마지막 자산의 변화 |
| 최대 낙폭 | −1.07% | 평가 자산이 이전 고점에서 가장 크게 하락한 폭 |

<details class="opt" markdown="1">
<summary>보고서 다시 열기</summary>

```bash
ohlryn report runs/walkthrough --definition generic-summary
```

</details>

[예제 시세 파일 찾기 →](data.md)
{ .guide-next }

[지표 계산법](../report-metrics.md) · [다음 예제에 쓸 시장 데이터 받기 →](market-data.md)

<details class="opt" markdown="1">
<summary>파일 위치와 원본 기록</summary>

실행 마지막에 표시된 결과 폴더를 여세요. `manifest.json`과 `data/` 아래의
데이터셋 다섯 개가 있습니다. 무슨 일이 있었는지 보려면 거래와 비용부터 확인하고,
요약 수치는 보고서로 계산하세요.

```
runs/walkthrough/manifest.json
runs/walkthrough/data/trades.parquet
runs/walkthrough/data/orders.parquet
runs/walkthrough/data/equity.parquet
runs/walkthrough/data/costs.parquet
runs/walkthrough/data/liquidations.parquet
```

결과 파일 묶음인 아티팩트에는 원래 기록을 그대로 남깁니다. 데이터셋은 모두
기록 필드마다 열 하나를 둔 Parquet 표이며, `pandas.read_parquet`로 열 수 있습니다.
계산한 보고서는 안에 저장하지 않습니다. 필요할 때 기록에서 다시 계산할 수 있습니다.

</details>

## 거래와 비용 파일 찾기 {#데이터셋-다섯-개}

확인할 내용에 맞는 파일을 고르세요.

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

**`trades`는 진입부터 청산까지 한 거래를 설명합니다.** 세 개의 `initial_*` 필드와
`entry_execution_price`는 청산 후에도 진입 당시 값을 유지합니다.
진입 때 감수한 위험을 계산할 때 이 값을 쓰세요. `quantity`와 `gross_pnl`은 거래
전체를 설명합니다. 수량은 추가 진입하면 늘고 일부 청산하면 줄어듭니다.

`exit_reason`도 확인하세요. `signal`, `stop_loss`, `take_profit`, `liquidation`,
`end_of_data`가 있습니다. 마지막 값은 캔들이 끝나서 Ohlryn이 포지션을 닫았다는
뜻입니다. 전략이 선택한 청산과 따로 구분하세요.

**`orders`는 실제 체결을 시간순으로 보여줍니다.** 거래를 구성한 체결 하나하나를
확인할 수 있습니다.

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

`requested_price`와 `fill_price`의 차이가 슬리피지입니다.
`trade_id`로 `trades`와 연결하면 언제 어떤 가격으로 추가 진입하거나 일부 청산했는지
알 수 있습니다. 체결되지 않은 주문은 이 데이터셋에 나오지 않습니다.

**`equity`는 계좌 가치를 기록합니다.** 각 행에는 `equity`, 가장 불리한 평가 가격을
쓴 `min_equity`, 열린 포지션의 평가액을 뺀 `realized_equity`가 있습니다.

**`costs`는 수수료·슬리피지·펀딩 비용을 기록합니다.** 슬리피지는 이미 체결 가격에
포함되어 있습니다. 현금에서 다시 빼지 마세요. 이 파일의 슬리피지 항목은 보고용입니다.

**`liquidations`는 강제 청산을 기록합니다.** 청산이 없어도 행 수가 0인 데이터셋을
남깁니다. 빈 기록이 있으면 청산이 없었음을 확인할 수 있지만, 기록 자체가 없으면 알 수 없습니다.

## 실행에 사용한 입력 확인 {#manifest가-기록하는-것}

어떤 입력으로 결과를 만들었는지 확인하려면 manifest를 보세요.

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

**지문(fingerprint)**은 기록한 입력이 바뀌면 달라지는 요약값입니다.
설정은 `spec_fingerprint`, 전략 소스는 `strategy_fingerprints`, 캔들은
`data_fingerprints`, 기록된 펀딩 정산은 `funding:8h` 시리즈 지문으로 확인합니다.

전략 지문은 소스 글자 자체를 비교합니다. 설명 문자열만 바꿔도 지문이 달라질 수 있습니다.
전략 동작이 같아도 마찬가지입니다. manifest에는 난수 seed나 빌드 버전을 기록하지
않습니다. 실행 루프는 난수를 쓰지 않고, 이 계층은 릴리스 정보를 기록하지 않습니다.
전체 규칙은 [실행 아티팩트 보고 계약](../run-artifact-reporting.md)을 보세요.

## 보고서 종류와 지표 선택 {#보고서--등록된-지표-묶음}

저장된 결과에 아래 보고서 명령을 실행하세요.
[보고서 지표 설명](../report-metrics.md)에는 요약 항목, 비용의 부호, 낙폭 계산 방식,
등록된 모든 지표 묶음이 설명되어 있습니다.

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

위 출력 예시는 공간을 줄이기 위해 일부 지표만 보여줍니다.

결과를 비교하기 전에 지표 묶음의 이름을 확인하세요.
`trade-quality`는 **비용을 뺀 손익**인 `net_pnl`을 씁니다.
`gross-`로 시작하는 이름은 **비용을 빼기 전 손익**인 `gross_pnl`을 씁니다.
수수료 때문에 수익 거래가 손실 거래가 될 수 있으므로 두 결과는 다를 수 있습니다.
[회계 기준](advanced.md#회계-기준--gross와-net)을 참고하세요.

보고서 출력은 표시용으로 반올림하지 않고 열 자리까지 유지합니다.
필요하면 읽는 쪽에서 반올림하세요.

## 값이 표시되지 않는 이유 {#unavailable이-뜻하는-것}

수치와 함께 `state`를 읽으세요. `present`, `not_applicable`, `unavailable` 중 하나입니다.

```json
"annualized_r_multiple": {
  "reason": "observation-window-spans-no-whole-day",
  "state": "unavailable",
  "unit": null,
  "value": null
}
```

`unavailable`이면 `reason`도 확인하세요. 데이터셋이 없거나, 그 수치를 정의할 수
없다는 뜻일 수 있습니다. 예를 들어 손실 거래가 없으면 profit factor를 계산할 수 없고,
하루보다 짧은 구간은 연간 수치로 환산할 수 없습니다.

`unavailable`을 `0`으로 바꾸지 마세요. 낙폭 0은 손실이 없었다는 뜻이지만,
기록이 없다고 그렇게 말할 수는 없습니다. 분모가 비어 있는 비율은 계산 불가입니다.
반면 개수와 합계는 `present`이면서 `0`일 수 있습니다. 기록된 거래가 0개인 것은 유효한 결과입니다.

---
