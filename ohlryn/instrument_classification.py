"""Offline economic classification from preserved public Binance observations.

These are product identities, not point-in-time trading eligibility or execution
constraints. An absent row in a newer observation never erases earlier evidence.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

ASSET_CLASSES = ("crypto", "equity", "commodity")


def parse_asset_classes(value: object) -> tuple[str, ...]:
    """Validate a config array and canonicalize its set without coercion."""
    if not isinstance(value, (list, tuple)) or not value:
        raise ValueError("asset_classes must be a non-empty array")
    if any(type(item) is not str or item not in ASSET_CLASSES for item in value):
        raise ValueError(f"asset_classes must contain only {list(ASSET_CLASSES)}")
    if len(value) != len(set(value)):
        raise ValueError("asset_classes must not contain duplicates")
    return tuple(item for item in ASSET_CLASSES if item in value)


def binance_product_class(row: Mapping[str, Any]) -> str | None:
    """Classify authoritative product fields; unfamiliar metadata stays unknown."""
    contract = row.get("contractType")
    if not isinstance(contract, str):
        return None
    if contract in {"CURRENT_QUARTER", "NEXT_QUARTER"}:
        return "other"
    if contract == "TRADIFI_PERPETUAL":
        underlying = row.get("underlyingType")
        if underlying in ("EQUITY", "HK_EQUITY", "KR_EQUITY", "CN_EQUITY", "PREMARKET"):
            return "equity"
        if underlying == "COMMODITY":
            return "commodity"
        # An unsupported TradFi subtype is non-crypto, but cannot opt into
        # equity/commodity without an authoritative mapping.
        return "other"
    if contract != "PERPETUAL":
        return None
    underlying = row.get("underlyingType")
    # PERPETUAL is Binance's crypto contract code. Older exchangeInfo responses
    # omit underlyingType; explicit unfamiliar or conflicting types are refused.
    if underlying in (None, "COIN"):
        return "crypto"
    if underlying == "INDEX":
        return "crypto"
    return None


def _payload_classes(payload: Mapping[str, Any]) -> dict[str, str | None]:
    if not isinstance(payload, Mapping) or not isinstance(payload.get("symbols"), list):
        raise ValueError("Binance universe metadata requires a symbols list")
    classes: dict[str, str | None] = {}
    for row in payload["symbols"]:
        if not isinstance(row, dict):
            raise ValueError("invalid universe metadata row")
        base, quote, margin = (row.get(key) for key in ("baseAsset", "quoteAsset", "marginAsset"))
        if not (
            isinstance(base, str)
            and base
            and isinstance(quote, str)
            and quote
            and isinstance(margin, str)
            and margin
        ):
            raise ValueError("universe metadata lacks base/quote/margin")
        # Dated contracts have a different wire identity, and cannot attest
        # the perpetual file under the same base/quote.
        if row.get("symbol") != base + quote:
            if row.get("contractType") in ("CURRENT_QUARTER", "NEXT_QUARTER"):
                continue
            raise ValueError("universe metadata symbol conflicts with base/quote")
        pair = f"{base}/{quote}:{margin}"
        if pair in classes:
            raise ValueError(f"universe metadata repeats {pair}")
        classes[pair] = binance_product_class(row)
    return classes


def _digest(payload: object) -> str:
    body = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def universe_metadata_folder(data_dir: Path, venue: str) -> Path:
    if not venue or Path(venue).name != venue or venue in {".", ".."}:
        raise ValueError("venue must name one local source directory")
    return data_dir / venue / "futures" / "universe-metadata"


def store_binance_universe_metadata(
    payload: Mapping[str, Any],
    *,
    data_dir: Path,
    venue: str = "binance",
    observed_at: datetime | None = None,
) -> Path:
    """Preserve a complete raw exchangeInfo response, without replacing history."""
    _payload_classes(payload)
    path = universe_metadata_folder(data_dir, venue) / f"{_digest(payload)}.json"
    if path.exists():
        _read(path)
        return path
    moment = observed_at or datetime.now(UTC)
    if moment.tzinfo is None or moment.utcoffset() != UTC.utcoffset(None):
        raise ValueError("universe metadata observed_at must be UTC")
    record = {
        "version": 1,
        "source": "binance",
        "observed_at": moment.isoformat(),
        "payload": dict(payload),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(f"{path.name}.{os.getpid()}.{uuid4().hex}.partial")
    try:
        partial.write_text(
            json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8"
        )
        partial.replace(path)
    finally:
        partial.unlink(missing_ok=True)
    return path


@dataclass(frozen=True)
class UniverseMetadataRecord:
    """What one observation added: ``path`` is ``None`` when it added nothing."""

    path: Path | None
    added: int


def record_binance_universe_metadata(
    payload: Mapping[str, Any],
    *,
    data_dir: Path,
    venue: str = "binance",
    observed_at: datetime | None = None,
) -> UniverseMetadataRecord:
    """Preserve an observation only when it adds classification evidence.

    Two consecutive responses differ in ``serverTime`` and in rows nobody
    classifies by, so storing each would grow the history by a megabyte per
    download and move every selector receipt that lists the snapshots. A pair
    already classified the same way, or one this response leaves unknown, adds
    nothing. A conflicting class is refused before it can poison later reads.
    """

    incoming = _payload_classes(payload)
    known, receipt = read_universe_classifications(data_dir=data_dir, venue=venue)
    # Raw exchangeInfo supersedes announcement judgments, even when they differ.
    known = {
        pair: value
        for pair, value in known.items()
        if receipt["instruments"][pair].get("evidence_kind") != "announcement"
    }
    added = [
        pair
        for pair, classification in incoming.items()
        if pair not in known or (classification is not None and known[pair] != classification)
    ]
    conflicting = sorted(pair for pair in added if known.get(pair) is not None)
    if conflicting:
        raise ValueError(f"conflicting universe classification for {', '.join(conflicting)}")
    if not added:
        return UniverseMetadataRecord(None, 0)
    path = store_binance_universe_metadata(
        payload, data_dir=data_dir, venue=venue, observed_at=observed_at
    )
    return UniverseMetadataRecord(path, len(added))


def _read(path: Path) -> Mapping[str, Any]:
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        if (
            not isinstance(record, dict)
            or record.get("version") not in (1, 2)
            or record.get("source") != "binance"
        ):
            raise ValueError("unsupported universe metadata version/source")
        moment = datetime.fromisoformat(record["observed_at"])
        if moment.tzinfo is None or moment.utcoffset() != UTC.utcoffset(None):
            raise ValueError("observed_at must be UTC")
        payload = record["payload"]
        if record["version"] == 2:
            if record.get("evidence_kind") != "announcement":
                raise ValueError("unsupported universe evidence kind")
            from ohlryn.universe_announcements import announcement_classes

            announcement_classes(payload, metadata_dir=path.parent)
        else:
            _payload_classes(payload)
        if path.stem != _digest(payload):
            raise ValueError("content fingerprint mismatch")
        return record
    except (KeyError, TypeError, ValueError, UnicodeError) as exc:
        raise ValueError(f"invalid universe metadata {path}: {exc}") from exc


def read_universe_classifications(
    *,
    data_dir: Path,
    venue: str,
) -> tuple[dict[str, str | None], dict[str, Any]]:
    """Read all preserved observations, rejecting conflicting product classes."""
    classes: dict[str, str | None] = {}
    evidence: dict[str, list[str]] = {}
    snapshots: list[dict[str, str]] = []
    announcements: list[tuple[Path, Mapping[str, Any]]] = []
    for path in sorted(universe_metadata_folder(data_dir, venue).glob("*.json")):
        record = _read(path)
        if record["version"] == 2:
            announcements.append((path, record))
            continue
        snapshots.append(
            {
                "path": str(path),
                "fingerprint": f"sha256:{path.stem}",
                "observed_at": record["observed_at"],
            }
        )
        for pair, classification in _payload_classes(record["payload"]).items():
            previous = classes.get(pair)
            if previous is not None and classification is not None and previous != classification:
                raise ValueError(f"conflicting universe classification for {pair}")
            classes[pair] = previous if classification is None else classification
            evidence.setdefault(pair, []).append(f"sha256:{path.stem}")
    raw_pairs = set(classes)
    for path, record in announcements:
        from ohlryn.universe_announcements import announcement_classes

        snapshots.append(
            {
                "path": str(path),
                "fingerprint": f"sha256:{path.stem}",
                "observed_at": record["observed_at"],
                "evidence_kind": "announcement",
            }
        )
        for pair, classification in announcement_classes(
            record["payload"], metadata_dir=path.parent
        ).items():
            if pair in raw_pairs:
                continue
            classes[pair] = classification
            evidence.setdefault(pair, []).append(f"sha256:{path.stem}")
    return classes, {
        "basis": "binance-asset-class-v2",
        "snapshots": snapshots,
        "instruments": {
            p: {"class": c, "snapshots": evidence[p]}
            | ({"evidence_kind": "announcement"} if p not in raw_pairs else {})
            for p, c in sorted(classes.items())
        },
    }


def unclassified_pairs(
    pairs: Iterable[str],
    *,
    data_dir: Path,
    venue: str,
    observe: Callable[[], Mapping[str, Any] | None] | None = None,
) -> tuple[str, ...]:
    """The pairs no classification evidence names a product class for.

    The question a selector-only backtest asks of every local candle file, where
    a pair left unknown stops the run. Preserved observations answer first;
    ``observe`` is asked for a further one -- the response a download is about
    to record -- only when they leave some pair unknown. It returns ``None``
    when there is none, and an observation that cannot be read adds nothing.
    """

    known, _ = read_universe_classifications(data_dir=data_dir, venue=venue)
    missing = tuple(pair for pair in dict.fromkeys(pairs) if known.get(pair) is None)
    if not missing or observe is None:
        return missing
    observation = observe()
    try:
        incoming = {} if observation is None else _payload_classes(observation)
    except ValueError:
        incoming = {}
    return tuple(pair for pair in missing if incoming.get(pair) is None)
