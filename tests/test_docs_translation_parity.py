"""What a translation may change, and what it may not.

Prose is translated; commands, code, JSON, identifiers and numbers are not. That
split is the whole reason a translated contract can exist without becoming a
second source of truth: if the values cannot diverge, a disagreement between the
two languages is a translation-quality problem rather than a contract one.

So the checks here are deliberately narrow. They do not read Korean, and they
cannot tell whether a sentence says what its counterpart says. They pin the
parts where a divergence would be a defect rather than a wording choice.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

_DOCS = Path(__file__).parents[1] / "docs"


def _translated_pairs() -> list[tuple[Path, Path]]:
    """Every English page that has a Korean counterpart, and its counterpart."""

    pairs = []
    for korean in sorted(_DOCS.rglob("*.ko.md")):
        english = korean.with_name(korean.name.removesuffix(".ko.md") + ".md")
        pairs.append((english, korean))
    return pairs


def _blocks(path: Path) -> list[str]:
    return re.findall(r"```[a-zA-Z]*\n(.*?)```", path.read_text(encoding="utf-8"), re.S)


def _links(path: Path) -> list[str]:
    return [
        target
        for target in re.findall(r"\]\(([^)]+)\)", path.read_text(encoding="utf-8"))
        if not target.startswith(("http://", "https://"))
    ]


def test_every_document_exists_in_both_languages() -> None:
    """언어를 고르면 같은 항목이 그 언어로 보여야 한다.

    번역 없는 문서는 목차 자리를 지키며 기본 언어로 fallback되므로 빌드가
    조용히 통과한다. 그래서 빠진 짝은 여기서만 드러난다.
    """

    english = [path for path in sorted(_DOCS.rglob("*.md")) if not path.name.endswith(".ko.md")]
    assert english
    untranslated = [
        path.relative_to(_DOCS).as_posix()
        for path in english
        if not path.with_name(path.name.removesuffix(".md") + ".ko.md").exists()
    ]
    assert not untranslated, untranslated


@pytest.mark.parametrize(
    "english, korean", _translated_pairs(), ids=lambda p: p.name if isinstance(p, Path) else p
)
def test_a_translation_keeps_every_code_block_byte_identical(english: Path, korean: Path) -> None:
    """명령·코드·JSON은 번역 대상이 아니다.

    산문은 언어마다 다르지만 붙여넣는 것과 돌아온 것은 같아야 한다. 한쪽만
    갱신되면 한 언어의 독자가 재현되지 않는 예시를 받는다.
    """

    assert english.exists(), english.name
    assert _blocks(english) == _blocks(korean), english.name


@pytest.mark.parametrize(
    "english, korean", _translated_pairs(), ids=lambda p: p.name if isinstance(p, Path) else p
)
def test_a_translation_states_the_same_number_of_stated_points(english: Path, korean: Path) -> None:
    """한쪽 언어의 독자가 더 적은 한계를 듣게 되어서는 안 된다.

    산문은 검사하지 않지만 **개수**는 검사한다. 굵게 시작하는 최상위 항목은
    이 트리에서 「진술 하나」의 모양이고, 특히 라이브 장의 「이것이 말해 주지
    못하는 것」에서는 항목 하나가 곧 밝혀 둔 한계 하나다. 실제로 그 절이 영문
    17개·한글 8개로 갈렸고, 코드 블록과 링크만 보는 다른 검사는 전부 통과했다.

    항목을 합치거나 나누는 번역은 이 검사에 걸린다. 그건 의도적이다 — 한계를
    세는 자리에서 개수가 달라지면 그건 표현 선택이 아니라 누락일 가능성이 크다.
    """

    def stated(path: Path) -> int:
        text = re.sub(r"```.*?```", "", path.read_text(encoding="utf-8"), flags=re.S)
        return len(re.findall(r"^- \*\*", text, re.M))

    assert stated(english) == stated(korean), english.name


@pytest.mark.parametrize(
    "english, korean", _translated_pairs(), ids=lambda p: p.name if isinstance(p, Path) else p
)
def test_a_translation_points_at_the_same_documents(english: Path, korean: Path) -> None:
    """번역본이 다른 곳을 가리키면 두 트리의 구조가 갈라진다.

    앵커는 뺀다. 헤딩이 번역되면 슬러그도 번역되므로, 두 언어의 앵커가 같으면
    오히려 한쪽이 자기 문서에 없는 곳을 가리키고 있다는 뜻이다.

    **한국어 문서도 `.md`를 가리킨다. 그게 맞다** — 자세한 근거는
    `test_a_translation_does_not_link_to_the_translated_filename`에 있다.
    """

    def documents(path: Path) -> list[str]:
        return sorted(target.split("#")[0] for target in _links(path) if target.split("#")[0])

    assert documents(english) == documents(korean), english.name


@pytest.mark.parametrize(
    "english, korean", _translated_pairs(), ids=lambda p: p.name if isinstance(p, Path) else p
)
def test_a_translation_keeps_the_same_path_placeholders(english: Path, korean: Path) -> None:
    """`{instrument}` 같은 자리표시자는 번역하지 않는다.

    자리표시자는 독자가 실제 값으로 치환하는 자리다. 한 문서 안에서 어떤 것은
    영문 키로 남고 어떤 것은 번역돼 있으면, 그것이 치환 대상인지 설명인지 가릴
    근거가 사라진다. 실제로 그렇게 갈렸다 — `{exchange}`·`{timeframe}`은 남고
    `{instrument}`만 `{종목}`이 되어, `{종목}-8h-funding_rate`처럼 경로 토큰 하나
    안에서 언어가 섞였다.

    산문이 아니라 **경로와 명령의 조각**을 보므로 인라인 코드 안만 검사한다.
    `--report <이름>`처럼 꺾쇠로 쓴 설명형 자리표시자는 의미를 바꾸지 않으므로
    번역할 수 있고, 여기서 걸리지 않는다.
    """

    def placeholders(path: Path) -> set[str]:
        text = re.sub(r"```.*?```", "", path.read_text(encoding="utf-8"), flags=re.S)
        return {
            name
            for snippet in re.findall(r"`([^`]+)`", text)
            for name in re.findall(r"\{([^}]*)\}", snippet)
        }

    missing = placeholders(english) - placeholders(korean)
    added = placeholders(korean) - placeholders(english)
    assert not (missing or added), (
        f"{korean.name}의 자리표시자가 원문과 다르다. "
        f"원문에만: {sorted(missing)} / 번역본에만: {sorted(added)}"
    )


@pytest.mark.parametrize("korean", [pair[1] for pair in _translated_pairs()], ids=lambda p: p.name)
def test_a_translation_does_not_link_to_the_translated_filename(korean: Path) -> None:
    """한국어 문서는 `.ko.md`가 아니라 `.md`를 가리킨다.

    소스만 보면 이것은 정확히 버그로 읽힌다 — 한국어로 읽다가 눌렀는데 영문으로
    떨어질 것처럼 보인다. 그래서 그 오해가 실제로 두 번 제기됐고, 고쳤다면 멀쩡한
    링크 59개를 깼을 것이다. 이 검사는 그 수정을 막기 위해 있다.

    `mkdocs-static-i18n`을 `docs_structure: suffix`로 쓰면 `/ko/` 아래에 **평행
    트리**가 지어진다. `installation.md`는 `/ko/guide/installation/`으로 렌더되고,
    링크는 상대 경로라 `/ko/` 안에 머문다. `.ko.md`라는 이름은 **빌드 산출물에
    존재하지 않으므로** 그렇게 쓰면 오히려 끊긴다.

    실측 (2026-08-10, `mkdocs build` 산출물의 ko 트리 전체): 본문 내부 링크 59개 중
    영문 트리로 새는 것 0, 대상 없는 것 0. `/ko/guide/index.html`의 「설치와 첫
    실행」은 `<title>설치와 첫 실행 - Ohlryn</title>`으로 간다.

    영문에만 있는 문서를 가리킬 때도 구분이 필요 없다. `fallback_to_default`가
    번역 없는 페이지를 `/ko/` 경로로 영문 내용을 실어 서빙하므로, 링크는 언제나
    `.md` 하나로 통일된다.
    """

    offenders = sorted({target for target in _links(korean) if ".ko.md" in target})
    assert not offenders, (
        f"{korean.name}이(가) 번역본 파일명을 가리킨다: {offenders}. "
        "빌드 산출물에 그 이름은 없다 — `.md`로 두면 ko 트리 안에서 해석된다."
    )


@pytest.mark.parametrize(
    "english, korean", _translated_pairs(), ids=lambda p: p.name if isinstance(p, Path) else p
)
def test_every_link_a_translation_makes_resolves(english: Path, korean: Path) -> None:
    for target in _links(korean):
        resolved = (korean.parent / target.split("#")[0]).resolve()
        if resolved.is_relative_to(_DOCS / "schemas") and resolved.name.endswith(".schema.json"):
            resolved = _DOCS.parent / "ohlryn" / resolved.relative_to(_DOCS)
        assert resolved.exists(), f"{korean.name} -> {target}"


def test_the_navigation_labels_are_translated() -> None:
    """섹션 라벨은 페이지가 아니라 설정에 있어서, 번역본이 데려오지 못한다."""

    navigation = (Path(__file__).parents[1] / "mkdocs.yml").read_text(encoding="utf-8")
    block = navigation.split("nav_translations:", 1)
    assert len(block) == 2, "한국어 로케일에 nav_translations가 없다"

    declared = dict(
        line.strip().split(": ", 1)
        for line in block[1].splitlines()
        if line.startswith("            ") and ": " in line
    )
    sections = re.findall(r"^  - ([A-Z][^:]*):", navigation, re.M)
    sections += re.findall(r"^      - ([A-Z][^:]*):", navigation, re.M)
    for section in sections:
        assert section in declared, section
