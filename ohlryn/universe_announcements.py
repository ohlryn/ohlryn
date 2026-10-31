"""Offline, attributed judgments for historical Binance products.

No exchangeInfo fields are synthesized. The operator supplies the assessment;
URLs and hashes establish provenance/integrity, not semantic truth or authenticity.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from ohlryn.instrument_classification import _digest, _payload_classes, universe_metadata_folder

_CURRENT_URL = "https://fapi.binance.com/fapi/v1/exchangeInfo"
_REQUIRED = {
    "asset_class",
    "product_type",
    "underlying",
    "base_asset",
    "quote_asset",
    "settlement_asset",
    "listed_at",
}


def _utc(value: Any) -> datetime:
    if not isinstance(value, str):
        raise ValueError("announcement timestamps must be UTC strings")
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None or moment.utcoffset() != UTC.utcoffset(None):
        raise ValueError("announcement timestamps must be UTC")
    return moment


def _source(
    source: Any,
    *,
    current: bool = False,
    metadata_dir: Path | None = None,
    current_raw: bytes | None = None,
) -> bytes:
    if not isinstance(source, dict):
        raise ValueError("announcement source must be an object")
    url = source.get("url")
    if not isinstance(url, str):
        raise ValueError("announcement requires an official Binance URL")
    parsed = urlsplit(url)
    if current:
        allowed = url == _CURRENT_URL
    else:
        allowed = (
            parsed.scheme == "https"
            and parsed.netloc in {"www.binance.com", "binance.com"}
            and not parsed.query
            and not parsed.fragment
            and re.fullmatch(
                r"/[a-z]{2}(?:-[A-Z]{2})?/support/announcement/detail/[a-f0-9]{32}", parsed.path
            )
            is not None
        )
    if not allowed:
        raise ValueError("announcement requires an official Binance announcement URL")
    request_url = source.get("request_url")
    allowed_requests = {url}
    if not current:
        code = parsed.path.rsplit("/", 1)[-1]
        allowed_requests.update(
            f"https://{host}/bapi/composite/v1/public/cms/article/detail/query?articleCode={code}"
            for host in ("binance.com", "www.binance.com")
        )
    if not isinstance(request_url, str) or request_url not in allowed_requests:
        raise ValueError("announcement requires a matching official Binance request_url")
    _utc(source.get("retrieved_at"))
    if current:
        digest = source.get("sha256")
        if not isinstance(digest, str) or re.fullmatch(r"[a-f0-9]{64}", digest) is None:
            raise ValueError("invalid current exchangeInfo SHA-256")
        reference = f"current-exchange-info/{digest}.json"
        if source.get("reference") != reference or "raw_base64" in source:
            raise ValueError("invalid current exchangeInfo reference")
        if current_raw is None:
            if metadata_dir is None:
                raise ValueError("current exchangeInfo reference requires a metadata directory")
            raw = (metadata_dir / reference).read_bytes()
        else:
            raw = current_raw
    else:
        try:
            raw = base64.b64decode(source.get("raw_base64", ""), validate=True)
        except (ValueError, TypeError) as exc:
            raise ValueError("invalid announcement raw_base64") from exc
    if not raw or hashlib.sha256(raw).hexdigest() != source.get("sha256"):
        raise ValueError("announcement source SHA-256 mismatch")
    return raw


def announcement_classes(
    payload: Any,
    *,
    metadata_dir: Path | None = None,
    current_raw: bytes | None = None,
) -> dict[str, str]:
    """Validate the persisted evidence as well as new imports; fail closed."""
    if not isinstance(payload, dict):
        raise ValueError("announcement payload must be an object")
    current_source = payload.get("current_exchange_info")
    current = json.loads(
        _source(current_source, current=True, metadata_dir=metadata_dir, current_raw=current_raw)
    )
    current_pairs = _payload_classes(current)
    assert isinstance(current_source, dict)  # _source validated its shape.
    current_time = _utc(current_source["retrieved_at"])
    instruments = payload.get("instruments")
    if not isinstance(instruments, list) or not instruments:
        raise ValueError("announcement requires instruments")
    classes: dict[str, str] = {}
    for item in instruments:
        if not isinstance(item, dict):
            raise ValueError("announcement instrument must be an object")
        unknown = sorted(set(item) - {"pair", "sources", "assessment"})
        if unknown:
            raise ValueError(f"unknown announcement instrument field: {unknown[0]}")
        sources = item.get("sources")
        if not isinstance(sources, list) or not sources:
            raise ValueError("announcement requires sources")
        for source in sources:
            _source(source)
        assessment = item.get("assessment")
        if not isinstance(assessment, dict) or not (
            _REQUIRED <= assessment.keys() <= _REQUIRED | {"delisted_at"}
        ):
            raise ValueError("announcement requires product, asset and listing assessments")
        values: dict[str, Any] = {}
        for field, claim in assessment.items():
            if not isinstance(claim, dict):
                raise ValueError(f"announcement {field} requires an assessment")
            if not isinstance(claim.get("rationale"), str) or not claim["rationale"].strip():
                raise ValueError(f"announcement {field} requires a rationale")
            refs = claim.get("sources")
            # A local file identity is not proof of the contract's settlement
            # asset. Preserve that gap instead of inventing a source fact.
            if field == "settlement_asset" and claim.get("basis") == "unknown":
                if "value" not in claim or claim["value"] is not None or refs != []:
                    raise ValueError("unknown settlement requires null value and no sources")
                values[field] = None
                continue
            if claim.get("basis") not in ("stated", "interpreted"):
                raise ValueError(f"announcement {field} requires stated/interpreted basis")
            if (
                not isinstance(refs, list)
                or not refs
                or any(type(ref) is not int or not 0 <= ref < len(sources) for ref in refs)
            ):
                raise ValueError(f"announcement {field} requires valid source references")
            value = claim.get("value")
            if not isinstance(value, str) or not value:
                raise ValueError(f"announcement {field} requires a string value")
            values[field] = value
        if (
            values["asset_class"] != "crypto"
            or values["product_type"] != "perpetual"
            or values["underlying"] not in {"crypto_asset", "crypto_index"}
        ):
            raise ValueError("announcement supports historical crypto perpetuals only")
        for field in ("base_asset", "quote_asset", "settlement_asset"):
            if values[field] is None:
                continue
            if re.fullmatch(r"[A-Z0-9]+", values[field]) is None:
                raise ValueError(f"invalid announcement {field}")
        if values["quote_asset"] != "USDT" or values["settlement_asset"] not in (None, "USDT"):
            raise ValueError("announcement supports USD-M USDT products only")
        pair = f"{values['base_asset']}/{values['quote_asset']}:USDT"
        if item.get("pair") != pair or pair in classes:
            raise ValueError("announcement pair conflicts with assessment or repeats")
        if pair in current_pairs:
            raise ValueError(f"announcement cannot classify current member {pair}")
        listed = _utc(values["listed_at"])
        if listed > current_time:
            raise ValueError("announcement listing must precede current observation")
        if "delisted_at" in values and not listed < _utc(values["delisted_at"]) <= current_time:
            raise ValueError("announcement delisting must follow listing and precede observation")
        classes[pair] = values["asset_class"]
    return classes


def import_binance_announcements(manifest_path: Path, *, data_dir: Path, venue: str) -> Path:
    """Import an offline manifest, embedding exact raw bytes for portable replay."""
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or manifest.get("version") != 1:
        raise ValueError("unsupported announcement manifest version")

    def embed(source: Any) -> dict[str, Any]:
        if not isinstance(source, dict) or not isinstance(source.get("path"), str):
            raise ValueError("announcement source requires a local path")
        raw = (manifest_path.parent / source["path"]).read_bytes()
        return {
            key: source.get(key) for key in ("url", "request_url", "retrieved_at", "sha256")
        } | {"raw_base64": base64.b64encode(raw).decode("ascii")}

    instruments = manifest.get("instruments")
    if not isinstance(instruments, list) or not instruments:
        raise ValueError("announcement requires instruments")
    items = []
    for item in instruments:
        if not isinstance(item, dict) or not isinstance(item.get("sources"), list):
            raise ValueError("announcement requires instrument sources")
        items.append(item | {"sources": [embed(source) for source in item["sources"]]})
    current = embed(manifest.get("current_exchange_info"))
    current_raw = base64.b64decode(current.pop("raw_base64"))
    current["reference"] = f"current-exchange-info/{current['sha256']}.json"
    payload = {"current_exchange_info": current, "instruments": items}
    announcement_classes(payload, current_raw=current_raw)
    folder = universe_metadata_folder(data_dir, venue)
    capture = folder / current["reference"]
    if capture.exists():
        if capture.read_bytes() != current_raw:
            raise ValueError("current exchangeInfo reference SHA-256 mismatch")
    else:
        capture.parent.mkdir(parents=True, exist_ok=True)
        partial = capture.with_name(f"{capture.name}.{os.getpid()}.{uuid4().hex}.partial")
        try:
            partial.write_bytes(current_raw)
            partial.replace(capture)
        finally:
            partial.unlink(missing_ok=True)
    path = folder / f"{_digest(payload)}.json"
    if path.exists():
        from ohlryn.instrument_classification import _read

        _read(path)
        return path
    record = {
        "version": 2,
        "source": "binance",
        "evidence_kind": "announcement",
        "observed_at": datetime.now(UTC).isoformat(),
        "payload": payload,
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
