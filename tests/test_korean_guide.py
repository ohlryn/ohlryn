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
_DOCS_ROOT = _REPOSITORY / "docs"
_WALKTHROUGH = _REPOSITORY / "examples" / "guide-walkthrough"
# 여정의 순서. 장 하나가 언어마다 파일 하나이고, index가 이 순서를 선언한다.
_CHAPTERS = (
    "market-data",
    "backtesting",
    "account-and-trading",
    "monitoring-and-notifications",
    "installation",
    "configuration",
    "writing-a-strategy",
    "data",
    "reading-results",
    "parameter-schedule",
    "research-to-live",
    "live-trading",
    "deploying",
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
        # Every guide page a chapter may link to, not only the chapters: a
        # reference page such as `project-layout` is linked without being a
        # step of the journey.
        targets = {
            path.name.removesuffix(".ko.md").removesuffix(".md"): path
            for path in _GUIDE_DIR.glob("*.ko.md" if locale == "ko" else "*.md")
            if locale == "ko" or not path.name.endswith(".ko.md")
        }
        headings = {
            f"{name}.md": {
                _anchor(line.lstrip("#").strip())
                for line in path.read_text(encoding="utf-8").splitlines()
                if line.startswith("#")
            }
            for name, path in targets.items()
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
    assert "uv sync\n" in data
    assert "python -m pip install -e ." in data
    assert "--extra download" not in data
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
    from ohlryn.backtest.artifact_records import decode_records_parquet

    expected = _WALKTHROUGH / "expected"
    manifest = json.loads((expected / "manifest.json").read_bytes())
    published = decode_records_parquet(
        (expected / "data" / "trades.parquet").read_bytes(),
        row_count=manifest["datasets"]["trades"]["row_count"],
        label="trades",
    )[0]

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
    # Page metadata controls navigation but is not rendered chapter content.
    body = re.sub(r"\A---\n.*?\n---\n", "", body, flags=re.S).lstrip()

    assert body.startswith("# "), f"{name} ({locale})"
    assert "\n# " not in body, f"{name} ({locale}): 한 파일에 최상위 제목은 하나다"


def _refuse(
    tmp_path: Path,
    mutate,
    *,
    strategy_source: str | None = None,
    drop_candles: bool = False,
) -> str:
    """Run a mutated copy of the walkthrough and answer with what it printed."""

    import shutil

    from ohlryn.cli import main

    root = tmp_path / "example"
    shutil.copytree(_WALKTHROUGH, root, ignore=shutil.ignore_patterns("expected"))
    if drop_candles:
        for candle in (root / "data").rglob("*.feather"):
            candle.unlink()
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
        main(
            [
                "backtest",
                "--config",
                str(config),
                "--output",
                str(tmp_path / "runs"),
                "--data",
                str(root / "data"),
            ]
        )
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

    async def apply_filters(self, *args, **kwargs):
        return None
"""


def _drop_cost_model(document: dict) -> None:
    document.pop("cost_model")


def _state_a_run_wide_calendar(document: dict) -> None:
    document["calendar"] = "always_open"


def _cash_margin(document: dict) -> None:
    document["account"]["margin"]["policy"] = "cash"


def _declare_a_format(document: dict) -> None:
    document["data"]["format"] = "feather"


def _misspell_a_parameter(document: dict) -> None:
    document["strategies"][0]["strategy_params"] = {"fast_ma": 10}


def _schedule_an_uncontracted_parameter(document: dict) -> None:
    document["strategies"][0]["parameter_schedule"][1]["params"] = {"can_short": True}


def _ask_for_cash_liquidation(document: dict) -> None:
    """cash 마진을 나머지 정책과 정합하게 진술한다.

    레버리지만 낮추면 다른 검사에 먼저 걸려 이 거부에 도달하지 못한다.
    """

    document["account"]["margin"] = {
        "policy": "cash",
        "max_leverage": 1,
        "short_enabled": False,
    }
    document["liquidation_policy"] = {"maintenance_margin_rate": 0}
    document["mark_policy"] = {"policy": "position_worst"}


def _declare_an_unknown_field(document: dict) -> None:
    document["max_open_trades"] = 3


def _use_an_unsupported_callback(document: dict) -> None:
    for strategy in document["strategies"]:
        strategy["class_name"] = "OrdersStrategy"
        strategy.pop("strategy_params", None)
        strategy.pop("parameter_schedule", None)


@pytest.mark.parametrize(
    "mutate, quoted",
    [
        (_drop_cost_model, "profile requires cost_model"),
        (
            _state_a_run_wide_calendar,
            "calendar is stated by each strategy, not by the run",
        ),
        (
            _cash_margin,
            "cash margin rejects max_leverage greater than 1",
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
            _ask_for_cash_liquidation,
            "this runtime resolves no cash-account liquidation; state cross or isolated margin",
        ),
        (
            _declare_an_unknown_field,
            "unknown top-level field: max_open_trades",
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
    quoted = "Capability 'strategy.filters' is unsupported; execution cannot continue"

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
                "--data",
                str(root / "data"),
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
                "--data",
                str(_WALKTHROUGH / "data"),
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


def test_every_command_the_guide_shows_is_one_the_cli_accepts() -> None:
    """가이드가 보여주는 명령과 플래그가 실제 CLI에 있어야 한다.

    실행 출력은 `test_the_guide_shows_the_output_the_run_actually_prints`가
    지킨다. 그런데 출력 블록이 없는 명령 -- `doctor --config`, `download` -- 은
    아무것도 지키지 않는다. 서브커맨드 이름이나 플래그가 바뀌면 가이드는
    붙여넣어도 안 도는 명령을 계속 보여준다.

    파서에서 실제 표면을 읽어 대조하므로, 규칙을 옮겨 적지 않는다.
    """

    import shlex

    from ohlryn.cli import build_parser

    def surface(parser, prefix: tuple[str, ...] = ()) -> dict[tuple[str, ...], set[str]]:
        """Every command path this parser accepts, and the flags it takes there.

        Walked rather than listed, because `ohlryn live doctor` is a command one
        level deeper than `ohlryn backtest` and a check that only knew the first
        level would read `--config` as a flag of `live`.
        """

        options = {
            option
            for action in parser._actions
            for option in action.option_strings
            if option.startswith("--")
        }
        accepted = {prefix: options} if prefix else {}
        for action in parser._actions:
            choices = getattr(action, "choices", None)
            if not isinstance(choices, dict):
                continue
            for name, child in choices.items():
                accepted.update(surface(child, (*prefix, name)))
        return accepted

    accepted = surface(build_parser())
    assert ("live", "doctor") in accepted, "the parser walk missed a nested command"

    fence = re.compile(r"```(?:bash|console|shell)?\n(.*?)```", re.S)
    checked = 0
    for page in sorted(_DOCS_ROOT.rglob("*.md")):
        for block in fence.findall(page.read_text(encoding="utf-8")):
            for line in block.replace("\\\n", " ").splitlines():
                line = line.strip()
                if not line.startswith("ohlryn "):
                    continue
                try:
                    tokens = shlex.split(line)
                except ValueError:
                    continue
                if len(tokens) < 2 or tokens[1].startswith("-"):
                    continue
                path = tuple(token for token in tokens[1:] if not token.startswith("-"))
                while path and path not in accepted:
                    path = path[:-1]
                assert path, f"{page.name}: `{line}`은 없는 서브커맨드다"
                used = {token for token in tokens if token.startswith("--")}
                unknown = used - accepted[path] - {"--help"}
                assert not unknown, (
                    f"{page.name}: `ohlryn {' '.join(path)}`이 받지 않는 플래그 {sorted(unknown)}"
                )
                checked += 1

    assert checked, "가이드에서 ohlryn 명령을 하나도 찾지 못했다"


def test_the_missing_candle_refusal_the_guide_quotes_is_the_real_one(
    guide: str, tmp_path: Path
) -> None:
    """캔들 파일이 없을 때의 거부 문구가 실제로 나오는 것이어야 한다.

    이 거부는 앞에 진단 로그 두 줄이 먼저 붙는다. 그래서 「stderr 첫 줄이
    거부다」를 가정한 검사로는 잡히지 않고, 실제로 그 상황을 만들어 마지막
    줄을 봐야 한다.
    """

    quoted = "no candle file was found for this run, so its window cannot be read"

    assert quoted in guide

    def unchanged(document: dict) -> None:
        """설정은 그대로 둔다. 사라지는 것은 캔들 파일뿐이다."""

    printed = _refuse(tmp_path, unchanged, drop_candles=True)

    assert quoted in printed
    assert "Traceback" not in printed


def test_every_strategy_callback_the_guide_names_is_one_that_exists() -> None:
    """가이드가 이름 댄 전략 콜백이 `IStrategy`에 실제로 있어야 한다.

    콜백 이름이 바뀌거나 사라지면 가이드는 아무도 부르지 않는 메서드를 쓰라고
    계속 가르친다. 전략을 쓰는 장에서 그것보다 나쁜 오류는 없다 — 독자가 쓴
    코드가 조용히 호출되지 않는다.

    표면을 `IStrategy`에서 직접 읽으므로 규칙을 옮겨 적지 않는다.
    """

    from ohlryn.strategy import IStrategy

    surface = {name for name in dir(IStrategy) if not name.startswith("_")}
    prefixes = ("calculate_", "custom_", "adjust_", "grid_", "bot_", "confirm_", "rank_")

    # 가이드는 콜백을 인라인 백틱이 아니라 **예제 코드 안에서** 보여준다. 독자가
    # 베껴 쓰는 것이 그쪽이므로 검사도 그쪽을 본다.
    named = set()
    for locale in ("en", "ko"):
        page = _pages(locale).get("writing-a-strategy", "")
        for block in re.findall(r"```(?:python)?\n(.*?)```", page, re.S):
            named |= {
                name
                for name in re.findall(r"\b([a-z_][a-z0-9_]*)\b", block)
                if name.startswith(prefixes)
            }
        named |= {
            name for name in re.findall(r"`([a-z_][a-z0-9_]*)`", page) if name.startswith(prefixes)
        }

    assert named, "가이드에서 콜백 이름을 하나도 찾지 못했다"
    missing = sorted(named - surface)
    assert not missing, f"IStrategy에 없는 콜백을 가이드가 가르친다: {missing}"


def test_the_advanced_chapter_names_exactly_the_policy_values_the_schema_allows() -> None:
    """심화 장이 나열한 정책 값이 스키마의 enum과 정확히 같아야 한다.

    양방향으로 본다. **스키마에 있는데 문서에 없으면** 독자는 쓸 수 있는 값을
    모른 채로 남고, **문서에 있는데 스키마에 없으면** 거부당할 설정을 쓰라고
    가르친다. 어느 쪽도 나열의 실패다.

    값 목록을 옮겨 적지 않고 스키마의 enum에서 읽는다. 처음에 하드코딩한
    목록으로 짰더니 이름이 바뀐 값을 **그냥 건너뛰어** 검사가 공허했다.
    """

    import json

    schema = json.loads(
        (_REPOSITORY / "ohlryn" / "schemas" / "backtest" / "v1" / "common.schema.json").read_text(
            encoding="utf-8"
        )
    )
    marks = set(schema["$defs"]["markPolicyName"]["enum"])
    margins = set(schema["$defs"]["margin"]["properties"]["policy"]["enum"])

    for locale in ("en", "ko"):
        advanced = _pages(locale).get("advanced", "")
        assert advanced, f"{locale} 심화 장이 없다"
        quoted = set(re.findall(r"`([a-z_][a-z0-9_]*)`", advanced))

        missing = sorted(marks - quoted)
        assert not missing, (
            f"{locale}: 스키마가 받는 마크 정책인데 심화 장이 나열하지 않는다: {missing}"
        )

        # 마크 정책처럼 보이는 이름을 문서가 지어내지 않았는가.
        invented = sorted(
            name
            for name in quoted
            if name.startswith("position_") or name.endswith("_netting")
            if name not in marks
        )
        assert not invented, f"{locale}: 스키마에 없는 마크 정책을 심화 장이 이름 댄다: {invented}"

        stated = sorted(name for name in margins if name in quoted)
        assert stated, f"{locale}: 심화 장이 마진 정책을 하나도 이름 대지 않는다"


def test_the_config_the_guide_shows_is_one_the_loader_accepts() -> None:
    """가이드가 보여주는 설정이 실제 로더를 통과해야 한다.

    설정 표면은 이 레포에서 가장 자주 좁아진 축이다. `report` 필드가 사라졌고,
    `fixed_rate` funding이 사라졌고, 필수 필드 여럿이 선택으로 바뀌었다. 그때마다
    가이드가 따라오지 않으면 독자는 **거부당하는 설정을 베껴 쓴다.**

    문자열을 뒤지는 대신 `load_backtest_spec`에 그대로 먹인다. 스키마가 좁아지면
    이 검사가 먼저 깨진다.
    """

    from ohlryn.config import load_backtest_spec

    checked = 0
    for locale in ("en", "ko"):
        page = _pages(locale).get("configuration", "")
        assert page, f"{locale} 설정 장이 없다"
        for block in re.findall(r"```jsonc\n(.*?)```", page, re.S):
            # `account`와 `strategies`가 함께 없는 것은 한 절을 떼어 보여주는 조각이다.
            if '"account"' not in block or '"strategies"' not in block:
                continue
            load_backtest_spec(block)
            checked += 1

    assert checked, "가이드에서 완결된 설정 예제를 찾지 못했다"
