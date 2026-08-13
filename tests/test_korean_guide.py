"""The journey guide is held to the runs it quotes, in every language it has.

A guide is worth having only while its examples reproduce. Every number and
every path in it comes from a committed example, so the cheapest way to keep it
honest is to read those back out of the artifact and compare. The two language
trees are checked against each other on the parts that are not translated --
the commands and the output they produced.

What this cannot check -- prose, ordering, whether an explanation is any good --
is what review is for.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

_REPOSITORY = Path(__file__).parents[1]
_GUIDE_DIR = _REPOSITORY / "docs" / "guide"
_WALKTHROUGH = _REPOSITORY / "examples" / "guide-walkthrough"
# 여정의 순서. 장 하나가 언어마다 파일 하나이고, index가 이 순서를 선언한다.
_CHAPTERS = (
    "installation",
    "configuration",
    "writing-a-strategy",
    "data",
    "reading-results",
    "parameter-schedule",
    "troubleshooting",
    "advanced",
)
_PAGES = ("index", *_CHAPTERS)


def _page(name: str, locale: str = "ko") -> Path:
    return _GUIDE_DIR / (f"{name}.{locale}.md" if locale != "en" else f"{name}.md")


def _pages(locale: str = "ko") -> dict[str, str]:
    return {
        name: _page(name, locale).read_text(encoding="utf-8")
        for name in _PAGES
        if _page(name, locale).exists()
    }


@pytest.fixture(scope="module")
def guide() -> str:
    """한국어 가이드 전문. 한 장에만 있으면 되는 진술은 이 위에서 확인한다."""

    pages = _pages("ko")
    return "\n".join(pages[name] for name in _PAGES if name in pages)


@pytest.mark.parametrize("locale", ["ko", "en"])
def test_every_chapter_exists_in_both_languages(locale: str) -> None:
    """언어를 바꾸면 같은 항목이 그 언어로 보여야 한다.

    한쪽에만 있는 장은 언어를 바꾸는 순간 사라지거나 다른 언어로 뜬다.
    """

    for name in _PAGES:
        assert _page(name, locale).exists(), f"{name} ({locale})"


@pytest.mark.parametrize("name", _PAGES)
def test_both_languages_carry_the_same_commands_and_output(name: str) -> None:
    """명령과 출력은 번역 대상이 아니다.

    산문은 언어마다 다르지만 붙여넣는 것과 돌아온 것은 같아야 한다. 한쪽만
    갱신되면 한 언어의 독자가 재현되지 않는 예시를 받는다.
    """

    blocks = {
        locale: re.findall(r"```[a-z]*\n(.*?)```", _page(name, locale).read_text("utf-8"), re.S)
        for locale in ("ko", "en")
    }

    assert blocks["ko"] == blocks["en"], name


def test_the_index_points_at_every_chapter() -> None:
    """index가 선언한 여정이 실제로 존재한다."""
    for locale in ("ko", "en"):
        index = _page("index", locale).read_text(encoding="utf-8")
        for chapter in _CHAPTERS:
            assert f"{chapter}.md" in index, f"{chapter} ({locale})"


def test_no_chapter_is_left_out_of_the_site_navigation() -> None:
    """nav에 없는 장은 사이트에서 도달할 수 없다."""
    navigation = (_REPOSITORY / "mkdocs.yml").read_text(encoding="utf-8")

    for name in _PAGES:
        assert f"guide/{name}.md" in navigation, name


def test_every_link_the_guide_makes_resolves() -> None:
    """계약 문서를 링크한다는 것은 그 링크가 살아 있다는 뜻이다."""
    checked = 0
    for locale in ("ko", "en"):
        for name, body in _pages(locale).items():
            for target in re.findall(r"\]\(([^)#][^)]*)\)", body):
                if target.startswith(("http://", "https://")):
                    continue
                resolved = (_GUIDE_DIR / target.split("#")[0]).resolve()
                assert resolved.exists(), f"{name} ({locale}) -> {target}"
                checked += 1

    assert checked


def test_every_anchor_the_guide_links_to_is_a_heading_that_page_has() -> None:
    """앵커 링크가 대상 문서의 헤딩을 실제로 가리켜야 한다.

    `mkdocs.yml`이 지정한 unicode-aware slugify를 그대로 불러 대조하므로,
    한글 앵커도 규칙을 옮겨 적지 않고 렌더링되는 값으로 검사한다.
    """

    for locale in ("ko", "en"):
        pages = _pages(locale)
        headings = {
            f"{name}.md": {
                _anchor(line.lstrip("#").strip())
                for line in body.splitlines()
                if line.startswith("#")
            }
            for name, body in pages.items()
        }
        for name, body in pages.items():
            for target in re.findall(r"\]\(([^)]*#[^)]+)\)", body):
                if target.startswith(("http://", "https://")):
                    continue
                page, _, anchor = target.partition("#")
                owner = page or f"{name}.md"
                assert owner in headings, f"{name} ({locale}) -> {target}"
                assert anchor in headings[owner], f"{name} ({locale}) -> {target}"


def _anchor(heading: str) -> str:
    """Slugify a heading exactly as the built site does.

    Reimplementing the rules here is what let a broken link pass: an em dash
    leaves two spaces behind and the site turns each into a hyphen, which a
    hand-rolled slug that collapses whitespace never produces.
    """

    from pymdownx.slugs import slugify

    return slugify(case="lower")(heading, "-")


def test_every_example_path_the_guide_names_exists(guide: str) -> None:
    """4절이 서술하는 파일 배치는 커밋된 예제 그 자체다."""
    for relative in (
        "config.jsonc",
        "make_data.py",
        "workspace/strategies/crossover.py",
        "data/demo-venue/DEMO_USDT-1d.feather",
        "data/demo-venue/futures/DEMOPERP_USDT_USDT-1d-futures.feather",
        "data/demo-venue/futures/DEMOPERP_USDT_USDT-1d-oi.feather",
        "data/demo-venue/futures/DEMOPERP_USDT_USDT-8h-funding_rate.feather",
    ):
        assert (_WALKTHROUGH / relative).exists(), relative
        assert relative.rsplit("/", 1)[-1] in guide, relative


def test_the_guide_walks_one_example_end_to_end(guide: str) -> None:
    """여정 문서는 예제를 갈아타지 않는다.

    1절에서 돌린 런과 5절에서 읽는 결과가 다른 예제이면, 독자는 절이 바뀔
    때마다 종목·config·수치를 다시 익혀야 한다. 손으로 검산할 수 있는 작은
    fixture를 곁들이는 것은 사용자 필요가 아니라 저자 취향이었다.
    """

    assert "examples/guide-walkthrough/config.jsonc" in guide
    # 최소 fixture는 레포에 남지만 이 문서의 소재는 아니다.
    for locale in ("ko", "en"):
        for name, body in _pages(locale).items():
            assert "engine-backtest/config.jsonc" not in body, f"{name} ({locale})"


def test_the_install_step_matches_where_the_package_actually_is(guide: str) -> None:
    """설치 안내가 실제로 되는 것을 말해야 한다.

    이 패키지는 인덱스에 없고 레포는 private이다. clone 경로는 SSH여야 하며
    checkout은 lock으로 동기화한다. 자기 프로젝트에 직접 설치하는 경로도
    같은 이유로 SSH URL을 사용한다.
    """

    installation = _pages("ko")["installation"]
    data = _pages("ko")["data"]

    assert "git clone git@github.com:ohlryn/ohlryn.git" in installation
    assert "uv sync" in installation
    assert "source .venv/bin/activate" in installation
    assert "uv pip install git+ssh://git@github.com/ohlryn/ohlryn" in installation
    assert "ohlryn doctor\n```\n\n```\nOhlryn" in installation
    assert "uv sync --extra download" in data
    assert "python -m pip install -e '.[download]'" in data
    assert re.search(r"pip install ['\"]?ohlryn", guide) is None


def test_the_metric_set_list_is_the_registered_one(guide: str) -> None:
    """`ohlryn report --list` 출력을 옮겨 적었으므로, 등록분과 같아야 한다."""
    from ohlryn.backtest import REPORT_DEFINITIONS

    block = guide.split("ohlryn report --list")[1]
    listed = block.split("```")[2].split()

    assert listed == list(REPORT_DEFINITIONS.definition_ids())


def test_the_quoted_metrics_are_what_the_committed_run_reports(guide: str) -> None:
    """5절이 인용한 수치는 커밋된 아티팩트에서 다시 읽어 나온 값이다."""
    from ohlryn.backtest import REPORT_DEFINITIONS, ArtifactReader

    report = REPORT_DEFINITIONS.build(
        "generic-summary", ArtifactReader().read(_WALKTHROUGH / "expected")
    )

    for name in ("roi", "mtm_mdd", "trade_count", "cost_total"):
        quoted = re.search(
            rf'"{name}": \{{"reason": null, "state": "present", '
            rf'"unit": "[a-z_]+", "value": (-?[\d.]+)\}}',
            guide,
        )
        assert quoted is not None, name
        assert float(quoted.group(1)) == pytest.approx(
            float(report.metrics[name].value), abs=1e-10
        ), name


def test_the_quoted_trade_record_is_the_committed_one(guide: str) -> None:
    """거래 레코드는 지어낸 모양이 아니라 발행된 첫 행이다."""
    first_line = (
        (_WALKTHROUGH / "expected" / "data" / "trades.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()[0]
    )
    published = json.loads(first_line)

    quoted = json.loads(
        guide.split('"trade_id": "walkthrough:trade:00000000"')[0].rsplit("```json", 1)[1]
        + '"trade_id": "walkthrough:trade:00000000"\n}'
    )

    assert quoted == published


def test_the_guide_states_the_run_identity_its_numbers_came_from(guide: str) -> None:
    """다른 run id로 돈 아티팩트를 인용하면 재현이 안 된다."""
    manifest = json.loads((_WALKTHROUGH / "expected" / "manifest.json").read_text(encoding="utf-8"))

    assert manifest["run_id"] == "walkthrough"
    assert f'"run_id": "{manifest["run_id"]}"' in guide


@pytest.mark.parametrize("name", _PAGES)
@pytest.mark.parametrize("locale", ["ko", "en"])
def test_every_chapter_leads_with_its_own_title(name: str, locale: str) -> None:
    """장 하나가 파일 하나다. 제목이 없으면 사이트에서 이름이 파일명이 된다."""

    body = _page(name, locale).read_text(encoding="utf-8")

    assert body.startswith("# "), f"{name} ({locale})"
    assert "\n# " not in body, f"{name} ({locale}): 한 파일에 최상위 제목은 하나다"


def _refuse(tmp_path: Path, mutate, *, strategy_source: str | None = None) -> str:
    """Run a mutated copy of the walkthrough and answer with what it printed."""

    import shutil

    from ohlryn.cli import main

    root = tmp_path / "example"
    shutil.copytree(_WALKTHROUGH, root, ignore=shutil.ignore_patterns("expected"))
    if strategy_source is not None:
        (root / "workspace" / "strategies" / "extra.py").write_text(
            strategy_source, encoding="utf-8"
        )

    from ohlryn.config import parse_jsonc

    document = json.loads(
        json.dumps(parse_jsonc((_WALKTHROUGH / "config.jsonc").read_text("utf-8")))
    )
    mutate(document)
    config = root / "config.json"
    config.write_text(json.dumps(document), encoding="utf-8")

    import contextlib
    import io

    captured = io.StringIO()
    with contextlib.redirect_stderr(captured), contextlib.redirect_stdout(io.StringIO()):
        main(["backtest", "--config", str(config), "--output", str(tmp_path / "runs")])
    return captured.getvalue()


_UNSUPPORTED_CALLBACK_STRATEGY = """
from ohlryn.strategy import IStrategy


class OrdersStrategy(IStrategy):
    can_short = False

    async def calculate_indicators(self, pair, dataframe):
        return dataframe.copy()

    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["enter_long"] = 0
        return rows

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = 0
        return rows

    async def get_entry_order(self, *args, **kwargs):
        return None
"""


def _drop_calendar(document: dict) -> None:
    document.pop("calendar")


def _cash_margin(document: dict) -> None:
    document["account"]["margin"]["policy"] = "cash"


def _declare_a_format(document: dict) -> None:
    document["data"]["format"] = "feather"


def _misspell_a_parameter(document: dict) -> None:
    document["strategies"][0]["strategy_params"] = {"fast_ma": 10}


def _schedule_an_uncontracted_parameter(document: dict) -> None:
    document["strategies"][0]["parameter_schedule"][1]["params"] = {"can_short": True}


def _use_an_unsupported_callback(document: dict) -> None:
    for strategy in document["strategies"]:
        strategy["class_name"] = "OrdersStrategy"
        strategy.pop("strategy_params", None)
        strategy.pop("parameter_schedule", None)


@pytest.mark.parametrize(
    "mutate, quoted",
    [
        (_drop_calendar, "profile requires calendar"),
        (
            _cash_margin,
            "cash margin rejects leverage greater than 1",
        ),
        (
            _declare_a_format,
            "this runtime does not read data field 'format'; remove it rather than leave it unread",
        ),
        (
            _misspell_a_parameter,
            "sets fast_ma, which CrossoverStrategy does not declare",
        ),
        (
            _schedule_an_uncontracted_parameter,
            "schedules can_short,\nwhich CrossoverStrategy does not declare a "
            "scheduling contract for",
        ),
    ],
)
def test_the_refusals_the_guide_quotes_are_the_ones_a_run_produces(
    guide: str, tmp_path: Path, mutate, quoted: str
) -> None:
    """7절이 인용한 문구는 실제로 그 상황을 만들었을 때 나오는 문구여야 한다.

    거부 메시지를 고치면서 가이드를 두고 가면, 사용자는 문서에 없는 문장을
    받아들고 자기가 다른 문제를 만난 줄 안다. 그래서 소스를 문자열로 뒤지는
    대신 실제로 거부를 일으켜 대조한다.
    """

    assert quoted in guide, quoted

    printed = _refuse(tmp_path, mutate)

    assert printed.startswith("backtest error: ")
    assert "Traceback" not in printed
    assert quoted.replace("\n", " ") in " ".join(printed.split())


def test_the_capability_refusal_the_guide_quotes_is_the_real_one(
    guide: str, tmp_path: Path
) -> None:
    quoted = "Capability 'strategy.callback.orders' is unsupported; execution cannot continue"

    assert quoted in guide

    printed = _refuse(
        tmp_path, _use_an_unsupported_callback, strategy_source=_UNSUPPORTED_CALLBACK_STRATEGY
    )

    assert quoted in printed
    assert "Traceback" not in printed


def test_the_missing_series_refusal_the_guide_quotes_is_the_real_one(
    guide: str, tmp_path: Path
) -> None:
    """4절의 "빈 프레임이 아니라 거부" 주장은 실행으로만 확인된다."""

    import shutil

    from ohlryn.cli import main

    assert "was asked for and this run has\nno file for it" in guide

    root = tmp_path / "example"
    shutil.copytree(_WALKTHROUGH, root, ignore=shutil.ignore_patterns("expected"))
    (root / "data" / "demo-venue" / "futures" / "DEMOPERP_USDT_USDT-1d-oi.feather").unlink()

    import contextlib
    import io

    captured = io.StringIO()
    with contextlib.redirect_stderr(captured), contextlib.redirect_stdout(io.StringIO()):
        exit_code = main(
            [
                "backtest",
                "--config",
                str(root / "config.jsonc"),
                "--output",
                str(tmp_path / "runs"),
            ]
        )

    assert exit_code == 2
    printed = captured.getvalue()
    assert "oi series for DEMOPERP/USDT:USDT 1d was asked for" in printed
    assert "no file for it" in printed
    assert "Traceback" not in printed


def test_the_clamp_message_the_guide_quotes_is_the_real_one(guide: str, tmp_path: Path) -> None:
    """7절은 자본 부족이 실패가 아니라 축소라고 주장한다. 그 문구도 실물이다."""

    quoted = "stake reduced to the strategy's"

    assert quoted in guide

    printed = _refuse(tmp_path, lambda document: document["account"].update(initial_cash=50))

    assert quoted in printed


def test_the_guide_shows_the_output_the_run_actually_prints(tmp_path, capsys) -> None:
    """가이드에 붙은 실행 출력이 지금 코드가 내는 것과 같아야 한다.

    이 검사가 없는 동안 실제로 어긋났다. 리포트 렌더러가 월별 격자 라벨을
    한국어에서 영문·숫자로 바꿨는데(`월간 수익률`→`Monthly Returns`,
    `총합`→`Total`, `2026년`→`2026`, 구분선 125→124자) 문서의 그 여섯 줄만
    따라오지 않았다. 수치는 사람이 챙겼고 라벨은 놓쳤다 — 둘 다 사람에게
    맡겨져 있었기 때문이다.

    「모든 실행 예시는 실제로 돌려본 것」이라는 규율은 **작성 시점에만**
    지켜졌다. 그 뒤 코드가 움직이면 문서는 조용히 거짓이 된다. 그래서 규율을
    사람이 아니라 이 검사가 소유한다.
    """

    from ohlryn.cli import main as cli_main

    assert (
        cli_main(
            [
                "backtest",
                "--config",
                str(_WALKTHROUGH / "config.jsonc"),
                "--output",
                str(tmp_path),
                "--run-id",
                "walkthrough",
                "--created-at",
                "2026-07-01T00:00:00Z",
            ]
        )
        == 0
    )
    printed = capsys.readouterr().out

    # 아티팩트 경로만 실행 위치에 따라 달라진다. 나머지는 전부 같아야 한다.
    def comparable(text: str) -> list[str]:
        return [line for line in text.strip().splitlines() if not line.startswith("artifact:")]

    for name in ("installation.md", "installation.ko.md"):
        page = (_GUIDE_DIR / name).read_text(encoding="utf-8")
        block = re.search(r"```\nrun_id: walkthrough\n(.*?)\n```", page, re.S)
        assert block, f"{name}에 실행 출력 블록이 없다"
        documented = comparable("run_id: walkthrough\n" + block.group(1))
        assert documented == comparable(printed), (
            f"{name}의 출력 블록이 실제 실행과 다르다. 코드가 움직였으면 블록을 다시 붙여넣어라."
        )
