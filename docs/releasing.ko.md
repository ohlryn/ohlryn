# 릴리스

Ohlryn의 버전은 [PEP 440](https://peps.python.org/pep-0440/)을 따릅니다. 첫 공개
버전은 `0.1.0a1`이며 PyPI 게시 전에 TestPyPI에서 설치를 확인합니다. 라이브 봇은
`ohlryn==0.1.0a1`처럼 정확한 버전으로 고정합니다.

## 두 가지 버전 번호

패키지마다 자기 버전을 자기 이유로만 올립니다.

| 번호 | 선언 위치 | 올리는 때 |
| --- | --- | --- |
| `ohlryn` 버전 (PEP 440) | `ohlryn/__init__.py` `__version__` | 릴리스마다. tag 이름이 이 번호입니다 |
| `ohlryn-engine` 버전 (SemVer) | `crates/ohlryn-engine/Cargo.toml` `version` | crate의 공개 Rust API가 바뀔 때, SemVer 규칙대로 |

두 버전을 같은 값으로 맞추지 않으며, 둘 다 Rust provider가 돌 수 있는지를 정하지
않습니다. [Rust provider와 Ohlryn 변경](#rust-provider와-ohlryn-변경)을 참고하세요.

`ohlryn` 버전은 모든 run manifest가 기록하는 `engine_version`이기도 하고, 라이브
주문 게이트는 전략의 검증 run이 지금 도는 Ohlryn의 `engine_version`을 갖고 있기를
요구합니다. `ohlryn` 버전이 바뀐 릴리스를 배포하기 전에는 그 릴리스로 각 라이브
전략을 다시 검증합니다(후보를 다시 빌드합니다). 커밋된 예제 artifact도 이 번호를
기록하므로, 같은 변경에서 다시 쓰기 전까지 그것을 비교하는 테스트가 실패합니다.

## Rust provider와 Ohlryn 변경

Rust provider는 Ohlryn 하나에 맞춰 컴파일됩니다. 그 crate들이 온 Git 커밋이거나, 빌드에
쓴 checkout의 crate 소스입니다. provider는 그 빌드를 기록하고 다른 Ohlryn 옆에서는 로드를
거부하므로, 캔들 루프가 바뀔 때 사람이 올려야 할 번호가 없습니다. 다른 Ohlryn은 곧 다른
빌드입니다. uv로 provider를 설치하는 저장소는 Ohlryn 고정이 바뀌면 provider를 다시
빌드합니다. 저장소의 lock이 provider의 cache key이기 때문입니다. 전역 CLI 옆에 설치한
provider는 `ohlryn provider build`로 다시 빌드합니다.

parity fixture(`crates/ohlryn-engine/tests/fixtures/python_parity.json`)는 Rust 루프를
Python 엔진의 결과에 맞춰 두는 테스트이지 버전이 아닙니다. 그 결과를 바꾸는 변경이면
fixture를 다시 쓰고 Rust 루프를 맞춥니다.

```bash
uv run python -m tests._rust_engine_parity
cargo test
```

## 릴리스 절차

릴리스 tag를 push하기 전에 저장소 관리자가 공개 `ohlryn/ohlryn` 저장소를 설정합니다.

- GitHub 환경 `testpypi`와 `pypi`를 만듭니다. 두 환경 모두 관리자 승인을 요구하고,
  관리자 우회를 끄고, `v*` 패턴에 맞는 tag에서만 배포를 허용합니다.
- 두 인덱스의 `ohlryn` 프로젝트에 각각 GitHub Actions Trusted Publisher를
  등록합니다. 소유자와 저장소는 모두 `ohlryn`, 워크플로 파일 이름은 `release.yml`로
  지정하고 인덱스에 맞는 환경 이름을 입력합니다.
- 저장소에 [공개 경계 검사 시크릿](public-boundary.md)을 설정합니다.
- 보안 정책의 신고 양식을 사용할 수 있도록
  [비공개 취약점 신고](https://docs.github.com/en/code-security/how-tos/report-and-fix-vulnerabilities/configure-vulnerability-reporting/configure-for-a-repository)를 켭니다.

1. 브랜치에서 `ohlryn/__init__.py`의 버전을 올립니다. Hatch는 이 값을 패키지
   메타데이터에 사용합니다. crate의 공개 API가 바뀌면 crate 버전도 올립니다.
2. 버전을 출력하는 커밋된 예제 artifact와 문서의 `ohlryn doctor` 출력을 다시 쓰고,
   전체 테스트와 `cargo test`를 돌립니다.
3. 릴리스 커밋에 `v`와 Ohlryn 버전을 이은 tag를 답니다. tag를 push하면 sdist와
   wheel을 빌드하고 두 파일 모두 공개 경계 검사를 통과해야 게시 단계로 넘어갑니다.
   tag와 게시한 릴리스 파일 이름은 다시 쓰지 않습니다.
4. `testpypi` 배포를 승인하고 TestPyPI에서 릴리스를 검증합니다. 리허설이 통과한
   뒤 `pypi` 배포를 승인합니다. 두 배포는 검사한 동일 파일을 사용합니다.
5. 라이브 봇에 배포하기 전에 위에 적은 대로 각 라이브 전략을 다시 검증합니다.

## Rust provider 빌드

wheel에는 Python 엔진과 보고서 뷰어가 들어 있습니다. Rust provider 개발과 운영
콘솔에는 소스 checkout을 사용합니다. provider crate와 Python checkout은 같은
커밋으로 고정하고, provider를 빌드할 때 해당 checkout을 editable로 설치합니다.
설치 절차는 [Rust provider](rust-providers.md)를 참고하세요.
