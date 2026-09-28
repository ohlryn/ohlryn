from datetime import UTC, datetime

import pytest

from ohlryn.backtest.fx import FxRateBook, FxRateError
from ohlryn.backtest.spec import FxConversionSpec, FxRateSpec


def _book(tmp_path, text: str, *, max_age_seconds: int = 3600) -> FxRateBook:
    directory = tmp_path / "fx"
    directory.mkdir()
    (directory / "usd-usdt.csv").write_text(text, encoding="utf-8")
    return FxRateBook(
        FxConversionSpec(
            "external_series",
            (FxRateSpec("USD", "USDT", "fx/usd-usdt", max_age_seconds),),
        ),
        data_dir=tmp_path,
    )


def test_external_fx_uses_publication_time_and_rejects_staleness(tmp_path) -> None:
    book = _book(
        tmp_path,
        "observed_at,available_at,rate\n"
        "2026-01-01T09:00:00Z,2026-01-01T09:05:00Z,1.1\n"
        "2026-01-01T10:00:00Z,2026-01-01T10:05:00Z,1.2\n",
    )
    with pytest.raises(FxRateError, match="no available rate"):
        book.quote("USD", "USDT", datetime(2026, 1, 1, 9, 4, tzinfo=UTC))
    quote = book.quote("USD", "USDT", datetime(2026, 1, 1, 10, 4, tzinfo=UTC))
    assert quote.rate == 1.1
    assert quote.available_at == datetime(2026, 1, 1, 9, 5, tzinfo=UTC)
    assert book.quote("USD", "USDT", datetime(2026, 1, 1, 10, 5, tzinfo=UTC)).rate == 1.2
    with pytest.raises(FxRateError, match="stale"):
        book.quote("USD", "USDT", datetime(2026, 1, 1, 11, 6, tzinfo=UTC))
    assert len(book.fingerprints["fx:USD/USDT:fx/usd-usdt"]) == 64


@pytest.mark.parametrize(
    "body,match",
    [
        ("", "no observations"),
        ("2026-01-01T09:06:00Z,2026-01-01T09:05:00Z,1.1\n", "before observation"),
        ("2026-01-01T09:00:00Z,2026-01-01T09:05:00Z,0\n", "positive"),
        ("2026-01-01T09:00:00Z,2026-01-01T09:05:00Z\n", "exactly 3 columns"),
        ("2026-01-01T09:00:00Z,2026-01-01T09:05:00Z,1,extra\n", "exactly 3 columns"),
    ],
)
def test_external_fx_rejects_invalid_observations(tmp_path, body, match) -> None:
    with pytest.raises(FxRateError, match=match):
        _book(tmp_path, "observed_at,available_at,rate\n" + body)
