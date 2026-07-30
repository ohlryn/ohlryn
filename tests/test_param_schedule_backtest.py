"""A referenced parameter schedule swaps a strategy's parameters mid-run.

The interval semantics live in the published ``ParameterScheduleSpec`` contract:
half-open UTC intervals, an explicit gap and after-end policy, and a strategy
that owns whether a parameter may be scheduled at all and what changing it
costs. These tests pin the mechanism against that contract -- what a window
contains, and the walk-forward search that produced it, belong to the caller.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from _toy_backtest import build_inputs

_FINGERPRINT = "a" * 64
_CANDLE = {"open": 10, "high": 11, "low": 9.5, "close": 10.5}
_CANDLES = [dict(_CANDLE) for _ in range(6)]


def _scheduled_strategy(record_path: Path) -> str:
    """A strategy whose exit candle is a scheduled, indicator-rebuilding parameter."""

    return f"""
from ohlryn.strategy import IStrategy

class ToyStrategy(IStrategy):
    can_short = False
    exit_on = 2
    note = 0.0
    parameter_contracts = {{
        "exit_on": {{
            "kind": "number",
            "schedulable": True,
            "effect": "recompute-indicators",
        }},
        "note": {{"kind": "number", "schedulable": True, "effect": "runtime-only"}},
        "sealed": {{"kind": "number", "schedulable": False, "effect": "runtime-only"}},
    }}
    sealed = 0.0

    def _record(self, line):
        with open({str(record_path)!r}, "a", encoding="utf-8") as handle:
            handle.write(line + "\\n")

    async def bot_end(self):
        self._record(f"end:{{self.exit_on}}:{{self.note}}")

    async def calculate_indicators(self, pair, dataframe):
        self._record(f"pass:{{self.exit_on}}:{{self.note}}")
        return dataframe.copy()

    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["enter_long"] = [position == 0 for position in range(len(rows))]
        return rows

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = [position + 1 == self.exit_on for position in range(len(rows))]
        return rows
""".lstrip()


def _hour(hour: int) -> str:
    return f"2026-01-01T{hour:02d}:00:00Z"


def _entry(
    start_hour: int,
    end_hour: int,
    parameters: dict[str, object],
    effects: dict[str, str],
) -> dict[str, object]:
    return {
        "start": _hour(start_hour),
        "end": _hour(end_hour),
        "parameters": parameters,
        "effects": effects,
    }


def _document(
    entries: list[dict[str, object]],
    *,
    gap_policy: str = "use-base-parameters",
    after_end_policy: str = "hold-last",
    strategy_id: str = "toy",
    **overrides: object,
) -> dict[str, object]:
    document: dict[str, object] = {
        "schema_version": 1,
        "schedule_id": "toy-wfa-2026-01",
        "strategy_id": strategy_id,
        "provenance": {
            "wfa_run_id": "wfa-2026-01",
            "run_artifact_fingerprint": _FINGERPRINT,
        },
        "gap_policy": gap_policy,
        "after_end_policy": after_end_policy,
        "entries": entries,
    }
    document.update(overrides)
    return document


def _records_path(tmp_path: Path) -> Path:
    return tmp_path / "records.txt"


def _inputs(
    tmp_path: Path,
    document: object,
    *,
    source: str = "toy.schedule.jsonc",
    payload_extra: dict[str, object] | None = None,
):
    if document is not None:
        (tmp_path / "toy.schedule.jsonc").write_text(json.dumps(document), encoding="utf-8")
    return build_inputs(
        tmp_path,
        candles=_CANDLES,
        strategy_source=_scheduled_strategy(_records_path(tmp_path)),
        strategy_extra={
            "parameter_schedule": {"source": source},
            **(payload_extra or {}),
        },
    )


def _lines(tmp_path: Path) -> list[str]:
    return _records_path(tmp_path).read_text(encoding="utf-8").splitlines()


# One interval owns the first three candles and holds the exit far enough out
# that nothing exits inside it; the second owns the rest and exits on candle 4.
_TWO_INTERVALS = [
    _entry(0, 3, {"exit_on": 5}, {"exit_on": "recompute-indicators"}),
    _entry(3, 6, {"exit_on": 4}, {"exit_on": "recompute-indicators"}),
]


class TestScheduledExecution:
    def test_a_scheduled_rebuild_moves_the_signal_it_feeds(self, tmp_path: Path) -> None:
        """The interval's value, not the class default, decides where the exit lands."""

        from ohlryn.backtest import run_backtest

        inputs = _inputs(tmp_path, _document(_TWO_INTERVALS))

        trade = run_backtest(inputs).artifact.trades.records[0]

        # Base ``exit_on`` is 2, which would have signalled on candle 2 and
        # filled on candle 3.
        assert trade["exit_signal_time"] == "2026-01-01T03:00:00.000000Z"
        assert trade["exit_time"] == "2026-01-01T04:00:00.000000Z"

    def test_the_pass_runs_once_per_boundary_not_once_per_candle(self, tmp_path: Path) -> None:
        """Rebuilding costs the run one pass per crossing, whatever the history."""

        from ohlryn.backtest import run_backtest

        inputs = _inputs(tmp_path, _document(_TWO_INTERVALS))

        run_backtest(inputs)

        assert _lines(tmp_path) == ["pass:5:0.0", "pass:4:0.0", "end:4:0.0"]

    def test_a_runtime_only_change_swaps_the_value_without_rebuilding(
        self, tmp_path: Path
    ) -> None:
        """A runtime-only parameter reaches the instance but does not re-publish.

        Its declared cost is that existing indicator state stays valid, so the
        swap must not pay for a pass it does not need.
        """

        from ohlryn.backtest import run_backtest

        effects = {"exit_on": "recompute-indicators", "note": "runtime-only"}
        entries = [
            _entry(0, 3, {"exit_on": 4, "note": 1.0}, effects),
            _entry(3, 6, {"exit_on": 4, "note": 2.0}, effects),
        ]
        inputs = _inputs(tmp_path, _document(entries))

        run_backtest(inputs)

        assert _lines(tmp_path) == ["pass:4:1.0", "end:4:2.0"]

    def test_a_gap_falls_back_to_the_configured_parameters(self, tmp_path: Path) -> None:
        """Outside every interval a strategy runs as configured, not as last scheduled."""

        from ohlryn.backtest import run_backtest

        entries = [
            _entry(0, 2, {"exit_on": 6}, {"exit_on": "recompute-indicators"}),
            _entry(5, 6, {"exit_on": 6}, {"exit_on": "recompute-indicators"}),
        ]
        inputs = _inputs(
            tmp_path,
            _document(entries),
            payload_extra={"strategy_params": {"exit_on": 4}},
        )

        run_backtest(inputs)

        # Candle 3 opens the gap, restoring the configured exit_on of 4; candle 6
        # re-enters the schedule.
        assert _lines(tmp_path) == ["pass:6:0.0", "pass:4:0.0", "pass:6:0.0", "end:6:0.0"]


class TestAfterEnd:
    def test_hold_last_keeps_the_final_interval(self, tmp_path: Path) -> None:
        from ohlryn.backtest import run_backtest

        entries = [_entry(0, 2, {"exit_on": 4}, {"exit_on": "recompute-indicators"})]
        inputs = _inputs(tmp_path, _document(entries, after_end_policy="hold-last"))

        run_backtest(inputs)

        assert _lines(tmp_path) == ["pass:4:0.0", "end:4:0.0"]

    def test_use_base_parameters_restores_the_injected_configuration(
        self, tmp_path: Path
    ) -> None:
        """Falling back means falling back to what this run configured."""

        from ohlryn.backtest import run_backtest

        entries = [_entry(0, 2, {"exit_on": 6}, {"exit_on": "recompute-indicators"})]
        inputs = _inputs(
            tmp_path,
            _document(entries, after_end_policy="use-base-parameters"),
            payload_extra={"strategy_params": {"exit_on": 4}},
        )

        run_backtest(inputs)

        assert _lines(tmp_path) == ["pass:6:0.0", "pass:4:0.0", "end:4:0.0"]

    def test_reject_fails_the_run_rather_than_guessing(self, tmp_path: Path) -> None:
        from ohlryn.backtest import BacktestRunError, run_backtest

        entries = [_entry(0, 2, {"exit_on": 2}, {"exit_on": "recompute-indicators"})]
        inputs = _inputs(tmp_path, _document(entries, after_end_policy="reject"))

        with pytest.raises(BacktestRunError, match="past the end of its schedule"):
            run_backtest(inputs)


class TestGapPolicy:
    def test_reject_fails_on_the_first_uncovered_candle(self, tmp_path: Path) -> None:
        from ohlryn.backtest import BacktestRunError, run_backtest

        entries = [
            _entry(1, 3, {"exit_on": 2}, {"exit_on": "recompute-indicators"}),
        ]
        inputs = _inputs(
            tmp_path, _document(entries, gap_policy="reject", after_end_policy="hold-last")
        )

        # Candle 1 opens before the first interval, which is a gap like any other.
        with pytest.raises(BacktestRunError, match="rejects a gap"):
            run_backtest(inputs)


class TestContractEnforcement:
    @pytest.mark.parametrize(
        ("parameters", "effects", "message"),
        [
            (
                {"sealed": 1.0},
                {"sealed": "runtime-only"},
                "declared as not schedulable",
            ),
            (
                {"warmup_bars": 3},
                {"warmup_bars": "runtime-only"},
                "has no declared parameter contract",
            ),
            (
                {"exit_on": 4},
                {"exit_on": "runtime-only"},
                "declares effect runtime-only",
            ),
            (
                {"exit_on": True},
                {"exit_on": "recompute-indicators"},
                "is a boolean, which its contract declares as number",
            ),
            (
                {"exit_on": 4.5},
                {"exit_on": "recompute-indicators"},
                "is not a integer",
            ),
        ],
    )
    def test_a_scheduled_key_must_satisfy_its_contract(
        self, tmp_path: Path, parameters: dict, effects: dict, message: str
    ) -> None:
        from ohlryn.backtest import BacktestRunError, run_backtest

        inputs = _inputs(tmp_path, _document([_entry(0, 6, parameters, effects)]))

        with pytest.raises(BacktestRunError, match=message):
            run_backtest(inputs)

    def test_a_schedule_must_name_the_strategy_it_is_attached_to(self, tmp_path: Path) -> None:
        from ohlryn.backtest import BacktestRunError, run_backtest

        document = _document(_TWO_INTERVALS, strategy_id="other")
        inputs = _inputs(tmp_path, document)

        with pytest.raises(BacktestRunError, match="names strategy other, not toy"):
            run_backtest(inputs)


class TestDocumentShape:
    @pytest.mark.parametrize(
        ("document", "message"),
        [
            ({"schema_version": 2}, "schema_version must be 1"),
            ({"gap_policy": "carry-forward"}, "gap_policy must be"),
            ({"after_end_policy": "extend"}, "after_end_policy must be"),
            ({"entries": []}, "entries must be a non-empty array"),
            (
                {"provenance": {"wfa_run_id": "wfa-2026-01"}},
                "provenance must declare exactly",
            ),
            ({"schedule_id": "  "}, "schedule_id must be a non-empty exact string"),
            (
                {"schedule_id": "toy\u0001"},
                "schedule_id must not contain Unicode control characters",
            ),
            (
                {
                    "provenance": {
                        "wfa_run_id": " ",
                        "run_artifact_fingerprint": _FINGERPRINT,
                    }
                },
                "provenance wfa_run_id must be a non-empty exact string",
            ),
            (
                {
                    "provenance": {
                        "wfa_run_id": "wfa-2026-01",
                        "run_artifact_fingerprint": "A" * 64,
                    }
                },
                "run_artifact_fingerprint must be a lowercase sha256 digest",
            ),
        ],
    )
    def test_a_malformed_document_fails_closed(
        self, tmp_path: Path, document: dict, message: str
    ) -> None:
        from ohlryn.backtest import BacktestRunError, run_backtest

        inputs = _inputs(tmp_path, {**_document(_TWO_INTERVALS), **document})

        with pytest.raises(BacktestRunError, match=message):
            run_backtest(inputs)

    @pytest.mark.parametrize(
        ("entries", "message"),
        [
            (
                [_entry(3, 3, {"exit_on": 4}, {"exit_on": "recompute-indicators"})],
                "must start before it ends",
            ),
            (
                [
                    _entry(0, 4, {"exit_on": 4}, {"exit_on": "recompute-indicators"}),
                    _entry(2, 6, {"exit_on": 5}, {"exit_on": "recompute-indicators"}),
                ],
                "overlaps or is out of order",
            ),
            (
                [_entry(0, 6, {"exit_on": 4}, {"note": "runtime-only"})],
                "effect keys must be exactly its parameter keys",
            ),
            (
                [_entry(0, 6, {"exit_on": "4"}, {"exit_on": "recompute-indicators"})],
                "must be a number or a boolean",
            ),
            (
                [_entry(0, 6, {}, {})],
                "parameters must be a non-empty object",
            ),
        ],
    )
    def test_malformed_intervals_fail_closed(
        self, tmp_path: Path, entries: list, message: str
    ) -> None:
        from ohlryn.backtest import BacktestRunError, run_backtest

        inputs = _inputs(tmp_path, _document(entries))

        with pytest.raises(BacktestRunError, match=message):
            run_backtest(inputs)

    def test_a_naive_instant_is_not_a_utc_instant(self, tmp_path: Path) -> None:
        from ohlryn.backtest import BacktestRunError, run_backtest

        entry = _entry(0, 6, {"exit_on": 4}, {"exit_on": "recompute-indicators"})
        entry["start"] = "2026-01-01T00:00:00"
        inputs = _inputs(tmp_path, _document([entry]))

        with pytest.raises(BacktestRunError, match="must be an RFC 3339 UTC instant"):
            run_backtest(inputs)

    def test_a_calendrically_impossible_instant_is_a_public_run_error(
        self, tmp_path: Path
    ) -> None:
        """The published pattern fixes the shape but not the field ranges."""

        from ohlryn.backtest import BacktestRunError, run_backtest

        entry = _entry(0, 6, {"exit_on": 4}, {"exit_on": "recompute-indicators"})
        entry["start"] = "2026-02-30T00:00:00Z"
        inputs = _inputs(tmp_path, _document([entry]))

        with pytest.raises(BacktestRunError, match="must be an RFC 3339 UTC instant"):
            run_backtest(inputs)

    @pytest.mark.parametrize(
        ("source", "message"),
        [
            ("/etc/passwd", "must be relative to its config"),
            ("../../../etc/passwd", "must stay beside its config"),
            ("..", "must stay beside its config"),
        ],
    )
    def test_a_source_outside_the_config_directory_is_refused(
        self, tmp_path: Path, source: str, message: str
    ) -> None:
        """The one path taken from config content is contained like the workspace is."""

        from ohlryn.backtest import BacktestRunError, run_backtest

        inputs = _inputs(tmp_path, _document(_TWO_INTERVALS), source=source)

        with pytest.raises(BacktestRunError, match=message):
            run_backtest(inputs)

    def test_a_symlinked_source_is_refused(self, tmp_path: Path) -> None:
        from ohlryn.backtest import BacktestRunError, run_backtest

        # The link points at a valid schedule beside the config, so nothing but
        # the link itself is left to refuse it.
        inputs = _inputs(tmp_path, _document(_TWO_INTERVALS), source="linked.schedule.jsonc")
        (tmp_path / "linked.schedule.jsonc").symlink_to(tmp_path / "toy.schedule.jsonc")

        with pytest.raises(BacktestRunError, match="must be a regular file"):
            run_backtest(inputs)

    def test_an_unreadable_source_is_a_public_run_error(self, tmp_path: Path) -> None:
        from ohlryn.backtest import BacktestRunError, run_backtest

        inputs = _inputs(tmp_path, None, source="absent.schedule.jsonc")

        with pytest.raises(BacktestRunError, match="cannot read strategy toy parameter_schedule"):
            run_backtest(inputs)

    @pytest.mark.parametrize(
        ("reference", "message"),
        [
            ({}, "must declare exactly a source"),
            ({"source": "a.jsonc", "extra": 1}, "must declare exactly a source"),
            ({"source": "  "}, "source must be a non-blank string"),
        ],
    )
    def test_the_reference_itself_is_closed(
        self, tmp_path: Path, reference: dict, message: str
    ) -> None:
        from ohlryn.backtest import BacktestRunError, run_backtest

        records = tmp_path / "records.txt"
        inputs = build_inputs(
            tmp_path,
            candles=_CANDLES,
            strategy_source=_scheduled_strategy(records),
            strategy_extra={"parameter_schedule": reference},
        )

        with pytest.raises(BacktestRunError, match=message):
            run_backtest(inputs)


class TestProvenance:
    """A run has to attest the windows it executed, not the filename it read."""

    def _digest(self, tmp_path: Path, exit_on: int) -> tuple[str, str]:
        from ohlryn.backtest import run_backtest

        tmp_path.mkdir(parents=True, exist_ok=True)
        entries = [_entry(0, 6, {"exit_on": exit_on}, {"exit_on": "recompute-indicators"})]
        result = run_backtest(_inputs(tmp_path, _document(entries)))
        manifest = result.artifact.manifest
        return (
            manifest.schedule_fingerprints["toy"],
            result.artifact.trades.records[0]["exit_time"],
        )

    def test_a_different_schedule_produces_a_different_manifest(self, tmp_path: Path) -> None:
        """Two runs that trade differently must not attest identically.

        Everything else here is byte-identical between the runs: the config, the
        strategy source, the candles, the run identity, the build, and the seed.
        Only the referenced document differs, and it decides where the exit lands.
        """

        first_fingerprint, first_exit = self._digest(tmp_path / "first", 3)
        second_fingerprint, second_exit = self._digest(tmp_path / "second", 4)

        assert first_exit != second_exit
        assert first_fingerprint != second_fingerprint

    def test_the_same_schedule_reproduces_its_fingerprint(self, tmp_path: Path) -> None:
        assert self._digest(tmp_path / "first", 3) == self._digest(tmp_path / "second", 3)

    def test_a_run_without_a_schedule_attests_an_empty_mapping(self, tmp_path: Path) -> None:
        from _toy_backtest import build_inputs

        from ohlryn.backtest import run_backtest

        result = run_backtest(
            build_inputs(
                tmp_path,
                candles=_CANDLES,
                strategy_source=_scheduled_strategy(_records_path(tmp_path)),
            )
        )

        assert dict(result.artifact.manifest.schedule_fingerprints) == {}


def test_the_published_schemas_own_valid_example_loads() -> None:
    """The code path and the published schema must accept the same documents.

    The runtime carries no JSON Schema dependency, so the loader is the schema's
    executable half rather than a check on top of it. The fixture the shared
    config contract validates against the schema is therefore the one document
    that must round-trip here, or the two halves have drifted.
    """

    from ohlryn.backtest.schedule import load_parameter_schedule

    fixture = (
        Path(__file__).parent / "fixtures" / "shared_config" / "valid-parameter_schedule.json"
    )

    schedule = load_parameter_schedule(fixture.read_text(encoding="utf-8"))

    assert schedule.strategy_id == "momentum-btc"
    assert schedule.gap_policy == "use-base-parameters"
    assert schedule.after_end_policy == "hold-last"
    assert schedule.scheduled_keys == {"lookback", "risk_enabled"}
    assert schedule.recomputed_keys == {"lookback"}


class TestSeveralInstruments:
    def test_a_boundary_rebuilds_every_instrument_the_strategy_trades(
        self, tmp_path: Path
    ) -> None:
        """One schedule belongs to a strategy, not to one of its instruments."""

        from _toy_backtest import build_multi_instrument_inputs

        from ohlryn.backtest import run_backtest

        (tmp_path / "toy.schedule.jsonc").write_text(
            json.dumps(_document(_TWO_INTERVALS)), encoding="utf-8"
        )
        inputs = build_multi_instrument_inputs(
            tmp_path,
            candles_by_instrument={
                "AAA-USDT": list(_CANDLES),
                "BBB-USDT": list(_CANDLES),
            },
            strategy_source=_scheduled_strategy(_records_path(tmp_path)),
            strategies=[
                {
                    "id": "toy",
                    "instrument_ids": ["AAA-USDT", "BBB-USDT"],
                    "parameter_schedule": {"source": "toy.schedule.jsonc"},
                }
            ],
            initial_cash=1000,
        )

        run_backtest(inputs)

        # One pass per instrument before the loop, one more per instrument at the
        # boundary, and one bot_end per instance.
        lines = _lines(tmp_path)
        assert [line for line in lines if line.startswith("pass:")] == [
            "pass:5:0.0",
            "pass:5:0.0",
            "pass:4:0.0",
            "pass:4:0.0",
        ]

    def test_a_schedule_covers_its_own_strategy_not_the_whole_timeline(
        self, tmp_path: Path
    ) -> None:
        """Another instrument's candles are not moments this strategy has to cover.

        The run's timeline is the union of every instrument's candles, so a
        schedule that covers its own strategy exactly would otherwise be
        rejected for a gap at a moment it never runs in.
        """

        from _toy_backtest import build_multi_instrument_inputs

        from ohlryn.backtest import run_backtest

        # ``toy`` trades three candles; ``plain`` trades six, so the union
        # timeline runs three hours past the end of toy's schedule.
        (tmp_path / "toy.schedule.jsonc").write_text(
            json.dumps(
                _document(
                    [_entry(0, 3, {"exit_on": 2}, {"exit_on": "recompute-indicators"})],
                    gap_policy="reject",
                    after_end_policy="reject",
                )
            ),
            encoding="utf-8",
        )
        inputs = build_multi_instrument_inputs(
            tmp_path,
            candles_by_instrument={
                "AAA-USDT": _CANDLES[:3],
                "BBB-USDT": list(_CANDLES),
            },
            strategy_source=_scheduled_strategy(_records_path(tmp_path)),
            strategies=[
                {
                    "id": "toy",
                    "instrument_ids": ["AAA-USDT"],
                    "parameter_schedule": {"source": "toy.schedule.jsonc"},
                },
                {"id": "plain", "instrument_ids": ["BBB-USDT"]},
            ],
            initial_cash=1000,
        )

        result = run_backtest(inputs)

        assert sorted(
            trade["strategy_id"] for trade in result.artifact.trades.records
        ) == ["plain", "toy"]

    def test_a_schedule_leaves_an_unscheduled_strategy_alone(self, tmp_path: Path) -> None:
        from _toy_backtest import build_multi_instrument_inputs

        from ohlryn.backtest import run_backtest

        (tmp_path / "toy.schedule.jsonc").write_text(
            json.dumps(_document(_TWO_INTERVALS)), encoding="utf-8"
        )
        inputs = build_multi_instrument_inputs(
            tmp_path,
            candles_by_instrument={"AAA-USDT": list(_CANDLES)},
            strategy_source=_scheduled_strategy(_records_path(tmp_path)),
            strategies=[
                {
                    "id": "toy",
                    "instrument_ids": ["AAA-USDT"],
                    "parameter_schedule": {"source": "toy.schedule.jsonc"},
                },
                {"id": "plain", "instrument_ids": ["AAA-USDT"]},
            ],
            initial_cash=1000,
        )

        run_backtest(inputs)

        # Runs prepare in traversal order, which sorts by instrument then by
        # strategy id, so the unscheduled strategy publishes first. It never
        # rebuilds and keeps the exit_on it was configured with, while the
        # scheduled one publishes again at its boundary.
        assert _lines(tmp_path) == [
            "pass:2:0.0",
            "pass:5:0.0",
            "pass:4:0.0",
            "end:4:0.0",
            "end:2:0.0",
        ]


class _ReadCounter:
    __slots__ = ("count",)

    def __init__(self) -> None:
        self.count = 0


class _CountingEntry:
    """A schedule entry that reports how often its interval bounds were read."""

    __slots__ = ("_counter", "_entry")

    def __init__(self, entry: object, counter: _ReadCounter) -> None:
        self._entry = entry
        self._counter = counter

    @property
    def start(self):
        self._counter.count += 1
        return self._entry.start

    @property
    def end(self):
        self._counter.count += 1
        return self._entry.end


def test_resolution_does_not_rescan_the_schedule_for_every_candle() -> None:
    """A run's resolution cost must not be its windows times its candles.

    The real workload is dozens of windows over hundreds of thousands of
    candles, where rescanning the schedule per candle is the difference between
    a linear run and a quadratic one. Because the intervals are chronological
    and the simulation clock only moves forward, each interval need be looked at
    once for the whole run.
    """

    from datetime import UTC, datetime, timedelta

    from ohlryn.backtest.schedule import (
        ParameterSchedule,
        ParameterScheduleCursor,
        ScheduleEntry,
    )

    epoch = datetime(2026, 1, 1, tzinfo=UTC)
    windows = 70
    candles_per_window = 100
    counter = _ReadCounter()
    entries = [
        _CountingEntry(
            ScheduleEntry(
                start=epoch + timedelta(hours=index * candles_per_window),
                end=epoch + timedelta(hours=(index + 1) * candles_per_window),
                parameters={"exit_on": index + 2},
                effects={"exit_on": "recompute-indicators"},
            ),
            counter,
        )
        for index in range(windows)
    ]
    schedule = ParameterSchedule(
        schedule_id="scale",
        strategy_id="toy",
        gap_policy="use-base-parameters",
        after_end_policy="hold-last",
        entries=entries,
        provenance={"wfa_run_id": "wfa", "run_artifact_fingerprint": _FINGERPRINT},
    )
    cursor = ParameterScheduleCursor(schedule)
    moments = [epoch + timedelta(hours=hour) for hour in range(windows * candles_per_window)]

    resolved = [cursor.index_for(moment) for moment in moments]

    assert resolved[0] == 0
    assert resolved[-1] == windows - 1
    # A rescan would cost about windows * len(moments) / 2 reads.
    assert counter.count <= 2 * (windows + len(moments))


def test_a_run_without_a_schedule_never_resolves_an_interval(tmp_path: Path) -> None:
    """The whole mechanism stays out of a run that did not reference a schedule."""

    from ohlryn.backtest import run_backtest

    records = tmp_path / "records.txt"
    inputs = build_inputs(
        tmp_path,
        candles=_CANDLES,
        strategy_source=_scheduled_strategy(records),
    )

    run_backtest(inputs)

    assert _lines(tmp_path) == ["pass:2:0.0", "end:2:0.0"]
