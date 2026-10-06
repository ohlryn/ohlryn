"""Historical all-symbol discovery must paginate and retain delisted members."""

import httpx

from ohlryn.acquisition.transfer import TransferPolicy


def test_binance_all_keeps_archived_and_new_symbols_across_pages():
    from ohlryn.acquisition.binance._universe import historical_binance_pairs

    asked = []

    def respond(request):
        asked.append(request)
        if "exchangeInfo" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "symbols": [
                        {
                            "symbol": "NEWUSDT",
                            "baseAsset": "NEW",
                            "quoteAsset": "USDT",
                            "marginAsset": "USDT",
                            "contractType": "PERPETUAL",
                            "status": "TRADING",
                        },
                        {
                            "symbol": "XAUUSDT",
                            "baseAsset": "XAU",
                            "quoteAsset": "USDT",
                            "marginAsset": "USDT",
                            "contractType": "TRADIFI_PERPETUAL",
                            "status": "TRADING",
                        },
                    ]
                },
            )
        prefix = request.url.params["prefix"]
        second = "continuation-token" in request.url.params
        symbols = (
            ["OLDUSDT", "BTCUSDT", "XAUUSDT", "BTCUSDT_250627"]
            if second
            else ["ETHUSDT", "ETHUSDC"]
        )
        contents = "".join(
            f"<CommonPrefixes><Prefix>{prefix}{s}/</Prefix></CommonPrefixes>" for s in symbols
        )
        return httpx.Response(
            200,
            text='<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
            f"<IsTruncated>{str(not second).lower()}</IsTruncated>{contents}"
            + ("" if second else "<NextContinuationToken>page-2</NextContinuationToken>")
            + "</ListBucketResult>",
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        assert historical_binance_pairs(client=client, policy=TransferPolicy(max_attempts=1)) == (
            "BTC/USDT:USDT",
            "ETH/USDT:USDT",
            "NEW/USDT:USDT",
            "OLD/USDT:USDT",
        )
    assert len([r for r in asked if r.url.params.get("continuation-token")]) == 2


def test_stalled_archive_pagination_is_an_error():
    import pytest

    from ohlryn.acquisition.binance._universe import historical_binance_pairs
    from ohlryn.acquisition.errors import AcquisitionError

    xml = '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/"><IsTruncated>true</IsTruncated><NextContinuationToken>same</NextContinuationToken></ListBucketResult>'
    with httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, text=xml))
    ) as client:
        with pytest.raises(AcquisitionError, match="pagination stalled"):
            historical_binance_pairs(client=client, policy=TransferPolicy(max_attempts=1))


def test_spot_all_has_spot_ids_and_ignores_futures_contract_fields():
    from ohlryn.acquisition.binance._universe import historical_binance_pairs

    def respond(request):
        if "exchangeInfo" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "symbols": [
                        {
                            "symbol": "NEWUSDC",
                            "baseAsset": "NEW",
                            "quoteAsset": "USDC",
                            "status": "TRADING",
                        }
                    ]
                },
            )
        prefix = request.url.params["prefix"]
        return httpx.Response(
            200,
            text=f'<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/"><IsTruncated>false</IsTruncated><CommonPrefixes><Prefix>{prefix}OLDUSDC/</Prefix></CommonPrefixes></ListBucketResult>',
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        assert historical_binance_pairs(market_type="spot", quote="USDC", client=client) == (
            "NEW/USDC",
            "OLD/USDC",
        )
