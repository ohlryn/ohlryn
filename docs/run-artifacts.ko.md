---
title: "실행 결과 파일"
section: "분석과 검증"
purpose: "저장된 입력과 난수 설정으로 어떤 실행을 재현할 수 있는지 확인합니다."
---

# 런 아티팩트와 난수

발행된 런이 무엇을 증명하는지, 어떻게 저장되는지, 그리고 seed가 어디에 속하고 어디에 속하지 않는지.

외부 실행 provider는 `name`과 `version`을 담은 선택적 `backend` 객체를 추가하며
content hash에 포함합니다. 생략은 기존 Python 의미를 유지합니다. 호환성과
source fingerprint 책임은 [백테스트 provider](backtest-backends.md)를 참고하세요.

`ohlryn.backtest.RunManifest`는 아티팩트 스키마 버전 `1`, 안전한 run ID 하나,
정확한 UTC 생성 시각, Ohlryn 패키지 버전, 분리된 canonical `BacktestSpec`
스냅샷과 그 SHA-256 지문, 그리고 정렬된 strategy·data·schedule·series 지문
맵을 기록합니다. 모든 전략 페이로드는 비어 있지 않은 유일한 `id`를 진술해야
하고, strategy 지문 키는 그 ID와 정확히 같아야 합니다. data 지문 키는 선언된
instrument ID와 정확히 같아야 하며, v1은 런 종목당 정규화된 `CandleFrame`/데이터
지문 하나를 집계해 기록합니다.

manifest는 **build 버전도 seed도 기록하지 않습니다.** 둘 다 이 런에 대한 사실이
아니기 때문입니다 — 루프가 난수를 소비하지 않으므로 여기 기록된 seed는 아무것도
쓸 수 없었던 수를 증명하게 되고, 릴리스 정체성은 그것을 가진 호출자만이 진술할
수 있습니다. 관측 funding은 기존 `series_fingerprints` 맵에
`{instrument}:funding:8h`로 증명되며 별도 funding 지문 필드는 없습니다. Funding
행은 부호 있는 정산 이벤트이고, 과거부터 쓰던 `8h` reader 라벨은 경로를 식별하지만
정산 간격이 균일하다고 약속하지 않습니다. 존재하는 0행 파일은 빈 시리즈 지문을
받고, 파일 부재는 funding 활성 런이 시작하기 전에 거부되며, funding 비활성 런은
파일을 열지 않아 항목도 발행하지 않습니다. config 스냅샷은 funding 활성 여부만
기록합니다. `fixed_rate`는 없으며 시리즈 지문이 덮는 관측 요율을 중복 기록하지
않습니다.

출처별 층 주식 데이터나 선언한 배당을 읽은 런은 선택 키 `input_sources`를 남깁니다.
키는 `SYMBOL:segment`(`AAPL:1d`, `SPY:dividends`)입니다. main 출처, 층마다 경로·sha256·
view에 넣은 행 수, 채운 층이 다르게 말한 내용, 조정 방식을 담습니다. 전략의 신호 입력도
같은 방식으로 `signal:{exchange}:{source}:{SYMBOL}:{timeframe}`(`signal:us:eodhd:SPY:1d`) 키에 남깁니다.
이 중 아무것도 읽지 않은 런에는 이 키가 없습니다. [출처별 저장](guide/data.md#출처별-저장과-하나로-합친-읽기)을
보세요.

지문 맵의 키는 인코딩 4096바이트 이하의 정확히 trim된 UTF-8 문자열이고, 값은
소문자 64자 SHA-256 hex 문자열입니다. 안정 키는 C0·DEL·C1을 포함한 모든 Unicode
`Cc` 제어문자를 거부합니다. 서로게이트는 나중에 직렬화에서 실패하는 대신
`SpecValidationError`로 거부됩니다. 여러 전략은 하나의 집계 지문으로 뭉개지지
않고 각각 별도로 키가 매겨집니다.

`resolve_seed`는 명시된 seed를 `0`을 포함해 보존하고, 주어지지 않으면 운영체제의
암호학적 엔트로피 소스에서 64비트를 해석합니다. 이것을 소비하는 것은 실제로
난수를 뽑는 검증 도구입니다. `derive_child_seed(parent, stable_key)`는 Python 해시
무작위화와 순회 순서에 무관합니다. 정확한 v1 preimage는 ASCII 도메인
`ohlryn.backtest.child-seed.v1` + NUL 바이트 + parent를 8바이트 big-endian으로 +
UTF-8 키 길이를 8바이트 big-endian으로 + 정확한 UTF-8 키이며, SHA-256의 첫
8바이트가 big-endian child seed가 됩니다. 안정 키는 비어 있지 않고 trim되고
제어문자가 없는 정확한 UTF-8 문자열이며 인코딩 4096바이트 이하이고, 대소문자
접기나 경로 정규화를 결코 하지 않습니다.

`RunArtifact`는 인메모리 요약과 순서 있는 엄격한 JSON 원자료 데이터셋을
분리합니다. canonical 영속화는 `manifest.json`과, present인 데이터셋마다 zstd로
압축한 Parquet 파일 `data/<name>.parquet`이며, **인메모리 요약은 의도적으로 제외**됩니다. 닫힌 manifest 콘텐츠
인덱스가 availability, canonical 경로, media type, 레코드 스키마 버전, SHA-256,
행 수, 정렬 키를 기록합니다. manifest는 정렬된 객체 키, 압축 구분자, 이스케이프하지
않은 비ASCII, 유한한 수치를 쓰고, 레코드 데이터셋은 키마다 열 하나를 키 순서로 두고
고정된 writer 설정으로 씁니다. 그래서 같은 pyarrow 버전에서 같은 아티팩트는
바이트 동일한 파일과 안정적인 콘텐츠 지문을 만듭니다.

`LocalRunArtifactStore`는 POSIX 전용이며 디렉터리 FD, no-follow, `flock` 지원이
없으면 명시적으로 실패합니다. 심볼릭 링크가 아닌 열린 루트 디렉터리를 고정하고,
완전한 canonical 트리를 자기 소유의 형제 임시 디렉터리에 쓴 뒤, 그 완성된
디렉터리를 원자적으로 제자리에 rename합니다. 루트 로컬 배타 예약이 협조하는
`LocalRunArtifactStore` writer들을 직렬화하고, 그 예약 안에서 발행 직전에 목적지를
다시 확인합니다. 따라서 협조하는 writer들은 원자적 가시성과 덮어쓰기 없음을
얻습니다 — 하나의 run ID에 대한 동시 쓰기는 성공 하나와 `FileExistsError` 하나를
내고, 서로 다른 run ID는 누적됩니다. 쓰기나 발행 실패는 그 writer가 소유한 임시
디렉터리만 제거합니다.

쓰기 중 아티팩트 루트의 외부 변경과 크래시 내구성은 미지원입니다. 특히 이 로컬
협조 계약은 무관한 프로세스가 임의의 빈 목적지로 발행과 경쟁하는 것을 막는다고
주장하지 않습니다. 이 store는 일반적인 보안 경계나 클라우드 저장소를 구현하지
않습니다.

이벤트 기반 엔진은 명시적 seed를 요구하고 이 정확한 로컬 아티팩트를 생산함으로써
`report.run_artifact`와 `randomness.seeded`를 지원합니다. 커널 자체는 재사용
가능하고 저장 방식에 무관하게 남습니다. 기존 v1 아티팩트는 불변 canonical 리포트
모델로 읽혀 [런 아티팩트 리포팅](run-artifact-reporting.md)에 서술된 등록 지표
묶음으로 질의할 수 있습니다. release-lock 워크플로, 더 넓은 성과 지표, WFA
오케스트레이션이나 fitness, private 자산은 이 tracer 밖에 남습니다.
