"""Public entry-point documentation must preserve the private Rust boundary."""

from pathlib import Path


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
