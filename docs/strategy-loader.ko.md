---
title: "전략 불러오기"
section: "설정과 데이터 규격"
purpose: "클래스를 찾지 못하면 설정의 이름과 전략 파일의 선언을 대조하세요."
---

# 외부 전략 로더

`ohlryn.strategy.loader`는 신뢰된 로컬 Python 코드에서 전략 클래스를
발견합니다. 이것은 **시작 시점 카탈로그 경계**입니다 — 이벤트 기반 백테스트
엔진을 제공하지 않고, 전략을 인스턴스화하지 않고, JSONC를 해석하지 않고,
콜백을 호출하지 않습니다.

## workspace 소스

`WorkspaceStrategySource(workspace)`는 명시적인 workspace 경로를 요구하고
`workspace/strategies/**/*.py`를 결정적인 디렉터리·파일 순서로 열거합니다.
`__init__.py`는 무시하고, strategies 루트 아래의 디렉터리 심볼릭 링크는 따라가지
않습니다. strategies 디렉터리가 없는 것은 소스 오류이며, 레포 상대 경로나
private legacy 카탈로그로 결코 되돌아가지 않습니다. 루트나 중첩 순회 오류도
부분 카탈로그를 돌려주는 대신 실패한 경로와 운영체제 오류를 담아
`StrategySourceError`를 냅니다.

각 파일은 격리된 디렉터리 로컬 스코프에서 import됩니다. 맨 형제 import, 일반
패키지, namespace 패키지, 분할 namespace 패키지, 심볼릭 링크된 헬퍼가 이 범용
신뢰 코드 로더에서는 계속 사용 가능합니다. Python의 소스 로더가 다루는 로컬
모듈은 기존 바이트코드 캐시를 읽거나 다시 쓰거나 지우지 않고 소스에서 직접
컴파일됩니다. 범용 카탈로그 API는 import된 모든 바이트가 러너 provenance
영수증으로 표현된다고 주장하지 않습니다.

로더는 충돌하는 사전 로드 모듈 트리를 일시적으로 밀어내고, 활성 디렉터리의
import 가능한 최상위 루트 아래 새로 생긴 키를 모두 제거한 뒤, 성공하든
실패하든 모든 import 이후에 사전 로드 스냅샷을 정확히 복원합니다. 이 키 범위
트랜잭션은 무관한 import 루트를 지우지 않으면서 유효한 심볼릭 링크 헬퍼를
포함합니다. 따라서 서로 다른 중첩 디렉터리의 동명 헬퍼는 정체성을 공유하지
않습니다.

호출자가 Ohlryn 레포에서 실행할 필요는 없습니다. 설치된 패키지가 새 프로세스에서
절대 경로의 외부 workspace를 발견할 수 있습니다.

## 카탈로그와 명시적 클래스 선택

```python
from ohlryn.strategy import IStrategy, StrategyLoader, WorkspaceStrategySource

catalog = StrategyLoader(IStrategy).load(WorkspaceStrategySource("/srv/research"))
strategy_type = catalog.select("MomentumStrategy")
```

카탈로그는 불변인 시작 시점 스냅샷입니다. `names`는 정렬되어 있고 **명시적
클래스 선택이 필수**입니다 — 첫 번째 클래스나 파일명 기반 기본값은 없습니다.
소스 모듈이 정의했고 주입된 base 타입을 상속하는 구체 클래스만 실행 후보입니다.
import된 클래스는 다시 발견되지 않습니다.

### 여러 백테스트에 한 번의 로드

백테스트를 조립할 때마다 workspace를 불러오고, 그때 안의 소스를 전부 실행합니다.
한 workspace에서 많은 실행을 조립하는 호출자(파라미터 그리드, walk-forward 탐색)는
한 번 불러 각 실행에 넘길 수 있습니다:

```python
from ohlryn.backtest.engine.assembly import build_engine, load_workspace_catalog

catalog = load_workspace_catalog(workspace_path)
engine = build_engine(spec, config_root=config_root, strategy_catalog=catalog)
```

카탈로그는 자신을 읽은 workspace를 기록하고, `build_engine`은 workspace가 다른
곳으로 해석되는 실행에는 그것을 거절합니다. import에 실패하는 소스는 실행을 조립할 때
카탈로그가 없을 때와 같은 메시지로 거절됩니다. 카탈로그는 스냅샷입니다 — 로드 뒤에
고친 소스는 실행되지 않고, 카탈로그로 만든 모든 실행이 같은 클래스를 공유하므로 전략은
상태를 클래스가 아니라 인스턴스에 두어야 합니다.

## 진단과 실패 정책

각 소스 파일은 결정적인 `StrategyDiagnostic` 하나를 만듭니다.

- `OK`: 구체 전략 클래스를 하나 이상 발견했습니다.
- `NO_STRATEGY`: 파일은 import됐지만 전략 클래스를 정의하지 않았습니다.
- `IMPORT_ERROR`: import가 실패했습니다. 메시지에 예외 타입이 포함됩니다.
- `INVALID_STRATEGY`: 서브클래스로 의도된 것이 추상으로 남아 있습니다.
- `DUPLICATE_NAME`: 이미 발견된 클래스 이름을 그 파일이 다시 들여왔습니다.

명시적 선택이 없으면 `StrategyNotFoundError`가 나며 사용 가능한 이름을
열거합니다. 정의된 비전략 클래스나 추상 클래스를 선택하면 소스 경로와 사유를
담아 `InvalidStrategyError`가 납니다. 이름 중복은 카탈로그를 모호하게 만들며
충돌하는 모든 경로를 담아 `DuplicateStrategyNameError`를 냅니다 — 발견은 결코
first-wins 우선순위를 적용하지 않습니다.

import 실패는 파일 단위 진단으로 남으므로 무관한 유효 전략은 여전히 선택할 수
있습니다. 발견을 이관이나 릴리스 preflight로 쓰는 호출자는 import·invalid·
duplicate 진단이 0인지를 **따로** 요구해야 합니다. 전략 소스는 신뢰된 로컬
Python 코드이고 모듈 수준 코드가 발견 중에 실행됩니다. 이 API는 신뢰되지 않은
코드를 위한 샌드박스도, 핫 리로드 메커니즘도 아닙니다.

## Phase 2.1 attested 실행 프로필

attested 전략 프로필은 범용 로더보다 **의도적으로 더 좁은** 소스 모양을
받아들입니다. 먼저 canonical하고 심볼릭 링크가 아닌 `workspace/strategies` 트리
하나를 검증한 뒤, `attested_sources=True`로 로더를 호출해 import된 로컬 루트가
외부나 비소스 기계장치로 흘러가지 않게 막습니다. 그 트리 아래의 평범한 `.py`
모듈과 물리적 `__init__.py`를 가진 일반 패키지만 실행 가능합니다. namespace 패키지,
workspace나 헬퍼 심볼릭 링크, 소스 없는 바이트코드, 확장 모듈, 커스텀이거나
출처 없는 로컬 로더, 트리 밖 로컬 해석은 어떤 전략 콜백이나 아티팩트 발행보다
먼저 실패합니다. 충돌하는 로컬 루트 후보가 없으면 표준 라이브러리와 설치된
import는 계속 사용 가능합니다.

이 프로필은 협조적인 신뢰 전략 코드를 위한 **결정적 영수증 경계이지
샌드박스가 아닙니다.** 자기 import 중에 의도적으로 `sys.meta_path`를 변경하는
전략 모듈은 트랜잭션이 프로세스 상태를 복원하기 전에 이후 해석을 바꿀 수
있습니다. 그 자기 변경을 막으려면 Phase 2.1 밖의 프로세스 격리가 필요합니다.

이 더 엄격한 프로필은 Phase 2.1 러너와 그 결정적 전체 소스 영수증에 속합니다.
신뢰된 이관 호출자를 위한 범용 로더 발견을 소급해 좁히지 않습니다.
