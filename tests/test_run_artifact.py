"""Immutable run artifacts, deterministic randomness, and local persistence."""

import hashlib
import json
import os
import threading
from collections.abc import Iterator, Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import MappingProxyType

import pytest

_FINGERPRINT_A = "a" * 64
_FINGERPRINT_B = "b" * 64


def _spec():
    from ohlryn.backtest import (
        AccountSpec,
        BacktestSpec,
        CostComponentSpec,
        CostModelSpec,
        ExecutionPolicySpec,
        FundingCostSpec,
        InstrumentSpec,
        LiquidationPolicySpec,
        MarginSpec,
        MarkPolicySpec,
        StrategyConfig,
        TradingCalendarSpec,
    )

    disabled = CostComponentSpec(False, "none", 0)
    return BacktestSpec(
        schema_version=1,
        strategies=(StrategyConfig({"id": "alpha", "window": 20}),),
        account=AccountSpec(
            settlement_currency="USDT",
            initial_cash=10_000,
            margin=MarginSpec("cash", 1, False),
        ),
        instruments=(InstrumentSpec("BTC-USDT", "BTC", "USDT", "perpetual", 1),),
        cost_model=CostModelSpec(disabled, disabled, FundingCostSpec(False)),
        calendar=TradingCalendarSpec("crypto-24x7", "always_open", "1", "UTC"),
        execution_policy=ExecutionPolicySpec("candle_event_order_v1"),
        mark_policy=MarkPolicySpec("position_worst"),
        liquidation_policy=LiquidationPolicySpec(0),
        data={"timeframe": "1h"},
        workspace={"strategy_root": "strategies"},
    )


def _manifest(run_id: str = "run-001"):
    from ohlryn.backtest import RunManifest

    return RunManifest(
        run_id=run_id,
        created_at=datetime(2026, 7, 18, 1, 2, 3, 456789, tzinfo=UTC),
        spec=_spec(),
        strategy_fingerprints={"alpha": _FINGERPRINT_A},
        data_fingerprints={"BTC-USDT": _FINGERPRINT_A},
    )


def _artifact(run_id: str = "run-001"):
    from ohlryn.backtest import ArtifactDataset, RunArtifact

    return RunArtifact(
        manifest=_manifest(run_id),
        trades=ArtifactDataset.present([{"trade_id": "trade-0001", "net_pnl": 1}]),
        equity=ArtifactDataset.present(
            [{"timestamp": "2026-07-18T00:00:00.000000Z", "equity": 10_001}]
        ),
    )


def test_run_artifact_public_api_is_importable() -> None:
    from ohlryn.backtest import (
        RUN_ARTIFACT_SCHEMA_VERSION,
        LocalRunArtifactStore,
        RunArtifact,
        RunManifest,
        derive_child_seed,
        resolve_seed,
    )

    assert RUN_ARTIFACT_SCHEMA_VERSION == 1
    assert RunManifest.__module__ == "ohlryn.backtest.artifacts"
    assert RunArtifact.__module__ == "ohlryn.backtest.artifacts"
    assert LocalRunArtifactStore.__module__ == "ohlryn.backtest.artifacts"
    assert callable(resolve_seed)
    assert callable(derive_child_seed)


def test_backtest_spec_snapshot_is_canonical_detached_and_uses_fingerprint_path() -> None:
    spec = _spec()

    snapshot = spec.snapshot()

    assert isinstance(snapshot, MappingProxyType)
    assert snapshot["account"]["initial_cash"] == 10_000
    assert snapshot["instruments"][0]["multiplier"] == 1
    assert spec.fingerprint() == hashlib.sha256(spec.canonical_json_bytes()).hexdigest()
    assert json.loads(spec.canonical_json_bytes()) == json.loads(
        json.dumps(snapshot, default=lambda value: dict(value), allow_nan=False)
    )
    with pytest.raises(TypeError):
        snapshot["schema_version"] = 2  # type: ignore[index]


def test_manifest_records_resolved_inputs_and_detaches_fingerprint_mappings() -> None:
    from ohlryn import __version__
    from ohlryn.backtest import RunManifest

    strategies = {"alpha": _FINGERPRINT_A}
    source_spec = _spec()
    manifest = RunManifest(
        run_id="run-001",
        created_at=datetime(2026, 7, 18, 1, 2, 3, 456789, tzinfo=UTC),
        spec=source_spec,
        strategy_fingerprints=strategies,
        data_fingerprints={"BTC-USDT": _FINGERPRINT_A},
    )
    detached = manifest.strategy_fingerprints
    strategies["later"] = _FINGERPRINT_A
    object.__setattr__(source_spec, "data", {})

    assert manifest.schema_version == 1
    assert manifest.run_id == "run-001"
    assert manifest.created_at == datetime(2026, 7, 18, 1, 2, 3, 456789, tzinfo=UTC)
    assert manifest.engine_version == __version__
    assert manifest.spec_fingerprint == manifest.spec.fingerprint()
    assert manifest.spec_snapshot == manifest.spec.snapshot()
    assert manifest.spec_snapshot["data"]["timeframe"] == "1h"
    assert tuple(detached) == ("alpha",)
    assert "later" not in detached


def test_manifest_omits_the_build_attestation_key_entirely_when_absent() -> None:
    """A run outside a capsule writes no key at all -- never a null -- so pre-Q2
    fixtures and goldens serialize unchanged."""

    assert _manifest().build_attestation is None
    payload = json.loads(_artifact().serialized_files()["manifest.json"])
    assert "build_attestation" not in payload


def test_manifest_carries_and_round_trips_a_build_attestation() -> None:
    from ohlryn.backtest.artifacts import BuildAttestation, RunArtifact

    attestation = BuildAttestation(capsule_digest="c" * 64, git_ref="a" * 40, wheel_sha256="d" * 64)
    manifest = replace(_manifest(), build_attestation=attestation)
    assert manifest.build_attestation == attestation
    artifact = RunArtifact(
        manifest=manifest,
        trades=_artifact().trades,
        equity=_artifact().equity,
    )
    payload = json.loads(artifact.serialized_files()["manifest.json"])
    assert payload["build_attestation"] == {
        "capsule_digest": "c" * 64,
        "git_ref": "a" * 40,
        "wheel_sha256": "d" * 64,
    }


@pytest.mark.parametrize(
    ("capsule_digest", "git_ref", "wheel_sha256", "message"),
    [
        ("not-hex", "a" * 40, "d" * 64, "capsule_digest"),
        ("c" * 64, "too-short", "d" * 64, "git_ref"),
        ("c" * 64, "a" * 40, "", "wheel_sha256"),
    ],
)
def test_build_attestation_rejects_malformed_fields(
    capsule_digest: str, git_ref: str, wheel_sha256: str, message: str
) -> None:
    from ohlryn.backtest.artifacts import BuildAttestation
    from ohlryn.backtest.spec import SpecValidationError

    with pytest.raises(SpecValidationError, match=message):
        BuildAttestation(capsule_digest=capsule_digest, git_ref=git_ref, wheel_sha256=wheel_sha256)


def test_current_build_attestation_is_none_outside_a_capsule(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ohlryn.backtest.artifacts import current_build_attestation

    for name in (
        "OHLRYN_RUNTIME_CAPSULE_DIGEST",
        "OHLRYN_RUNTIME_GIT_REF",
        "OHLRYN_RUNTIME_WHEEL_SHA256",
    ):
        monkeypatch.delenv(name, raising=False)

    assert current_build_attestation() is None


def test_current_build_attestation_reads_the_launcher_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ohlryn.backtest.artifacts import BuildAttestation, current_build_attestation

    monkeypatch.setenv("OHLRYN_RUNTIME_CAPSULE_DIGEST", "c" * 64)
    monkeypatch.setenv("OHLRYN_RUNTIME_GIT_REF", "a" * 40)
    monkeypatch.setenv("OHLRYN_RUNTIME_WHEEL_SHA256", "d" * 64)

    assert current_build_attestation() == BuildAttestation(
        capsule_digest="c" * 64, git_ref="a" * 40, wheel_sha256="d" * 64
    )


def test_current_build_attestation_refuses_a_partial_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ohlryn.backtest.artifacts import current_build_attestation
    from ohlryn.backtest.spec import SpecValidationError

    monkeypatch.delenv("OHLRYN_RUNTIME_CAPSULE_DIGEST", raising=False)
    monkeypatch.setenv("OHLRYN_RUNTIME_GIT_REF", "a" * 40)
    monkeypatch.setenv("OHLRYN_RUNTIME_WHEEL_SHA256", "d" * 64)

    with pytest.raises(SpecValidationError, match="partial build attestation"):
        current_build_attestation()


class _DuplicateFingerprintMapping(Mapping[str, str]):
    def __getitem__(self, key: str) -> str:
        if key == "alpha":
            return _FINGERPRINT_A
        raise KeyError(key)

    def __iter__(self) -> Iterator[str]:
        yield "alpha"
        yield "alpha"

    def __len__(self) -> int:
        return 2


def test_manifest_rejects_duplicate_keys_from_adversarial_mapping() -> None:
    from ohlryn.backtest import SpecValidationError

    with pytest.raises(SpecValidationError, match="duplicate key"):
        replace(_manifest(), strategy_fingerprints=_DuplicateFingerprintMapping())


@pytest.mark.parametrize("run_id", ["", ".", "..", "../escape", "a/b", "a\\b", " space"])
def test_manifest_rejects_unsafe_run_ids(run_id: str) -> None:
    from ohlryn.backtest import SpecValidationError

    with pytest.raises(SpecValidationError, match="run_id"):
        replace(_manifest(), run_id=run_id)


@pytest.mark.parametrize("seed", [True, -1, 2**64, 1.0, "7"])
def test_seed_rejects_non_uint64_values(seed: object) -> None:
    from ohlryn.backtest import SpecValidationError, resolve_seed

    with pytest.raises(SpecValidationError, match="seed"):
        resolve_seed(seed)  # type: ignore[arg-type]


def test_seed_accepts_zero_and_omission_records_patched_system_entropy(monkeypatch) -> None:
    from ohlryn.backtest import randomness

    monkeypatch.setattr(
        randomness.secrets,
        "randbits",
        lambda width: 0x0123456789ABCDEF if width == 64 else pytest.fail(str(width)),
    )

    assert randomness.resolve_seed(0) == 0
    assert randomness.resolve_seed(None) == 0x0123456789ABCDEF


def test_child_seed_derivation_is_stable_domain_separated_and_order_independent() -> None:
    from ohlryn.backtest import derive_child_seed

    expected = {
        "strategy/alpha": 8913009126410928067,
        "strategy/beta": 15179130400938374440,
    }
    forward = {key: derive_child_seed(7, key) for key in expected}
    reverse = {key: derive_child_seed(7, key) for key in reversed(expected)}

    assert forward == expected
    assert reverse == expected
    assert derive_child_seed(8, "strategy/alpha") != expected["strategy/alpha"]


@pytest.mark.parametrize("stable_key", ["", " key", "key ", "bad\x00key", 1])
def test_child_seed_requires_one_canonical_stable_key(stable_key: object) -> None:
    from ohlryn.backtest import SpecValidationError, derive_child_seed

    with pytest.raises(SpecValidationError, match="stable_key"):
        derive_child_seed(1, stable_key)  # type: ignore[arg-type]


@pytest.mark.parametrize("stable_key", ["bad\x7fkey", "bad\x80key"])
def test_child_seed_rejects_all_unicode_control_characters(stable_key: str) -> None:
    from ohlryn.backtest import SpecValidationError, derive_child_seed

    with pytest.raises(SpecValidationError) as error:
        derive_child_seed(1, stable_key)

    assert str(error.value) == "stable_key must not contain Unicode control characters"


def test_shared_stable_key_accepts_4096_utf8_bytes_and_rejects_4097() -> None:
    from ohlryn.backtest import SpecValidationError, StrategyConfig, derive_child_seed

    boundary = "a" * 4096
    assert isinstance(derive_child_seed(1, boundary), int)
    manifest = replace(
        _manifest(),
        spec=replace(_spec(), strategies=(StrategyConfig({"id": boundary}),)),
        strategy_fingerprints={boundary: _FINGERPRINT_A},
    )
    assert tuple(manifest.strategy_fingerprints) == (boundary,)

    with pytest.raises(SpecValidationError) as error:
        derive_child_seed(1, boundary + "a")
    assert str(error.value) == "stable_key UTF-8 encoding must not exceed 4096 bytes"


def test_shared_utf8_validation_wraps_surrogate_as_public_error() -> None:
    from ohlryn.backtest import SpecValidationError, derive_child_seed

    with pytest.raises(SpecValidationError) as error:
        derive_child_seed(1, "bad\ud800key")

    assert str(error.value) == "stable_key must be UTF-8 encodable"


def test_manifest_fingerprint_key_wraps_surrogate_as_public_error() -> None:
    from ohlryn.backtest import SpecValidationError

    with pytest.raises(SpecValidationError) as error:
        replace(_manifest(), strategy_fingerprints={"bad\ud800": _FINGERPRINT_A})

    assert str(error.value) == ("run manifest strategy_fingerprints key must be UTF-8 encodable")


def test_backtest_spec_replace_eagerly_wraps_surrogate_as_public_error() -> None:
    from ohlryn.backtest import SpecValidationError

    with pytest.raises(SpecValidationError) as error:
        replace(_spec(), data={"label": "bad\ud800"})

    assert str(error.value) == "resolved spec string must be UTF-8 encodable"


def test_manifest_normalizes_hostile_cyclic_spec_copy_error() -> None:
    from ohlryn.backtest import SpecValidationError

    spec = _spec()
    cycle: list[object] = []
    cycle.append(cycle)
    object.__setattr__(spec, "data", MappingProxyType({"cycle": cycle}))

    with pytest.raises(SpecValidationError) as error:
        replace(_manifest(), spec=spec)

    assert str(error.value) == "resolved spec nesting exceeds maximum depth 64"


@pytest.mark.parametrize(
    ("strategies", "fingerprints", "message"),
    [
        (({"window": 20},), {"alpha": _FINGERPRINT_A}, "strategy payload id"),
        (({"id": ""},), {"alpha": _FINGERPRINT_A}, "strategy payload id"),
        (({"id": "alpha"},), {"other": _FINGERPRINT_A}, "exactly match strategy ids"),
    ],
)
def test_manifest_requires_exact_strategy_provenance_coverage(
    strategies: tuple[dict[str, object], ...],
    fingerprints: dict[str, str],
    message: str,
) -> None:
    from ohlryn.backtest import SpecValidationError, StrategyConfig

    spec = replace(_spec(), strategies=tuple(StrategyConfig(item) for item in strategies))
    with pytest.raises(SpecValidationError, match=message):
        replace(_manifest(), spec=spec, strategy_fingerprints=fingerprints)


def test_manifest_defensively_rejects_duplicate_strategy_ids_after_corrupt_spec_copy(
    monkeypatch,
) -> None:
    from ohlryn.backtest import BacktestSpec, SpecValidationError, StrategyConfig

    spec = _spec()
    object.__setattr__(
        spec,
        "strategies",
        (StrategyConfig({"id": "alpha"}), StrategyConfig({"id": "alpha"})),
    )
    # A canonical copy normally repairs hostile state through BacktestSpec validation.
    # Bypass only that defense to prove RunManifest retains its independent guard.
    monkeypatch.setattr(BacktestSpec, "copy", lambda self: self)

    with pytest.raises(SpecValidationError, match="duplicate strategy id: alpha"):
        replace(_manifest(), spec=spec, strategy_fingerprints={"alpha": _FINGERPRINT_A})


@pytest.mark.parametrize(
    "fingerprints",
    [{}, {"other": _FINGERPRINT_A}, {"BTC-USDT": _FINGERPRINT_A, "extra": _FINGERPRINT_B}],
)
def test_manifest_requires_exact_instrument_data_provenance_coverage(
    fingerprints: dict[str, str],
) -> None:
    from ohlryn.backtest import SpecValidationError

    with pytest.raises(SpecValidationError, match="exactly match instrument ids"):
        replace(_manifest(), data_fingerprints=fingerprints)


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("strategy_fingerprints", {}, "strategy_fingerprints"),
        ("strategy_fingerprints", {" key": _FINGERPRINT_A}, "key"),
        ("strategy_fingerprints", {"key": "A" * 64}, "SHA-256"),
        ("data_fingerprints", {"key": "short"}, "SHA-256"),
    ],
)
def test_manifest_rejects_incomplete_or_noncanonical_provenance(
    field: str, value: object, message: str
) -> None:
    from ohlryn.backtest import SpecValidationError

    with pytest.raises(SpecValidationError, match=message):
        replace(_manifest(), **{field: value})


def test_manifest_rejects_non_utc_created_at() -> None:
    from ohlryn.backtest import SpecValidationError

    with pytest.raises(SpecValidationError, match="UTC"):
        replace(_manifest(), created_at=datetime(2026, 1, 1))
    with pytest.raises(SpecValidationError, match="UTC"):
        replace(
            _manifest(),
            created_at=datetime(2026, 1, 1, tzinfo=timezone(timedelta(hours=9))),
        )


def test_artifact_detaches_ordered_records_from_source_mutation() -> None:
    from ohlryn.backtest import ArtifactDataset, RunArtifact

    trades = [{"trade_id": "a"}, {"trade_id": "b"}]
    equity = [
        {"timestamp": "2026-07-18T00:00:00.000000Z", "equity": 1},
        {"timestamp": "2026-07-18T01:00:00.000000Z", "equity": 2},
    ]
    manifest = _manifest()
    artifact = RunArtifact(
        manifest,
        ArtifactDataset.present(trades),
        ArtifactDataset.present(equity),
    )
    object.__setattr__(manifest, "run_id", "mutated")
    trades.reverse()
    trades[0]["trade_id"] = "changed"
    equity.clear()

    assert artifact.manifest.run_id == "run-001"
    assert tuple(record["trade_id"] for record in artifact.trades.records) == ("a", "b")
    assert tuple(record["equity"] for record in artifact.equity.records) == (1, 2)


@pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), object(), 10**513])
def test_artifact_rejects_non_strict_json_values(bad_value: object) -> None:
    from ohlryn.backtest import ArtifactDataset, SpecValidationError

    with pytest.raises(SpecValidationError, match="JSON|finite|digits"):
        ArtifactDataset.present([{"trade_id": "a", "bad": bad_value}])


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        (
            {"bad\ud800": "value"},
            "artifact dataset records item 0 JSON object key must be UTF-8 encodable",
        ),
        (
            {"bad": "value\ud800"},
            "artifact dataset records item 0 JSON string value must be UTF-8 encodable",
        ),
    ],
)
def test_artifact_rejects_non_utf8_json_at_construction(
    payload: dict[str, str], message: str
) -> None:
    from ohlryn.backtest import ArtifactDataset, SpecValidationError

    with pytest.raises(SpecValidationError) as error:
        ArtifactDataset.present([payload])

    assert str(error.value) == message


def test_artifact_json_values_may_contain_valid_utf8_controls() -> None:
    from ohlryn.backtest import ArtifactDataset, RunArtifact

    artifact = RunArtifact(
        _manifest(),
        ArtifactDataset.present([{"trade_id": "a", "controls": "\x00\x7f\x80"}]),
        ArtifactDataset.present([{"timestamp": "2026-07-18T00:00:00.000000Z", "equity": 1}]),
    )

    assert artifact.trades.records[0]["controls"] == "\x00\x7f\x80"
    assert "report.json" not in artifact.serialized_files()


def test_artifact_rejects_cycles_and_excess_nesting() -> None:
    from ohlryn.backtest import MAX_NESTING_DEPTH, ArtifactDataset, SpecValidationError

    cycle: list[object] = []
    cycle.append(cycle)
    with pytest.raises(SpecValidationError, match="cyclic"):
        ArtifactDataset.present([{"trade_id": "a", "cycle": cycle}])

    nested: object = "leaf"
    for _ in range(MAX_NESTING_DEPTH):
        nested = [nested]
    with pytest.raises(SpecValidationError, match="nesting"):
        ArtifactDataset.present([{"trade_id": "a", "nested": nested}])


def test_trade_outer_array_counts_toward_exact_nesting_limit() -> None:
    from ohlryn.backtest import (
        MAX_NESTING_DEPTH,
        ArtifactDataset,
        RunArtifact,
        SpecValidationError,
    )

    accepted: object = "leaf"
    for _ in range(MAX_NESTING_DEPTH - 2):
        accepted = [accepted]
    artifact = RunArtifact(
        _manifest(),
        ArtifactDataset.present([{"trade_id": "a", "nested": accepted}]),
        ArtifactDataset.present([{"timestamp": "2026-07-18T00:00:00.000000Z", "equity": 1}]),
    )
    assert "data/trades.jsonl" in artifact.serialized_files()

    rejected: object = [accepted]
    with pytest.raises(SpecValidationError, match="nesting"):
        ArtifactDataset.present([{"trade_id": "a", "nested": rejected}])


def test_backtest_spec_owns_exact_snapshot_copy() -> None:
    source = _spec()

    copied = source.copy()

    assert copied is not source
    assert copied.snapshot() == source.snapshot()
    assert copied.fingerprint() == source.fingerprint()


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("manifest", object(), "exact RunManifest"),
        ("trades", (), "trades must be an exact ArtifactDataset"),
        ("equity", [], "equity must be an exact ArtifactDataset"),
        ("costs", {}, "costs must be an exact ArtifactDataset"),
    ],
)
def test_artifact_requires_every_dataset_to_be_an_exact_dataset(
    field: str, value: object, message: str
) -> None:
    from ohlryn.backtest import ArtifactDataset, RunArtifact, SpecValidationError

    arguments: dict[str, object] = {
        "manifest": _manifest(),
        "trades": ArtifactDataset.present(()),
        "equity": ArtifactDataset.present(
            [{"timestamp": "2026-07-18T00:00:00.000000Z", "equity": 1}]
        ),
    }
    arguments[field] = value
    with pytest.raises(SpecValidationError, match=message):
        RunArtifact(**arguments)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("records", "message"),
    [
        ("records", "array"),
        (5, "array"),
        ({}, "array"),
        ({"trade_id": "a"}, "array"),
        ([1], "item.*object"),
    ],
)
def test_dataset_requires_exact_public_record_shapes(records: object, message: str) -> None:
    from ohlryn.backtest import ArtifactDataset, SpecValidationError

    with pytest.raises(SpecValidationError, match=message):
        ArtifactDataset.present(records)  # type: ignore[arg-type]


def test_artifact_rejects_duplicate_json_keys_from_adversarial_mapping() -> None:
    from ohlryn.backtest import ArtifactDataset, SpecValidationError

    with pytest.raises(SpecValidationError, match="duplicate JSON key"):
        ArtifactDataset.present([_DuplicateFingerprintMapping()])


def test_serialization_is_strict_golden_and_byte_identical_on_replay() -> None:
    artifact = _artifact()

    first = artifact.serialized_files()
    second = artifact.serialized_files()

    assert first == second
    assert tuple(first) == ("manifest.json", "data/trades.jsonl", "data/equity.jsonl")
    assert first["data/trades.jsonl"] == (b'{"net_pnl":1,"trade_id":"trade-0001"}\n')
    assert first["data/equity.jsonl"] == (
        b'{"equity":10001,"timestamp":"2026-07-18T00:00:00.000000Z"}\n'
    )
    manifest = json.loads(first["manifest.json"])
    assert manifest["created_at"] == "2026-07-18T01:02:03.456789Z"
    assert manifest["spec_fingerprint"] == _spec().fingerprint()
    assert manifest["datasets"]["trades"]["row_count"] == 1
    assert manifest["datasets"]["costs"] == {
        "availability": "unavailable",
        "reason": "v1-cost-ledger-unavailable",
    }
    assert len(manifest["artifact_content_fingerprint"]) == 64


def test_local_store_accumulates_runs_and_never_overwrites(tmp_path: Path) -> None:
    from ohlryn.backtest import LocalRunArtifactStore

    store = LocalRunArtifactStore(tmp_path / "runs")
    first = store.write(_artifact("run-001"))
    original = (first / "manifest.json").read_bytes()
    second = store.write(_artifact("run-002"))

    assert first == tmp_path / "runs" / "run-001"
    assert second == tmp_path / "runs" / "run-002"
    assert {path.name for path in first.iterdir()} == {"manifest.json", "data"}
    assert {path.name for path in (first / "data").iterdir()} == {
        "trades.jsonl",
        "equity.jsonl",
    }
    with pytest.raises(FileExistsError):
        store.write(_artifact("run-001"))
    assert (first / "manifest.json").read_bytes() == original


def test_local_store_serializes_cooperating_same_run_writers(tmp_path: Path) -> None:
    from ohlryn.backtest import LocalRunArtifactStore

    root = tmp_path / "runs"
    stores = (LocalRunArtifactStore(root), LocalRunArtifactStore(root))
    barrier = threading.Barrier(2)
    successes: list[Path] = []
    failures: list[BaseException] = []

    def write(store: LocalRunArtifactStore) -> None:
        barrier.wait()
        try:
            successes.append(store.write(_artifact()))
        except BaseException as error:
            failures.append(error)

    threads = [threading.Thread(target=write, args=(store,)) for store in stores]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert successes == [root / "run-001"]
    assert len(failures) == 1
    assert isinstance(failures[0], FileExistsError)
    assert {path.name for path in (root / "run-001").iterdir()} == {
        "manifest.json",
        "data",
    }


def test_local_store_concurrent_different_runs_accumulate(tmp_path: Path) -> None:
    from ohlryn.backtest import LocalRunArtifactStore

    root = tmp_path / "runs"
    barrier = threading.Barrier(2)
    failures: list[BaseException] = []

    def write(run_id: str) -> None:
        barrier.wait()
        try:
            LocalRunArtifactStore(root).write(_artifact(run_id))
        except BaseException as error:
            failures.append(error)

    threads = [threading.Thread(target=write, args=(f"run-00{index}",)) for index in (1, 2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert failures == []
    assert {path.name for path in root.iterdir() if path.is_dir()} == {"run-001", "run-002"}


def test_local_store_pins_root_directory_against_path_replacement(
    tmp_path: Path, monkeypatch
) -> None:
    from ohlryn.backtest import LocalRunArtifactStore, artifacts

    root = tmp_path / "runs"
    moved_root = tmp_path / "original-runs"
    original = artifacts._create_temp_directory

    def replace_root_path(root_fd: int, run_id: str) -> tuple[str, int]:
        os.rename(root, moved_root)
        root.mkdir()
        return original(root_fd, run_id)

    monkeypatch.setattr(artifacts, "_create_temp_directory", replace_root_path)

    LocalRunArtifactStore(root).write(_artifact())

    assert (moved_root / "run-001" / "manifest.json").is_file()
    assert not (root / "run-001").exists()


@pytest.mark.parametrize("failure_point", ["write", "publish"])
def test_local_store_cleans_temp_and_exposes_no_partial_run(
    tmp_path: Path, monkeypatch, failure_point: str
) -> None:
    from ohlryn.backtest import LocalRunArtifactStore, artifacts

    root = tmp_path / "runs"
    store = LocalRunArtifactStore(root)
    if failure_point == "write":
        original = artifacts._write_bytes
        calls = 0

        def fail_second(directory_fd: int, filename: str, data: bytes) -> None:
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("injected write failure")
            original(directory_fd, filename, data)

        monkeypatch.setattr(artifacts, "_write_bytes", fail_second)
    else:

        def fail_publish(root_fd: int, source: str, target: str) -> None:
            raise OSError("publish failure")

        monkeypatch.setattr(artifacts, "_publish_directory", fail_publish)

    with pytest.raises(OSError, match="failure"):
        store.write(_artifact())
    assert not (root / "run-001").exists()
    assert list(root.glob(".run-001.tmp-*")) == []


def test_local_store_releases_reservation_after_failure(tmp_path: Path, monkeypatch) -> None:
    from ohlryn.backtest import LocalRunArtifactStore, artifacts

    root = tmp_path / "runs"
    original = artifacts._publish_directory

    def fail_publish(root_fd: int, source: str, target: str) -> None:
        raise OSError("injected failure")

    monkeypatch.setattr(artifacts, "_publish_directory", fail_publish)
    with pytest.raises(OSError, match="injected failure"):
        LocalRunArtifactStore(root).write(_artifact())

    monkeypatch.setattr(artifacts, "_publish_directory", original)
    assert LocalRunArtifactStore(root).write(_artifact()) == root / "run-001"


def test_local_store_rejects_symlink_root_and_existing_symlink_target(tmp_path: Path) -> None:
    from ohlryn.backtest import LocalRunArtifactStore, SpecValidationError

    actual = tmp_path / "actual"
    actual.mkdir()
    linked_root = tmp_path / "linked"
    linked_root.symlink_to(actual, target_is_directory=True)
    with pytest.raises(SpecValidationError, match="symlink"):
        LocalRunArtifactStore(linked_root).write(_artifact())

    root = tmp_path / "runs"
    root.mkdir()
    (root / "run-001").symlink_to(actual, target_is_directory=True)
    with pytest.raises(FileExistsError):
        LocalRunArtifactStore(root).write(_artifact())


def test_open_store_root_closes_fd_once_when_fstat_fails(tmp_path: Path, monkeypatch) -> None:
    from ohlryn.backtest import artifacts

    root = tmp_path / "runs"
    closed: list[int] = []
    inspected: list[int] = []
    real_close = artifacts.os.close

    def fail_fstat(file_descriptor: int):
        inspected.append(file_descriptor)
        raise OSError("injected fstat failure")

    def track_close(file_descriptor: int) -> None:
        closed.append(file_descriptor)
        real_close(file_descriptor)

    monkeypatch.setattr(artifacts.os, "fstat", fail_fstat)
    monkeypatch.setattr(artifacts.os, "close", track_close)

    for _ in range(10):
        with pytest.raises(OSError, match="injected fstat failure"):
            artifacts._open_store_root(root)

    assert closed == inspected
    assert len(closed) == 10


def test_open_store_root_not_directory_closes_once(tmp_path: Path, monkeypatch) -> None:
    import stat
    from types import SimpleNamespace

    from ohlryn.backtest import artifacts

    root = tmp_path / "runs"
    closed: list[int] = []
    real_close = artifacts.os.close

    def track_close(file_descriptor: int) -> None:
        closed.append(file_descriptor)
        real_close(file_descriptor)

    monkeypatch.setattr(artifacts.os, "fstat", lambda _: SimpleNamespace(st_mode=stat.S_IFREG))
    monkeypatch.setattr(artifacts.os, "close", track_close)

    with pytest.raises(NotADirectoryError):
        artifacts._open_store_root(root)

    assert len(closed) == 1


def test_open_store_root_success_transfers_one_open_fd_to_caller(
    tmp_path: Path, monkeypatch
) -> None:
    from ohlryn.backtest import artifacts

    root = tmp_path / "runs"
    closed: list[int] = []
    real_close = artifacts.os.close

    def track_close(file_descriptor: int) -> None:
        closed.append(file_descriptor)
        real_close(file_descriptor)

    monkeypatch.setattr(artifacts.os, "close", track_close)

    root_fd = artifacts._open_store_root(root)

    assert closed == []
    artifacts.os.close(root_fd)
    assert closed == [root_fd]


def test_canonical_v1_store_round_trips_raw_layout_into_query_report(
    tmp_path: Path,
) -> None:
    from ohlryn.backtest import (
        ArtifactDataset,
        ArtifactReader,
        DatasetState,
        LocalRunArtifactStore,
        RunArtifact,
        build_generic_summary,
    )

    artifact = RunArtifact(
        manifest=_manifest("canonical-v1"),
        trades=ArtifactDataset.present(
            [
                {
                    "trade_id": "trade-001",
                    "strategy_id": "alpha",
                    "instrument_id": "BTC-USDT",
                    "side": "long",
                    "entry_time": "2026-07-18T00:00:00.000000Z",
                    "exit_time": "2026-07-18T02:00:00.000000Z",
                    "quantity": 1,
                    "gross_pnl": 100,
                    "net_pnl": 100,
                }
            ]
        ),
        equity=ArtifactDataset.present(
            [
                {"timestamp": "2026-07-18T00:00:00.000000Z", "equity": 10_000},
                {"timestamp": "2026-07-18T01:00:00.000000Z", "equity": 9_000},
                {"timestamp": "2026-07-18T02:00:00.000000Z", "equity": 10_100},
            ]
        ),
        costs=ArtifactDataset.unavailable("accounting-cost-events-unavailable"),
        liquidations=ArtifactDataset.unavailable("accounting-liquidation-events-unavailable"),
    )

    artifact_path = LocalRunArtifactStore(tmp_path / "runs").write(artifact)
    model = ArtifactReader().read(artifact_path)
    summary = build_generic_summary(model)
    manifest = json.loads((artifact_path / "manifest.json").read_bytes())

    assert {path.name for path in artifact_path.iterdir()} == {"manifest.json", "data"}
    assert not (artifact_path / "report.json").exists()
    assert manifest["schema_version"] == 1
    assert manifest["artifact_content_fingerprint"] == (model.source.artifact_content_fingerprint)
    assert manifest["datasets"]["trades"]["path"] == "data/trades.jsonl"
    assert manifest["datasets"]["costs"] == {
        "availability": "unavailable",
        "reason": "accounting-cost-events-unavailable",
    }
    assert model.source.artifact_schema_version == 1
    assert model.trades[0].trade_id == "trade-001"
    assert model.trades[0].identity_kind == "canonical"
    assert model.costs_availability.state is DatasetState.UNAVAILABLE
    assert summary.metrics["roi"].value == 1.0
    assert summary.metrics["mtm_mdd"].value == -10.0


@pytest.mark.parametrize(
    ("field", "records", "message"),
    [
        (
            "trades",
            [{"trade_id": "trade-0002"}, {"trade_id": "trade-0001"}],
            "strictly increasing trade_id",
        ),
        (
            "equity",
            [
                {"timestamp": "2026-07-18T01:00:00.000000Z", "equity": 1},
                {"timestamp": "2026-07-18T01:00:00.000000Z", "equity": 2},
            ],
            "strictly increasing timestamp",
        ),
    ],
)
def test_canonical_v1_writer_rejects_noncanonical_record_order(
    field: str,
    records: list[dict[str, object]],
    message: str,
) -> None:
    from ohlryn.backtest import ArtifactDataset, RunArtifact, SpecValidationError

    arguments = {
        "manifest": _manifest(),
        "trades": ArtifactDataset.present([{"trade_id": "trade-0001"}]),
        "equity": ArtifactDataset.present(
            [{"timestamp": "2026-07-18T00:00:00.000000Z", "equity": 10_000}]
        ),
    }
    arguments[field] = ArtifactDataset.present(records)

    with pytest.raises(SpecValidationError, match=message):
        RunArtifact(**arguments)


def test_canonical_v1_availability_controls_dataset_files(tmp_path: Path) -> None:
    from ohlryn.backtest import ArtifactDataset, LocalRunArtifactStore, RunArtifact

    artifact = RunArtifact(
        manifest=_manifest(),
        trades=ArtifactDataset.present(()),
        equity=ArtifactDataset.present([{"timestamp": "2026-07-18T00:00:00.000000Z", "equity": 1}]),
        costs=ArtifactDataset.present(()),
        liquidations=ArtifactDataset.not_applicable("cash-account-has-no-liquidations"),
    )

    artifact_path = LocalRunArtifactStore(tmp_path / "runs").write(artifact)
    manifest = json.loads((artifact_path / "manifest.json").read_bytes())

    assert (artifact_path / "data" / "costs.jsonl").read_bytes() == b""
    assert not (artifact_path / "data" / "liquidations.jsonl").exists()
    assert manifest["datasets"]["costs"]["availability"] == "present"
    assert manifest["datasets"]["costs"]["row_count"] == 0
    assert manifest["datasets"]["liquidations"] == {
        "availability": "not_applicable",
        "reason": "cash-account-has-no-liquidations",
    }


@pytest.mark.parametrize(
    ("equity", "message"),
    [
        (
            [{"timestamp": "2026-07-18T00:00:00Z", "equity": 10_000}],
            "canonical UTC timestamp",
        ),
        (
            [
                {
                    "timestamp": "2026-07-18T00:00:00.000000Z",
                    "equity": 10_000,
                    "cash": 10_000,
                }
            ],
            "complete and closed",
        ),
        (
            [{"timestamp": "2026-07-18T00:00:00.000000Z", "equity": -1}],
            "non-negative",
        ),
        (
            [
                {
                    "timestamp": "2026-07-18T00:00:00.000000Z",
                    "equity": 10_000,
                    # A near miss on an optional key is a producer bug, not a
                    # producer that recorded nothing.
                    "min_equtiy": 9_000,
                }
            ],
            "complete and closed",
        ),
        (
            [
                {
                    "timestamp": "2026-07-18T00:00:00.000000Z",
                    "equity": 10_000,
                    "min_equity": 10_001,
                }
            ],
            "min_equity must not exceed equity",
        ),
        (
            [
                {
                    "timestamp": "2026-07-18T00:00:00.000000Z",
                    "equity": 10_000,
                    "min_equity": "9000",
                }
            ],
            "min_equity must be a finite number",
        ),
        (
            [
                {
                    "timestamp": "2026-07-18T00:00:00.000000Z",
                    "equity": 10_000,
                    "realized_equity": True,
                }
            ],
            "realized_equity must be a finite number",
        ),
    ],
)
def test_canonical_v1_writer_cannot_publish_equity_the_reader_would_reject(
    equity: list[dict[str, object]],
    message: str,
) -> None:
    from ohlryn.backtest import ArtifactDataset, RunArtifact, SpecValidationError

    with pytest.raises(SpecValidationError, match=message):
        RunArtifact(
            manifest=_manifest(),
            trades=ArtifactDataset.present(()),
            equity=ArtifactDataset.present(equity),
        )


def test_canonical_v1_writer_requires_nonempty_equity() -> None:
    from ohlryn.backtest import ArtifactDataset, RunArtifact, SpecValidationError

    with pytest.raises(SpecValidationError, match="equity must not be empty"):
        RunArtifact(
            manifest=_manifest(),
            trades=ArtifactDataset.present(()),
            equity=ArtifactDataset.present(()),
        )


def test_canonical_v1_writer_accepts_a_terminal_zero_equity_row() -> None:
    from ohlryn.backtest import ArtifactDataset, RunArtifact

    artifact = RunArtifact(
        manifest=_manifest(),
        trades=ArtifactDataset.present(()),
        equity=ArtifactDataset.present(
            (
                {"timestamp": "2026-07-18T00:00:00.000000Z", "equity": 10_000},
                {"timestamp": "2026-07-18T01:00:00.000000Z", "equity": 0},
            )
        ),
    )

    payload = artifact.serialized_files()["data/equity.jsonl"]
    assert payload.endswith(b'{"equity":0,"timestamp":"2026-07-18T01:00:00.000000Z"}\n')


def test_canonical_v1_writer_persists_the_optional_equity_observations() -> None:
    from ohlryn.backtest import ArtifactDataset, RunArtifact

    artifact = RunArtifact(
        manifest=_manifest(),
        trades=ArtifactDataset.present(()),
        equity=ArtifactDataset.present(
            (
                {
                    "timestamp": "2026-07-18T00:00:00.000000Z",
                    "equity": 10_000,
                    # The account dipped below zero inside the observation and
                    # recovered by its close: an honest record the equity floor
                    # deliberately does not apply to.
                    "min_equity": -250.5,
                    "realized_equity": 9_900,
                },
            )
        ),
    )

    payload = artifact.serialized_files()["data/equity.jsonl"]
    assert payload == (
        b'{"equity":10000,"min_equity":-250.5,"realized_equity":9900,'
        b'"timestamp":"2026-07-18T00:00:00.000000Z"}\n'
    )


def test_canonical_v1_equity_observations_may_be_recorded_one_at_a_time() -> None:
    """A producer that tracks one of the two is not forced to invent the other."""

    from ohlryn.backtest import ArtifactDataset, RunArtifact

    artifact = RunArtifact(
        manifest=_manifest(),
        trades=ArtifactDataset.present(()),
        equity=ArtifactDataset.present(
            (
                {
                    "timestamp": "2026-07-18T00:00:00.000000Z",
                    "equity": 10_000,
                    "realized_equity": 9_900,
                },
            )
        ),
    )

    assert b"min_equity" not in artifact.serialized_files()["data/equity.jsonl"]


@pytest.mark.parametrize("name", ["trades", "equity"])
def test_artifact_requires_the_core_datasets_to_declare_presence(name: str) -> None:
    from ohlryn.backtest import ArtifactDataset, RunArtifact, SpecValidationError

    arguments = {
        "manifest": _manifest(),
        "trades": ArtifactDataset.present(()),
        "equity": ArtifactDataset.present(
            [{"timestamp": "2026-07-18T00:00:00.000000Z", "equity": 1}]
        ),
    }
    arguments[name] = ArtifactDataset.unavailable("producer-did-not-create-dataset")

    with pytest.raises(SpecValidationError, match=f"{name} dataset must be present"):
        RunArtifact(**arguments)  # type: ignore[arg-type]


def test_present_empty_trade_dataset_is_distinct_from_a_missing_one(tmp_path: Path) -> None:
    from ohlryn.backtest import (
        ArtifactDataset,
        ArtifactReader,
        DatasetState,
        LocalRunArtifactStore,
        RunArtifact,
    )

    artifact = RunArtifact(
        manifest=_manifest("empty-trades"),
        trades=ArtifactDataset.present(()),
        equity=ArtifactDataset.present([{"timestamp": "2026-07-18T00:00:00.000000Z", "equity": 1}]),
    )

    artifact_path = LocalRunArtifactStore(tmp_path / "runs").write(artifact)
    model = ArtifactReader().read(artifact_path)

    assert (artifact_path / "data" / "trades.jsonl").read_bytes() == b""
    assert model.trades_availability.state is DatasetState.PRESENT
    assert model.trades == ()


def test_the_run_summary_lives_with_the_publication_and_not_in_the_artifact() -> None:
    """A summary is a convenience for one caller; the artifact is for every reader.

    Known gap: the publication holds its report as an ordinary attribute. The
    narrow runner deep-froze it and checked it was strict-JSON representable, so
    a summary carrying a NaN or aliasing a caller's mutable mapping was refused
    at construction. Nothing does that now.
    """

    from ohlryn.backtest import RunArtifact
    from ohlryn.backtest.engine import EngineRunPublication

    assert "report" not in RunArtifact.__dataclass_fields__
    assert "report" in EngineRunPublication.__dataclass_fields__


@pytest.mark.parametrize(
    "field",
    ["strategy_fingerprints", "data_fingerprints"],
)
def test_manifest_fingerprint_mappings_must_be_objects(field: str) -> None:
    from ohlryn.backtest import SpecValidationError

    with pytest.raises(SpecValidationError, match=f"{field} must be an object"):
        replace(_manifest(), **{field: [("alpha", _FINGERPRINT_A)]})


def _order_record(index: int, **overrides):
    record = {
        "event_id": f"run-001:order:{index:08d}",
        "trade_id": "trade-0001",
        "timestamp": "2026-07-18T00:00:00.000000Z",
        "effect": "open",
        "requested_price": 100.0,
        "fill_price": 100.5,
        "quantity": 2.0,
        "realized_pnl": 0.0,
    }
    record.update(overrides)
    return record


def test_a_run_artifact_carries_the_orders_that_built_its_trades() -> None:
    from dataclasses import replace as dataclass_replace

    from ohlryn.backtest import ArtifactDataset

    artifact = dataclass_replace(
        _artifact(),
        orders=ArtifactDataset.present([_order_record(0), _order_record(1, effect="close")]),
    )

    files = artifact.serialized_files()
    manifest = json.loads(files["manifest.json"])

    assert "data/orders.jsonl" in files
    assert manifest["datasets"]["orders"]["ordering_key"] == "event_id"
    assert manifest["datasets"]["orders"]["row_count"] == 2


def test_orders_default_to_a_declared_absence_like_the_other_optional_streams() -> None:
    artifact = _artifact()

    manifest = json.loads(artifact.serialized_files()["manifest.json"])

    # A run that indexes no order stream says so, the same way costs and
    # liquidations do. Silence is not the same claim as an empty stream.
    assert manifest["datasets"]["orders"]["availability"] == "unavailable"
    assert manifest["datasets"]["orders"]["reason"]


def test_orders_require_strictly_increasing_event_ids() -> None:
    from dataclasses import replace as dataclass_replace

    from ohlryn.backtest import ArtifactDataset, SpecValidationError

    with pytest.raises(SpecValidationError, match="strictly increasing event_id"):
        dataclass_replace(
            _artifact(),
            orders=ArtifactDataset.present([_order_record(1), _order_record(0)]),
        )


def test_a_manifest_refuses_a_spec_that_only_has_the_right_method_names() -> None:
    """The gate is structural, so it has to check more than that four names exist.

    `RunSpec` is `runtime_checkable`, and `isinstance` against such a Protocol
    asks only whether the attributes are present. On its own that would let a
    manifest attest an object that answers nothing meaningful -- and store
    whatever its `copy()` returned as the spec it claims to reproduce.
    """

    from ohlryn.backtest import RunManifest
    from ohlryn.backtest._validation import SpecValidationError
    from ohlryn.backtest.spec import RunSpec, SpecProvenance

    class LooksCloseEnough:
        reporting_currency = "USDT"

        def fingerprint(self) -> str:
            return "f" * 64

        def snapshot(self) -> Mapping[str, object]:
            return {}

        def provenance(self) -> object:
            return None

        def copy(self) -> object:
            return "not a spec at all"

    assert isinstance(LooksCloseEnough(), RunSpec), "the name check alone lets this through"

    with pytest.raises(SpecValidationError, match="declare provenance as SpecProvenance"):
        RunManifest(
            run_id="run-001",
            created_at=datetime(2026, 7, 18, tzinfo=UTC),
            spec=LooksCloseEnough(),  # type: ignore[arg-type]
            strategy_fingerprints={"alpha": _FINGERPRINT_A},
            data_fingerprints={"BTC-USDT": _FINGERPRINT_A},
        )

    class CopiesIntoSomethingElse(LooksCloseEnough):
        def provenance(self) -> SpecProvenance:
            return SpecProvenance(strategy_ids=("alpha",), data_ids=("BTC-USDT",))

    with pytest.raises(SpecValidationError, match="copy must be the same type"):
        RunManifest(
            run_id="run-001",
            created_at=datetime(2026, 7, 18, tzinfo=UTC),
            spec=CopiesIntoSomethingElse(),  # type: ignore[arg-type]
            strategy_fingerprints={"alpha": _FINGERPRINT_A},
            data_fingerprints={"BTC-USDT": _FINGERPRINT_A},
        )
