"""What an exchange says an instrument's execution constraints are, and when.

An exchange publishes the price and quantity increments an order has to respect.
Those are facts about the venue, not choices a user should copy into a config,
so acquisition collects them beside the candles it already writes. This module
owns what such an observation *is*; the venue modules own how each exchange
spells it.

Three rules make the difference between an observation and a claim about
history:

- **The file is a function of the content, not of the request.** Re-observing
  the same instrument writes nothing at all — the bytes and the modification
  time are left exactly as they were. The re-observation is still a fact the run
  knows, and it is carried by :class:`InstrumentAcquisitionResult` rather than
  by rewriting a file to say the same thing with a newer timestamp.
- **``observed_at`` is not ``effective_from``.** It says when *we* first saw
  this content, which bounds the rule's start from one side and says nothing
  about the other. A snapshot taken today therefore cannot be applied to a
  candle from last year, and nothing here suggests otherwise: the file is
  append-only, so a rule that changes leaves the earlier observation in place
  instead of erasing the only evidence that it was ever different.
- **A value the venue does not publish stays absent.** Filling in ``1`` for a
  contract multiplier or ``0`` for a minimum would be indistinguishable from
  the exchange having declared it, and a later sizing change would then quantize
  against a number nobody published. Each absent field names why it is absent.

Values are stored as the exact decimal strings the exchange published.
``0.00001`` has no exact float, and this package has no consumer that needs a
number yet, so rounding here would only bake an error into the record a future
quantization change has to trust. A reader wanting arithmetic should parse them
with :class:`~decimal.Decimal`.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Final
from uuid import uuid4

from ohlryn.acquisition.errors import AcquisitionDependencyError, AcquisitionError
from ohlryn.backtest.engine.data import resolve_instrument_file

#: The constraints every venue is asked for, in the order they are recorded.
INSTRUMENT_VALUE_FIELDS: Final = (
    "price_increment",
    "quantity_increment",
    "min_quantity",
    "min_notional",
    "settlement_currency",
    "contract_multiplier",
)

# Without these two there is nothing to quantize against, so a response missing
# either is a failed observation rather than a partial one.
_REQUIRED_FIELDS: Final = ("price_increment", "quantity_increment")

# Increments must be positive to be an increment at all; the rest are amounts,
# which a venue may legitimately publish as zero.
_POSITIVE_FIELDS: Final = ("price_increment", "quantity_increment")
_AMOUNT_FIELDS: Final = ("min_quantity", "min_notional", "contract_multiplier")

# "Is this a number at all" and "which sign rule applies" are two questions, and
# reading the second one's constant to answer the first hides that.
_NUMERIC_FIELDS: Final = _POSITIVE_FIELDS + _AMOUNT_FIELDS

_DIGEST_PREFIX: Final = "sha256:"


def _canonical_digest(payload: Any) -> str:
    """A digest that depends on the content and not on how it was serialised."""

    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return f"{_DIGEST_PREFIX}{hashlib.sha256(encoded).hexdigest()}"


@dataclass(frozen=True, slots=True)
class InstrumentSnapshot:
    """One observation of what a venue publishes about one instrument."""

    source: str
    market: str
    symbol: str
    pair: str
    observed_at: datetime
    price_increment: str
    quantity_increment: str
    min_quantity: str | None = None
    min_notional: str | None = None
    settlement_currency: str | None = None
    contract_multiplier: str | None = None
    #: Why each absent field is absent, so "the venue does not publish it" stays
    #: distinguishable from "nobody looked".
    unavailable_fields: Mapping[str, str] = field(default_factory=dict)
    #: The venue's own entry, kept verbatim as the evidence for the values above
    #: and as the place a later contract reads a field this one does not model.
    payload: Mapping[str, Any] = field(default_factory=dict)

    @property
    def fingerprint(self) -> str:
        """Identity of what this snapshot claims, which decides what is recorded.

        Only the identified instrument and the values it carries. The reasons
        absent fields are absent are our prose rather than the exchange's
        statement, and an exchange field this snapshot does not model — a risk
        limit, a maximum order size — is not part of what it claims. Including
        either would append a new observation because we reworded a sentence or
        because Bybit moved a ceiling.
        """

        return _canonical_digest(
            {
                "source": self.source,
                "market": self.market,
                "symbol": self.symbol,
                "pair": self.pair,
                **{name: getattr(self, name) for name in INSTRUMENT_VALUE_FIELDS},
            }
        )

    @property
    def payload_fingerprint(self) -> str:
        """Identity of the response entry these values were read out of.

        This is the evidence half. It changes whenever the venue changes
        anything about the instrument, which is exactly what makes it useless
        for deciding whether to record a new observation and exactly what makes
        it useful for saying which response a recorded value came from.
        """

        return _canonical_digest(self.payload)

    def to_record(self) -> dict[str, Any]:
        """The JSON object one line of a snapshot file holds."""

        return {
            "source": self.source,
            "market": self.market,
            "symbol": self.symbol,
            "pair": self.pair,
            "observed_at": self.observed_at.isoformat(),
            **{name: getattr(self, name) for name in INSTRUMENT_VALUE_FIELDS},
            "unavailable_fields": dict(self.unavailable_fields),
            "fingerprint": self.fingerprint,
            "payload_fingerprint": self.payload_fingerprint,
            "payload": dict(self.payload),
        }


def build_snapshot(
    *,
    source: str,
    market: str,
    symbol: str,
    pair: str,
    observed_at: datetime,
    payload: Mapping[str, Any],
    values: Mapping[str, str | None],
    unavailable: Mapping[str, str],
) -> InstrumentSnapshot:
    """Validate one venue's reading of an instrument into a snapshot.

    ``values`` carries the exchange's own strings and ``unavailable`` names why
    each ``None`` among them is missing. The two are required to agree: a value
    that vanished without a reason is a normaliser bug that would otherwise
    reach the file as an unexplained null.
    """

    unknown = set(values) - set(INSTRUMENT_VALUE_FIELDS)
    if unknown:
        raise AcquisitionError(f"instrument snapshot has no field named {sorted(unknown)[0]}")
    absent = {name for name in INSTRUMENT_VALUE_FIELDS if values.get(name) is None}
    # The two mappings can disagree in either direction, and the two directions
    # are opposite mistakes. One sentence for both would describe the wrong one
    # half the time.
    unexplained = sorted(absent - set(unavailable))
    if unexplained:
        raise AcquisitionError(
            f"instrument snapshot for {symbol} does not say why {unexplained[0]} is absent"
        )
    contradicted = sorted(set(unavailable) - absent)
    if contradicted:
        raise AcquisitionError(
            f"instrument snapshot for {symbol} says {contradicted[0]} is absent "
            "but carries a value for it"
        )
    for name in _REQUIRED_FIELDS:
        if values.get(name) is None:
            raise AcquisitionError(
                f"{source} {market} publishes no {name} for {symbol}; "
                "an instrument without it cannot be quantized against"
            )
    for name in INSTRUMENT_VALUE_FIELDS:
        raw = values.get(name)
        if raw is None:
            continue
        if type(raw) is not str or not raw:
            raise AcquisitionError(
                f"{source} {market} published {name} for {symbol} as {raw!r} "
                "rather than as a decimal string"
            )
        if name in _NUMERIC_FIELDS:
            _require_decimal(raw, name=name, symbol=symbol, positive=name in _POSITIVE_FIELDS)
    return InstrumentSnapshot(
        source=source,
        market=market,
        symbol=symbol,
        pair=pair,
        observed_at=_as_utc(observed_at),
        payload=dict(payload),
        unavailable_fields=dict(unavailable),
        **{name: values.get(name) for name in INSTRUMENT_VALUE_FIELDS},  # type: ignore[arg-type]
    )


def _require_decimal(raw: str, *, name: str, symbol: str, positive: bool) -> None:
    try:
        value = Decimal(raw)
    except (ArithmeticError, InvalidOperation, ValueError) as exc:
        raise AcquisitionError(f"{name} for {symbol} is not a number: {raw!r}") from exc
    if not value.is_finite():
        raise AcquisitionError(f"{name} for {symbol} is not a finite number: {raw!r}")
    if positive and value <= 0:
        raise AcquisitionError(f"{name} for {symbol} must be positive: {raw!r}")
    if not positive and value < 0:
        raise AcquisitionError(f"{name} for {symbol} must not be negative: {raw!r}")


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def resolve_instrument_destination(pair: str, *, data_dir: Path, venue: str) -> Path:
    """The file this instrument's observations are recorded in.

    Metadata is a property of the instrument rather than of a timeframe, so one
    file serves every candle series of the same pair.
    """

    return resolve_instrument_file(pair, data_dir=Path(data_dir), exchange=venue)


def snapshot_from_record(record: Any, *, path: Path) -> InstrumentSnapshot:
    """Read one recorded line back, refusing one that does not attest itself.

    The digests are recomputed rather than trusted, so a damaged or hand-edited
    line is refused instead of being read as something the exchange said. What
    they cover is exactly the identified instrument, the six values and the
    venue's entry — ``observed_at`` and the absence reasons are deliberately
    outside :attr:`InstrumentSnapshot.fingerprint` so that a run happening does
    not append an observation, and they are therefore unattested. This catches
    damage, not an editor: anyone who can rewrite a line can recompute a digest.
    """

    if not isinstance(record, dict):
        raise AcquisitionError(f"instrument snapshot in {path} is not an object")
    try:
        snapshot = InstrumentSnapshot(
            source=record["source"],
            market=record["market"],
            symbol=record["symbol"],
            pair=record["pair"],
            observed_at=datetime.fromisoformat(record["observed_at"]),
            payload=record["payload"],
            unavailable_fields=record["unavailable_fields"],
            **{name: record[name] for name in INSTRUMENT_VALUE_FIELDS},
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise AcquisitionError(f"instrument snapshot in {path} is not canonical: {exc}") from exc
    for name, recorded in (
        ("fingerprint", snapshot.fingerprint),
        ("payload_fingerprint", snapshot.payload_fingerprint),
    ):
        if record.get(name) != recorded:
            raise AcquisitionError(f"instrument snapshot in {path} does not match its {name}")
    return snapshot


def read_stored_snapshots(path: Path) -> tuple[InstrumentSnapshot, ...]:
    """Every observation already recorded for one instrument, oldest first.

    A file that cannot be read is an error rather than something to replace:
    overwriting it would destroy the evidence of whatever produced it, which is
    the only thing this file exists to hold.
    """

    if not path.exists():
        return ()
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise AcquisitionError(f"cannot read stored instrument snapshots {path}: {exc}") from exc
    snapshots: list[InstrumentSnapshot] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            raise AcquisitionError(f"instrument snapshot in {path} is not JSON: {exc}") from exc
        snapshots.append(snapshot_from_record(record, path=path))
    return tuple(snapshots)


def record_snapshot(snapshot: InstrumentSnapshot, path: Path) -> bool:
    """Append an observation unless it says exactly what the last one said.

    Comparison is against the **last** record rather than against every record,
    so an instrument whose rule changes and later changes back is recorded three
    times. That is three observations, and collapsing them would claim the rule
    never moved.
    """

    stored = read_stored_snapshots(path)
    if stored and stored[-1].fingerprint == snapshot.fingerprint:
        return False
    _write_snapshots((*stored, snapshot), path)
    return True


def _write_snapshots(snapshots: tuple[InstrumentSnapshot, ...], path: Path) -> None:
    """Publish the whole file atomically, as the candle and series writers do.

    A filesystem that refuses the write — read-only, full, out of inodes — is
    reported the same way an unreadable one already is, rather than as an
    exception nobody on this path catches. Left raw it would escape
    :func:`acquire_instrument`, abort a download part way through, and leave
    every remaining pair unobserved over one bad directory.
    """

    from ohlryn.acquisition.control import check_cancelled

    check_cancelled()
    body = "".join(
        json.dumps(item.to_record(), ensure_ascii=False, sort_keys=True) + "\n"
        for item in snapshots
    )
    partial = path.with_name(f"{path.name}.{os.getpid()}.{uuid4().hex}.partial")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        partial.write_text(body, encoding="utf-8")
        partial.replace(path)
    except OSError as exc:
        partial.unlink(missing_ok=True)
        raise AcquisitionError(f"cannot record instrument snapshots {path}: {exc}") from exc
    except BaseException:
        partial.unlink(missing_ok=True)
        raise


@dataclass(frozen=True, slots=True)
class InstrumentAcquisitionResult:
    """What one instrument's metadata acquisition produced, including nothing.

    ``written`` false with a snapshot present means the venue said what it said
    last time. ``written`` false with no snapshot means the observation failed,
    and ``unavailable_reason`` says how. The two are not the same answer and the
    file is untouched either way.

    ``snapshot`` is **this run's** observation, so its ``observed_at`` is when
    this run looked rather than when the recorded line was written. That is the
    whole separation: the result carries the observation event, the file carries
    the content. A caller wanting what is on disk reads
    :func:`read_stored_snapshots` at ``path``.
    """

    pair: str
    path: Path
    snapshot: InstrumentSnapshot | None = None
    written: bool = False
    unavailable_reason: str | None = None

    @property
    def complete(self) -> bool:
        """Whether this run knows what the venue publishes for this instrument."""

        return self.snapshot is not None


def acquire_instrument(
    pair: str,
    *,
    data_dir: Path,
    venue: str,
    read: Callable[[], InstrumentSnapshot],
) -> InstrumentAcquisitionResult:
    """Observe one instrument and record it, reporting rather than raising.

    A metadata failure is never allowed to take down the rest of a download, so
    it is returned as a result. Nothing is written on any failing path: a
    zero-length or half-filled file would later be read as the venue's answer.

    A missing download dependency is the one thing not reported this way. It is
    not a fact about the instrument, and reporting it per pair would answer "we
    could not read BTC/USDT" to a machine that has no HTTP client installed at
    all — once per pair, with the sentence naming the fix nowhere in sight.
    """

    destination = resolve_instrument_destination(pair, data_dir=data_dir, venue=venue)
    try:
        snapshot = read()
        written = record_snapshot(snapshot, destination)
    except AcquisitionDependencyError:
        raise
    except AcquisitionError as exc:
        return InstrumentAcquisitionResult(pair=pair, path=destination, unavailable_reason=str(exc))
    return InstrumentAcquisitionResult(
        pair=pair,
        path=destination,
        snapshot=snapshot,
        written=written,
    )


def require_pairs(pairs: Any) -> tuple[str, ...]:
    """Read a pair sequence, refusing the bare string that iterates as letters."""

    if isinstance(pairs, str):
        raise AcquisitionError("instrument metadata takes a sequence of pairs, not one string")
    return tuple(pairs)


__all__ = [
    "INSTRUMENT_VALUE_FIELDS",
    "InstrumentAcquisitionResult",
    "InstrumentSnapshot",
    "acquire_instrument",
    "build_snapshot",
    "read_stored_snapshots",
    "record_snapshot",
    "require_pairs",
    "resolve_instrument_destination",
    "snapshot_from_record",
]
