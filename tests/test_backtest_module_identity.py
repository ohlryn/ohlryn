from ohlryn import config
from ohlryn.backtest import spec


def test_config_reexports_canonical_backtest_domain_objects() -> None:
    public_names = (
        "SCHEMA_VERSION",
        "MAX_INTEGER_DIGITS",
        "MAX_NESTING_DEPTH",
        "SpecValidationError",
        "MarginPolicy",
        "MarginSpec",
        "FxRateSpec",
        "FxConversionSpec",
        "AccountSpec",
        "InstrumentSpec",
        "CostComponentSpec",
        "CostModelSpec",
        "EventOrderPolicy",
        "ExecutionPolicySpec",
        "CalendarKind",
        "TradingCalendarSpec",
        "StrategyConfig",
        "BacktestSpec",
    )

    for name in public_names:
        assert getattr(config, name) is getattr(spec, name)


def test_backtest_package_reexports_canonical_domain_objects() -> None:
    from ohlryn import backtest

    assert backtest.BacktestSpec is spec.BacktestSpec
    assert backtest.StrategyConfig is spec.StrategyConfig


def test_validation_error_has_one_identity_owned_by_validation_module() -> None:
    from ohlryn import backtest, config
    from ohlryn.backtest import _validation

    assert (
        _validation.SpecValidationError
        is spec.SpecValidationError
        is config.SpecValidationError
        is backtest.SpecValidationError
    )
    assert _validation.SpecValidationError.__module__ == "ohlryn.backtest._validation"


def test_run_artifact_and_randomness_exports_keep_canonical_identity() -> None:
    from ohlryn import backtest
    from ohlryn.backtest import artifacts, randomness

    assert backtest.RunManifest is artifacts.RunManifest
    assert backtest.RunArtifact is artifacts.RunArtifact
    assert backtest.LocalRunArtifactStore is artifacts.LocalRunArtifactStore
    assert backtest.resolve_seed is randomness.resolve_seed
    assert backtest.derive_child_seed is randomness.derive_child_seed
