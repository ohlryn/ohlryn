"""What a bot is waiting on a person for, as records a program can act on.

A run that stops for a person used to say so in a sentence -- a Telegram line,
a journal warning -- which a person reads and a program cannot. Each of these
is a record instead: what kind of stop, which instruments and by how much,
what would end it, and the choices a person has. A reader beside the bot (an
operator inbox, a to-do card) shows it and offers the choices; nothing here
takes one.

Two writers keep them, each the owner of its stop:

- The reference refresh, a process of its own, writes one file per strategy
  beside its reference (``<strategy>.attention.json``) from the first vendor
  read it refuses until a read is written. Data it refused is not written; a
  person adopting it (``ohlryn reference adopt``) is the only way in.
- The running bot states a disagreement between its ledger and the account in
  its operator document; :func:`position_mismatches` turns those into records.
  A bot whose one strategy owns the account takes the account's count instead
  of stopping, and keeps what it took in its ledger (:func:`account_taken`).

``GET /api/v1/console/attention`` answers with both, for one bot.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

#: The record format. A reader that meets a later one should show the summary.
ATTENTION_VERSION = 1

#: The reference refresh refused a vendor's read because its adjusted close
#: disagrees with its own corporate actions. Choices: adopt the read, or hold.
REFERENCE_DATA_REJECTED = "reference_data_rejected"
#: The reference refresh could not read its vendor for any other reason.
REFERENCE_REFRESH_FAILED = "reference_refresh_failed"
#: The bot's ledger and the account hold different quantities of an
#: instrument; entries that add to it are held until they agree.
POSITION_MISMATCH = "position_mismatch"

#: A trade's custom data naming the moment its cost became an estimate: the
#: holding was restated to the account's count, the money paid kept.
COST_ESTIMATED_KEY = "cost_estimated_after_mismatch"
#: Where a bot keeps its records in its own ledger's key-value state.
STORE_PREFIX = "attention:"

ADOPT = "adopt"
HOLD = "hold"
RESTATE_SPLIT = "restate_split"


def attention_path(reference_dir: Path, strategy_id: str) -> Path:
    return Path(reference_dir) / f"{strategy_id}.attention.json"


def reference_attention(
    *,
    bot: str,
    strategy_id: str,
    at: datetime,
    instruments: Iterable[Mapping[str, Any]],
    reason: str,
    previous: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """The record of a vendor read the refresh refused, kept since its first refusal.

    ``instruments`` are the refused symbols; one that carries a ``gap`` was
    refused for an adjusted close that far from its rebuild, and only when
    every one does can the read be adopted.
    """

    listed = [dict(item) for item in instruments]
    adoptable = bool(listed) and all("gap" in item for item in listed)
    kind = REFERENCE_DATA_REJECTED if adoptable else REFERENCE_REFRESH_FAILED
    since = (
        previous["since"]
        if previous is not None and previous.get("kind") == kind and previous.get("since")
        else at.isoformat()
    )
    names = ", ".join(str(item["instrument_id"]) for item in listed) or "the vendor"
    summary = (
        f"Reference data for {strategy_id} is not updated: the vendor's adjusted close for "
        f"{names} disagrees with its own splits and dividends. Signals keep the sessions "
        "already stored until the read is adopted or the vendor corrects it."
        if adoptable
        else f"Reference data for {strategy_id} is not updated: the vendor read failed for "
        f"{names}. Signals keep the sessions already stored."
    )
    return {
        "version": ATTENTION_VERSION,
        "kind": kind,
        "key": f"{kind}:{bot}:{strategy_id}:{since}",
        "bot": bot,
        "strategy_id": strategy_id,
        "since": since,
        "updated_at": at.isoformat(),
        "instruments": listed,
        "reason": reason,
        "summary": summary,
        "choices": [ADOPT, HOLD] if adoptable else [],
        "adopt": (
            f"ohlryn reference adopt --bot {bot} --strategy {strategy_id}" if adoptable else None
        ),
    }


def write_attention(path: Path, record: Mapping[str, Any]) -> None:
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(record, indent=2, sort_keys=True), encoding="utf-8")
    temporary.replace(path)


def read_attention(path: Path) -> dict[str, Any] | None:
    try:
        record = json.loads(Path(path).read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def attention_store_key(symbol: str) -> str:
    return f"{STORE_PREFIX}{POSITION_MISMATCH}:{symbol}"


def account_taken(
    *,
    symbol: str,
    ledger: float,
    account: float,
    at: datetime,
    split: str | None,
    average_price: float | None,
) -> dict[str, Any]:
    """The record of a difference the bot ended by taking the account's count.

    Nothing to choose: the bot trades on. It is kept so a reader sees that the
    count changed without an order, what it looked like, and that the cost of
    the holding is an estimate from then on. The latest one per instrument.
    """

    return {
        "version": ATTENTION_VERSION,
        "kind": POSITION_MISMATCH,
        "key": f"{POSITION_MISMATCH}:{symbol}:{at.isoformat()}",
        "strategy_id": None,
        "since": at.isoformat(),
        "instruments": [{"instrument_id": symbol, "ledger": ledger, "venue": account}],
        "resolution": {
            "taken": "account_quantity",
            "quantity": account,
            "average_price": average_price,
            "cost": "estimated_after_mismatch",
            "looks_like": split,
        },
        "summary": (
            f"{symbol}: the ledger held {ledger:g} and the account {account:g}; the bot now "
            f"holds {account:g} at the same total cost and trades on"
            + (f". It looks like a {split}" if split else "")
        ),
        "choices": [],
    }


def position_mismatches(bot: str, residuals: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Records of the operator document's ledger/account differences that hold entries back.

    A difference shaped like a split names it and the ``restate_split`` that
    would end it. A bot whose one strategy owns the account takes the
    account's count itself, so one listed here is one it could not take: an
    account several strategies share, a part held by hand, an order resting.
    """

    from fractions import Fraction

    from ohlryn.application.live.splits import describe_split, likely_split

    records = []
    for row in residuals:
        if not row.get("entries_held"):
            continue
        instrument = str(row["instrument_id"])
        ledger = float(row["strategies"]) + float(row.get("manual") or 0.0)
        venue = float(row["venue"])
        guess = likely_split(abs(ledger), abs(venue)) if ledger * venue > 0 else None
        suggestion = None
        if guess is not None:
            suggestion = {
                "split": describe_split(*guess),
                "ratio": str(Fraction(str(venue)) / Fraction(str(ledger))),
                "expected_venue_amount": abs(venue),
            }
        records.append(
            {
                "version": ATTENTION_VERSION,
                "kind": POSITION_MISMATCH,
                "key": f"{POSITION_MISMATCH}:{bot}:{instrument}:{ledger:g}:{venue:g}",
                "bot": bot,
                "strategy_id": None,
                "since": None,
                "instruments": [{"instrument_id": instrument, "ledger": ledger, "venue": venue}],
                "summary": (
                    f"{instrument}: the ledger holds {ledger:g} and the account {venue:g}; "
                    "entries that add to it are held until they agree"
                    + (f". It looks like a {suggestion['split']}" if suggestion else "")
                ),
                "choices": [RESTATE_SPLIT, HOLD] if suggestion else [HOLD],
                "restate_split": suggestion,
            }
        )
    return records


__all__ = [
    "ADOPT",
    "COST_ESTIMATED_KEY",
    "STORE_PREFIX",
    "account_taken",
    "attention_store_key",
    "ATTENTION_VERSION",
    "HOLD",
    "POSITION_MISMATCH",
    "REFERENCE_DATA_REJECTED",
    "REFERENCE_REFRESH_FAILED",
    "RESTATE_SPLIT",
    "attention_path",
    "position_mismatches",
    "read_attention",
    "reference_attention",
    "write_attention",
]
