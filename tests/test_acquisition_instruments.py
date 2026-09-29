"""What an exchange says an instrument's execution constraints are, and when.

A snapshot is an observation, not a rule with a start date. These checks pin the
two things that separates those: the file's content is a function of what the
exchange published and never of when we asked, and the value the exchange
published is stored exactly as published rather than rounded into a float.

Every published shape here is pinned to a response captured on 2026-08-13,
because the four market/venue combinations disagree about which filter carries
the minimum order value, what the quantity increment is called, and whether a
settlement currency exists at all — and every one of those disagreements fails
by producing ``None`` rather than by raising.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from ohlryn.acquisition import (
    AcquisitionDependencyError,
    AcquisitionError,
    TransferPolicy,
    build_snapshot,
    download_binance_instruments,
    download_bybit_instruments,
    read_stored_snapshots,
    record_snapshot,
    resolve_instrument_destination,
)
from tests._instrument_fixtures import (
    binance_spot_body,
    bybit_body,
    captured,
    default_client,
    entry,
    handler_for,
    replayed,
    serving,
)

_NO_WAIT = TransferPolicy(initial_backoff=0.0, max_backoff=0.0)
_NOON = datetime(2026, 8, 13, 12, tzinfo=UTC)
_LATER = datetime(2026, 8, 14, 12, tzinfo=UTC)


def _binance(pairs, tmp_path: Path, *, client, as_of=_NOON, venue="binance"):
    return download_binance_instruments(
        pairs,
        data_dir=tmp_path,
        venue=venue,
        policy=_NO_WAIT,
        as_of=as_of,
        client=client,
    )


def _bybit(pairs, tmp_path: Path, *, client, as_of=_NOON, venue="bybit"):
    return download_bybit_instruments(
        pairs,
        data_dir=tmp_path,
        venue=venue,
        policy=_NO_WAIT,
        as_of=as_of,
        client=client,
    )


# --------------------------------------------------------------------------
# What each market actually publishes
# --------------------------------------------------------------------------


def test_binance_spot_reads_the_notional_filter_and_declares_the_rest_absent(tmp_path) -> None:
    (result,) = _binance(["BTC/USDT"], tmp_path, client=default_client())

    snapshot = result.snapshot
    assert snapshot is not None
    assert (snapshot.source, snapshot.market, snapshot.symbol) == ("binance", "spot", "BTCUSDT")
    assert snapshot.price_increment == "0.01000000"
    assert snapshot.quantity_increment == "0.00001000"
    assert snapshot.min_quantity == "0.00001000"
    # Spot carries it as NOTIONAL.minNotional; futures spell both differently.
    assert snapshot.min_notional == "5.00000000"
    assert snapshot.settlement_currency is None
    assert snapshot.contract_multiplier is None
    assert set(snapshot.unavailable_fields) == {"settlement_currency", "contract_multiplier"}


def test_binance_usd_m_reads_the_other_notional_spelling_and_the_margin_asset(tmp_path) -> None:
    (result,) = _binance(["BTC/USDT:USDT"], tmp_path, client=default_client())

    snapshot = result.snapshot
    assert snapshot is not None
    assert snapshot.market == "usd-m-futures"
    assert snapshot.price_increment == "0.10"
    assert snapshot.quantity_increment == "0.001"
    assert snapshot.min_quantity == "0.001"
    # MIN_NOTIONAL.notional here, NOTIONAL.minNotional on spot. Reading one
    # spelling for both markets silently produces no minimum at all.
    assert snapshot.min_notional == "50"
    assert snapshot.settlement_currency == "USDT"
    assert set(snapshot.unavailable_fields) == {"contract_multiplier"}


def test_the_older_spot_minimum_notional_filter_is_still_read(tmp_path) -> None:
    # The spot documentation lists both NOTIONAL and MIN_NOTIONAL; a symbol
    # carrying only the older one must not lose its minimum.
    legacy = entry("binance-spot-exchangeinfo", "BTCUSDT")
    legacy["filters"] = [
        {"filterType": "PRICE_FILTER", "tickSize": "0.01000000"},
        {"filterType": "LOT_SIZE", "minQty": "0.00001000", "stepSize": "0.00001000"},
        {"filterType": "MIN_NOTIONAL", "minNotional": "10.00000000"},
    ]

    (result,) = _binance(["BTC/USDT"], tmp_path, client=replayed(spot=binance_spot_body(legacy)))

    assert result.snapshot is not None
    assert result.snapshot.min_notional == "10.00000000"


def test_the_declared_price_precision_is_never_used_as_the_tick_size(tmp_path) -> None:
    # The published USDⓈ-M documentation says of pricePrecision: "please do not
    # use it as tickSize". The captured response proves why -- 2 decimals
    # declared against a 0.10 tick.
    published = entry("binance-usd-m-exchangeinfo", "BTCUSDT")
    assert published["pricePrecision"] == 2

    (result,) = _binance(["BTC/USDT:USDT"], tmp_path, client=default_client())

    assert result.snapshot is not None
    assert result.snapshot.price_increment == "0.10"


def test_bybit_spot_quantity_increment_is_the_base_precision(tmp_path) -> None:
    (result,) = _bybit(["BTC/USDT"], tmp_path, client=default_client())

    snapshot = result.snapshot
    assert snapshot is not None
    assert (snapshot.source, snapshot.market) == ("bybit", "spot")
    assert snapshot.price_increment == "0.1"
    # Spot publishes no qtyStep at all; the increment is basePrecision.
    assert snapshot.quantity_increment == "0.000001"
    assert snapshot.min_quantity == "0.000001"
    assert snapshot.min_notional == "5"
    assert snapshot.settlement_currency is None
    assert set(snapshot.unavailable_fields) == {"settlement_currency", "contract_multiplier"}


def test_bybit_linear_publishes_a_step_a_notional_value_and_a_settle_coin(tmp_path) -> None:
    (result,) = _bybit(["BTC/USDT:USDT"], tmp_path, client=default_client())

    snapshot = result.snapshot
    assert snapshot is not None
    assert snapshot.market == "linear"
    assert snapshot.price_increment == "0.10"
    assert snapshot.quantity_increment == "0.001"
    assert snapshot.min_quantity == "0.001"
    assert snapshot.min_notional == "5"
    assert snapshot.settlement_currency == "USDT"
    assert set(snapshot.unavailable_fields) == {"contract_multiplier"}


def test_no_market_in_scope_publishes_a_contract_multiplier(tmp_path) -> None:
    # None of the four combinations declares one, so the envelope keeps the
    # field and names it absent rather than filling in 1.
    results = [
        *_binance(["BTC/USDT", "BTC/USDT:USDT"], tmp_path, client=default_client()),
        *_bybit(["BTC/USDT", "BTC/USDT:USDT"], tmp_path, client=default_client()),
    ]

    for result in results:
        assert result.snapshot is not None
        assert result.snapshot.contract_multiplier is None
        assert "contract_multiplier" in result.snapshot.unavailable_fields
        assert result.snapshot.unavailable_fields["contract_multiplier"]


def test_a_published_decimal_is_stored_exactly_as_the_exchange_wrote_it(tmp_path) -> None:
    # 0.00001 has no exact float; storing the exchange's own digits keeps the
    # value a later quantization change can trust.
    (result,) = _binance(["BTC/USDT"], tmp_path, client=default_client())

    record = json.loads(result.path.read_text(encoding="utf-8").splitlines()[0])
    assert record["price_increment"] == "0.01000000"
    assert isinstance(record["quantity_increment"], str)


# --------------------------------------------------------------------------
# Where it lands
# --------------------------------------------------------------------------


def test_the_snapshot_lands_beside_the_candles_of_the_same_instrument(tmp_path) -> None:
    spot = resolve_instrument_destination("BTC/USDT", data_dir=tmp_path, venue="binance")
    futures = resolve_instrument_destination("BTC/USDT:USDT", data_dir=tmp_path, venue="binance")

    assert spot == tmp_path / "binance" / "BTC_USDT-instrument.jsonl"
    assert futures == tmp_path / "binance" / "futures" / "BTC_USDT_USDT-instrument.jsonl"


def test_the_venue_directory_a_run_declares_is_the_one_written_to(tmp_path) -> None:
    (result,) = _binance(["BTC/USDT"], tmp_path, client=default_client(), venue="binance-spot")

    assert result.path == tmp_path / "binance-spot" / "BTC_USDT-instrument.jsonl"
    assert result.path.exists()


# --------------------------------------------------------------------------
# Observation time against content identity
# --------------------------------------------------------------------------


def test_an_unchanged_instrument_leaves_the_file_byte_for_byte_alone(tmp_path) -> None:
    (first,) = _binance(["BTC/USDT"], tmp_path, client=default_client())
    before = first.path.read_bytes()

    (second,) = _binance(["BTC/USDT"], tmp_path, client=default_client(), as_of=_LATER)

    assert first.written is True
    assert second.written is False
    assert second.path.read_bytes() == before
    # The re-observation is a fact the run knows and the file does not record.
    # The result says when we looked; the file says what was there.
    assert second.snapshot is not None
    assert second.snapshot.observed_at == _LATER
    (stored,) = read_stored_snapshots(second.path)
    assert stored.observed_at == _NOON
    assert stored.fingerprint == second.snapshot.fingerprint


def test_request_time_noise_in_the_envelope_is_not_part_of_the_instrument(tmp_path) -> None:
    # Binance stamps serverTime and Bybit stamps time on every response. A
    # fingerprint over the envelope would make every re-run a new observation.
    first = captured("bybit-linear-instruments")
    second = captured("bybit-linear-instruments")
    second["time"] = first["time"] + 60_000
    client = replayed(bybit={"linear": handler_for([first, second])})

    (initial,) = _bybit(["BTC/USDT:USDT"], tmp_path, client=client)
    (repeat,) = _bybit(["BTC/USDT:USDT"], tmp_path, client=client, as_of=_LATER)

    assert initial.written is True
    assert repeat.written is False
    assert len(read_stored_snapshots(repeat.path)) == 1


def test_a_changed_increment_appends_without_disturbing_the_earlier_observation(
    tmp_path,
) -> None:
    changed = entry("bybit-linear-instruments", "BTCUSDT")
    changed["priceFilter"] = {**changed["priceFilter"], "tickSize": "0.50"}
    client = replayed(
        bybit={
            "linear": handler_for(
                [captured("bybit-linear-instruments"), bybit_body("linear", changed)]
            )
        }
    )

    (first,) = _bybit(["BTC/USDT:USDT"], tmp_path, client=client)
    (second,) = _bybit(["BTC/USDT:USDT"], tmp_path, client=client, as_of=_LATER)

    stored = read_stored_snapshots(second.path)
    assert second.written is True
    assert [item.price_increment for item in stored] == ["0.10", "0.50"]
    assert [item.observed_at for item in stored] == [_NOON, _LATER]
    assert first.snapshot is not None and stored[0].fingerprint == first.snapshot.fingerprint


def test_a_change_the_snapshot_does_not_record_is_not_a_new_observation(tmp_path) -> None:
    # maxOrderQty moves with Bybit's risk limits and is not part of what this
    # snapshot claims, so it must not churn the file.
    noisy = entry("bybit-linear-instruments", "BTCUSDT")
    noisy["lotSizeFilter"] = {**noisy["lotSizeFilter"], "maxOrderQty": "2000.000"}
    client = replayed(
        bybit={
            "linear": handler_for(
                [captured("bybit-linear-instruments"), bybit_body("linear", noisy)]
            )
        }
    )

    (first,) = _bybit(["BTC/USDT:USDT"], tmp_path, client=client)
    (second,) = _bybit(["BTC/USDT:USDT"], tmp_path, client=client, as_of=_LATER)

    assert second.written is False
    stored = read_stored_snapshots(second.path)
    assert len(stored) == 1
    # The evidence still points at the response the recorded facts came from.
    assert first.snapshot is not None
    assert stored[0].payload_fingerprint == first.snapshot.payload_fingerprint


def test_the_two_fingerprints_answer_different_questions(tmp_path) -> None:
    (result,) = _bybit(["BTC/USDT:USDT"], tmp_path, client=default_client())

    snapshot = result.snapshot
    assert snapshot is not None
    assert snapshot.fingerprint != snapshot.payload_fingerprint
    assert snapshot.fingerprint.startswith("sha256:")
    assert snapshot.payload_fingerprint.startswith("sha256:")


def test_rewording_our_own_prose_is_not_an_exchange_statement_changing(tmp_path) -> None:
    """The reasons absent fields are absent are ours, not the venue's.

    They are recorded, so an editing pass over them must not append an
    observation the exchange never made, and must not invalidate the files
    already on disk by moving the digest they attest themselves with.
    """

    (first,) = _bybit(["BTC/USDT:USDT"], tmp_path, client=default_client())
    before = first.path.read_bytes()
    assert first.snapshot is not None
    reworded = replace(
        first.snapshot,
        unavailable_fields={
            name: f"{reason}, as of this wording"
            for name, reason in first.snapshot.unavailable_fields.items()
        },
    )

    assert reworded.fingerprint == first.snapshot.fingerprint
    assert record_snapshot(reworded, first.path) is False
    assert first.path.read_bytes() == before
    # And the stored line still reads back, rather than failing its own digest.
    assert len(read_stored_snapshots(first.path)) == 1


def test_a_rule_that_reverts_is_recorded_as_a_third_observation(tmp_path) -> None:
    changed = entry("bybit-linear-instruments", "BTCUSDT")
    changed["priceFilter"] = {**changed["priceFilter"], "tickSize": "0.50"}
    original = captured("bybit-linear-instruments")
    client = replayed(
        bybit={"linear": handler_for([original, bybit_body("linear", changed), original])}
    )

    _bybit(["BTC/USDT:USDT"], tmp_path, client=client)
    _bybit(["BTC/USDT:USDT"], tmp_path, client=client, as_of=_LATER)
    (third,) = _bybit(
        ["BTC/USDT:USDT"], tmp_path, client=client, as_of=datetime(2026, 8, 15, tzinfo=UTC)
    )

    assert third.written is True
    assert [item.price_increment for item in read_stored_snapshots(third.path)] == [
        "0.10",
        "0.50",
        "0.10",
    ]


def test_the_observation_time_is_not_offered_as_an_effective_date(tmp_path) -> None:
    (result,) = _binance(["BTC/USDT"], tmp_path, client=default_client())

    record = json.loads(result.path.read_text(encoding="utf-8").splitlines()[0])
    assert record["observed_at"] == "2026-08-13T12:00:00+00:00"
    assert "effective_from" not in record
    assert "effective_to" not in record


# --------------------------------------------------------------------------
# Failure never becomes a file
# --------------------------------------------------------------------------


def test_an_instrument_the_response_does_not_list_writes_nothing(tmp_path) -> None:
    other = entry("binance-spot-exchangeinfo", "BTCUSDT")
    other["symbol"] = "ETHUSDT"

    (result,) = _binance(["BTC/USDT"], tmp_path, client=replayed(spot=binance_spot_body(other)))

    assert result.snapshot is None
    assert result.written is False
    assert result.complete is False
    assert "BTCUSDT" in (result.unavailable_reason or "")
    assert not result.path.exists()


def test_a_refusal_delivered_with_http_200_is_not_read_as_an_absent_instrument(
    tmp_path,
) -> None:
    refusal = {
        "retCode": 10001,
        "retMsg": "params error: symbol invalid",
        "result": {"category": "", "list": []},
        "time": 1786617474782,
    }

    (result,) = _bybit(["NOPE/USDT:USDT"], tmp_path, client=replayed(bybit={"linear": refusal}))

    assert result.snapshot is None
    assert "10001" in (result.unavailable_reason or "")
    assert not result.path.exists()


def test_a_null_result_beside_a_success_code_stays_inside_the_result_contract(
    tmp_path,
) -> None:
    # ``.get("result", {})`` hands back None when the key is present and null,
    # so the chained read would raise an AttributeError straight past the
    # per-pair result this entry point promises.
    null_result = {"retCode": 0, "retMsg": "OK", "result": None, "time": 1786617474782}

    (result,) = _bybit(["BTC/USDT:USDT"], tmp_path, client=replayed(bybit={"linear": null_result}))

    assert result.snapshot is None
    assert "carries no list" in (result.unavailable_reason or "")
    assert not result.path.exists()


def test_a_delisted_bybit_symbol_answers_empty_and_is_still_a_failure(tmp_path) -> None:
    empty = {"retCode": 0, "retMsg": "OK", "result": {"category": "linear", "list": []}}

    (result,) = _bybit(["BTC/USDT:USDT"], tmp_path, client=replayed(bybit={"linear": empty}))

    assert result.snapshot is None
    assert result.complete is False
    assert not result.path.exists()


def test_an_http_refusal_is_reported_rather_than_raised_at_the_caller(tmp_path) -> None:
    (result,) = _binance(["BTC/USDT"], tmp_path, client=replayed(status=400))

    assert result.snapshot is None
    assert result.unavailable_reason
    assert not result.path.exists()


@pytest.mark.parametrize("dropped", ["PRICE_FILTER", "LOT_SIZE"])
def test_a_missing_required_filter_leaves_no_partial_snapshot(tmp_path, dropped: str) -> None:
    partial = entry("binance-spot-exchangeinfo", "BTCUSDT")
    partial["filters"] = [item for item in partial["filters"] if item["filterType"] != dropped]

    (result,) = _binance(["BTC/USDT"], tmp_path, client=replayed(spot=binance_spot_body(partial)))

    assert result.snapshot is None
    assert not result.path.exists()


@pytest.mark.parametrize("tick", ["0", "-0.1", "", "abc"])
def test_an_increment_that_is_not_a_positive_number_is_refused(tmp_path, tick: str) -> None:
    broken = entry("binance-spot-exchangeinfo", "BTCUSDT")
    broken["filters"] = [
        {**item, "tickSize": tick} if item["filterType"] == "PRICE_FILTER" else item
        for item in broken["filters"]
    ]

    (result,) = _binance(["BTC/USDT"], tmp_path, client=replayed(spot=binance_spot_body(broken)))

    assert result.snapshot is None
    assert not result.path.exists()


def test_one_failing_instrument_does_not_cost_the_others_their_snapshot(tmp_path) -> None:
    def answer(request):
        symbol = request.url.params.get("symbol")
        if symbol == "ETHUSDT":
            return binance_spot_body()
        return captured("binance-spot-exchangeinfo")

    results = _binance(["BTC/USDT", "ETH/USDT"], tmp_path, client=replayed(spot=answer))

    assert [result.complete for result in results] == [True, False]
    assert results[0].path.exists()
    assert not results[1].path.exists()


@pytest.mark.parametrize("edited", ["price_increment", "payload"])
def test_a_line_that_no_longer_matches_its_own_digest_is_refused(tmp_path, edited: str) -> None:
    """The digests are the reason this file counts as evidence.

    Recomputing them on read is what keeps a hand-edited or half-written line
    from being read back as something the exchange said. Without this the whole
    attestation is a value nobody checks.
    """

    (result,) = _binance(["BTC/USDT"], tmp_path, client=default_client())
    record = json.loads(result.path.read_text(encoding="utf-8"))
    if edited == "payload":
        record["payload"]["status"] = "BREAK"
    else:
        record["price_increment"] = "0.02000000"
    result.path.write_text(json.dumps(record) + "\n", encoding="utf-8")

    with pytest.raises(AcquisitionError, match="does not match its"):
        read_stored_snapshots(result.path)


def test_a_filesystem_that_refuses_the_write_does_not_abort_the_run(tmp_path) -> None:
    # A read-only directory is one pair's bad luck, not a reason to leave every
    # remaining pair unobserved behind a traceback.
    (tmp_path / "binance").mkdir()
    (tmp_path / "binance").chmod(0o500)
    try:
        results = _binance(["BTC/USDT", "ETH/USDT"], tmp_path, client=default_client())

        assert [result.complete for result in results] == [False, False]
        assert "cannot record instrument snapshots" in (results[0].unavailable_reason or "")
    finally:
        (tmp_path / "binance").chmod(0o700)


def test_a_reason_given_for_a_field_that_carries_a_value_is_refused() -> None:
    # The two mappings can disagree in either direction and they are opposite
    # mistakes, so neither may be described with the other's sentence.
    with pytest.raises(AcquisitionError, match="but carries a value"):
        build_snapshot(
            source="binance",
            market="spot",
            symbol="BTCUSDT",
            pair="BTC/USDT",
            observed_at=_NOON,
            payload={},
            values={"price_increment": "0.01", "quantity_increment": "0.001"},
            unavailable={
                "min_quantity": "not published",
                "min_notional": "not published",
                "settlement_currency": "not published",
                "contract_multiplier": "not published",
                # The one that disagrees: it is right there in `values`.
                "price_increment": "not published",
            },
        )


def test_a_missing_download_dependency_names_what_to_install_rather_than_the_pair(
    tmp_path, monkeypatch
) -> None:
    # "we could not read BTC/USDT" is the wrong sentence for a machine with no
    # HTTP client installed, and every other entry point in this package lets
    # that one exception through for the same reason.
    def missing(*_args, **_kwargs):
        raise AcquisitionDependencyError("install it with: pip install 'ohlryn[download]'")

    monkeypatch.setattr("ohlryn.acquisition.binance._instruments.fetch", missing)

    with pytest.raises(AcquisitionDependencyError):
        _binance(["BTC/USDT"], tmp_path, client=default_client())


def test_a_stored_file_that_is_not_readable_is_an_error_rather_than_overwritten(
    tmp_path,
) -> None:
    destination = resolve_instrument_destination("BTC/USDT", data_dir=tmp_path, venue="binance")
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text("not a snapshot\n", encoding="utf-8")

    with pytest.raises(AcquisitionError):
        read_stored_snapshots(destination)

    (result,) = _binance(["BTC/USDT"], tmp_path, client=default_client())

    assert result.snapshot is None
    assert destination.read_text(encoding="utf-8") == "not a snapshot\n"


# --------------------------------------------------------------------------
# What gets asked of the endpoints
# --------------------------------------------------------------------------


def test_the_usd_m_response_is_fetched_once_and_shared_by_every_futures_pair(
    tmp_path,
) -> None:
    # The endpoint ignores `symbol` and answers with all 865 symbols and 1 MB,
    # so asking again per pair costs a megabyte for nothing.
    client, seen = serving(usd_m=captured("binance-usd-m-exchangeinfo"))

    results = _binance(["BTC/USDT:USDT", "ETH/USDT:USDT"], tmp_path, client=client)

    assert [result.complete for result in results] == [True, True]
    assert len(seen) == 1


def test_a_failed_usd_m_response_is_not_rediscovered_once_per_pair(tmp_path) -> None:
    # The response is shared, so its failure is shared too. Asking again per
    # pair would spend the whole retry budget rediscovering one outage.
    attempts: list[httpx.Request] = []

    def refuse(request: httpx.Request) -> httpx.Response:
        attempts.append(request)
        return httpx.Response(400, json={"code": -1121, "msg": "Invalid symbol."})

    client = httpx.Client(transport=httpx.MockTransport(refuse))

    results = _binance(["BTC/USDT:USDT", "ETH/USDT:USDT"], tmp_path, client=client)

    assert [result.complete for result in results] == [False, False]
    assert results[0].unavailable_reason == results[1].unavailable_reason
    assert len(attempts) == 1


def test_a_spot_instrument_is_asked_for_by_name_so_one_bad_symbol_cannot_poison_the_rest(
    tmp_path,
) -> None:
    client, seen = serving(spot=captured("binance-spot-exchangeinfo"))

    _binance(["BTC/USDT", "ETH/USDT"], tmp_path, client=client)

    assert len(seen) == 2
    assert [request.url.params.get("symbol") for request in seen] == ["BTCUSDT", "ETHUSDT"]


def test_bybit_is_asked_per_symbol_within_the_category_the_pair_states(tmp_path) -> None:
    client, seen = serving(
        bybit={
            "spot": captured("bybit-spot-instruments"),
            "linear": captured("bybit-linear-instruments"),
        }
    )

    _bybit(["BTC/USDT", "BTC/USDT:USDT"], tmp_path, client=client)

    asked = [
        (request.url.params.get("category"), request.url.params.get("symbol")) for request in seen
    ]
    assert asked == [("spot", "BTCUSDT"), ("linear", "BTCUSDT")]


def test_a_settlement_currency_outside_the_supported_markets_is_refused(tmp_path) -> None:
    (result,) = _binance(["BTC/USD:BTC"], tmp_path, client=default_client())

    assert result.snapshot is None
    assert "BTC" in (result.unavailable_reason or "")


def test_reading_back_a_stored_snapshot_returns_what_was_written(tmp_path) -> None:
    (result,) = _bybit(["BTC/USDT:USDT"], tmp_path, client=default_client())

    (stored,) = read_stored_snapshots(result.path)

    assert result.snapshot is not None
    assert stored == result.snapshot


def test_binance_trading_pairs_is_one_listing_and_reads_the_status() -> None:
    from ohlryn.acquisition.binance import trading_binance_pairs

    listing = captured("binance-usd-m-exchangeinfo")
    settling = entry("binance-usd-m-exchangeinfo", "ETHUSDT") | {"status": "SETTLING"}
    listing["symbols"] = [entry("binance-usd-m-exchangeinfo", "BTCUSDT"), settling]
    client, seen = serving(usd_m=listing)

    trading = trading_binance_pairs(
        ["BTC/USDT:USDT", "ETH/USDT:USDT", "GONE/USDT:USDT"], policy=_NO_WAIT, client=client
    )

    assert trading == {"BTC/USDT:USDT"}
    assert len(seen) == 1


def test_bybit_trading_pairs_follows_every_page() -> None:
    from ohlryn.acquisition.bybit import trading_bybit_pairs

    btc = entry("bybit-linear-instruments", "BTCUSDT")
    first = bybit_body("linear", btc)
    first["result"]["nextPageCursor"] = "page-2"
    second = bybit_body("linear", btc | {"symbol": "ETHUSDT"})
    second["result"]["nextPageCursor"] = ""
    client, seen = serving(bybit={"linear": handler_for([first, second])})

    trading = trading_bybit_pairs(
        ["BTC/USDT:USDT", "ETH/USDT:USDT", "GONE/USDT:USDT"], policy=_NO_WAIT, client=client
    )

    assert trading == {"BTC/USDT:USDT", "ETH/USDT:USDT"}
    assert [request.url.params.get("cursor") for request in seen] == [None, "page-2"]
