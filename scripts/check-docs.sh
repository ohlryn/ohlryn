#!/bin/sh
# Run inside uv with the test and docs groups. Keep the preview out of the checkout.
set -eu
site=$(mktemp -d)
trap 'rm -rf "$site"' EXIT
mkdocs build --strict --site-dir "$site"
python -m pytest -q -m 'not integration' \
    tests/test_docs_translation_parity.py \
    tests/test_korean_guide.py \
    tests/test_live_guide.py \
    'tests/test_cli.py::test_backtest_publishes_the_committed_example[guide-walkthrough]' \
    tests/test_public_boundary_docs.py \
    tests/test_trading_calendar_timeline.py \
    tests/test_backtest_json_schema.py::test_schema_documentation_names_the_surface_and_runtime_only_checks \
    tests/test_capabilities.py::test_the_public_docs_match_the_capability_states_they_qualify \
    tests/test_indicators.py::test_indicator_reference_covers_every_public_callable \
    tests/test_strategy_contract.py::test_strategy_contract_documents_parameter_metadata_ownership_and_extraction \
    tests/test_validation_tools.py::test_public_docs_state_the_mechanism_policy_boundary \
    tests/test_wfa_windows.py::TestDeclaredContract
