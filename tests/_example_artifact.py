"""Compare a fresh run with the committed example artifact."""

import json
from pathlib import Path

from ohlryn.backtest import ArtifactReader


def assert_example_artifact(actual: Path, expected: Path, *, engine_version: str) -> None:
    # The reader verifies the manifest's content fingerprint and dataset receipts.
    ArtifactReader().read(actual)
    actual_manifest = json.loads((actual / "manifest.json").read_bytes())
    expected_manifest = json.loads((expected / "manifest.json").read_bytes())
    assert actual_manifest.pop("engine_version") == engine_version
    expected_manifest.pop("engine_version")
    actual_manifest.pop("artifact_content_fingerprint")
    expected_manifest.pop("artifact_content_fingerprint")
    assert actual_manifest == expected_manifest

    for dataset in sorted((expected / "data").glob("*.parquet")):
        assert (actual / "data" / dataset.name).read_bytes() == dataset.read_bytes()
