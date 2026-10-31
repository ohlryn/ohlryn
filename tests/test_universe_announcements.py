"""Historical announcements remain attributed judgments, never exchangeInfo rows."""

import hashlib
import json

from ohlryn.cli import main
from ohlryn.instrument_classification import read_universe_classifications


def announcement_input(tmp_path):
    def source(name, raw, url):
        path = tmp_path / name
        path.write_bytes(raw)
        return {
            "path": name,
            "url": url,
            "request_url": url,
            "retrieved_at": "2026-10-31T17:43:56+00:00",
            "sha256": hashlib.sha256(raw).hexdigest(),
        }

    current = source(
        "current.json",
        b'{"symbols": []}',
        "https://fapi.binance.com/fapi/v1/exchangeInfo",
    )
    article = source(
        "article.html",
        b"DOTECOUSDT crypto basket perpetual, USDT collateral. 2021-01-20 07:00 UTC",
        "https://www.binance.com/en/support/announcement/detail/9381a09f6dae4899b8c00046a4afc08b",
    )
    values = {
        "asset_class": "crypto",
        "product_type": "perpetual",
        "underlying": "crypto_index",
        "base_asset": "DOTECO",
        "quote_asset": "USDT",
        "settlement_asset": "USDT",
        "listed_at": "2021-01-20T07:00:00+00:00",
    }
    return {
        "version": 1,
        "current_exchange_info": current,
        "instruments": [
            {
                "pair": "DOTECO/USDT:USDT",
                "sources": [article],
                "assessment": {
                    field: {
                        "value": value,
                        "basis": "interpreted",
                        "rationale": "Crypto basket contract.",
                        "sources": [0],
                    }
                    for field, value in values.items()
                },
            }
        ],
    }


def import_manifest(tmp_path, manifest):
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(manifest))
    return main(
        [
            "download-universe-metadata",
            "--data",
            str(tmp_path / "data"),
            "--announcements",
            str(path),
        ]
    )


def test_offline_announcement_is_attributed_self_contained_and_idempotent(tmp_path, monkeypatch):
    import socket

    def no_network(*args, **kwargs):
        raise AssertionError("announcement import must stay offline")

    manifest = announcement_input(tmp_path)
    monkeypatch.setattr(socket, "socket", no_network)
    assert import_manifest(tmp_path, manifest) == 0
    paths = list((tmp_path / "data/binance/futures/universe-metadata").glob("*.json"))
    assert len(paths) == 1
    path = paths[0]
    before = path.read_bytes(), path.stat().st_mtime_ns
    assert import_manifest(tmp_path, manifest) == 0
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    (tmp_path / "article.html").unlink()
    (tmp_path / "current.json").unlink()
    classes, receipt = read_universe_classifications(data_dir=tmp_path / "data", venue="binance")
    assert classes == {"DOTECO/USDT:USDT": "crypto"}
    assert receipt["instruments"]["DOTECO/USDT:USDT"]["evidence_kind"] == "announcement"
    record = json.loads(path.read_text())
    assert record["evidence_kind"] == "announcement"
    item = record["payload"]["instruments"][0]
    assert item["assessment"]["underlying"]["basis"] == "interpreted"
    assert "delisted_at" not in item["assessment"]
    assert item["sources"][0]["sha256"] == manifest["instruments"][0]["sources"][0]["sha256"]


def test_rejects_unofficial_domains_and_source_hash_mismatch(tmp_path, capsys):
    manifest = announcement_input(tmp_path)
    source = manifest["instruments"][0]["sources"][0]
    official = source["url"]
    for url in [
        official.replace("www.binance.com", "www.binance.com.evil.test"),
        official.replace("www.binance.com", "evil.test@www.binance.com"),
        official.replace("https:", "http:"),
        "https://www.binance.com/en/markets",
    ]:
        source["url"] = url
        assert import_manifest(tmp_path, manifest) == 2
        assert "official Binance" in capsys.readouterr().err
        assert not (tmp_path / "data").exists()
    source["url"] = official
    (tmp_path / "article.html").write_text("tampered")
    assert import_manifest(tmp_path, manifest) == 2
    assert "SHA-256 mismatch" in capsys.readouterr().err
    assert not (tmp_path / "data").exists()


def test_rejects_current_members_even_when_current_class_is_unknown(tmp_path, capsys):
    manifest = announcement_input(tmp_path)
    raw = json.dumps(
        {
            "symbols": [
                {
                    "symbol": "DOTECOUSDT",
                    "baseAsset": "DOTECO",
                    "quoteAsset": "USDT",
                    "marginAsset": "USDT",
                    "contractType": "UNRECOGNIZED",
                }
            ]
        }
    ).encode()
    (tmp_path / "current.json").write_bytes(raw)
    manifest["current_exchange_info"]["sha256"] = hashlib.sha256(raw).hexdigest()
    assert import_manifest(tmp_path, manifest) == 2
    assert "current member" in capsys.readouterr().err
    assert not (tmp_path / "data").exists()


def test_original_exchange_info_supersedes_announcement_in_either_import_order(tmp_path):
    from ohlryn.instrument_classification import record_binance_universe_metadata

    manifest = announcement_input(tmp_path)
    data = tmp_path / "data"
    assert import_manifest(tmp_path, manifest) == 0
    original = {
        "symbols": [
            {
                "symbol": "DOTECOUSDT",
                "baseAsset": "DOTECO",
                "quoteAsset": "USDT",
                "marginAsset": "USDT",
                "contractType": "TRADIFI_PERPETUAL",
                "underlyingType": "EQUITY",
            }
        ]
    }
    assert record_binance_universe_metadata(original, data_dir=data).added == 1
    classes, receipt = read_universe_classifications(data_dir=data, venue="binance")
    assert classes == {"DOTECO/USDT:USDT": "equity"}
    assert "evidence_kind" not in receipt["instruments"]["DOTECO/USDT:USDT"]
    # A distinct announcement imported later still cannot override the raw row.
    manifest["instruments"][0]["assessment"]["underlying"]["rationale"] = "Reviewed again."
    assert import_manifest(tmp_path, manifest) == 0
    assert read_universe_classifications(data_dir=data, venue="binance")[0] == classes
    assert record_binance_universe_metadata(original, data_dir=data).added == 0
    # Unknown authoritative fields stay unknown, rather than falling back to a judgment.
    original["symbols"][0]["contractType"] = "UNRECOGNIZED"
    other = tmp_path / "other"
    record_binance_universe_metadata(original, data_dir=other)
    from ohlryn.universe_announcements import import_binance_announcements

    import_binance_announcements(tmp_path / "manifest.json", data_dir=other, venue="binance")
    assert read_universe_classifications(data_dir=other, venue="binance")[0] == {
        "DOTECO/USDT:USDT": None
    }


def test_missing_or_unsupported_assessments_fail_without_partial_writes(tmp_path, capsys):
    import copy

    template = announcement_input(tmp_path)
    variants = [
        ("basis", ["stated"]),
        ("basis", "guessed"),
        ("rationale", ""),
        ("sources", [True]),
        ("sources", [1]),
        ("value", "equity"),
    ]
    for key, value in variants:
        manifest = copy.deepcopy(template)
        manifest["instruments"][0]["assessment"]["asset_class"][key] = value
        assert import_manifest(tmp_path, manifest) == 2
        assert "universe metadata error" in capsys.readouterr().err
        assert not (tmp_path / "data").exists()
    template["instruments"][0]["assessment"].pop("listed_at")
    assert import_manifest(tmp_path, template) == 2
    assert not (tmp_path / "data").exists()


def test_unspecified_settlement_is_preserved_as_unknown_not_invented(tmp_path):
    manifest = announcement_input(tmp_path)
    claim = manifest["instruments"][0]["assessment"]["settlement_asset"]
    claim.update(
        value=None, basis="unknown", rationale="Not stated in retained announcement.", sources=[]
    )
    assert import_manifest(tmp_path, manifest) == 0
    path = next((tmp_path / "data/binance/futures/universe-metadata").glob("*.json"))
    stored = json.loads(path.read_text())["payload"]["instruments"][0]
    assert stored["assessment"]["settlement_asset"]["value"] is None
    assert read_universe_classifications(data_dir=tmp_path / "data", venue="binance")[0] == {
        "DOTECO/USDT:USDT": "crypto"
    }


def test_candidate_snapshot_carries_announcement_bytes_and_replays_offline(tmp_path):
    import pandas as pd

    from ohlryn.application.live.candidate_data import prepare_candidate_data, universe_membership

    assert import_manifest(tmp_path, announcement_input(tmp_path)) == 0
    data = tmp_path / "data"
    candle = data / "binance/futures/DOTECO_USDT_USDT-1d-futures.feather"
    pd.DataFrame(
        {
            "date": pd.date_range("2021-01-20", periods=2, freq="1D", tz="UTC"),
            **{key: [1.0, 2.0] for key in ("open", "high", "low", "close", "volume")},
        }
    ).to_feather(candle)
    document = {
        "account": {
            "settlement_currency": "USDT",
            "initial_cash": 1000,
            "margin": {"policy": "cross", "short_enabled": False},
        },
        "cost_model": {"commission": 0.0006, "slippage": 0.0002, "funding": False},
        "execution_policy": {"event_order": "candle_event_order_v1"},
        "mark_policy": "position_worst",
        "liquidation_policy": 0.005,
        "data": {"exchange": "binance"},
        "strategies": [
            {
                "id": "selector",
                "class_name": "Anything",
                "timeframe": "1d",
                "calendar": "always_open",
                "live": {
                    "instrument_universe": {
                        "source": "exchange",
                        "quote": "USDT",
                        "contract": "perpetual",
                        "status": "trading",
                        "refresh_interval_seconds": 3600,
                    }
                },
            }
        ],
    }
    config = tmp_path / "config.json"
    config.write_text(json.dumps(document))
    frozen = tmp_path / "frozen"
    result = prepare_candidate_data(config, data_dir=data, snapshot_dir=frozen, acquire=False)
    metadata = [name for name in result["files"] if "/universe-metadata/" in name]
    assert len(metadata) == 2
    assert any("/current-exchange-info/" in name for name in metadata)
    assert all((frozen / name).read_bytes() == (data / name).read_bytes() for name in metadata)
    (tmp_path / "article.html").unlink()
    (tmp_path / "current.json").unlink()
    assert universe_membership(document, data_dir=frozen) == {"selector": ["DOTECO/USDT:USDT"]}


def test_replay_rejects_tampered_raw_bytes_even_if_record_fingerprint_is_updated(tmp_path):
    import pytest

    from ohlryn.instrument_classification import _digest

    assert import_manifest(tmp_path, announcement_input(tmp_path)) == 0
    path = next((tmp_path / "data/binance/futures/universe-metadata").glob("*.json"))
    record = json.loads(path.read_text())
    record["payload"]["instruments"][0]["sources"][0]["raw_base64"] = "dGFtcGVyZWQ="
    path.unlink()
    tampered = path.with_name(_digest(record["payload"]) + ".json")
    tampered.write_text(json.dumps(record))
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        read_universe_classifications(data_dir=tmp_path / "data", venue="binance")


def test_invalid_batch_or_chronology_never_publishes_partial_evidence(tmp_path, capsys):
    import copy

    template = announcement_input(tmp_path)
    invalid = copy.deepcopy(template["instruments"][0])
    invalid["pair"] = "LEND/USDT:USDT"
    template["instruments"].append(invalid)
    assert import_manifest(tmp_path, template) == 2
    assert not (tmp_path / "data").exists()
    assert "pair conflicts" in capsys.readouterr().err

    template = announcement_input(tmp_path)
    for stamp in ["2021-01-20T07:00:00", "2021-01-20T07:00:00+09:00", "2027-01-01T00:00:00Z"]:
        template["instruments"][0]["assessment"]["listed_at"]["value"] = stamp
        assert import_manifest(tmp_path, template) == 2
        assert not (tmp_path / "data").exists()


def test_import_preserves_request_urls_alongside_public_article_urls(tmp_path):
    manifest = announcement_input(tmp_path)
    current = manifest["current_exchange_info"]
    current["request_url"] = current["url"]
    source = manifest["instruments"][0]["sources"][0]
    source["request_url"] = (
        "https://www.binance.com/bapi/composite/v1/public/cms/article/detail/query"
        "?articleCode=9381a09f6dae4899b8c00046a4afc08b"
    )
    assert import_manifest(tmp_path, manifest) == 0
    path = next((tmp_path / "data/binance/futures/universe-metadata").glob("*.json"))
    payload = json.loads(path.read_text(encoding="utf-8"))["payload"]
    assert payload["current_exchange_info"]["request_url"] == current["request_url"]
    stored = payload["instruments"][0]["sources"][0]
    assert stored["url"] == source["url"]
    assert stored["request_url"] == source["request_url"]


def test_unknown_instrument_keys_are_rejected_before_publication(tmp_path, capsys):
    manifest = announcement_input(tmp_path)
    manifest["instruments"][0]["assessmant"] = {}
    assert import_manifest(tmp_path, manifest) == 2
    assert "unknown announcement instrument field: assessmant" in capsys.readouterr().err
    assert not (tmp_path / "data").exists()


def test_current_exchange_info_is_shared_by_hash_without_inlining_or_rewriting(tmp_path):
    manifest = announcement_input(tmp_path)
    assert import_manifest(tmp_path, manifest) == 0
    folder = tmp_path / "data/binance/futures/universe-metadata"
    path = next(folder.glob("*.json"))
    current = json.loads(path.read_text(encoding="utf-8"))["payload"]["current_exchange_info"]
    assert "raw_base64" not in current
    assert current["sha256"] == manifest["current_exchange_info"]["sha256"]
    reference = folder / current["reference"]
    assert reference.read_bytes() == (tmp_path / "current.json").read_bytes()
    before = reference.read_bytes(), reference.stat().st_mtime_ns
    manifest["instruments"][0]["assessment"]["underlying"]["rationale"] = "Independent review."
    assert import_manifest(tmp_path, manifest) == 0
    assert len(list(folder.glob("*.json"))) == 2
    assert len(list((folder / "current-exchange-info").glob("*.json"))) == 1
    assert (reference.read_bytes(), reference.stat().st_mtime_ns) == before
    assert read_universe_classifications(data_dir=tmp_path / "data", venue="binance")[0] == {
        "DOTECO/USDT:USDT": "crypto"
    }


def test_request_url_must_be_present_official_and_match_the_public_article(tmp_path, capsys):
    manifest = announcement_input(tmp_path)
    source = manifest["instruments"][0]["sources"][0]
    for request_url in (
        None,
        "https://evil.test/capture",
        "https://www.binance.com/bapi/composite/v1/public/cms/article/detail/query?articleCode="
        + "0" * 32,
    ):
        source["request_url"] = request_url
        assert import_manifest(tmp_path, manifest) == 2
        assert "request_url" in capsys.readouterr().err
        assert not (tmp_path / "data").exists()


def test_shared_current_capture_is_hash_checked_and_never_silently_overwritten(tmp_path):
    import pytest

    manifest = announcement_input(tmp_path)
    assert import_manifest(tmp_path, manifest) == 0
    folder = tmp_path / "data/binance/futures/universe-metadata"
    path = next(folder.glob("*.json"))
    before = path.read_bytes()
    current = json.loads(before)["payload"]["current_exchange_info"]
    reference = folder / current["reference"]
    reference.write_bytes(b'{"symbols": [{"wrong": true}]}')
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        read_universe_classifications(data_dir=tmp_path / "data", venue="binance")
    assert import_manifest(tmp_path, manifest) == 2
    assert path.read_bytes() == before
    assert reference.read_bytes() == b'{"symbols": [{"wrong": true}]}'
    reference.unlink()
    with pytest.raises(FileNotFoundError):
        read_universe_classifications(data_dir=tmp_path / "data", venue="binance")


def test_announcement_record_uses_utf8_even_when_default_encoding_is_ascii(tmp_path, monkeypatch):
    from pathlib import Path

    original_write_text = Path.write_text

    def ascii_default(path, data, encoding=None, errors=None, newline=None):
        return original_write_text(
            path, data, encoding=encoding or "ascii", errors=errors, newline=newline
        )

    monkeypatch.setattr(Path, "write_text", ascii_default)
    manifest = announcement_input(tmp_path)
    manifest["instruments"][0]["assessment"]["underlying"]["rationale"] = "암호화폐 지수 판단"
    assert import_manifest(tmp_path, manifest) == 0
    path = next((tmp_path / "data/binance/futures/universe-metadata").glob("*.json"))
    assert "암호화폐 지수 판단" in path.read_text(encoding="utf-8")
