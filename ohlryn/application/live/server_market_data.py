"""Leave a server holding the market data a candidate reads, installing nothing there."""

from __future__ import annotations

import json
import shlex
import subprocess
import sys
import tarfile
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from ohlryn.application.live import server_market_check
from ohlryn.application.live.candidate_data import AcquiredSeries, acquired_series
from ohlryn.application.live.candidate_progress import CandidateProgress, run_streamed
from ohlryn.application.live.deploy import ServerSettings
from ohlryn.application.live.remote_materialize import ship_files_step
from ohlryn.application.live.server_market_check import (
    ABSENT,
    SHORT,
    UNREAD,
    holes,
    judge,
    read_open_seconds,
    sha256,
)
from ohlryn.application.root import OHLRYN_ROOT_ENV
from ohlryn.deployment.integrity import relative_path

EXCLUDED = "excluded"
_LACKING = frozenset({ABSENT, SHORT, UNREAD})
_FILES_PER_SHIPMENT = 200


@dataclass(frozen=True, slots=True)
class CandidateMarketData:
    config: Path
    frozen: Path
    files: Mapping[str, str]
    seedable: Sequence[str]
    membership: Mapping[str, Sequence[str]]
    as_of: datetime


def prepare_server_market_data(
    server: ServerSettings,
    bot: str,
    data: CandidateMarketData,
    *,
    progress: CandidateProgress | None = None,
) -> dict[str, Any]:
    connection = _Connection(server, progress)
    acquired = acquired_series(
        data.config, data_dir=data.frozen, universe_membership=data.membership, as_of=data.as_of
    )
    wanted = _wanted_series(data, acquired)
    optional = {series.name for series in acquired if series.optional}
    connection.say("Checking server market data")
    first = found = connection.survey(bot, wanted)
    sent: list[str] = []

    absent_files = _named(wanted, found, kinds={"file"}, statuses={ABSENT})
    if absent_files:
        connection.say("Sending inputs the server does not download")
        sent += connection.send({name: (data.frozen / name, None) for name in absent_files})

    refusal = None
    to_download = [
        *_named(wanted, found, kinds={"candles", "funding"}, statuses=_LACKING),
        *found.may_lack_history,
    ]
    downloaded = False
    if to_download and found.release:
        connection.say("Downloading missing market data on the server")
        refusal = connection.fill(found.release, data, wanted)
        downloaded = refusal is None
    if absent_files or (to_download and found.release):
        found = connection.survey(bot, wanted)

    lacking = _named(wanted, found, kinds={"candles", "funding"}, statuses=_LACKING)
    if lacking and downloaded:
        connection.say("Checking for listing candles the download leaves out")
        copied, wanted = _send_backtest_series(
            connection, data, wanted, found, lacking, only_listing_candle=True
        )
        if copied:
            sent += copied
            found = connection.survey(bot, wanted)
            lacking = _named(wanted, found, kinds={"candles", "funding"}, statuses=_LACKING)
    excluded = {name for name in lacking if downloaded and name in optional}
    lacking = [name for name in lacking if name not in excluded]
    if lacking and not downloaded:
        connection.say("Sending local market data the server lacks")
        copied, wanted = _send_backtest_series(connection, data, wanted, found, lacking)
        sent += copied
        found = connection.survey(bot, wanted)
    still_lacking = [
        name
        for name, status in sorted(found.statuses.items())
        if status in _LACKING and name not in excluded
    ]
    if still_lacking:
        raise ValueError(_shortage(still_lacking, found, refusal))
    return {
        "checked_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "files": {
            name: EXCLUDED if name in excluded else status
            for name, status in sorted(found.statuses.items())
        },
        "downloaded": sorted(
            name
            for name in (to_download if downloaded else ())
            if name not in excluded and first.statuses[name] != found.statuses[name]
        ),
        "sent": sorted(sent),
    }


@dataclass(frozen=True, slots=True)
class _Survey:
    release: str | None
    statuses: Mapping[str, str]
    may_lack_history: Sequence[str]


class _Connection:
    def __init__(self, server: ServerSettings, progress: CandidateProgress | None) -> None:
        self._server = server
        self._progress = progress
        self._source = Path(server_market_check.__file__).read_text(encoding="utf-8")

    def say(self, activity: str) -> None:
        if self._progress:
            self._progress.event({"activity": activity, "status": "step"})
        else:
            print(f"candidate: {activity[0].lower()}{activity[1:]}", file=sys.stderr, flush=True)

    def survey(self, bot: str, wanted: Sequence[Mapping[str, Any]]) -> _Survey:
        answer = self._ask(
            "survey",
            {
                "bot": bot,
                "managed_root": self._server.managed_root.as_posix(),
                "series": list(wanted),
                "source": self._source,
            },
        )
        return _Survey(answer["release"], answer["statuses"], answer["may_lack_history"])

    def fill(
        self, release: str, data: CandidateMarketData, wanted: Sequence[Mapping[str, Any]]
    ) -> str | None:
        try:
            self._run(
                "fill",
                {
                    "release": release,
                    "document": data.config.read_text(encoding="utf-8"),
                    "membership": dict(data.membership),
                    "series": list(wanted),
                    "source": self._source,
                },
            )
        except subprocess.CalledProcessError as exc:
            return _last_line(exc)
        return None

    def send(self, files: Mapping[str, tuple[Path, str | None]]) -> list[str]:
        for name in files:
            relative_path(name)
        staging = self._server.data_root / f".incoming-{uuid4().hex}"
        names = sorted(files)
        shipped: list[str] = []
        try:
            for offset in range(0, len(names), _FILES_PER_SHIPMENT):
                batch = names[offset : offset + _FILES_PER_SHIPMENT]
                step = ship_files_step(
                    "ship market data",
                    self._server,
                    {name: (files[name][0], sha256(files[name][0])) for name in batch},
                    staging,
                    what="market data",
                    replace=False,
                )
                subprocess.run(step.argv, check=True, capture_output=True, text=True)
            shipped = names
        except subprocess.CalledProcessError as exc:
            raise ValueError(f"sending market data failed: {_last_line(exc)}") from exc
        finally:
            placed = self._ask(
                "place",
                {
                    "staging": staging.as_posix(),
                    "files": [{"name": name, "replaces": files[name][1]} for name in shipped],
                },
            )
        return placed

    def fetch(self, names: Sequence[str], directory: Path) -> None:
        for name in names:
            relative_path(name)
        command = ("tar", "-C", self._server.data_root.as_posix(), "-cf", "-", "-T", "-")
        with tempfile.TemporaryFile() as archive:
            fetched = subprocess.run(
                ("ssh", self._server.host, shlex.join(command)),
                input="".join(f"{name}\n" for name in names).encode(),
                stdout=archive,
                stderr=subprocess.PIPE,
            )
            if fetched.returncode != 0:
                reason = fetched.stderr.decode(errors="replace").strip()
                raise ValueError(f"reading the server's market data failed: {reason}")
            archive.seek(0)
            with tarfile.open(fileobj=archive) as members:
                members.extractall(directory, filter="data")

    def _ask(self, action: str, request: Mapping[str, Any]) -> Any:
        try:
            return json.loads(self._run(action, request).stdout)
        except subprocess.CalledProcessError as exc:
            raise ValueError(f"server market data {action} failed: {_last_line(exc)}") from exc

    def _run(self, action: str, request: Mapping[str, Any]) -> subprocess.CompletedProcess[str]:
        environment = [f"{OHLRYN_ROOT_ENV}={self._server.root.as_posix()}"]
        if self._progress:
            environment += ["OHLRYN_PROGRESS=jsonl", "OHLRYN_PROGRESS_LOCATION=server"]
        argv = (
            "ssh",
            self._server.host,
            shlex.join(("env", *environment, "python3", "-c", self._source, action)),
        )
        stdin = json.dumps({"data_root": self._server.data_root.as_posix(), **request})
        if self._progress is None:
            return subprocess.run(argv, input=stdin, check=True, capture_output=True, text=True)
        return run_streamed(
            argv,
            self._progress.event,
            heartbeat=self._progress.tick,
            log=self._progress.log,
            verbose=self._progress.verbose,
            stdin=stdin,
        )


def _wanted_series(
    data: CandidateMarketData, acquired: Sequence[AcquiredSeries]
) -> list[dict[str, Any]]:
    wanted: dict[str, dict[str, Any]] = {
        name: {"name": name, "kind": "file"} for name in data.seedable
    }
    for series in acquired:
        first_allowed, last_allowed = series.start.timestamp(), series.last.timestamp()
        step = int(series.step.total_seconds())
        opens = [
            moment
            for moment in read_open_seconds(data.frozen / series.name)
            if first_allowed <= moment <= last_allowed
        ]
        if not opens:
            wanted[series.name] = {"name": series.name, "kind": "file"}
            continue
        wanted[series.name] = {
            "name": series.name,
            "kind": series.kind,
            "step": step,
            "start": int(first_allowed),
            "last": opens[-1],
            "backtest_first": opens[0],
            "backtest_last": opens[-1],
            "backtest_count": len(opens),
            "backtest_holes": holes(opens, step) if series.kind == "candles" else [],
            "listing_candle_close": opens[0] + (step if series.kind == "candles" else 0),
            "history_bars": series.history_bars,
            "sha256": data.files[series.name],
        }
    _bound_funding_by_candles(wanted, acquired)
    return [wanted[name] for name in sorted(wanted)]


def _bound_funding_by_candles(
    wanted: Mapping[str, dict[str, Any]], acquired: Sequence[AcquiredSeries]
) -> None:
    for funding in acquired:
        if funding.kind != "funding" or wanted[funding.name]["kind"] != "funding":
            continue
        candles = [
            wanted[series.name]
            for series in acquired
            if series.instrument == funding.instrument and wanted[series.name]["kind"] == "candles"
        ]
        if candles:
            entry = wanted[funding.name]
            entry["start"] = min(candle["backtest_first"] for candle in candles)
            entry["listing_candle_close"] = min(
                candle["listing_candle_close"] for candle in candles
            )
            entry["last"] = max(candle["last"] + candle["step"] for candle in candles)


def _named(
    wanted: Sequence[Mapping[str, Any]],
    found: _Survey,
    *,
    kinds: set[str],
    statuses: frozenset[str] | set[str],
) -> list[str]:
    return [
        entry["name"]
        for entry in wanted
        if entry["kind"] in kinds and found.statuses[entry["name"]] in statuses
    ]


def _send_backtest_series(
    connection: _Connection,
    data: CandidateMarketData,
    wanted: Sequence[dict[str, Any]],
    found: _Survey,
    lacking: Sequence[str],
    *,
    only_listing_candle: bool = False,
) -> tuple[list[str], list[dict[str, Any]]]:
    entries = {entry["name"]: entry for entry in wanted}
    held = [name for name in lacking if found.statuses[name] != ABSENT]
    outgoing: dict[str, tuple[Path, str | None]] = {
        name: (data.frozen / name, None)
        for name in lacking
        if name not in held and not only_listing_candle
    }
    with tempfile.TemporaryDirectory(prefix="ohlryn-server-series-") as scratch:
        on_server, merged = Path(scratch) / "server", Path(scratch) / "merged"
        if held:
            connection.fetch(held, on_server)
        for name in held:
            server_file = on_server / name
            if only_listing_candle and not _lacks_only_the_listing_candle(
                data.frozen / name, server_file, entries[name]
            ):
                continue
            accepted = server_file
            if judge(on_server, entries[name], read_open_seconds) == SHORT:
                accepted = merged / name
                _merge(entries[name]["kind"], data.frozen / name, server_file, accepted)
                outgoing[name] = (accepted, sha256(server_file))
            entries[name] = {**entries[name], "sha256": sha256(accepted)}
        sent = connection.send(outgoing) if outgoing else []
    return sent, list(entries.values())


def _lacks_only_the_listing_candle(local: Path, server: Path, wanted: Mapping[str, Any]) -> bool:
    missing = {
        moment
        for moment in read_open_seconds(local)
        if wanted["backtest_first"] <= moment <= wanted["backtest_last"]
    } - set(read_open_seconds(server))
    return bool(missing) and max(missing) < wanted["listing_candle_close"]


def _merge(kind: str, local: Path, server: Path, output: Path) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    if kind == "candles":
        from ohlryn.acquisition.store import merge_candles, read_stored_candles, write_candles

        write_candles(
            merge_candles([read_stored_candles(local), read_stored_candles(server)]), output
        )
        return
    from ohlryn.acquisition.series import merge_series, read_stored_series, write_series

    series = {"kind": "funding_rate", "timeframe": "8h"}
    frames = [read_stored_series(path, **series) for path in (local, server)]
    write_series(merge_series(frames, **series), output, **series)


def _shortage(names: Sequence[str], found: _Survey, refusal: str | None) -> str:
    shown = ", ".join(f"{name} ({found.statuses[name]})" for name in names[:5])
    more = f" and {len(names) - 5} more" if len(names) > 5 else ""
    cause = f"; the server's download failed: {refusal}" if refusal else ""
    return f"server market data incomplete: {shown}{more}{cause}"


def _last_line(exc: subprocess.CalledProcessError) -> str:
    lines = [line for line in (exc.stderr or "").splitlines() if line.strip()]
    return lines[-1].strip() if lines else f"exit {exc.returncode}"


__all__ = ["EXCLUDED", "CandidateMarketData", "prepare_server_market_data"]
