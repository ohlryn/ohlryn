"""Research WFA result and schedule bookkeeping for an adjacent JSON schedule."""

from __future__ import annotations

import json
import operator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, cast

from ohlryn._validation import SpecValidationError

UpdateMode = Literal["full", "incremental", "regenerate", "skip"]
_CONDITIONS = {
    "lt": operator.lt,
    "le": operator.le,
    "gt": operator.gt,
    "ge": operator.ge,
    "eq": operator.eq,
    "ne": operator.ne,
}
_WINDOW_KEYS = ("start", "end", "source", "params")


def apply_derived_params(params: dict[str, Any], rules: dict[str, Any]) -> None:
    """Apply sidecar boolean rules to a candidate or scheduled parameter set."""

    for target, rule in rules.items():
        source = params.get(rule["source"])
        if source is not None:
            try:
                operation = _CONDITIONS[rule["condition"]]
            except KeyError as exc:
                raise SpecValidationError(
                    f"unknown derived parameter condition {exc.args[0]!r}"
                ) from exc
            params[target] = operation(source, rule["value"])


def results_to_schedule(
    results: list[dict[str, Any]],
    *,
    data_start: str,
    bool_params: list[str] | None = None,
    derived_params: dict[str, Any] | None = None,
    test_days: int | None = None,
    coverage_end: datetime | None = None,
) -> list[dict[str, Any]]:
    """Project decided windows, marking skipped intervals and carried values."""

    if not results:
        raise SpecValidationError("WFA has no selected window from which to build a schedule")
    schedule: list[dict[str, Any]] = []
    for result in results:
        start, end = result["test"].split("~")
        params = dict(result["best_params"])
        for name in bool_params or []:
            if name in params:
                params[name] = bool(params[name])
        if derived_params:
            apply_derived_params(params, derived_params)
        schedule.append(
            {
                "start": start + "T00:00:00+00:00",
                "end": end + "T00:00:00+00:00",
                "params": params,
                "source": "wfa",
            }
        )

    last_start = datetime.fromisoformat(schedule[-1]["start"])
    last_end = datetime.fromisoformat(schedule[-1]["end"])
    if test_days is not None:
        planned_end = last_start + timedelta(days=test_days)
    elif len(schedule) >= 2:
        previous = schedule[-2]
        planned_end = last_start + (
            datetime.fromisoformat(previous["end"]) - datetime.fromisoformat(previous["start"])
        )
    else:
        planned_end = last_end
    schedule[-1]["end"] = max(planned_end, last_end).isoformat()

    bridged: list[dict[str, Any]] = []
    for entry, next_entry in zip(schedule, schedule[1:], strict=False):
        bridged.append(entry)
        if entry["end"] != next_entry["start"]:
            bridged.append(
                {
                    "start": entry["end"],
                    "end": next_entry["start"],
                    "params": dict(entry["params"]),
                    "source": "bridge",
                }
            )
    bridged.append(schedule[-1])
    schedule = bridged

    if coverage_end is not None and test_days is not None:
        while datetime.fromisoformat(schedule[-1]["end"]) < coverage_end:
            tail = datetime.fromisoformat(schedule[-1]["end"])
            schedule.append(
                {
                    "start": tail.isoformat(),
                    "end": min(tail + timedelta(days=test_days), coverage_end).isoformat(),
                    "params": dict(schedule[-1]["params"]),
                    "source": "carry_forward",
                }
            )

    first = dict(schedule[0])
    first["start"] = f"{data_start}T00:00:00+00:00"
    first["end"] = schedule[0]["start"]
    first["source"] = "prefix"
    # The first winner sees the whole training period. Using it before its OOS
    # interval would bring future information into the earlier prefix. An
    # empty override retains the canonical strategy's base parameters there.
    first["params"] = {}
    schedule.insert(0, first)
    return schedule


def write_schedule_json(schedule: list[dict[str, Any]], path: Path) -> None:
    """Write one stable JSON line per interval, preserving parameter value types."""

    rows = []
    for entry in schedule:
        unknown = set(entry) - set(_WINDOW_KEYS)
        if unknown:
            raise SpecValidationError(
                f"schedule window states unknown field {sorted(unknown)[0]!r}"
            )
        rows.append(
            "  "
            + json.dumps(
                {key: entry[key] for key in _WINDOW_KEYS if key in entry},
                ensure_ascii=False,
                allow_nan=False,
            )
        )
    path.write_text("[\n" + ",\n".join(rows) + "\n]\n", encoding="utf-8")


def check_schedule(path: Path, *, expected_n_entries: int, now: datetime) -> str:
    """Distinguish missing/inconsistent schedules from genuinely expired ones."""

    if not path.exists():
        return "missing"
    entries = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(entries, list) or not entries:
        return "missing"
    evaluated = [entry for entry in entries if entry.get("source") != "carry_forward"]
    if len(evaluated) != expected_n_entries:
        return "inconsistent"
    last_end = datetime.fromisoformat((evaluated or entries)[-1]["end"])
    if last_end.tzinfo is None:
        last_end = last_end.replace(tzinfo=UTC)
    return "expired" if last_end <= now else "valid"


def detect_update_mode(
    results_path: Path,
    schedule_path: Path,
    *,
    config_hash: str,
    expected_n_entries: int,
    now: datetime,
    force: bool,
) -> UpdateMode:
    """Choose the same full/incremental/regenerate/skip lifecycle as Vector."""

    if force or not results_path.exists():
        return "full"
    stored = json.loads(results_path.read_text(encoding="utf-8"))
    if not isinstance(stored, dict) or stored.get("config_hash") != config_hash:
        return "full"
    state = check_schedule(schedule_path, expected_n_entries=expected_n_entries, now=now)
    return cast(
        UpdateMode,
        {
            "missing": "regenerate",
            "inconsistent": "regenerate",
            "expired": "incremental",
            "valid": "skip",
        }[state],
    )
