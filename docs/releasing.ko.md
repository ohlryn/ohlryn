---
title: "패키지 출시"
section: "프로젝트 관리"
purpose: "배포 파일을 만들고 검증하는 절차를 확인합니다."
---

# 릴리스

## Python 버전 정책

Ohlryn은 [PEP 440](https://peps.python.org/pep-0440/) 버전 표기를 따릅니다. 1.0
전에는 `0.MINOR.PATCH`를 사용합니다. MINOR에서는 호환성을 깨는 변경이 있을 수
있습니다. PATCH는 버그만 수정하고 호환성을 유지합니다.

- 첫 공개 알파는 `0.1.0a1`입니다. 필요에 따라 알파(`aN`), 베타(`bN`), 릴리스
  후보(`rcN`) 순으로 시험판을 내고, 알파 피드백을 반영한 뒤 `0.1.0` 같은 정식
  버전을 냅니다.
- 기존 동작을 제거하기 최소 한 MINOR 릴리스 전에 변경 로그와 관련 문서로 호환성
  변경을 알리고 이전 방법을 안내합니다.
- 공개 CLI(`doctor`, `init`, `backtest`), 전략 인터페이스, 설정 형식의 호환성을
  유지할 수 있을 만큼 안정화되면 1.0을 냅니다.

Python 배포 버전의 정본은 Git 릴리스 태그입니다. 예를 들어 `v0.1.0a1`에서
빌드한 배포 버전은 `0.1.0a1`입니다. 태그 없는 빌드에는 개발 버전을 붙입니다.
`ohlryn.__version__`과 `ohlryn --version`은 설치된 배포 메타데이터를 읽습니다.

`0.1.0a2`부터 깨끗한 체크아웃에서 빌드한 배포 파일은 전체 소스 커밋을 기록합니다.
sdist에서 다시 만든 wheel에도 같은 커밋이 들어갑니다. 커밋하지 않은 변경이 있는
체크아웃에서 빌드하면 커밋 기록을 생략합니다.

Rust crate인 `ohlryn-engine`의 버전은 공개 Rust API에 대해 SemVer를 따르며
`crates/ohlryn-engine/Cargo.toml`에 선언합니다. Provider 호환성은
[Rust provider와 Ohlryn 변경](#rust-provider와-ohlryn-변경)을 참고하세요.

## Rust provider와 Ohlryn 변경

Rust provider는 빌드에 사용한 Ohlryn 커밋이나 로컬 crate 소스와 일치해야 로드됩니다. uv 프로젝트는 Ohlryn 고정값이 바뀌면 lock을 기준으로 다시 빌드합니다. 전역 CLI를 쓴다면 `ohlryn provider build`를 실행하세요.

parity fixture(`crates/ohlryn-engine/tests/fixtures/python_parity.json`)는 Rust 루프를
Python 엔진의 결과에 맞춰 두는 테스트이지 버전이 아닙니다. 그 결과를 바꾸는 변경이면
fixture를 다시 쓰고 Rust 루프를 맞춥니다.

```bash
uv run python -m tests._rust_engine_parity
cargo test
```

## 릴리스 절차

릴리스 tag를 push하기 전에 저장소 관리자가 공개 `ohlryn/ohlryn` 저장소를 설정합니다.

- GitHub 환경 `pypi`는 `v*` 패턴에 맞는 태그에서만 배포를 허용합니다.
  2027-01-01부터 이 환경에 필수 승인자가 없습니다.
- PyPI의 [게시자 설정](https://pypi.org/manage/account/publishing/)에서 GitHub Actions를
  등록합니다. 프로젝트 이름, 소유자, 저장소는 각각 `ohlryn`, 워크플로 파일 이름은
  `release.yml`, 환경은 `pypi`입니다. [첫 업로드 전](https://docs.pypi.org/trusted-publishers/creating-a-project-through-oidc/)에는
  게시자가 대기 상태로 표시되며 프로젝트 이름은 예약되지 않습니다.
- 저장소에 [공개 경계 검사 시크릿](public-boundary.md)을 설정합니다.
- 보안 정책의 신고 양식을 사용할 수 있도록
  [비공개 취약점 신고](https://docs.github.com/en/code-security/how-tos/report-and-fix-vulnerabilities/configure-vulnerability-reporting/configure-for-a-repository)를 켭니다.

릴리스는 필요할 때 수동으로 진행합니다.

1. 브랜치에서 [변경 로그](https://github.com/ohlryn/ohlryn/blob/main/CHANGELOG.md)를
   준비합니다. 이번 변경 사항을 해당 버전 제목으로 옮기고 릴리스 날짜를 적습니다.
   Python 테스트 전체와 `cargo test`를 실행합니다.
2. 릴리스 변경이 `main`에 들어가면 검토한 릴리스 커밋에 주석이 있는 태그를 달고
   배포 파일을 빌드합니다. 아래는 세 번째 알파의 예시입니다. `version`에 출시할 버전을 적습니다.

   ```bash
   version=0.1.0a3
   git tag -a "v${version}" -m "Ohlryn ${version}"
   uv build
   ```

   배포 파일을 검토하고 출시 승인을 받은 뒤 태그를 올립니다.

   ```bash
   git push origin "refs/tags/v${version}"
   ```

3. 태그를 push하면 `release.yml`이 sdist와 wheel의 버전을 태그와 대조하고, wheel의
   소스 커밋과 두 배포 파일을 검사합니다. 별도 작업에서는 소스 코드를 복제하지 않고
   검사한 wheel을 새 환경에 설치합니다. `ohlryn doctor`와 `ohlryn init`을 실행하고 합성 데이터로
   백테스트한 뒤 저장된 결과에서 요약 보고서를 생성합니다.
4. 검사가 통과하면 Trusted Publishing이 검사한 sdist와 wheel을 자동으로 PyPI에 올립니다. 공개한 태그와
   배포 파일 이름은 다시 쓰지 않습니다.

## 라이브 봇 버전 올리기

라이브 봇의 엔진은 `ohlryn[deploy]==<version>` 형식으로 배포할 PyPI 버전에 정확히 고정합니다. 봇
저장소마다 PR을 열어 고정 버전과 잠금 파일을 갱신합니다.

봇 프로젝트에서 `uv run --locked ohlryn build-candidate --bot NAME`을 실행합니다.
빌더는 내려받은 wheel의 SHA-256을 `uv.lock`과 대조하고, 설치된 패키지 파일을 잠긴
wheel과 비교합니다. 배포 후보에는 그 wheel과 소스 커밋이 들어갑니다.

Run manifest는 Python 배포 버전을 `engine_version`으로 기록합니다. 라이브
주문 게이트는 전략을 검증한 실행과 현재 봇의 엔진 버전이 같아야 통과합니다. 봇
업데이트를 배포하기 전에 새 고정 버전으로 각 전략의 후보를 다시 빌드하고 검증합니다.

## Rust provider 빌드

wheel에는 Python 엔진과 보고서 뷰어가 들어 있습니다. Rust provider crate는 PyPI
wheel의 소스 커밋이나 Git 설치에서 지정한 커밋으로 고정합니다. editable 설치는
로컬 crate 체크아웃과 함께 씁니다. 설치 절차는 [Rust provider](rust-providers.md)를
참고하세요.
