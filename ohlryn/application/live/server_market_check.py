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
from datetime import datetime
from pathlib import Path
from typing import Any

COMPLETE = "complete"
BACKTEST_WINDOW = "backtest-window"
PRESENT = "present"
ABSENT = "absent"
SHORT = "short"
UNREAD = "unread"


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
    return len(inside) >= wanted["backtest_count"] and bool(inside) and inside[-1] == last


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
        statuses = _judge_in_release(release, request)
        if statuses is not None:
            return {"release": release.as_posix(), "statuses": statuses}
        release = None
    return {
        "release": None if release is None else release.as_posix(),
        "statuses": {wanted["name"]: judge(data_root, wanted, None) for wanted in series},
    }


def _judge_in_release(release: Path, request: Mapping[str, Any]) -> dict[str, str] | None:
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
        return subprocess.run(command, stdout=subprocess.DEVNULL).returncode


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
    if action == "judge":
        data_root = Path(request["data_root"])
        answer: object = {
            wanted["name"]: judge(data_root, wanted, read_open_seconds)
            for wanted in request["series"]
        }
    else:
        answer = {"survey": survey, "place": place}[action](request)
    print(json.dumps(answer))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
