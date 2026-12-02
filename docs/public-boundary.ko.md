# 공개 경계 검사

관리자는 push 전에 파일과 메타데이터를 비공개 이름·파라미터 객체의 키 기반 해시
목록과 대조합니다. 비공개 Python 패키지 import를 차단하고 Gitleaks로 시크릿을
검사합니다. 전략과 운영 설정은 각각의 비공개 작업 공간에 둡니다. 문제를 재현할
때는 합성 전략과 합성 데이터를 사용합니다.

## 관리자 훅 설치

Python 3.12 이상, uv, Gitleaks를 설치합니다. Ohlryn checkout에서 실행합니다.

```sh
uv sync --all-extras --group dev
git config --local core.hooksPath .githooks
```

저장소의 훅은 기존 pre-commit 검사도 실행합니다. Pre-push 훅은 push할 각각의
커밋 트리와 발신 커밋의 메시지·diff부터 검사합니다. 작업 브랜치를 push할 때는
예정 또는 현재 PR의 제목과 본문을 파일에 저장해 훅에 전달합니다. PR을 열거나
수정할 때 같은 텍스트를 사용합니다.

```sh
export OHLRYN_PRIVATE_NAME_KEY_FILE=/path/outside/git/private-name.key
OHLRYN_PR_BODY_FILE=/path/to/pr-text.md git push
```

관리자는 목록에 맞는 32바이트 키를 소문자 16진수 64자로 준비합니다. 키 파일은 모든
Git 저장소 바깥의 일반 파일로 두고 권한은 최대 `0600`으로 설정합니다. 끝의 LF 하나를
허용합니다. CI에서는 동일한 값을 `OHLRYN_PRIVATE_NAME_HMAC_KEY` secret으로 사용합니다.
키를 명령 인자나 로그에 넣지 않습니다. 커밋된 목록에는 줄마다 HMAC 값 하나만
있습니다. 비공개 목록이 변경되거나 키를 교체하면 비공개 생성기로 목록을 갱신합니다.

외부 기여자는 `uv run --group dev pre-commit run --all-files`로 개발 검사를 실행할
수 있습니다. 관리자는 외부 PR을 수락하기 전에 키를 사용한 대조까지 실행합니다.

## 커밋, PR, 패키지 검사

```sh
python3 scripts/check_public_boundary.py --tree HEAD \
    --commit-range origin/main..HEAD --pr-body-file /path/to/pr-text.md
uv build
python3 scripts/check_public_boundary.py \
    --artifact dist/ohlryn-VERSION.tar.gz --artifact dist/ohlryn-VERSION-py3-none-any.whl
```

이름은 Unicode NFKC 정규화와 casefold를 적용합니다. 전체 토큰과 점·하이픈·밑줄로
나눈 연속 구성 요소를 대조합니다. 파라미터 객체는 키를 정렬한 간결한 JSON으로
대조합니다. 흔한 이름, 루프백 주소, 짧은 이름, 문자로만 된 전략 ID는 목록에서
제외되므로 전략 코드·설정·PR 텍스트도 직접 검토합니다.

정당한 파일 내용 일치는 `private-name-hmac-exceptions-v1.json`에 정확한 `scope`
(`tree`, `sdist`, `wheel`), 상대 POSIX `path`, 목록의 `hmac`, 공개 가능한 `reason`을
기록합니다. 예외는 지정된 경로의 파일 내용에만 적용합니다.
