"""Public entry-point documentation must preserve private extension boundaries."""

import json
import re
import tomllib
from pathlib import Path


def test_public_strategy_examples_use_the_engine_owned_working_frame():
    repository = Path(__file__).parents[1]
    examples = (
        repository / "examples" / "sample-run" / "workspace" / "strategies" / "example.py",
        repository / "examples" / "engine-backtest" / "workspace" / "strategies" / "example.py",
        repository / "examples" / "guide-walkthrough" / "workspace" / "strategies" / "crossover.py",
    )
    for example in examples:
        assert "dataframe.copy(" not in example.read_text(encoding="utf-8")

    english = (repository / "docs" / "guide" / "writing-a-strategy.md").read_text(encoding="utf-8")
    korean = (repository / "docs" / "guide" / "writing-a-strategy.ko.md").read_text(
        encoding="utf-8"
    )
    english = " ".join(english.split())
    korean = " ".join(korean.split())
    assert "one pandas Copy-on-Write working frame" in english
    assert "You do not need a defensive `dataframe.copy()`" in english
    assert "Copy-on-Write 작업용 DataFrame 하나" in korean
    assert "방어적으로 `dataframe.copy()`를 할 필요는 없습니다" in korean


def _dependencies(manifest: dict) -> dict:
    tables = [manifest]
    tables.extend(manifest.get("target", {}).values())
    return {
        name: spec
        for table in tables
        for kind in ("dependencies", "dev-dependencies", "build-dependencies")
        for name, spec in table.get(kind, {}).items()
    }


def test_public_entry_docs_keep_rust_strategies_private():
    """README의 Not Included가 이 경계의 유일한 소유자다.

    `crates/`에는 범용 캔들 루프 crate와, 그것을 설치된 provider로 잇는 공통
    라이브러리만 있다. Rust 전략은 전략 저장소의 것이다. 엔진 crate는 binding도
    다른 crate도 끌어오지 않고, provider crate는 PyO3를 `python` feature 뒤에만
    두며 스스로 확장 모듈(cdylib)이 되지 않는다 -- 확장은 `ohlryn provider build`가
    전략 crate마다 만든다. 어느 쪽이든 전략 catalog(`STRATEGIES`)를 선언하면 전략이
    이 트리에 들어왔다는 신호다.
    """

    repository = Path(__file__).parents[1]
    readme = (repository / "README.md").read_text(encoding="utf-8")

    crates = repository / "crates"
    assert sorted(path.name for path in crates.iterdir()) == ["ohlryn-engine", "ohlryn-provider"]
    engine = crates / "ohlryn-engine"
    manifests = sorted(path.relative_to(engine).as_posix() for path in engine.rglob("Cargo.toml"))
    assert manifests == ["Cargo.toml"], manifests
    manifest = tomllib.loads((engine / "Cargo.toml").read_text("utf-8"))
    dependencies = _dependencies(manifest)
    assert not [name for name in dependencies if "pyo3" in name], dependencies
    assert not [
        name
        for name, spec in dependencies.items()
        if isinstance(spec, dict) and ("path" in spec or "git" in spec)
    ], dependencies
    # A Python extension is a cdylib exporting a module, whatever links it.
    assert "cdylib" not in manifest.get("lib", {}).get("crate-type", [])
    sources = [path.read_text("utf-8") for path in engine.rglob("*.rs")]
    assert not [source for source in sources if "pymodule" in source]

    provider = tomllib.loads((crates / "ohlryn-provider" / "Cargo.toml").read_text("utf-8"))
    pyo3 = _dependencies(provider)["pyo3"]
    assert pyo3.get("optional") is True, pyo3
    assert provider["features"]["python"] == ["dep:pyo3"]
    assert "default" not in provider["features"]
    assert "cdylib" not in provider.get("lib", {}).get("crate-type", [])
    for crate in crates.iterdir():
        for source in crate.rglob("*.rs"):
            declared = re.search(
                r"^\s*(pub\s+)?(const|static)\s+STRATEGIES\b", source.read_text("utf-8"), re.M
            )
            assert declared is None, source

    assert "Rust acceleration crates" not in readme
    assert "Rust strategies; a strategy project keeps its own" in " ".join(readme.split())


def test_public_docs_define_the_read_only_allocation_kernel_boundary():
    repository = Path(__file__).parents[1]
    index = " ".join((repository / "docs" / "index.md").read_text(encoding="utf-8").split())
    contract = " ".join(
        (repository / "docs" / "allocation-kernel.md").read_text(encoding="utf-8").split()
    )

    assert "allocation-kernel.md" in index
    for statement in (
        "IAllocationStrategy.compute_weights(context)",
        "ordinary Python class",
        "latest completed business month-end",
        "never exposes later rows",
        "capital_utilization_pct",
        "absolute percentage-point band",
        "sell intents before buy intents",
        "cannot submit an order",
        "not an execution idempotency key",
        "KIS transport",
    ):
        assert statement in contract


def test_public_docs_separate_the_allocation_loop_from_the_read_only_kernel():
    """루프가 커널 안으로 돌아오지 않았다는 것까지 문서로 고정한다.

    `ohlryn.allocation`은 스스로를 read-only kernel로 선언한다. 상태를 갖고
    시간을 걷는 리밸런싱 루프가 그 패키지로 들어오면 그 선언이 깨지므로,
    경계를 두 문서가 서로 가리키는 형태로 남긴다.
    """

    repository = Path(__file__).parents[1]
    index = " ".join((repository / "docs" / "index.md").read_text(encoding="utf-8").split())
    kernel = " ".join(
        (repository / "docs" / "allocation-kernel.md").read_text(encoding="utf-8").split()
    )
    loop = " ".join(
        (repository / "docs" / "allocation-backtest.md").read_text(encoding="utf-8").split()
    )

    assert "allocation-backtest.md" in index
    assert "allocation-backtest.md" in kernel
    assert not (repository / "ohlryn" / "allocation" / "engine.py").exists()
    for statement in (
        "stateful half",
        "last session the calendar has for the month",
        "snaps forward to the next one",
        "without shortening the history",
        "less information than the fill",
        "pays neither, because it does not trade",
        "dropped rather than filled at an invented price",
        "absence rather than a defect",
        "does not continue on a negative account",
        "Live order submission is outside it too",
        "The loop has no risk rule of its own",
    ):
        assert statement in loop, statement


def test_public_docs_describe_the_supported_loader_without_overclaiming_engine_support():
    repository = Path(__file__).parents[1]
    readme = " ".join((repository / "README.md").read_text(encoding="utf-8").split())
    loader_doc = " ".join(
        (repository / "docs" / "strategy-loader.md").read_text(encoding="utf-8").split()
    )

    assert "WorkspaceStrategySource" in readme
    assert 'catalog.select("MomentumStrategy")' in readme
    for statement in (
        "trusted local Python code",
        "workspace/strategies/**/*.py",
        "explicit class selection",
        "fresh process",
        "does not provide an event-driven backtest engine",
        "generic loader",
        "canonical, non-symlink",
        "not a sandbox",
        "self-mutation",
        "process isolation",
        "does not retroactively narrow generic loader discovery",
    ):
        assert statement in loader_doc


def test_public_docs_include_the_trade_runtime_contract_receipt():
    repository = Path(__file__).parents[1]
    index = " ".join((repository / "docs" / "index.md").read_text(encoding="utf-8").split())
    trade_doc = " ".join(
        (repository / "docs" / "trade-runtime-contract.md").read_text(encoding="utf-8").split()
    )

    assert "trade-runtime-contract.md" in index
    for statement in (
        "migration parity",
        "Order.to_dict()",
        "Trade.to_dict()",
        "take_profit_request",
        "take_profit",
        "round-trips losslessly within the approved codec fields",
        'ValueError("current_average_price must be greater than 0")',
        "vector-only behavior stays outside this package boundary",
    ):
        assert statement in trade_doc


def test_vector_legacy_database_migration_remains_consumer_owned():
    repository = Path(__file__).parents[1]
    for private_adapter_path in (
        repository / "ohlryn" / "application" / "live" / "vector_migration.py",
        repository / "scripts" / "migrate_vector_live_db.py",
    ):
        assert not private_adapter_path.exists()

    capabilities = json.loads(
        (repository / "ohlryn" / "strategy" / "capabilities.json").read_text(encoding="utf-8")
    )["capabilities"]
    migration = capabilities["migration.vector_legacy_adapter"]
    assert migration["state"] == "private-extension"
    assert "Legacy database migration" in migration["notes"]

    english = " ".join(
        (repository / "docs" / "trade-runtime-contract.md").read_text(encoding="utf-8").split()
    )
    korean = " ".join(
        (repository / "docs" / "trade-runtime-contract.ko.md").read_text(encoding="utf-8").split()
    )
    # 번들 앱의 README 가 사설 마이그레이션 스크립트를 광고하지 않는다. 앱이
    # `apps/monitor` 에서 `apps/console` 로 바뀌었고, 지키려는 경계는 같다.
    shipped_app_readme = (repository / "apps" / "console" / "README.md").read_text(encoding="utf-8")
    assert "That includes database migration" in english
    assert "owned by vector-backtester" in english
    assert "vector 전용 DB 이관" in korean
    assert "vector-backtester가 소유" in korean
    assert "migrate_vector_live_db.py" not in shipped_app_readme


def test_public_docs_include_the_live_execution_contract():
    repository = Path(__file__).parents[1]
    index = " ".join((repository / "docs" / "index.md").read_text(encoding="utf-8").split())
    live_doc = " ".join(
        (repository / "docs" / "live-execution.md").read_text(encoding="utf-8").split()
    )

    assert "live-execution.md" in index
    for statement in (
        "LiveExecutionCoordinator",
        "Cumulative filled quantity is a monotonic watermark",
        "A cancel response is only a transport acknowledgement",
        "never becomes a second semantic order attempt",
        "at-least-once",
        "not an exactly-once guarantee",
        "Absence from an open-order snapshot is not terminal evidence",
        "must not mirror state",
        "DEFERRED_RECENT_FILL",
        "get_entry_scale()",
        "only for partial or filled observations",
        "reissues cancellation",
        "A sink failure does not block a durable order command",
        "POSITION_RECONCILIATION_REQUIRED",
    ):
        assert statement in live_doc


def test_public_docs_include_the_trading_calendar_runtime_contract():
    repository = Path(__file__).parents[1]
    readme = " ".join((repository / "README.md").read_text(encoding="utf-8").split())
    index = " ".join((repository / "docs" / "index.md").read_text(encoding="utf-8").split())
    calendar_doc = " ".join(
        (repository / "docs" / "trading-calendar.md").read_text(encoding="utf-8").split()
    )

    assert "trading-calendar.md" in readme
    assert "trading-calendar.md" in index
    for statement in (
        "from ohlryn.calendar import",
        "always_open",
        "us_rth",
        "nyse_rth",
        "cme_globex",
        "off_us_rth",
        "from ohlryn.data import",
        "compatibility-only",
        "half-open",
        "DST",
        "pandas_market_calendars",
        "SessionBounds",
        "closure_overrides",
        "vector-bug",
    ):
        assert statement in calendar_doc


def test_public_docs_include_the_market_data_contract():
    repository = Path(__file__).parents[1]
    index = " ".join((repository / "docs" / "index.md").read_text(encoding="utf-8").split())
    data_doc = " ".join(
        (repository / "docs" / "market-data.md").read_text(encoding="utf-8").split()
    )

    assert "market-data.md" in index
    for statement in (
        "ohlryn.data",
        "open_time + timeframe <= as_of",
        "HistoricalCandleProvider",
        "LiveCandleProvider",
        "per-key single-flight",
        "CandleQueryService",
        "monitor remains an API client",
        # The non-price axes are a separate value contract, not a candle one.
        "MarketSeriesFrame",
        "observation.date + timeframe <= as_of",
        "the *series'* own",
        "no OHLC envelope to satisfy",
        "Zero is a value rather than an error",
        "Gaps are left alone",
    ):
        assert statement in data_doc


def test_public_docs_include_the_market_data_acquisition_contract():
    repository = Path(__file__).parents[1]
    index = " ".join((repository / "docs" / "index.md").read_text(encoding="utf-8").split())
    acquisition_doc = " ".join(
        (repository / "docs" / "market-data-acquisition.md").read_text(encoding="utf-8").split()
    )

    assert "market-data-acquisition.md" in index
    for statement in (
        "ohlryn.acquisition",
        # Downloads work with the default install; the import guard diagnoses damage.
        "HTTP client is included in a normal Ohlryn install",
        "AcquisitionDependencyError",
        "Every exchange source uses public, unauthenticated endpoints and reads no API key",
        # FRED is the one credentialed source, and how the key travels is a boundary.
        "There is no flag that takes the key itself",
        "`--api-key-env` names the environment variable",
        # Macro series keep a second time axis; losing it would import lookahead.
        "`released_date` is a required column",
        "`output_type=4` (Initial Release Only)",
        "A row becomes public when its release day ends, not when it starts",
        "The realtime window is ALFRED's, not the calendar's",
        "the series does not exist in ALFRED",
        "more than 2000 vintage dates is rejected as too wide",
        "Most rows only state a floor",
        "`release_attested` is false",
        "withholds unattested rows unless the caller asks",
        "The cadence is a label",
        "for everything else FRED is asked",
        "neither a gate nor the source of cadences",
        # The two undeclared archive properties, and that neither follows the market.
        "Neither is a function of the market",
        "checking rather than thresholding",
        "factor of a thousand",
        "report milliseconds on **both** markets",
        # Integrity, and that declining it is explicit.
        "Verification is therefore fail-closed",
        "verify_checksums=False",
        # The three answers a download can give.
        "Absence, failure, and gaps are three different answers",
        "CandleAcquisitionResult",
        "never interpolated or carried forward",
        # The limits this layer has, stated rather than left to be discovered.
        "Gap filling is scoped to the window that was asked for",
        "A genuine absence keeps reporting incomplete",
        "An interval already stored is not re-verified",
        "cannot interleave into one buffer",
        # The visibility rule, reused rather than approximated.
        "open_time + timeframe <= as_of",
        # The mechanism/policy line this package draws differently from the gates.
        "transport parameters, not research policy",
        "silently clamps `limit` to 1000",
        "cursor stops advancing",
        # The venues disagree, and each disagreement is silent.
        "truncated from opposite ends",
        "OKX aligns bars to Hong Kong midnight",
        "the reverse of the words",
        "Only OKX states completeness",
        "close before high",
        "retention floor rather than a page ceiling",
        "quotes `vol` in *contracts*",
        "changes a *value* rather than a shape",
        "A rate limit does not always arrive as a status",
        # Derivative series land in the same reader-owned layout without
        # pretending settlement events are fixed-interval candles.
        "SeriesAcquisitionResult",
        "download_binance_open_interest",
        "download_binance_taker_volume",
        "download_bybit_funding_rate",
        "download_okx_funding_rate",
        "A zero-row feather file",
        "Funding is a settlement-event series",
        "`realizedRate`",
        "up to three months",
        "period end",
        "latest-one-month",
        "AvailabilityBoundary",
        "CandleAcquisitionResult.availability",
        "CandleAcquisitionResult.leading_shortfall",
        "exchangeInfo.onboardDate",
        "instruments-info.launchTime",
        "public/instruments.listTime",
        "The first received candle is never listing evidence",
        "warning evidence",
        "Missing, malformed or unreachable evidence supplies no boundary",
    ):
        assert statement in acquisition_doc


def test_korean_acquisition_contract_states_the_macro_release_rules():
    """매크로 계약의 핵심 서술이 한국어 문서에도 있어야 한다.

    영문만 고정하면 번역이 뒤처져도 아무도 모른다. 두 문서는 같은 계약을
    진술하며, lookahead 를 막는 규칙은 둘 중 하나에만 있으면 안 된다.
    """

    repository = Path(__file__).parents[1]
    korean = " ".join(
        (repository / "docs" / "market-data-acquisition.ko.md").read_text(encoding="utf-8").split()
    )
    for statement in (
        "행은 발표일이 시작될 때가 아니라 끝날 때 공개됩니다",
        "대부분의 행은 하한만 진술합니다",
        "`release_attested` 가 false 입니다",
        "realtime 창은 달력이 아니라 ALFRED 의 것입니다",
        "키 자체를 받는 플래그는 없습니다",
    ):
        assert statement in korean


def test_public_docs_name_only_the_liquidation_surface_that_exists():
    """청산 문서는 엔진이 실제로 쓰는 공개 함수만 이름 붙인다.

    엔진과 따로 돌던 리스크 커널(`evaluate_liquidation`과 그 입출력 타입,
    `calculate_maintenance_margin`)은 지웠다. 문서가 그 이름을 계속 부르면 독자는
    없는 API를 찾게 된다.
    """

    repository = Path(__file__).parents[1]
    policy = " ".join((repository / "docs" / "risk-kernel.md").read_text(encoding="utf-8").split())
    assert "ohlryn.backtest.resolve_isolated_liquidation_price" in policy

    pages = [repository / "README.md", *sorted((repository / "docs").rglob("*.md"))]
    removed = (
        "evaluate_liquidation",
        "calculate_maintenance_margin",
        "RiskPosition",
        "InstrumentCandle",
        "PositionMark",
        "LiquidationEvent",
        "LiquidationDecision",
    )
    for page in pages:
        text = page.read_text(encoding="utf-8")
        for name in removed:
            assert name not in text, f"{page.relative_to(repository)} names {name}"


def test_public_docs_describe_the_data_layout_the_engine_reads():
    """The engine reads tabular files under a venue directory, and only those.

    The contract described a JSON adapter, a `spec.data.format` dispatch and a
    series axis declared in the config -- all of which this runtime refuses. A
    reader following it would have written a document the engine rejects, and
    laid out files it never opens.
    """

    repository = Path(__file__).parents[1]
    engine_doc = " ".join(
        (repository / "docs" / "backtest-engine.md").read_text(encoding="utf-8").split()
    )
    readme = " ".join((repository / "README.md").read_text(encoding="utf-8").split())

    for statement in (
        "feather for a crypto venue, parquet for an equity one",
        "`/` and `:` each become `_`",
        "{exchange}/EXAMPLE_USDT-{timeframe}.feather",
        "stocks/{exchange}/{timeframe}/AAPL.parquet",
        "refused, and the refusal names the path it looked for",
        "observed series is the sole accounting source for funding",
        "All five public profiles run.",
    ):
        assert statement in engine_doc, statement

    # A document naming these would be refused, so the contract cannot teach them.
    for withdrawn in ("JSON data adapter", "All four public profiles"):
        assert withdrawn not in engine_doc, withdrawn

    for statement in (
        # Not `pip install ohlryn`: the package is not on an index, so that
        # command fails and the README would be leading with something broken.
        "pip install .",
        "ohlryn doctor",
        "ohlryn doctor --config",
        "ohlryn report --list",
    ):
        assert statement in readme, statement
    assert "pip install ohlryn" not in readme


def test_public_docs_state_that_the_engine_consumes_the_scheduling_contract():
    repository = Path(__file__).parents[1]
    contract = " ".join(
        (repository / "docs" / "strategy-contract.md").read_text(encoding="utf-8").split()
    )

    assert "The event-driven engine consumes the declaration." in contract
    assert "schedule consumption remain later" not in contract


def test_strategy_contract_does_not_restate_drifting_call_counts():
    """정확한 호출 개수는 사설 기준선에서 나온 값이라 문서가 복제하면 안 된다.

    이 개수들은 `vector-backtester`의 `4327cba`를 AST로 센 결과였다. 그 감사
    기록은 사설 레포 메타데이터라 공개 트리에서 제거했고, 문서가 숫자를 다시
    적으면 대조할 근거 없이 어긋나는 값만 남는다. 경계는 산문으로 서술한다.
    """

    repository = Path(__file__).parents[1]
    for name in ("strategy-contract.md", "strategy-contract.ko.md"):
        contract = (repository / "docs" / name).read_text(encoding="utf-8")
        assert "audit/strategy-dependency-ownership.json" not in contract, name
        for counter in (
            "trade retrieval 6 times",
            "analyzed frames 128 times",
            "OHLCV loads 51 times",
        ):
            assert counter not in contract, (name, counter)


def test_the_wheel_does_not_ship_the_documentation_tree():
    """`docs/`는 발행되는 사이트의 소스이지 wheel이 싣는 런타임 리소스가 아니다.

    포함을 실제로 결정하는 것 -- build backend의 inclusion 설정 -- 을 보고
    판단한다. 파일 전체에서 "docs"를 찾으면 문서 toolchain을 설치하는 optional
    dependency group까지 걸리는데, 그 절은 backend가 파일 포함에 쓰지 않는다.
    """

    repository = Path(__file__).parents[1]
    manifest = tomllib.loads((repository / "pyproject.toml").read_text(encoding="utf-8"))
    build = manifest.get("tool", {}).get("hatch", {}).get("build", {})
    scopes = [build, *build.get("targets", {}).values()]

    inclusions: list[str] = []
    for scope in scopes:
        for key in ("include", "artifacts", "force-include", "only-include"):
            entry = scope.get(key, [])
            inclusions.extend([entry] if isinstance(entry, str) else [str(item) for item in entry])

    assert not [entry for entry in inclusions if "docs" in entry], inclusions
