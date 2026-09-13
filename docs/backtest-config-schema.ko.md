# 백테스트 config JSON Schema v1

Ohlryn은 에디터 자동완성, 이식 가능한 작성 검사, 오프라인 검증을 위해 Draft
2020-12 JSON Schema 리소스를 발행합니다. `ohlryn.config`가 받아들이는 config
세 종류를 서술합니다.

| 입력 표면 | 리소스 | 런타임 진입점 |
| --- | --- | --- |
| Complete config | `complete-config.schema.json` | `load_backtest_spec` |
| Profile config | `profile.schema.json` | `compose_backtest_spec`의 첫 인자 |
| Strategy config | `strategy-config.schema.json` | `compose_backtest_spec`에 넘기는 순서 있는 각 전략 문서 |

조합된 런은 Profile config 하나에 순서 있는 Strategy config 파일 하나 이상을
더해 씁니다. 각 Strategy config는 `strategy` 페이로드 하나를 소유하며, "순서
있는"은 조합에 공급되는 목록을 서술하는 것이지 다른 파일 형식이나 반복 형식을
뜻하지 않습니다.

`common.schema.json`은 공유 정의를 담고 있으며 작성 루트가 아닙니다. 모든
리소스는 `https://ohlryn.github.io/ohlryn/schemas/backtest/v1/` 아래에 안정적인
식별자를 갖습니다. 이 식별자는 스키마 정체성과 상대 참조의 기준을 정의하는
것이지 **가져오기 엔드포인트가 아닙니다.** 진입 스키마는 `common.schema.json`을
상대 참조하므로, 검증기는 패키징된 네 리소스를 전부 로컬에 등록하고 네트워크
조회를 하지 않아야 합니다.

## 입력 모양

[설정·계좌·비용](config-and-account.md)에 필수 typed 객체를 전부 포함한 완전한
Complete config 예제가 있습니다. 그 루트는 `schema_version`, `strategies`, 필수
Profile config 필드, 선택적 `data`·`workspace` 객체를 소유합니다.

Profile config는 그 Complete config에서 `strategies`를 뺀 것과 같은 루트를
가집니다 — 그리고 instrument는 run-wide 등록부가 아니라 전략 안에서 선언되므로,
Profile config는 결코 `instruments` 필드를 갖지 않습니다. 조합은 호출자가 준
순서대로 Strategy config 파일을 더합니다. 예를 들어 아래는 완전한 Strategy
config 문서 두 개입니다.

`breakout.json`:

```json
{
  "schema_version": 1,
  "strategy": {
    "id": "breakout",
    "instruments": ["BTC/USDT:USDT"],
    "params": {"window": 20}
  }
}
```

`redacted_5f7bfad4f8f43baf.json`:

```json
{
  "schema_version": 1,
  "strategy": {
    "id": "redacted_5f7bfad4f8f43baf",
    "instruments": ["BTC/USDT:USDT"],
    "params": {"window": 50}
  }
}
```

각 전략의 `instruments` 배열 항목은 canonical `BASE/QUOTE`(spot) 또는
`BASE/QUOTE:QUOTE`(linear perpetual) 형태의 bare id이거나 — 위 `BTC/USDT:USDT`
처럼 id 자체에서 currency·settlement_currency·type이 유도됩니다 — 그 문법 밖의
id나 1이 아닌 multiplier를 위한 완전한 instrument 객체(`id`, `currency`,
`settlement_currency`, `type`, 선택적 `multiplier`)입니다. 두 전략이 같은
instrument id를 선언할 수 있으며, 런타임은 두 선언이 해석하는 메타데이터가
정확히 일치하기를 요구합니다.

런타임에 넘기는 순서는 명시적입니다.

```python
from pathlib import Path

from ohlryn.config import compose_backtest_spec

profile_text = Path("profile.jsonc").read_text(encoding="utf-8")
strategy_texts = [
    Path("breakout.json").read_text(encoding="utf-8"),
    Path("redacted_5f7bfad4f8f43baf.json").read_text(encoding="utf-8"),
]
spec = compose_backtest_spec(profile_text, strategy_texts)
```

## 패키징된 리소스 접근

이 파일들은 `ohlryn` wheel 안에 실려 나가며 런타임 JSON Schema 라이브러리를
요구하지 않습니다. `importlib.resources`로 읽으세요.

```python
from importlib.resources import files

schema = files("ohlryn").joinpath(
    "schemas", "backtest", "v1", "complete-config.schema.json"
)
text = schema.read_text(encoding="utf-8")
```

Ohlryn은 `jsonschema`를 **의도적으로** 런타임 의존성 밖에 둡니다. Python 기반
편집 시점 검증을 원하는 사용자는 호환되는 JSON Schema 검증기를 따로
설치하세요 — 예를 들어 `python -m pip install "jsonschema>=4.22,<5"`. 레포는 그
검증기를 test extra에만 선언하며, 애플리케이션 코드가 테스트 환경이 설치돼
있다는 것에 의존해서는 안 됩니다.

## 오프라인 검증 예제

아래 완전한 예제는 패키징된 네 리소스를 메모리에 등록하고 네트워크 접근 없이
Strategy config를 검증합니다.

```python
import json
from importlib.resources import files

from jsonschema import Draft202012Validator
from referencing import Registry
from referencing.jsonschema import DRAFT202012

root = files("ohlryn").joinpath("schemas", "backtest", "v1")
names = (
    "common.schema.json",
    "complete-config.schema.json",
    "profile.schema.json",
    "strategy-config.schema.json",
)
schemas = {
    name: json.loads(root.joinpath(name).read_text(encoding="utf-8"))
    for name in names
}
registry = Registry().with_resources(
    (schema["$id"], DRAFT202012.create_resource(schema))
    for schema in schemas.values()
)
strategy_config = {
    "schema_version": 1,
    "strategy": {"id": "demo", "instruments": ["BTC/USDT:USDT"]},
}
Draft202012Validator(
    schemas["strategy-config.schema.json"], registry=registry
).validate(strategy_config)
```

에디터에서는 로컬 파일 glob을 진입 스키마의 로컬 사본에 연결하세요 — 예를 들어
Profile config 파일을 `profile.schema.json`에, Strategy config 파일을
`strategy-config.schema.json`에 매핑합니다. 에디터 설정은 벤더마다 다릅니다.
스키마 `$id` URL이 아니라 체크아웃했거나 추출한 로컬 리소스를 가리키게 하세요.

## 스키마가 검증하는 것

Complete config·Profile config·Strategy config 루트는 `ohlryn.config`와 정확히
같은 필드와 필수 필드를 가집니다. typed account·margin·FX·instrument·cost·
execution·mark·liquidation 객체는 알 수 없는 필드에 대해 닫혀 있습니다.
`calendar`는 registry ID 5개 중 하나입니다. 전략 페이로드와 선택적
`data`·`workspace` 객체는 **설계상** 열린 JSON
객체로 남습니다.

`cost_model.commission`·`cost_model.slippage`·`cost_model.funding`·
`mark_policy`·`liquidation_policy`는 각각 Complete config 예제에 나온 명시적
typed 객체, 또는 [설정·계좌·비용](config-and-account.md)에 서술된 동등한 스칼라
축약형을 받아들입니다 — cost component에는 부호 있는 숫자 또는 `false`,
funding에는 `false`나 `true`, `mark_policy`에는 bare policy 이름, `liquidation_
policy`에는 bare maintenance-margin-rate 숫자. 두 형태 모두 런타임에서 동일한
typed 값으로 해석되며, 스키마는 둘 다 받아들입니다.

스키마는 JSON Schema가 표현할 수 있는 구조 규칙을 표현합니다.

- 정확한 enum과 양수/비음수 수치 범위
- Complete config의 strategies와 각 전략 고유의 instruments에 대한 비어 있지
  않은 배열
- 부호 있는 수수료와 비음수 슬리피지의 정확한 enabled/model/rate 결합 및 funding
  enabled 스위치 — 명시적 객체 형태와 스칼라 축약 형태 모두에서
- cash·cross·isolated 마진/리스크 조합 — `mark_policy`/`liquidation_policy`의
  객체 형태에 대해서만 검사되며, 축약형에 대한 cross-field 검사는 아래 런타임
  전용 경계에 기록된 대로 수행되지 않습니다
- 전략 고유의 `instruments`, 완전한 instrument 객체, 완전한 FX rate 객체에 대한
  `uniqueItems`

스키마 검증은 엔진·로더·CLI·기본값을 활성화하지 않습니다. 검증 성공은 작성
문서가 이 버전이 매겨진 구조 계약을 만족한다는 것**만**을 뜻합니다.

[Backtest config field reference](backtest-config-reference.md)는 field별 허용값을
열거하고 구조적 유효성과 현재 event-driven runtime의 실행·거부 범위를 구분합니다.

## JSONC와 런타임 전용 검증

JSON Schema는 JSONC 소스 텍스트가 아니라 파싱된 JSON 값을 평가합니다. JSONC
주석과 trailing comma는 물론 어휘·자원 검사도 Ohlryn 런타임 파서의 책임으로
남습니다 — 중복 객체 키, 유한하지 않은 수치, 부동소수점 오버플로, 512자리 정수
한계, 64단계 중첩 한계, UTF-8 인코딩 가능성, 순환하는 직접 생성자 컨테이너.
스키마 검증기가 그 검사들을 대체하는 것처럼 제시되어서는 안 됩니다.

스키마는 `schema_version`에 `const: 1`을 씁니다. JSON Schema의 수치 동등성은
`1.0`을 `1`과 정수 동치로 취급하지만, Ohlryn 런타임 검증은 정확한 정수 값을
요구하고 `1.0`을 거부합니다. fixture manifest가 이 의도된 "스키마 유효 / 런타임
무효" 경계를 기록합니다.

아래 관계들도 등록부, 외부 지식, 여러 값, 또는 조합 이력에 의존하므로 런타임
전용으로 남습니다.

- 선택한 registry ID에서 calendar metadata 해석
- 전략 고유 instruments 안에서의 instrument ID 유일성, 그리고 두 전략이 같은
  id를 공유할 때의 cross-strategy 메타데이터 일치
- bare instrument id의 settlement 접미사가 quote 통화를 그대로 반복하는지
  (`BTC/USD:USDT`는 스키마 유효지만 런타임에서 거부됩니다)
- cash·cross·isolated 마진-리스크 cross-field 검사를 `mark_policy`/
  `liquidation_policy` 스칼라 축약형에 대해 수행하는 것
- FX 경로 유일성과 정산 통화 → 리포트 통화의 정확한 커버리지
- FX rate 안에서의 `from_currency != to_currency`
- Strategy config 조합 순서와 문서 간 정체성/참조 검사
- 해석된 spec의 canonical화와 지문 계산

JSON Schema `uniqueItems`는 배열 값 전체를 비교합니다. 따라서 동일한 항목은
잡지만 instrument ID나 방향 있는 FX 관계 같은 **속성 하나 기준의 유일성은 강제할
수 없습니다.** 위의 모든 경계에 대해서는 런타임 검증이 권위를 갖습니다.

## 검증 레인

### 편집 시점 작성 레인

에디터와 독립 작성 도구는 적절한 진입 스키마를 연결하거나 로컬에 등록할 수
있습니다. 엄격한 JSON은 직접 검증할 수 있고, JSONC는 JSONC를 아는 도구가 먼저
파싱된 JSON 값으로 변환해야 합니다. 이 레인은 **선택적 피드백이며 런타임
유효성을 확립하지 않습니다.**

### 권위 있는 런타임 레인

애플리케이션은 원본 Complete config를 `load_backtest_spec`에, 또는 원본 Profile
config와 순서 있는 Strategy config 파일 하나 이상을 `compose_backtest_spec`에
넘깁니다. 이 API들이 JSONC 파싱과 권위 있는 런타임 의미 전부를 소유합니다. 사전
스키마 검증을 요구하지 않으며, 호출자가 같은 소스를 두 번 파싱할 필요도
없습니다.
