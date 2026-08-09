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

    english = [
        path
        for path in sorted(_DOCS.rglob("*.md"))
        if not path.name.endswith(".ko.md")
    ]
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
def test_a_translation_keeps_every_code_block_byte_identical(
    english: Path, korean: Path
) -> None:
    """명령·코드·JSON은 번역 대상이 아니다.

    산문은 언어마다 다르지만 붙여넣는 것과 돌아온 것은 같아야 한다. 한쪽만
    갱신되면 한 언어의 독자가 재현되지 않는 예시를 받는다.
    """

    assert english.exists(), english.name
    assert _blocks(english) == _blocks(korean), english.name


@pytest.mark.parametrize(
    "english, korean", _translated_pairs(), ids=lambda p: p.name if isinstance(p, Path) else p
)
def test_a_translation_points_at_the_same_documents(english: Path, korean: Path) -> None:
    """번역본이 다른 곳을 가리키면 두 트리의 구조가 갈라진다.

    앵커는 뺀다. 헤딩이 번역되면 슬러그도 번역되므로, 두 언어의 앵커가 같으면
    오히려 한쪽이 자기 문서에 없는 곳을 가리키고 있다는 뜻이다.
    """

    def documents(path: Path) -> list[str]:
        return sorted(target.split("#")[0] for target in _links(path) if target.split("#")[0])

    assert documents(english) == documents(korean), english.name


@pytest.mark.parametrize(
    "english, korean", _translated_pairs(), ids=lambda p: p.name if isinstance(p, Path) else p
)
def test_every_link_a_translation_makes_resolves(english: Path, korean: Path) -> None:
    for target in _links(korean):
        resolved = (korean.parent / target.split("#")[0]).resolve()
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
