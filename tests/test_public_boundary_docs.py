"""Public entry-point documentation must preserve private extension boundaries."""

import json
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
    assert "one pandas Copy-on-Write working frame" in english
    assert "`dataframe.copy()` is unnecessary" in english
    assert "Copy-on-Write working frame 하나" in korean
    assert "`dataframe.copy()`는 필요 없습니다" in korean


def test_public_entry_docs_keep_rust_strategy_acceleration_private():
    repository = Path(__file__).parents[1]
    readme = (repository / "README.md").read_text(encoding="utf-8")
    crates_readme = (repository / "crates" / "README.md").read_text(encoding="utf-8")
    crates_words = " ".join(crates_readme.split())

    assert "Rust acceleration crates" not in readme
    assert "Rust strategy acceleration remains in `vector-backtester`" in readme
    assert "will be migrated here" not in crates_words
    assert "not an Ohlryn migration target" in crates_words
    assert "private `vector-backtester` extension" in crates_words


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
    monitor_readme = (repository / "apps" / "monitor" / "README.md").read_text(encoding="utf-8")
    assert "That includes database migration" in english
    assert "owned by vector-backtester" in english
    assert "vector 전용 DB 이관" in korean
    assert "vector-backtester가 소유" in korean
    assert "migrate_vector_live_db.py" not in monitor_readme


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
        # The optional dependency and what says so.
        "uv sync --extra download",
        "AcquisitionDependencyError",
        "No API key is read, required, or accepted",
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


def test_public_docs_describe_the_maintenance_margin_primitive():
    """유지증거금 primitive의 공개 계약이 문서에 고정돼 있어야 한다."""

    repository = Path(__file__).parents[1]
    # The risk kernel has its own contract now; the index links to it.
    kernel = " ".join((repository / "docs" / "risk-kernel.md").read_text(encoding="utf-8").split())

    for statement in (
        "ohlryn.backtest.calculate_maintenance_margin",
        "abs(mark_price * quantity * multiplier) * rate",
        "without restating the arithmetic",
        "rate outside `[0, 1)`",
        "a negative mark never yields a negative requirement",
        "from the same single arithmetic definition",
        "Validation belongs to the public boundary, not to the kernel's per-candle evaluation loop",
    ):
        assert statement in kernel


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
