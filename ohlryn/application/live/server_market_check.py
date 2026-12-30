"""Judge, fill and place a server's market data. The server runs this file's source.

Only the standard library is imported at load time: the server's own python3 starts it, and
``judge`` runs in a deployed release, which has pandas.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

COMPLETE = "complete"
BACKTEST_WINDOW = "backtest-window"
PRESENT = "present"
ABSENT = "absent"
SHORT = "short"
UNREAD = "unread"
_ORIGIN_ANSWER = ".origin-answer.json"


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def read_open_seconds(path: Path) -> list[int]:
    import pandas as pd

    dates = pd.read_feather(path, columns=["date"])["date"].astype("datetime64[ns, UTC]")
    return sorted({stamp // 1_000_000_000 for stamp in dates.astype("int64").tolist()})


def judge(
    data_root: Path,
    wanted: Mapping[str, Any],
    read_opens: Callable[[Path], list[int]] | None,
) -> str:
    path = data_root / wanted["name"]
    if not path.is_file():
        return ABSENT
    if wanted["kind"] == "file":
        return PRESENT
    if read_opens is None:
        return BACKTEST_WINDOW if sha256(path) == wanted["sha256"] else UNREAD
    opens = read_opens(path)
    if wanted["kind"] == "candles":
        complete = _candles_fill_window(path, wanted, opens)
    else:
        complete = _funding_observed_through_window(path, wanted)
    if complete:
        return COMPLETE
    return BACKTEST_WINDOW if _holds_what_the_backtest_read(wanted, opens) else SHORT


def _candles_fill_window(path: Path, wanted: Mapping[str, Any], opens: Sequence[int]) -> bool:
    start, last, step = wanted["start"], wanted["last"], wanted["step"]
    inside = [moment for moment in opens if start <= moment <= last]
    if not inside or inside[-1] != last:
        return False
    if len(inside) != (last - inside[0]) // step + 1:
        return False
    return inside[0] - step < start or _listing_observed(path, start, opens[0])


def _listing_observed(path: Path, start: int, first_open: int) -> bool:
    evidence = _read_evidence(path, ".leading-observation.json")
    try:
        clamped = max(start, _seconds(evidence["available_from"]))
        return (
            _seconds(evidence["first_open"]) == first_open
            and _seconds(evidence["observed_start"]) <= clamped
            and clamped <= _seconds(evidence["observed_end"])
        )
    except (KeyError, TypeError, ValueError):
        return False


def _funding_observed_through_window(path: Path, wanted: Mapping[str, Any]) -> bool:
    evidence = _read_evidence(path, ".observation.json")
    try:
        return (
            evidence["sha256"] == sha256(path)
            and _seconds(evidence["start"]) <= wanted["start"]
            and _seconds(evidence["end"]) >= wanted["last"]
        )
    except (KeyError, TypeError, ValueError):
        return False


def _holds_what_the_backtest_read(wanted: Mapping[str, Any], opens: Sequence[int]) -> bool:
    first, last = wanted["backtest_first"], wanted["backtest_last"]
    inside = [moment for moment in opens if first <= moment <= last]
    if wanted["kind"] == "candles":
        return (
            bool(inside)
            and (inside[0], inside[-1]) == (first, last)
            and all(
                any(low <= start and end <= high for low, high in wanted["backtest_holes"])
                for start, end in holes(inside, wanted["step"])
            )
        )
    return len(inside) >= wanted["backtest_count"] and bool(inside) and inside[-1] == last


def holes(opens: Sequence[int], step: int) -> list[tuple[int, int]]:
    return [
        (before + step, after - step)
        for before, after in zip(opens, opens[1:], strict=False)
        if after - before > step
    ]


def may_lack_history(
    data_root: Path, wanted: Mapping[str, Any], read_opens: Callable[[Path], list[int]]
) -> bool:
    path, step = data_root / wanted["name"], wanted["step"]
    held = {moment for moment in read_opens(path) if moment <= wanted["last"]}
    earliest = wanted["last"]
    while earliest - step in held:
        earliest -= step
    if (wanted["last"] - earliest) // step + 1 >= wanted["history_bars"]:
        return False
    if earliest - step < wanted["start"]:
        return False
    return not _origin_has_nothing_before(path, wanted["start"], earliest)


def _origin_has_nothing_before(path: Path, start: int, earliest: int) -> bool:
    answer = _read_evidence(path, _ORIGIN_ANSWER)
    try:
        return _seconds(answer["asked_from"]) <= start and earliest <= _seconds(
            answer["first_open"]
        )
    except (KeyError, TypeError, ValueError):
        return False


def record_origin_answers(
    data_root: Path,
    series: Sequence[Mapping[str, Any]],
    read_opens: Callable[[Path], list[int]],
) -> None:
    for wanted in series:
        path = data_root / wanted["name"]
        if wanted["kind"] != "candles" or not path.is_file():
            continue
        opens = read_opens(path)
        if not opens:
            continue
        answer = {
            "asked_from": datetime.fromtimestamp(wanted["start"], UTC).isoformat(),
            "first_open": datetime.fromtimestamp(opens[0], UTC).isoformat(),
        }
        with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as stream:
            json.dump(answer, stream)
        os.replace(stream.name, path.with_name(path.name + _ORIGIN_ANSWER))


def _read_evidence(path: Path, suffix: str) -> dict[str, Any]:
    try:
        evidence = json.loads(path.with_name(path.name + suffix).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return evidence if isinstance(evidence, dict) else {}


def _seconds(value: str) -> float:
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None:
        raise ValueError("evidence without a timezone")
    return moment.timestamp()


def survey(request: Mapping[str, Any]) -> dict[str, Any]:
    data_root, series = Path(request["data_root"]), request["series"]
    release = _deployed_release(Path(request["managed_root"]), request["bot"])
    needs_reading = any(
        wanted["kind"] != "file" and (data_root / wanted["name"]).is_file() for wanted in series
    )
    if release is not None and needs_reading:
        judged = _judge_in_release(release, request)
        if judged is not None:
            return {"release": release.as_posix(), **judged}
        release = None
    return {
        "release": None if release is None else release.as_posix(),
        "statuses": {wanted["name"]: judge(data_root, wanted, None) for wanted in series},
        "may_lack_history": [],
    }


def _judge_in_release(release: Path, request: Mapping[str, Any]) -> dict[str, Any] | None:
    judged = subprocess.run(
        [release / "bin" / "python", "-c", request["source"], "judge"],
        input=json.dumps(request),
        stdout=subprocess.PIPE,
        text=True,
    )
    if judged.returncode != 0:
        print(f"{release.name[:12]} could not read the stored series", file=sys.stderr)
        return None
    return json.loads(judged.stdout)


def judge_series(request: Mapping[str, Any]) -> dict[str, Any]:
    data_root, read_opens = Path(request["data_root"]), lru_cache(maxsize=1)(read_open_seconds)
    statuses, lacking_history = {}, []
    for wanted in request["series"]:
        name = wanted["name"]
        statuses[name] = judge(data_root, wanted, read_opens)
        if (
            wanted["kind"] == "candles"
            and statuses[name] == BACKTEST_WINDOW
            and may_lack_history(data_root, wanted, read_opens)
        ):
            lacking_history.append(name)
    return {"statuses": statuses, "may_lack_history": lacking_history}


def _deployed_release(managed_root: Path, bot: str) -> Path | None:
    own = managed_root / "registry" / f"{bot}.json"
    others = sorted(path for path in own.parent.glob("*.json") if path != own)
    for entry in (own, *others):
        try:
            active = json.loads(entry.read_text(encoding="utf-8"))["active"]["candidate_digest"]
            candidate = json.loads((managed_root / "candidates" / f"{active}.json").read_text())
            release = managed_root / "releases" / candidate["capsule"]["digest"]
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if (release / "bin" / "ohlryn").is_file():
            return release
    return None


def fill(request: Mapping[str, Any]) -> int:
    with tempfile.TemporaryDirectory(prefix="ohlryn-fill-") as scratch:
        config = Path(scratch) / "bot.json"
        config.write_text(request["document"], encoding="utf-8")
        command = [
            Path(request["release"]) / "bin" / "ohlryn",
            "candidate-data",
            "--config",
            config,
            "--data",
            request["data_root"],
        ]
        if request["membership"]:
            membership = Path(scratch) / "universe-membership.json"
            membership.write_text(json.dumps(request["membership"]), encoding="utf-8")
            command += ["--universe-membership", membership]
        downloaded = subprocess.run(command, stdout=subprocess.DEVNULL).returncode
    if downloaded == 0:
        subprocess.run(
            [Path(request["release"]) / "bin" / "python", "-c", request["source"], "record"],
            input=json.dumps(request),
            text=True,
        )
    return downloaded


def place(request: Mapping[str, Any]) -> list[str]:
    staging, data_root = Path(request["staging"]), Path(request["data_root"])
    placed = []
    try:
        for item in request["files"]:
            source, target = staging / item["name"], data_root / item["name"]
            target.parent.mkdir(parents=True, exist_ok=True)
            if item["replaces"] is None:
                try:
                    os.link(source, target)
                except FileExistsError:
                    continue
            elif target.is_file() and sha256(target) == item["replaces"]:
                os.replace(source, target)
            else:
                continue
            placed.append(item["name"])
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return placed


def main() -> int:
    action, request = sys.argv[1], json.load(sys.stdin)
    if action == "fill":
        return fill(request)
    if action == "record":
        record_origin_answers(Path(request["data_root"]), request["series"], read_open_seconds)
        return 0
    actions = {"survey": survey, "judge": judge_series, "place": place}
    print(json.dumps(actions[action](request)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
