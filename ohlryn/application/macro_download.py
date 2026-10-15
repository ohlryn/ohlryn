"""``ohlryn download --source fred``: published macro series, named by hand.

The series a strategy declares are fetched by ``download --config``; this is
the same refresh for series named on the command line. Both go through
``run_config_data``, so the key is found the same way, a series is merged and
checked before anything is written, and one failed series writes none of them.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

from ohlryn.acquisition.credentials import resolve_source_key
from ohlryn.acquisition.errors import AcquisitionError
from ohlryn.application.config_data import ConfigDataPlan, run_config_data
from ohlryn.application.root import OhlrynRootError, resolve_ohlryn_root
from ohlryn.data import MacroSeries


def run_macro_download(args: argparse.Namespace) -> int:
    """Refresh the FRED series ``--pair`` names; 0 when all were written, 2 when none was."""

    from ohlryn.cli import _parse_utc_moment

    names: Sequence[str] = tuple(dict.fromkeys(args.pair or ()))
    if not names:
        print(
            "download error: --source fred needs --pair SERIES ..., such as UNRATE or T10Y2Y:1d",
            file=sys.stderr,
        )
        return 2
    for option in ("end", "timeframe", "all", "config", "venue", "funding"):
        if getattr(args, option, None):
            print(f"download error: --{option} is not read by --source fred", file=sys.stderr)
            return 2
    try:
        data_dir = args.data if args.data is not None else resolve_ohlryn_root("local").data
        start = None if args.start is None else _parse_utc_moment(args.start, label="--start")
        key = resolve_source_key("fred")
    except (AcquisitionError, OhlrynRootError, ValueError) as exc:
        print(f"download error: {exc}", file=sys.stderr)
        return 2
    key.guard_logs()
    try:
        series = _resolve_series(names, api_key=key.value)
    except AcquisitionError as exc:
        print(f"download error: {key.redact(str(exc))}", file=sys.stderr)
        return 2
    # Two names can be one series (``unemployment`` and ``UNRATE``); it is fetched once.
    declared = dict.fromkeys(f"{s.source}:{s.code}:{s.cadence}" for s in series)
    plan = ConfigDataPlan(data_dir, macro=list(declared))
    return run_config_data(plan, full=bool(args.full), start=start)


def _resolve_series(names: Sequence[str], *, api_key: str) -> list[MacroSeries]:
    """Each name as a series: a known name or ``CODE:CADENCE`` as given, else FRED is asked."""

    from ohlryn.acquisition.fred import resolve_fred_series
    from ohlryn.acquisition.transfer import TransferPolicy, open_client

    policy = TransferPolicy()
    client = open_client(policy)
    try:
        resolved = []
        for name in names:
            code, separator, cadence = name.partition(":")
            try:
                if ":" in cadence:
                    raise AcquisitionError("a series is CODE or CODE:CADENCE, such as T10Y2Y:1d")
                resolved.append(
                    resolve_fred_series(
                        code,
                        cadence=cadence if separator else None,
                        api_key=api_key,
                        client=client,
                        policy=policy,
                    )
                )
            except (AcquisitionError, ValueError) as exc:
                raise AcquisitionError(f"{name}: {exc}") from None
        return resolved
    finally:
        client.close()


__all__ = ["run_macro_download"]
