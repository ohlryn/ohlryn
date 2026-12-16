---
title: "보고서 계산 원리"
section: "분석과 검증"
purpose: "보고서는 저장된 원본 기록을 읽어 필요할 때 다시 계산합니다."
---

# 런 아티팩트 리포팅

Ohlryn의 리포트는 불변 raw 런 아티팩트로부터의 **query-time 투영**입니다.
canonical 런 상태가 아닙니다. 같은 아티팩트 바이트와 리포트 definition 버전을
쓸 수 있는 한 호출자는 리포트를 버리고 다시 만들 수 있습니다.

아티팩트 스키마 버전 `1`이 canonical 사전 릴리스 raw 계약입니다. writer, reader,
CLI fixture, query 투영이 모두 그 하나의 배치를 쓰며, 이전 초안 배치를 위한 호환
reader는 남아 있지 않습니다.

## 공개 질의 경로

```python
from ohlryn.backtest import ArtifactReader, build_generic_summary

model = ArtifactReader().read("/artifacts/public-toy-run")
report = build_generic_summary(model)
payload = report.canonical_json_bytes()
```

리포팅은 **지표 묶음 축**으로 확장됩니다. `REPORT_DEFINITIONS`가 이름 붙은
definition의 레지스트리이고, `build_generic_summary`는 `generic-summary` 하나를
만드는 얇은 별칭입니다.

```python
from ohlryn.backtest import REPORT_DEFINITIONS, ArtifactReader

model = ArtifactReader().read("/artifacts/public-toy-run")
quality = REPORT_DEFINITIONS.build("trade-quality", model)
every = REPORT_DEFINITIONS.build_all(model)
```

`definition_ids()`와 `build_all()`은 등록 순서가 아니라 **definition ID 순**으로
정렬하므로, 모델 하나에서 여러 리포트를 직렬화해도 결정적입니다. 호출자는
`ReportDefinition`을 하나 더 등록해 새 리포팅 방식을 더합니다 — 봉투, availability
어휘, 기존 definition은 손대지 않습니다. 중복 ID 등록이나 미등록 조회는
fail-close합니다.

`ohlryn.backtest.report_definitions`가 등록된 모든 definition을 담습니다.
`ohlryn.backtest.reporting`은 reader, 봉투, 레지스트리 타입을 담습니다 — 새
definition이 쓰지만 결코 바꾸지는 않는 기계장치입니다.

## metric 값

`ReportMetric.value`는 스칼라이거나 구조화 값입니다 — 순서 있는 기간 관측
시계열, 또는 종목이나 전략으로 키가 매겨진 매핑. 스칼라만 허용하는 계약에서는
시계열과 그룹별 분해를 아예 진술할 수 없고, 그것을 문자열에 욱여넣으면 파싱이
모든 소비자에게 떠넘겨집니다.

availability는 **지표 단위**로 유지됩니다. 그룹 값은 항목마다 상태를 두지 않고
그룹 전체에 상태 하나를 지니므로, 3-state 어휘가 중첩되고 재해석되는 일이
없습니다. 그룹 안의 개별 항목에 정의된 값이 없으면 — 손실 거래가 없는 그룹에는
profit factor가 없습니다 — 그 항목은 JSON `null`입니다. 답인 척하는 숫자가 아닌
유일한 값이기 때문입니다.

생성 시점에 아티팩트 writer가 쓰는 것과 같은 strict-JSON walk로 값을
동결합니다. 그래서 구조화 값은 호출자의 dict에서 분리되고, 순환·유한하지 않은
수치·writer의 자릿수 한계를 넘는 정수·문자열이 아닌 키는 직렬화가 아니라
**생성에서** fail-close합니다. canonical 값은 표시용으로 반올림하지 않고 소수
10자리를 지니며, 반올림은 렌더러가 표시 시점에 합니다.

`ArtifactReader`는 닫힌 콘텐츠 인덱스, canonical 경로, 데이터셋 availability,
해시, 행 수, 정렬 키, strict JSON 자원 경계, 내장된 spec과 그 지문을 검증한 뒤 불변
`CanonicalReportModel`을 생성합니다. 이전의 flat 초안 배치는 fail-close합니다.
형식 버전을 없애기 전에 쓴 아티팩트는 manifest에 `schema_version`, 존재하는 각
데이터셋에 `record_schema_version`을 지니는데, 둘 다 받아들이되 읽지 않으며 콘텐츠
지문은 쓰인 그대로 이 키들까지 덮습니다.

canonical 디렉터리는 `manifest.json`과 `data/`만 담습니다. 파생된 `report.json`,
인덱싱되지 않은 파일, 심볼릭 링크, 해시 불일치, 정렬 불일치는 아티팩트를
무효화합니다. 지표는 **인덱싱된 raw 데이터셋에서만** 나옵니다.

### 열로 넘기는 equity

equity 스트림을 이미 배열로 가진 producer는 관측마다 `EquityPoint`를 만들지 않고
모델에 넘길 수 있습니다:

```python
columns = EquityColumns(
    timestamps=curve.index.values,  # datetime64, UTC instants
    equity=curve["equity"].to_numpy(),
    min_equity=curve["min_equity"].to_numpy(),
    realized_equity=curve["capital"].to_numpy(),
)
model = CanonicalReportModel(source=source, equity=columns, ...)
```

`ArtifactReader`는 모델의 equity를 `EquityColumns.from_artifact`로 이렇게 만들고,
발행하지 않고 비교만 하는 런은 `build_report_model(source, trades=...,
equity=columns)`에 equity 레코드 대신 같은 열을 넘깁니다. 이 경로는
`EquityColumns`가 확인하는 것 외에는 다시 검사하지 않습니다 — 정렬과 부호는 같은
방식으로 넘긴 레코드와 마찬가지로 producer가 보장합니다.

`EquityColumns`는 point 튜플과 같은 관측을 서술합니다. 시각은 UTC `datetime64`
값이며 마이크로초 단위로 떨어져야 하고, 모든 마크는 유한수여야 합니다. 선택 마크는
열 전체가 있거나 없는 둘 중 하나입니다 — 그 마크를 읽는 지표는 관측 하나만 빠져도
전부 거절하기 때문입니다. 생성 시 각 열을 복사해 고정합니다. 열을 인덱싱하거나
순회하면 여전히 `EquityPoint`가 나오므로 point 기준으로 쓴 코드는 그대로 동작합니다.

모든 definition은 `model.equity_columns()`로 스트림을 읽고, 이 메서드는 point
튜플을 모델당 한 번만 열로 펼칩니다. 따라서 입력 형태는 리포트를 만드는 속도만
바꿀 뿐 내용은 바꾸지 않습니다.

## 소스 정체성

v1에서 `artifact_content_fingerprint`는 지문 필드 자신을 생략한 canonical
manifest 서술자에 대한 도메인 분리 SHA-256입니다. present인 각 데이터셋 서술자가
자기 canonical 경로·media type·레코드 스키마 버전·SHA-256·행 수·정렬 키를
묶으므로, 결과 정체성이 재귀적 manifest 해시 없이 canonical raw 바이트 전부를
묶습니다.

Native manifest는 strategy/instrument별 run·history window, 내부 resample timeframe,
보조 series column 이름을 optional `price_inputs`에 기록할 수 있습니다. 이 선언도
content hash에 포함하며 viewer는 전략 코드를 불러오지 않고 원본 저장 값으로
`ohlryn.native.inputs.v1` 지문을 재구성합니다. 기존 manifest와 candle digest domain은
변경하지 않으며 과거 artifact를 다시 쓰지 않습니다.


optional `chart_frames`는 producer가 실제 계산한 지표 snapshot을 같은 content 지문에
묶습니다. strategy/pair/timeframe별 runtime main/subplot 선언, numeric field,
unavailable 이유, 행 수, canonical `data/chart-<identity-sha256>.parquet` 경로와 SHA-256을
기록합니다. 파일에는 UTC 마이크로초 timestamp와 nullable Float64 값이 담깁니다.
파라미터 window와 마지막 window의 유지 구간까지 실제 분석 프레임에서 가져오며,
viewer는 별도로 검증한 OHLCV와 정확한 timestamp로 연결합니다. 이 추가 필드가 없는
기존 manifest도 유효하고 실행 ledger는 바뀌지 않습니다.

`manifest_fingerprint`는 최종 `manifest.json` 바이트를 따로 해시합니다.
`artifact_content_fingerprint`는 재생성되는 리포트의 raw 소스 키이고,
`generic-summary` 버전 `1`은 별도의 리포트 definition 키입니다. canonical 거래
레코드는 안정적인 `trade_id`를 영속화하며, 대체 정체성을 만들지 않습니다.

## canonical v1 배치

```text
<run-id>/
  manifest.json
  data/
    trades.parquet
    equity.parquet
    orders.parquet         # only when availability is present
    costs.parquet          # only when availability is present
    liquidations.parquet   # only when availability is present
```

present인 데이터셋은 모두 zstd로 압축한 Parquet 파일 하나이며 media type은
`application/vnd.apache.parquet`입니다. equity 스트림은 고정 스키마를 씁니다
([Equity record fields](#equity-record-fields) 참고). 그 밖의 데이터셋은 레코드에서
배치를 정하며, 키마다 열 하나를 키 순서로 두어 각 레코드가 쓴 그대로 읽힙니다.

- 모든 레코드에 있고 null이 아닌 값이 모두 `bool`, 모두 int64 안의 정수, 모두
  실수, 모두 문자열인 키는 그 타입의 열이며, 그 열의 null은 JSON `null`입니다.
  모든 레코드에서 `null`인 키는 null 열입니다.
- 그 밖의 키 -- 일부 레코드에 없거나, `1`과 `1.5`처럼 타입이 섞이거나, int64를
  넘는 정수이거나, 중첩 객체·배열인 키 -- 는 각 값의 canonical JSON을 담은 텍스트
  열이며 필드 메타데이터에 `ohlryn.encoding: json`으로 표시합니다. 이 열에서 null은
  키가 없다는 뜻이고 텍스트 `null`은 JSON `null`입니다.

레코드가 0인 `present`도 빈 정렬 키 열을 담은 Parquet 파일이며, manifest에
안정적인 사유가 있고 placeholder 파일이 없는 `unavailable`·`not_applicable`과
구별됩니다. 레코드 데이터셋을 JSONL로 쓴 아티팩트는 읽지 않습니다. 리포트는 결코 권위 있는 아티팩트
구성원이 아닙니다.

`RunArtifact`는 equity를 뺀 모든 데이터셋을 `ArtifactDataset` 값으로 지니므로 그
구분이 균일합니다 — 아무것도 거래하지 않은 런은 present인 빈 거래 데이터셋을
진술하며, 그것은 아예 발행하지 않은 생산자와 **다른 주장**입니다. `trades`는
canonical 배치가 요구하므로 present여야 합니다. equity는 항상 present이고 비어 있지
않으므로 스트림 자체, 즉 `ArtifactEquityColumns`로 지닙니다. 인메모리 런 요약은 아티팩트가 아니라 `BacktestRunResult.report`에
있습니다 — 영속화된 구성원이었던 적이 없고, 아티팩트에 두면 그런 것처럼
읽혔습니다.

### 인덱스는 어휘보다 좁을 수 있다

reader가 모르는 데이터셋 이름은 거부됩니다. equity 레코드 키가 닫혀 있는 것과
같은 이유입니다 — **오탈자가 아무도 쓰지 않은 스트림으로 읽혀서는 안 됩니다.**

반면 reader가 **아는** 이름이 인덱스에서 통째로 빠져 있을 수 있고, 그것은
`dataset-not-indexed` 사유와 함께 `unavailable`로 읽힙니다. 발행된 아티팩트는
불변이므로 어떤 스트림이 존재하기 전에 쓰인 아티팩트를 그것을 진술하도록 다시 쓸
수 없고, 그렇다고 읽기를 거부하면 어휘가 늘어날 때마다 이전 런이 전부 읽을 수
없게 됩니다. 그 부재는 생산자가 스트림을 unavailable로 진술한 것과 다릅니다 —
후자는 아티팩트가 쓰인 시점의 어휘가 아니라 **그 런에 대한** 진술입니다. 오늘
쓰는 생산자는 자기가 아는 모든 스트림을 진술하므로, `dataset-not-indexed`는
언제나 그 이름보다 오래된 아티팩트만을 서술합니다.

### `orders`

거래 데이터셋은 라운드트립을 진술합니다. 주문 데이터셋은 그것을 이룬 체결들을
진술하며, 그것이 리포트가 포지션이 **어떻게 끝났는지**만이 아니라 어떻게
진입되고 해소됐는지를 물으려면 필요한 것입니다 — 분할 진입하거나 조각내어
해소하는 전략은 자기 행동 전부를 거래 하나 안에 담고 있습니다.

| 필드 | 의미 |
|---|---|
| `event_id` | ordering key, unique within the run |
| `trade_id` | the trade this fill belongs to, joining to the trade dataset |
| `timestamp` | when the fill executed |
| `effect` | `open` · `add` · `reduce` · `close` |
| `requested_price` | what the order asked for |
| `fill_price` | what it got |
| `quantity` | how much filled |
| `realized_pnl` | what this fill banked |
| `quantity_rule` | only on a portfolio order whose instrument has a `rule_history`: the lot rule it was sized by (see the portfolio rebalance guide) |

`requested_price`와 `fill_price`를 **둘 다** 유지합니다. 둘의 차이가 그 체결에서
런이 물린 슬리피지이고, 어느 하나만 두면 그것을 잃습니다.

`realized_pnl`은 포지션이 **그 순간에** 지니고 있던 평균가로 값매겨집니다. 한
거래의 체결들에 대해 합하면 정확히 그 거래의 `gross_pnl`이 되므로, 리포트는
결과를 포지션이 우연히 닫힌 시점이 아니라 **그것이 취해진 시점**에 귀속시킬 수
있습니다. 포지션이 나중에야 도달한 평균가로 체결을 다시 값매기면 다른 수치가
되고 대사가 맞지 않습니다.

체결된 주문만 발행됩니다 — 체결되지 않은 주문은 어떤 포지션도 움직이지 않았고
아무것도 벌지 않았으며, 그것을 넣으면 다른 어떤 데이터셋도 조인하지 않는 행이
스트림에 생깁니다.

거래 데이터셋은 그것과 함께 `entry_execution_price`를 얻습니다 — 포지션이 닫힐
때 지니고 있던 평균 원가이며, 그 결과들이 값매겨진 기준입니다. 분할 진입은 그것을
움직이고 부분 청산은 그대로 두므로, 거래가 둘 다 한 뒤에는 그것이 진입
명목금액을 `quantity`로 나눈 값이 **아닙니다** — 그것을 원하는 리포트는 진입
체결을 직접 합해야 하고, 주문 스트림이 바로 그것을 위해 있습니다. 이 이름은 형제
생산자가 같은 양에 대해 이미 발행하고 있는 이름입니다.

## generic summary 버전 1

리포트 봉투는 결정적이고 개행으로 끝나는 strict JSON입니다.

```json
{
  "metrics": {
    "cost_total": {
      "reason": "v1-cost-ledger-unavailable",
      "state": "unavailable"
    },
    "liquidation_count": {
      "reason": "v1-liquidation-events-unavailable",
      "state": "unavailable"
    },
    "mtm_mdd": {
      "state": "present",
      "unit": "percent",
      "value": 0.0
    }
  },
  "report_definition": {
    "id": "generic-summary",
    "version": 1
  },
  "source": {
    "artifact_content_fingerprint": "<sha256>",
    "engine_version": "<engine>",
    "manifest_fingerprint": "<sha256>",
    "reporting_currency": "USDT",
    "run_id": "<run-id>"
  }
}
```

전체 지표 묶음은 다음과 같습니다.

| metric | 입력 | 단위 |
|---|---|---|
| `period_start` | first MTM equity timestamp | `utc_timestamp` |
| `period_end` | last MTM equity timestamp | `utc_timestamp` |
| `roi` | first and last MTM equity | `percent` |
| `mtm_mdd` | ordered MTM equity path; signed running-peak drawdown, at most `0` | `percent` |
| `trade_count` | trade records | `count` |
| `cost_total` | cost ledger records, summed | `amount` |
| `liquidation_count` | liquidation event records | `count` |

availability는 명시적입니다. present인 빈 거래 데이터셋은 `trade_count = 0`을
만들며, 이는 unavailable 데이터셋과 같지 않습니다. 비용 원장과 청산 스트림도
마찬가지입니다 — `cost_total`과 `liquidation_count`는 자기 데이터셋이 진술한
availability를 사유까지 그대로 지니며, 인덱싱된 레코드에서만 계산됩니다. 범용
리포트는 두 값 중 어느 것도 거래 레코드에 박힌 수수료 필드나 인메모리 요약이나
설정 진술에서 추론하지 않습니다. 커밋된 예제 fixture는 두 데이터셋을 모두
unavailable로 진술하므로 그 리포트도 그렇게 보고합니다.

이제 지표가 자기 데이터셋의 상태를 그대로 물려받으므로, `cost_total`과
`liquidation_count`는 `present`·`unavailable`뿐 아니라 `not_applicable`도
직렬화할 수 있습니다. **소비자는 세 상태 전부를 분기해야 합니다.** 또한 지표는
데이터셋이 없어서가 아니라 값이 정의되지 않아서 `unavailable`일 수도 있습니다 —
손실 거래가 없는 `profit_factor`, 채점된 거래가 없는 `win_rate`. 어느 쪽인지는
상태가 아니라 `reason` 문자열이 말합니다.

현재 event-driven runner는 costs와 liquidations를 비어 있어도 `present`
dataset으로 발행합니다. 과거 reporting fixture의 unavailable은 그 fixture의
생산자를 설명하며 현재 runner의 상태가 아닙니다. [Run artifacts](run-artifacts.md)를
참조하세요.

### Cost and liquidation record fields

두 데이터셋의 정렬 키는 `event_id`이며, writer가 그것이 안정적이고 엄격히
증가함을 강제합니다. 비용 레코드는 `accounting.CostEvent` 하나의 canonical
직렬화이고, 그 `application_id`가 `event_id`로 쓰입니다.

| Field | Requirement |
|---|---|
| `event_id` | non-empty string, strictly increasing across the dataset |
| `timestamp` | canonical UTC timestamp ending in `Z` |
| `component` | exactly one of `commission`, `slippage`, `funding` |
| `amount` | finite number; non-negative when the component is `slippage` |

청산 레코드는 엔진이 기록한 강제 청산 하나입니다.

| Field | Requirement |
|---|---|
| `event_id` | non-empty string, strictly increasing across the dataset |
| `timestamp` | canonical UTC timestamp ending in `Z` |
| `position_id` | optional non-empty string |
| `instrument_id` | optional non-empty string |

두 reader 모두 거래 투영이 그러하듯 이 밖의 필드를 무시하므로, 생산자가 더 풍부한
레코드를 영속화해도 리포트가 무효화되지 않습니다.

### Equity record fields

equity 스트림은 열로 저장합니다. 그 위의 모든 필드가 리포트가 산술로 다루는 수이고,
긴 런은 관측이 수십만 개이기 때문입니다. producer는 이를 `ArtifactEquityColumns`로
`RunArtifact`에 넘기고, 이 타입이 생성 시 스트림 전체를 한 번 검사합니다.
`data/equity.parquet`는 정확히 아래 네 열만 가집니다:

| Column | Requirement |
|---|---|
| `timestamp` | required; UTC, whole microseconds, strictly increasing, years 1–9999 |
| `equity` | required; finite `float64`, non-negative — the close-marked account |
| `min_equity` | optional; finite `float64`, at most `equity` — the account at the worst mark supplied for the observation |
| `realized_equity` | optional; finite `float64` — the account with every open mark removed |

선택 열은 모든 관측을 덮거나 아예 없습니다 — producer는 그 마크를 추적하거나 하지
않으며, 일부 행만 null인 열은 거부됩니다. 수치는 `float64`만 받습니다. 변환은
producer가 하므로 아티팩트가 반올림 방식을 대신 고르지 않습니다. 시각은 일~나노초
어느 단위의 `datetime64`든 마이크로초 단위로 떨어지면 받습니다.

파일은 Zstd level 3, row group 65,536, dictionary 없음, `DELTA_BINARY_PACKED` 시각,
`BYTE_STREAM_SPLIT` double, 열 통계 없음으로 쓰며, 서술자의 `media_type`은
`application/vnd.apache.parquet`입니다. 같은 pyarrow 버전에서 같은 스트림은 같은
바이트가 되고, footer가 그 버전을 기록합니다. reader는 파일을 읽기 전에 경계를
둡니다 — 파일 크기와, 이어서 footer가 선언한 압축 해제 크기가 1 MiB + 선언 행당
48바이트를 넘으면 안 됩니다. 그다음 SHA-256, 행 수, 정확한 스키마와 압축을 확인하고,
마지막으로 `ArtifactEquityColumns`를 다시 만들어 모든 관측을 재검사합니다.

`min_equity`는 `equity`가 가진 비음수 바닥을 **의도적으로** 적용받지 않습니다.
캔들 안의 최악 가격은 그것을 해소하는 청산 이전에 계좌를 0 아래로 놓을 수 있고,
그것을 거부하면 생산자에게 자기 breach를 반올림해 없애라고 요구하는 셈입니다.
다만 종가 마크를 넘을 수는 없습니다 — "최악"이 그 필드가 하는 주장 전부이기
때문입니다. 별도의 worst 마크를 공급하지 않는 생산자는 그것을 `equity`와 같게
기록하며, 그것은 종가만으로 마킹했을 때의 계좌 최악값이지 종가 사이의 가격에
대한 주장이 아닙니다. `realized_equity`에는 부호 제약이 아예 없습니다 — 손실이
조달한 것을 넘으면 은행 잔고는 음수가 됩니다.

**부재는 0이 아닙니다.** optional 마크를 추적하지 않는 producer는 그 열을 null로
남기고, 그 마크는 `None`으로 투영되며, 그것을 읽는 definition은 허공에서 나온 전손
낙폭이 아니라 사유를 담은 `unavailable`로 보고합니다. `AccountLedger`는
`realized_equity`를 자본에서 마크를 빼는 방식이 아니라, 계좌를 값매길 때 이미 쓴
마진 정책으로 정산합니다. 그래서 움직이지 않은 실현 곡선은 마지막 비트에서
흔들리는 대신 정확히 평평하게 남습니다.

거래 투영은 optional 필드 셋을 더 읽으며, 그것들이 합쳐 포지션 하나가 열릴 때
무엇을 걸었는지를 서술합니다 — `initial_quantity`, `initial_entry_price`,
`initial_stop_loss`.

이것들은 `quantity`·`entry_execution_price`와 **의도적으로 분리**돼 있습니다.
후자는 각각 개시가 아니라 라운드트립을 서술하지만, 둘이 짝을 이루지도 않고 그
곱이 원가 기준도 아닙니다 — `entry_execution_price`는 포지션이 마감 시점에 여전히
지니고 있던 원가이고, `quantity`가 세는 것은 생산자에 따라 다릅니다(엔진은 들어온
것 전부를, 원장은 남은 것을 보고합니다). 진입 명목금액을 원하는 리포트는 주문
스트림의 진입 체결을 합합니다. 분할 진입한 포지션은 열었을 때보다 크게, 다른 보유
원가로 끝납니다. 부분 청산한 포지션은 작게 끝나지만 `gross_pnl`은 여전히 노출
전체의 결과를 담습니다. 개시 스톱을 그 어느 집계로 값매기든 포지션이 취한 적 없는
리스크를 재게 됩니다 — 증량 후에는 거의 두 배로, 부분 청산 후에는 절반으로, 그러면
리스크 단위당 보고 결과가 두 배가 됩니다.

`initial_entry_price`는 진입이 **실제로 체결된** 가격이지, 그 체결이 요청된 기준
시그널 가격이 아닙니다.

스톱 없이 열린 거래는 키를 생략하는 대신 `initial_stop_loss: null`을 기록합니다 —
"이 포지션에는 진술된 리스크가 없었다"는 하나의 답이고, 키를 생략하면 스톱을 아예
기록하지 않는 생산자와 구분할 수 없게 됩니다.

## trade quality 버전 1

`trade-quality`는 거래 데이터셋과 자본 구간에서 실현 거래 통계를 투영합니다. 모든
지표가 거래 데이터셋의 availability를 지니므로, 데이터셋이 없으면 0이 아니라
부재한 지표가 나옵니다.

| metric | 입력 | 단위 |
|---|---|---|
| `trade_count` | trade records | `count` |
| `scored_trade_count` | trade records carrying `net_pnl` | `count` |
| `win_rate` | scored trades with positive `net_pnl` | `percent` |
| `net_pnl_total` | scored `net_pnl` | `amount` |
| `winning_pnl_total` | positive scored `net_pnl` | `amount` |
| `losing_pnl_total` | negative scored `net_pnl`, as a magnitude | `amount` |
| `profit_factor` | `winning_pnl_total / losing_pnl_total` | `ratio` |
| `trade_cost_total` | `gross_pnl - net_pnl` per trade | `amount` |
| `long_trade_count` / `short_trade_count` | trade side | `count` |
| `market_in_time` | merged open-trade intervals over the equity period | `percent` |

비율은 분모가 비면 0이 아니라 unavailable입니다 — `profit_factor`는
`no-losing-trades` 사유로, `win_rate`는 `no-scored-trades` 사유로. 개수와 합계는
0인 채 present로 남습니다. **거래 0건은 측정 부재가 아니라 사실**이기
때문입니다.

`market_in_time`은 겹치는 거래를 병합해 동시 보유 포지션이 이중 계산되지 않게
하고, 모든 구간을 관측된 자본 창으로 잘라내어 마크보다 먼저 열리거나 나중에 닫힌
거래가 비율을 `100` 너머로 밀지 못하게 합니다. 자본 구간에 기간이 없으면
unavailable입니다.

선택적 리포트 캐시는 런 디렉터리 **밖**에 있으며 버릴 수 있습니다. 그 정체성은
`artifact_content_fingerprint + 리포트 definition ID/버전 + 정규화된 옵션
지문`입니다. 없거나 손상됐거나 어긋난 항목은 무시되고 raw 데이터셋에서 다시
만들어집니다. canonical 데이터셋 파일이 권위로 남습니다.

## 회계 기준

두 기준이 **의도적으로** 공존합니다. `trade-quality`는 비용 원장이 적용된 뒤의
`net_pnl`로 거래를 채점합니다. 모든 `gross-` definition은 수수료와 funding 이전의
`gross_pnl`로 채점합니다. 작은 승리를 작은 손실로 뒤집는 수수료가 같은 런에서 두
기준을 갈라놓으며, 그래서 기준이 각주가 아니라 **definition ID의 일부**입니다 —
잘못된 definition을 고르면 오류 없이 다른 수치가 보고되기 때문입니다.

어느 기준도 다른 쪽의 교정이 아닙니다. "포지션이 돈을 벌었다"와 "포지션이 비용
후에도 돈을 벌었다"는 다른 질문이고, 그중 하나만 답하는 리포팅 엔진은 호출자의
몫인 판단을 대신 내리는 셈입니다.

## growth profile 버전 1

`growth-profile`은 mark-to-market 자본 경로만 읽습니다. 거래를 완전히 무시하므로,
거래 데이터셋이 없는 런도 자기 성장률을 보고합니다.

| metric | 입력 | 단위 |
|---|---|---|
| `cagr` | first and last equity marks, annualized over the observed span | `percent` |
| `max_underwater_days` | longest stretch that never recovered the running high | `days` |
| `monthly_returns` | per calendar month, the compounded mark-to-mark returns | `percent` |
| `yearly_returns` | per calendar year, the compounded monthly returns | `percent` |

관측 기간은 초 단위로 재고 초 미만 나머지는 버립니다. 연간은 raw 마크에서 다시
계산하는 것이 아니라 **이 리포트가 진술하는 월간들**을 복리로 묶은 것이므로, 연간은
언제나 그것을 이루는 월간들과 대사가 맞습니다. 한 달의 마지막 마크와 다음 달 첫
마크 사이의 성장은 관측이 이루어진 곳인 **나중 달**에 귀속됩니다.

관측이 없는 달은 빠진 달이 아니라 평평한 달이며 `0`을 보고합니다. 그래야 시계열이
연속으로 유지되어, 그것을 연간으로 복리 계산할 때 공백 처리가 필요 없습니다.

`max_underwater_days`는 상대 허용오차 `1e-9` 안에서 새 최고점을 인정합니다. 부동
소수점 누적은 회복을 자기 이전 고점보다 몇 ulp 모자라게 남길 수 있고, 그 순간을
수면 아래로 세면 실제로 회복한 런의 보고 회복 기간이 늘어납니다. 고점 아래에서
끝난 런은 회복되지 않은 꼬리를 셉니다 — 그 구간을 닫았을 회복이 일어나지
않았기 때문입니다.

개시 마크가 양수가 아니거나(`non-positive-first-equity`), 자본이 0에서
벗어나거나(`equity-recovers-from-zero`), 자본 데이터셋이 없으면 definition 전체가
모든 지표에 걸쳐 하나의 사유로 사절합니다. `cagr`만은 아주 짧은 창에 대한 연환산이
double이 담을 수 있는 범위를 넘을 때 `growth-exceeds-representable-range`로
사절합니다 — canonical 봉투는 유한한 수를 담으므로, 지표는 무한대를 직렬화하는
대신 값이 왜 없는지를 말합니다. 0으로 소진된 계좌는 `-100`으로 보고되고, 0에
머무는 자본은 정의되지 않은 달이 아니라 평평한 달을 기여합니다.

## gross trade quality 버전 1

`gross-trade-quality`는 각 거래의 `gross_pnl`을 그 거래가 열릴 때 마주한 자본에
대해 채점하므로, 거래와 자본 데이터셋을 모두 읽습니다.

| metric | 입력 | 단위 |
|---|---|---|
| `entry_scored_trade_count` | trades with a gross result and non-zero entry equity | `count` |
| `win_rate` | share of those trades with a positive gross result | `percent` |
| `avg_trade_return` | mean gross result as a share of entry capital | `percent` |

진입 자본은 거래가 열린 시점 또는 그 이전의 마크입니다. 첫 마크보다 앞선 거래는
버려지는 대신 개시 자본에 대해 채점됩니다. 자본이 0인 상태에서 열린 거래는
버려집니다 — 그 수익률이 정의되지 않고, 그것을 0으로 받아들이면 평균과 승률이 둘
다 아무도 취할 수 없었던 거래 쪽으로 끌려가기 때문입니다.

## gross attribution 버전 1

`gross-attribution`은 gross 거래 결과를 종목별·전략별로 분해합니다. 각 분해는 값이
그룹으로 키가 매겨진 지표 하나입니다.

| Metric | Input |
|---|---|
| `instrument_stats` | trades grouped by `instrument_id` |
| `strategy_stats` | trades grouped by `strategy_id` |

각 그룹은 `trade_count`·`win_rate`·`gross_pnl_total`·`winning_pnl_total`·
`losing_pnl_total`·`profit_factor`·`long_trade_count`·`short_trade_count`·
`long_pnl_total`·`short_pnl_total`을 지닙니다. 귀속 키가 없거나 gross 결과가 없는
거래는 그 분해에서 빠집니다.

그룹이 둘 미만인 분해는 내보내는 대신 사절합니다
(`fewer-than-two-instruments`, `fewer-than-two-strategies`). 그룹 하나짜리 분해는
런 전체 수치를 다른 제목 아래 다시 진술하는 것이고, 분해를 보는 독자는 **분해할
것이 있었다고 가정할 자격**이 있기 때문입니다.

## statistical validation 버전 1

`statistical-validation`은 `cagr_ci`를 보고합니다 — 성장률의 부트스트랩 신뢰
구간이며, 값은 `ci_lower`·`ci_upper`·`point_estimate`를 백분율로 지닙니다.

절대 손익이 아니라 **거래 수익률**을 재표본추출하며, 이는 같은 거래들의 다른
순서에서도 런의 성장이 살아남는지를 뒤에 얼마의 자본이 있었는지와 무관하게
묻습니다. 각 거래의 수익률은 그 직전 자본에 대한 gross 결과이고, 마감 순으로
정렬됩니다.

버전 `1`은 seed, 재표본 횟수(`1000`), 신뢰 수준(`0.95`)을 고정합니다. 이것들은
호출자 옵션이 아니라 **definition의 속성**입니다 — 어느 하나를 바꾸면 보고되는 모든
구간이 바뀌므로 버전을 올리는 일입니다. 같은 모델이 주어지면 구간은 언제나
같습니다.

관측 창이 하루를 채우지 못하거나, 양의 자본에 대해 채점할 수 있는 거래가 없거나,
재표본추출된 경로가 double이 담을 수 있는 범위를 넘어 복리로 불어나면
(`bootstrap-growth-exceeds-representable-range`) 사절합니다.

## cost breakdown 버전 1

`cost-breakdown`은 비용 원장을 `commission_cost_total`·`slippage_cost_total`·
`funding_cost_total`로 나누며 각각 `amount` 단위입니다. 모든 지표가 원장 자신의
availability를 지니므로, 원장이 없는 런은 비용 0이 아니라 **부재한 성분**을
보고합니다 — 그렇지 않으면 공짜로 거래한 런처럼 읽힙니다. `cost_total`과
마찬가지로 이것들은 인덱싱된 비용 레코드에서만 나오며, 거래 레코드에 박힌 수수료
필드에서는 결코 나오지 않습니다.

## drawdown profile 버전 1

`drawdown-profile`은 같은 런의 최악 하락을 종가가 아닌 두 마크에 대해 잽니다.
`generic-summary`가 이미 종가 마크 기준 `mtm_mdd`를 보고하며, 여기서는 다른
걱정에 답하는 마크로 같은 질문을 던집니다.

| metric | 입력 | 단위 |
|---|---|---|
| `intrabar_mdd` | `min_equity` against the running peak of the close marks | `percent` |
| `realized_mdd` | `realized_equity` against its own running peak | `percent` |

`intrabar_mdd`는 스톱이나 마진콜이 보았을 것입니다 — 각 관측 안의 최악 가격에서의
계좌입니다. 그 최고점은 **종가 마크**로 잡는데, 계좌가 스쳐 지나가기만 한 고점은
도달한 수준이 아니기 때문입니다. `realized_mdd`는 계좌가 잠시 얼마의 값어치였는지가
아니라 **실제로 얼마를 잃었는지**이며, 미실현 마크가 잡음일 때 호출자가 원하는
읽기입니다.

각 지표는 자기 입력에 대해 답하므로, 장중 경계는 기록하지만 실현 자본은 기록하지
않는 생산자도 자기가 뒷받침할 수 있는 쪽은 얻습니다. 시계열 어디든 관측이 하나라도
빠지면 그 지표 전체가 사절합니다(`intrabar-equity-not-recorded`,
`realized-equity-not-recorded`). 공백을 건너뛰면 두 마킹 기준을 한 시계열로
이어붙여, 관측된 적 없는 곡선의 최저점을 보고하게 되기 때문입니다. 개시 수준이
양수가 아니어도 사절합니다(`non-positive-first-equity`,
`non-positive-first-realized-equity`) — 최고점이 그 아래로 내려가지 않으므로 비율에
분모가 없기 때문입니다.

현재 event-driven runner는 candle low/high를 position manager의 equity
update에 전달하고 `min_equity`와 실현 자본을 발행합니다. 따라서 `intrabar_mdd`는
`mtm_mdd`와 다를 수 있습니다. 이는 캔들 이벤트 처리 후 관측 시점에 남은
포지션의 mark이며, 캔들 내부의 모든 계좌 값을 재구성한 것은 아닙니다.
underlying netting은 계좌의 공통 worst-mark policy를 사용합니다. 과거 close-only
reporting fixture에서는 두 낙폭이 같지만 현재 runtime 계약이 아닙니다. 해당
필드가 없는 artifact는 `intrabar-equity-not-recorded`로 사절합니다.

## gross r multiple 버전 2

`gross-r-multiple`은 자기 리스크 단위로 표현된 평균 거래 결과를 연환산합니다.
1R은 그 거래가 잃을 수 있었던 것 — 크기 곱하기 진입에서 개시 스톱까지의
거리입니다. R로 채점하면 작고 신중한 거래와 크고 무모한 거래가 비교 가능해지고,
관측된 거래 빈도로 연환산하면 거래당 우위가 연간 수치가 됩니다.

| metric | 입력 | 단위 |
|---|---|---|
| `scored_trade_count` | trades carrying a gross result and an entry time | `count` |
| `trade_r_multiples` | each scored trade's R, keyed by `trade_id` | `r_multiple` |
| `mean_r_multiple` | the centre of that distribution | `r_multiple` |
| `r_multiple_std_dev` | its sample spread, one degree of freedom spent on the mean | `r_multiple` |
| `r_multiple_signal_to_noise` | mean over spread | `ratio` |
| `annual_trade_frequency` | scored trades per observed year | `trades_per_year` |
| `annualized_r_multiple` | mean R per trade times trades per observed year | `r_multiple_per_year` |


버전 2는 마지막 두 행의 입력을 제외한 위의 모든 것을 더했습니다. 그 두 입력은
버전 1이 연간 수치로 가는 길에 이미 계산하면서 보고하지 않던 것입니다. 연간 수치
하나만으로는 그것이 꾸준한 우위에서 왔는지 이상치 하나에서 왔는지 말할 수 없고,
호출자가 산포를 다시 유도하는 것은 채점을 재구현하는 일이 됩니다. 버전 1의 모든
지표는 산술과 값을 그대로 유지합니다.

각 지표는 사유를 공유하지 않고 **자기 사유로** 사절합니다. 하루가 안 되는 관측
창은 연환산을 멈추지만 채점을 멈추지는 않고, 재구성된 자본이 0에 닿는 런은 채점을
멈추지만 빈도를 멈추지는 않습니다. 채점된 거래가 하나면 평균은 있지만 산포가
없으므로 `r_multiple_std_dev`와 `r_multiple_signal_to_noise`가
`fewer-than-two-scored-trades`로 사절합니다. 모든 거래가 같은 R로 채점되면 산포가
정확히 0이 되어 비율에 분모가 없습니다 — `0`이 아니라
`r-multiples-do-not-vary`인데, 0은 변하지 않는 분포가 보여주지 않는 "신호 부재"를
보고하게 되기 때문입니다.

진술된 리스크의 모든 항은 진입 시점에 앵커됩니다 — `initial_quantity` 곱하기
`initial_entry_price`에서 `initial_stop_loss`까지의 거리 — 라운드트립 집계는 결코
아닙니다. 이유는 자본·거래 레코드 절이 밝힌 것과 같습니다.

리스크 기준은 둘이며, 어느 것이 적용되는지는 호출자 옵션이 아니라 **런의
속성**입니다. 어떤 거래든 스톱을 진술한 런은 그 진술된 리스크에 대해 채점됩니다.
그 런 안에서 자기 스톱이 없는 거래는 나머지가 통상 걸었던 것에 대해
채점되는데, 그것을 0R로 취급하면 아무도 취하지 않은 리스크에 대해 공을 주거나 탓을
씌우게 되기 때문입니다. 스톱은 진술했지만 그것을 값매길 크기나 가격을 영속화하지
않은 거래는 다른 거래의 리스크를 빌리는 대신 R을 아예 채점하지 않습니다 — 그것이
진술한 리스크가 여기서는 알 수 없기 때문입니다. 어디에도 스톱이 없는 런에는 사전에
진술된 리스크가 없으므로, 남는 유일한 단위는 그 런이 실제로 평균한 손실입니다 —
각 거래의 직전 자본 대비 수익률을 평균 손실 수익률로 나눈 것. 그 기준은 의도가
아니라 사후 일관성을 재며, 한 번도 잃지 않은 런은 아무것도 나누지 않는 대신 모든
거래를 0R로 채점합니다.

손실 거래는 수익률이 아니라 **결과**로 선택합니다 — 음의 자본에 대해서는 손실이
양의 수익률을 내고, 그것을 승리라 부르면 리스크 단위의 부호가 뒤집힙니다. 거래
빈도는 평범한 달력 연도(`365`)로 연환산하고 `cagr`는 `365.25`를 씁니다. 이
불일치는 **의도적**이며, 이 수치의 소비자가 이미 보고하고 있는 산술이기
때문입니다.

채점할 수 있는 거래가 없거나(`no-scored-trades`), 관측 창이 하루를 채우지
못하거나(`observation-window-spans-no-whole-day`) — 더 짧은 창을 연환산하면 관측된
우위에 임의로 큰 빈도를 곱하게 됩니다 — 재구성한 진행 자본이 정확히 0에
닿으면(`running-capital-reaches-zero`) 사절합니다. 마지막 경우 이후의 모든 거래는
자본이 전혀 없는 상태에 대해 채점될 것이기 때문입니다.

같은 순간에 열린 거래는 정체성으로 정렬되므로, 각 거래가 마주한 자본은 투영이
어떻게 정렬했는지가 아니라 **런의 속성**입니다. 이 기준이 맞추는 소비자는 진입
시각만으로 정렬하고 동률을 미지정으로 두므로, 동시 진입이 있는 런이 바로 둘이
어긋날 수 있는 지점입니다.

## gross running capital quality 버전 1

`gross-running-capital-quality`는 각 거래가 열릴 때 런이 쌓아 올린 자본에 대해
거래를 채점합니다. `gross-trade-quality`는 진입 시점에 **관측된** 자본에 대해
재는데, 거기에는 그 순간 열린 포지션들의 값어치가 포함됩니다. 이쪽은 실현 결과만으로
자본을 재구성하고 각 거래가 그중 얼마를 돌려줬는지 묻습니다. 둘은 다른 질문에
답합니다 — 계좌가 얼마의 값어치였나, 그리고 런이 실제로 얼마를 벌어들였나 — 그리고
같은 거래들에 대해 다른 수치를 냅니다. 그래서 분모가 ID의 일부입니다.

| metric | 입력 | 단위 |
|---|---|---|
| `win_rate` | share of scored trades that returned something | `percent` |
| `avg_trade_return` | mean return over running capital | `percent` |
| `avg_winning_return` | mean over the trades that returned something | `percent` |
| `avg_losing_return` | mean over the trades that cost something, as a magnitude | `percent` |
| `reward_to_risk_ratio` | average win over average loss | `ratio` |
| `profit_factor` | winning returns over losing returns | `ratio` |
| `max_consecutive_losses` | longest unbroken run of non-winners | `count` |

거래는 **열린 순서**로 걷습니다. 그래야 분모가 그 거래의 크기를 정한 자본이
됩니다. `statistical-validation`은 같은 자본을 마감 순으로 걷는데, 부트스트랩은 런이
무엇을 투입했는지가 아니라 무엇을 실현했는지를 묻기 때문입니다.

**동시 진입은 `trade_id`로 정렬합니다.** 한 봉에서 횡단면 전체에 진입하는 전략은
많은 거래에 같은 진입 타임스탬프를 주고, 그중 어느 것이 더 작은 자본을 마주하느냐가
여기의 모든 지표를 바꿉니다. 타임스탬프만으로 정렬하면 그것이 정렬의 안정성에
맡겨지므로, **동률 처리 규칙이 definition의 일부**입니다.

재구성된 자본이 0에 닿는 순간 묶음 전체가 `running-capital-reaches-zero`로
사절합니다 — 이후의 모든 거래가 아무것도 아닌 것에 대해 채점될 것이기
때문입니다. 손실 거래가 없는 런은 두 비율 모두에 분모가 없고(`no-losing-trades`),
승리 거래가 없는 런은 `avg_winning_return`이 없습니다(`no-winning-trades`). 이기지도
지지도 않은 런은 아무것도 아닌 것을 아무것도 아닌 것으로 나누며, 산술은 그것을
`profit_factor` `0`으로 진술합니다.


## annual drawdown profile 버전 1

`annual-drawdown-profile`은 런의 하락을 그것이 일어난 달력 연도로 분해합니다.
`generic-summary`와 `drawdown-profile`은 관측 전체에 대해 답하므로, 한 번 3분의 1을
잃고 이후 2년간 조용히 복리로 불어난 런이 **매년 3분의 1을 잃는 런과 같은 최악
하락**을 보고하게 됩니다.

| metric | 입력 | 단위 |
|---|---|---|
| `annual_mtm_drawdown` | close marks, compounded within each year | `percent` |
| `annual_intrabar_drawdown` | worst intrabar mark against the year's running peak of closes | `percent` |
| `annual_realized_drawdown` | banked capital, compounded within each year | `percent` |

각각은 `{"period": "<year>", "drawdown": <percent>}`의 순서 있는 시계열이며,
`drawdown-profile`에서와 같이 각자 자기 입력에 대해 사절합니다.

모든 연도는 **자기 자신에 대해** 측정되며, 경계를 걸친 하락은 어느 쪽에도 잡히지
않습니다. 그것을 재려면 각 해의 고점을 전 해에서 물려받아야 하는데, 그것은 런 전체
`drawdown-profile`이 이미 답하는 다른 질문 — 계좌가 더 오래된 고점보다 얼마나 아래에
있었나 — 입니다.

복리로 묶인 두 마크는 전 해 마지막 관측에서 그 해 첫 관측으로 변화를 이월하기는
합니다. 다만 그 이월은 거의 언제나 무해합니다 — 그 해의 경로는 1로 재기준화되고
낙폭은 비율이므로, 한 해 전체를 상수배 해도 그것이 움직이지 않습니다. 이월이 사는
경우는 정확히 하나입니다 — 모든 것을 잃으며 시작한 해는 떨어질 고점이 없으므로,
아무것도 하락하지 않은 해가 아니라 **답할 수 없는 해**로 보고됩니다.

답할 수 없는 해는 자기 상태를 갖는 대신 `null`을 지닙니다 — availability는 지표
단위로 유지되므로 어휘가 결코 중첩되지 않습니다. 그런 경우는 그 해에 떨어질 고점이
없을 때, 그리고 그 해의 경로가 음의 기준에서 복리로 불어날 때입니다. 후자에서는
부호가 뒤집혀 하락이 상승으로 기록됩니다. 음수가 될 수 있는 마크는
`realized_equity`입니다. 어느 경우든 `0`을 보고하면 **그 해가 아무것도 잃지
않았다**고 말하는 셈입니다.

런 전체 `drawdown-profile`은 그 선을 다르게 긋습니다 — 한쪽으로는 더 엄격하고
다른 쪽으로는 더 느슨합니다. 그쪽은 **첫** 마크가 양수가 아니면 지표 전체를
사절하고, 그렇지 않으면 나중에 음수로 돌아서는 시계열에도 답합니다. 여기서는
돌아선 그 해만 잃고, 전 해에서 이월된 음수 마크는 아무 비용도 들지 않습니다 —
이월이 버려지고 그 해가 자기 경로에서 측정되기 때문입니다.

## gross annual attribution 버전 1

`gross-annual-attribution`은 gross 거래 결과를 포지션이 **열린** 해로 분해하며,
그것이 거래를 리스크가 취해진 자리에 놓습니다. 경계를 넘어 보유된 포지션은 마감
시점으로 쪼개지지 않고 한 번만 셉니다.

단일 `annual_stats` 지표는 연도로 키가 매겨진 매핑이며, `gross-attribution`이
종목·전략에 쓰는 모양과 같습니다. 단위를 지니지 않는데, 그쪽이 그러지 않는 것과
같은 이유입니다 — 항목들이 개수와 백분율을 섞기 때문입니다.

| Entry | Meaning |
|---|---|
| `trade_count` | trades opened that year |
| `long_trade_count` / `short_trade_count` | split by the side taken |
| `win_rate` | share of that year's trades with a positive gross result |
| `long_win_rate` / `short_win_rate` | the same, per side |

그 해에 아무도 거래하지 않은 방향은 0이 아니라 `null` 승률을 가집니다 — "하나도
없었다"와 "전부 잃었다"는 다른 주장입니다. gross 결과와 진입 시각을 **둘 다** 지닌
거래가 없으면 지표는 `no-scored-trades`로 사절합니다.

`trade_count`는 이 지표가 채점할 수 있었던 거래를 세며, 이는
`generic-summary.trade_count`보다 좁습니다 — gross 결과가 없거나 진입 시각이 없는
레코드는 런 안에 있지만 어느 해에도 귀속될 수 없습니다. 모든 레코드가 둘 다 지니면
두 수치는 일치합니다.


## 범위 경계

이 슬라이스는 v2 아티팩트 배치, 영속 리포트 캐시, Config 지문 결합, 회계
경제결과 결합, WFA fitness, selection/promotion/deploy 정책, 비공개 지표,
Rust 실행, live/server/monitor 동작을 정의하지 않습니다.
