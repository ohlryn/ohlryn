"""Regression checks for the audited strategy dependency boundary."""

import json
from pathlib import Path


def _entries_by_surface(dependencies):
    entries = {}
    for entry in dependencies:
        surface = entry["surface"]
        if surface in entries:
            raise ValueError(f"duplicate dependency surface: {surface}")
        entries[surface] = entry
    return entries


def test_dependency_inventory_closes_every_audited_source_surface():
    inventory_path = Path(__file__).parents[1] / "audit" / "strategy-dependency-ownership.json"
    payload = json.loads(inventory_path.read_text(encoding="utf-8"))

    assert payload["baseline"] == {
        "repository": "vector-backtester",
        "commit": "4327cba",
        "python_files": 59,
        "parse_failures": 0,
    }
    assert payload["audit_evidence"] == {
        "parser": "Python ast.walk; comments and docstrings are not counted as calls",
        "import_nodes": 345,
        "import_records_sha256": "97a8f59f434cd2ce50721e28ffb955d0883186d51ad1e28526475b88f7b8e2af",
        "service_attribute_nodes": 277,
        "service_records_sha256": (
            "7b56430a3de2924392c7c281215236dfedcff99681d52e6f2cfcdfdfd24b98fb"
        ),
        "executable_service_calls": {
            "executor.current_capital": 30,
            "executor.get_trades": 0,
            "executor.has_position": 1,
            "dp.get_analyzed_dataframe": 127,
            "dp.get_latest_bar": 10,
            "dp.load_ohlcv_data": 50,
            "dp.load_oi_data": 2,
            "dp.load_taker_volume_data": 1,
            "repository.get_kv": 16,
            "repository.get_trades": 24,
            "repository.set_kv": 9,
        },
    }
    entries = _entries_by_surface(payload["dependencies"])
    assert set(entries) == {
        "strategy-contract-and-domain",
        "injected-services",
        "indicator-library",
        "timeframe-and-informative-merge",
        "signal-helpers",
        "legacy-filter-builder",
        "legacy-discovery-adapter",
        "strategy-to-strategy-imports",
        "legacy-data-loaders-and-settings",
        "live-notification-and-wrapper-types",
        "external-python-runtime",
        "strategy-owned-filesystem-io",
        "rust-strategy-backend",
    }
    assert {entry["owner"] for entry in entries.values()} <= {
        "public",
        "private-extension",
        "external-workspace",
        "deferred",
    }
    assert all(entry["disposition"] and entry["evidence"] for entry in entries.values())
    assert not any(entry["owner"] == "unresolved" for entry in entries.values())


def test_dependency_inventory_rejects_duplicate_or_conflicting_surfaces():
    duplicate = {
        "surface": "indicator-library",
        "owner": "public",
        "disposition": "first",
        "evidence": ["first"],
    }
    conflicting = {**duplicate, "owner": "private-extension", "disposition": "second"}

    try:
        _entries_by_surface([duplicate, conflicting])
    except ValueError as exc:
        assert "indicator-library" in str(exc)
    else:
        raise AssertionError("duplicate surfaces must be rejected before dict construction")


def test_contract_docs_delegate_exact_usage_counts_to_ast_audit_evidence():
    contract = (Path(__file__).parents[1] / "docs" / "strategy-contract.md").read_text(
        encoding="utf-8"
    )

    assert "Exact executable AST counts" in contract
    assert "trade retrieval 6 times" not in contract
    assert "analyzed frames 128 times" not in contract
    assert "OHLCV loads 51 times" not in contract
