"""Answering for a live run without starting one.

The value of this command is entirely in what it refuses to do. It assembles
the run -- config, account profile, credential binding, venue, strategies,
verified-run evidence, order gate -- and then stops, so every refusal a live process
would reach in its first second is reachable without a socket, an order, or a
production window.

It prints environment-variable *names* and never their values. A preflight that
echoed what it resolved would be the easiest place in the system to leak a key.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from ohlryn.application.live import sealed_release
from ohlryn.application.live.composition import LiveComposition, compose_live_run
from ohlryn.application.live.config import LiveRunConfig
from ohlryn.application.live.driven_capabilities import (
    DRIVEN_CALLBACKS,
    UNDRIVEN_DECLARATIONS,
)
from ohlryn.application.live.handler import LiveHandler
from ohlryn.application.live.sealed_release import read_capsule_only_candidate
from ohlryn.application.live.shared_config import SharedStrategyConfig, StrategyDataRequirements
from ohlryn.application.live.streams import (
    PRICE_STALE_AFTER,
    market_stream_binding,
    order_stream_binding,
)
from ohlryn.application.live.verified import DEFERRED_CHECKS, PERFORMED_CHECKS


def describe(composition: LiveComposition) -> Iterator[str]:
    """Every line the report prints, in the order a reader needs them."""

    config = composition.config
    venue = config.venue

    yield f"config: {_display(config.config_path)}"
    # Named whenever there is one. A report that showed only the strategy
    # document would leave the reader unable to tell which account this run
    # assembled, which is the whole reason the second file exists.
    if config.live_path is not None:
        yield f"live: {_display(config.live_path)}"
    yield f"venue: {venue.exchange} {venue.market} {venue.position_mode}"
    for field in sorted(venue.credential_envs):
        yield f"  credential {field}: ${venue.credential_envs[field]} resolved"
    yield f"  connector {composition.venue_reference} -> {composition.venue.name}"
    yield f"  {_endpoint(composition)}"
    yield f"  {_order_stream(composition)}"
    yield f"  {_price_stream(composition)}"
    if config.execution_policy is not None:
        policy = config.execution_policy
        tif = "" if policy.time_in_force is None else f"/{policy.time_in_force.value}"
        yield (
            f"  primary orders {policy.order_type.value}{tif}, "
            f"timeout {policy.timeout_seconds}s; no retry or MARKET fallback"
        )
    yield f"account: {config.account.margin_policy} margin{_account_ceiling(config)}"
    yield f"runtime: {_display(config.runtime.directory)}"
    yield "  no periodic tick: candle closes, lead windows, order deadlines and retries are timers"
    # The one cadence the document states: what the run spends against the
    # venue's request budget, and how late an unowned change on the account
    # is noticed. Observation only; it decides no order.
    yield (
        f"  account audit every {config.runtime.account_audit_interval_seconds:g}s "
        "(observation only)"
    )
    yield f"  checkpoint {_repository_label(config)}"
    yield f"  events {_event_sink_label(config)}"
    yield f"  news {_notifier_label(config)}"

    yield from _data(config)
    for shared, handler in zip(config.strategies, composition.strategies, strict=True):
        yield from _strategy(shared, handler)
        yield from _signal_inputs(shared, config.data_directory)
        yield from _dividends(shared, config)

    yield from _verified(composition)
    yield f"orders: {composition.gate.summary}"
    for reason in composition.gate.reasons:
        yield f"  closed because {reason}"
    yield from _paper(composition)


def _paper(composition: LiveComposition) -> Iterator[str]:
    """What a paper run fills against, said where the order mode is.

    Worth its lines because the numbers here are assumptions, not the
    venue's: a result read later is only as good as the fee and slippage it
    was simulated with.
    """

    paper = composition.config.venue.paper
    if not composition.gate.paper or paper is None:
        return
    venue = composition.config.venue.exchange
    currency = composition.venue.balance_currency
    yield f"  paper book {_display(composition.config.runtime.directory)}/paper_venue.db"
    yield f"  starts with {paper.starting_balance:g} {currency} when the book is new"
    yield (
        f"  fills at {venue}'s public price: maker {paper.maker_fee:.4%}, "
        f"taker {paper.taker_fee:.4%}, market slippage {paper.slippage_bps:g}bp"
    )
    keys = composition.config.venue.credential_envs
    yield (
        f"  no order reaches {venue}; its market is read with "
        + ", ".join(f"${keys[field]}" for field in sorted(keys))
        if keys
        else f"  no order reaches {venue}, and no key is read"
    )


def _account_ceiling(config: LiveRunConfig) -> str:
    ceiling = config.account.max_leverage
    return "" if ceiling is None else f", at most {ceiling:g}x"


def _strategy(shared: SharedStrategyConfig, handler: LiveHandler) -> Iterator[str]:
    """One strategy, and what the document it was read from states.

    What an operator has to check before enabling orders is that document, and
    the way to check it is to see what this run resolved out of it.
    """

    yield f"strategy {shared.strategy_id!r} -> {shared.class_name}"
    requirements = shared.requirements
    yield f"  driven from {_display(shared.path)}"
    if shared.instrument_universe is None:
        yield f"  instruments {', '.join(shared.instrument_ids)}"
    else:
        universe = shared.instrument_universe
        yield (
            f"  instruments exchange catalog where quote={universe.quote}, "
            f"contract={universe.contract}, status={universe.status}; "
            f"refresh every {universe.refresh_interval_seconds}s"
        )
    informative = (
        ""
        if not requirements.informative_timeframes
        else f", informative {' '.join(requirements.informative_timeframes)}"
    )
    yield (
        f"  candles {requirements.primary_timeframe}{informative}, "
        f"{_history(requirements)}, "
        f"{requirements.event_timing}"
    )
    # Said out loud because it is the difference between what the document
    # declares and what this run does: nothing here touches the account's own
    # margin settings, and an operator who assumed otherwise would be levered
    # differently than the strategy was verified at.
    yield (
        f"  sizes at {handler.sizing_leverage:g}x, which the strategy declares as "
        "custom_leverage and the venue is set to when orders are enabled"
    )
    yield f"  capital weight {shared.capital_weight:g}x of the account"
    yield f"  calendar {shared.calendar.id.value}"
    yield f"  {_entry_lead(shared)}"
    yield f"  {_placements(shared, handler)}"
    yield f"  {_effective_order_policy(shared)}"
    if shared.safety_limits:
        stated = ", ".join(
            f"{name} {shared.safety_limits[name]:g}" for name in sorted(shared.safety_limits)
        )
        yield f"  safety limits enforced on orders that add exposure: {stated}"
    # The matrix, where the person deciding whether to enable orders is already
    # reading. A strategy declaring anything on the second line never gets this
    # far -- it is refused while the run is assembled -- so printing both is
    # what tells an operator that the absence of a refusal means something.
    yield f"  driver runs {', '.join(DRIVEN_CALLBACKS)}"
    # Said in words when there is nothing to list. A trailing "refuses" with an
    # empty line after it reads as a report that ran out rather than as a
    # driver that refuses nothing, and this line exists to be read.
    refused = ", ".join(sorted(UNDRIVEN_DECLARATIONS))
    yield f"  driver refuses {refused}" if refused else "  driver refuses nothing it is asked"


def _signal_inputs(shared: SharedStrategyConfig, data_directory: Path | None) -> Iterator[str]:
    """Each declared signal input, and the newest session it holds now.

    The newest session is what an operator checks against today's calendar
    before enabling orders: a decision is held, not made, while it is behind.
    """

    from ohlryn.data.signal_inputs import SignalInputUnavailable, StoredSignalCandles

    reader = None if data_directory is None else StoredSignalCandles(data_directory)
    for series in shared.requirements.series_inputs:
        yield f"  signal {series.id}: {series.series_id} (confirmed releases)"
    for declared in shared.requirements.candle_inputs:
        if declared.market_type:
            yield (
                f"  signal {declared.id}: {declared.exchange} {declared.market_type} "
                f"{declared.symbols[0]} {declared.timeframe}, "
                f"{declared.required_history_bars} closed bars"
            )
        else:
            if declared.id:
                yield f"  signal {declared.id} requires {declared.required_history_bars} sessions"
            yield (
                f"  signal candles {declared.exchange}/{declared.source} {declared.timeframe} "
                f"on {declared.calendar} sessions, {declared.delivery}: "
                f"{', '.join(declared.symbols)} (read, never traded)"
            )
        if reader is None:
            continue
        newest: dict[str, list[str]] = {}
        for symbol in declared.symbols:
            try:
                frame = reader.read(declared, symbol)
                if declared.market_type:
                    stated = frame.index[-1].isoformat() if len(frame) else "none"
                else:
                    stated = frame.index[-1].date().isoformat() if len(frame) else "none"
            except SignalInputUnavailable as exc:
                stated = f"unreadable ({exc})"
            newest.setdefault(stated, []).append(symbol)
        for stated, symbols in sorted(newest.items()):
            yield f"    newest session {stated}: {', '.join(symbols)}"


def _data(config: LiveRunConfig) -> Iterator[str]:
    """The sources the history is read from and where each one's key is found.

    Said only for a run that names sources, declares macro series or reads
    signal inputs: those are what its reference refresh downloads with a
    vendor's key. A missing key is reported, not refused -- the deploy check
    refuses it in the bot's environment file -- because the run itself reads
    stored files only.
    """

    from ohlryn.acquisition.credentials import declared_sources, source_key_lines

    store = config.candle_store
    macro = sorted({series for shared in config.strategies for series in shared.requirements.macro})
    signals = [
        declared.to_payload()
        for shared in config.strategies
        for declared in shared.requirements.signal_inputs
    ]
    if store is not None and (store.sources is not None or macro):
        if store.sources is None:
            yield f"data: {store.exchange} store, no sources named (the unlabeled files)"
        else:
            named = json.dumps(store.sources.to_payload(), sort_keys=True)
            yield f"data: {store.exchange} store, sources {named}"
    payload = (
        {} if store is None or store.sources is None else {"sources": store.sources.to_payload()}
    )
    strategies = [{"macro": macro, "signal_inputs": signals}]
    for line in source_key_lines(declared_sources(payload, strategies)):
        yield f"  key {line}"


def _dividends(shared: SharedStrategyConfig, config: LiveRunConfig) -> Iterator[str]:
    """Each declared dividend's newest ex-date, read as the run reads it.

    What an operator checks against the issuer's calendar: a dividend the
    store does not hold yet is one the strategy decides without.
    """

    from ohlryn.application.live.stored_candles import StoreAuxiliaryReads
    from ohlryn.data.equity_store import PENDING, EquityStoreError, latest_versions

    store = config.candle_store
    if store is None:
        return
    reads = StoreAuxiliaryReads(
        store,
        frozenset(shared.requirements.dividends),
        frozenset(),
        shared.requirements.candle_inputs,
    )
    for symbol in shared.requirements.dividends:
        try:
            history, receipt = reads.dividend_view(symbol)
        except EquityStoreError as exc:
            yield f"  dividends {symbol}: unreadable ({exc})"
            continue
        if not receipt.layers:
            yield f"  dividends {symbol}: MISSING in every source"
            continue
        layers = ", ".join(layer.source for layer in receipt.layers)
        current = latest_versions(history.versions, include_unattested=True)
        if current.empty:
            yield f"  dividends {symbol}: none stated ({layers})"
            continue
        newest = current.iloc[-1]
        amount = (
            "amount pending"
            if newest["kind"] == PENDING
            else f"{newest['amount']:g} {newest['currency']}"
        )
        yield (
            f"  dividends {symbol}: newest ex-date {newest['ex_date'].date().isoformat()}, "
            f"{amount}, from {newest['source']} ({layers})"
        )


def _history(requirements: StrategyDataRequirements) -> str:
    """Spell a scalar-compatible budget briefly and a varied map completely."""

    budgets = tuple(
        requirements.history_bars_for(timeframe) for timeframe in requirements.timeframes
    )
    if len(set(budgets)) == 1:
        return f"{budgets[0]} bars of history"
    stated = ", ".join(
        f"{timeframe}={requirements.history_bars_for(timeframe)} bars"
        for timeframe in requirements.timeframes
    )
    return f"history {stated}"


def _verified(composition: LiveComposition) -> Iterator[str]:
    """What each strategy was verified on, and whether it still matches.

    The verified-run gate, said in the terms it is actually decided in. There is no
    document to present any more: a strategy names the backtest run that
    verified it, and this run recomputes what it is about to trade and compares.
    A strategy edited since that run resolves differently and does not match.
    """

    for shared in composition.config.strategies:
        if shared.verified_run is None:
            yield f"strategy {shared.strategy_id!r}: no verified run named; cannot open orders"
            continue
        candidate = read_capsule_only_candidate(shared.verified_run)
        if candidate is not None:
            yield from _sealed(shared, candidate, compared=composition.config.orders_requested)
            continue
        yield f"strategy {shared.strategy_id!r} verified on {_display(shared.verified_run)}"
        for check in PERFORMED_CHECKS:
            yield f"  checked: {check}"
        for check in DEFERRED_CHECKS:
            yield f"  not checked: {check}"


def _sealed(
    shared: SharedStrategyConfig, candidate: dict[str, Any], *, compared: bool
) -> Iterator[str]:
    yield (
        f"strategy {shared.strategy_id!r} sealed without a backtest in candidate "
        f"{candidate['digest'][:12]}"
    )
    for check in sealed_release.PERFORMED_CHECKS:
        yield (
            f"  checked: {check}"
            if compared
            else f"  not checked while orders are disabled: {check}"
        )
    for check in sealed_release.DEFERRED_CHECKS:
        yield f"  not checked: {check}"


def _placements(shared: SharedStrategyConfig, handler: LiveHandler) -> str:
    """Where each order kind is enforced on this venue, as the run will do it.

    Stated as the run resolves it rather than as the document states it: a
    ``venue`` placement on a venue that holds no conditional order is carried
    out by the engine, and an operator reading the document alone would
    expect the venue to.
    """

    summary = getattr(handler, "placement_summary", None)
    if callable(summary):
        resolved = summary()
        return (
            f"stop loss {resolved['stop_loss']}, take profit {resolved['take_profit']}, "
            f"entry target {resolved['entry_target']}"
        )
    return (
        f"stop loss {shared.stop_loss_placement}, take profit {shared.take_profit_placement}, "
        f"entry target {shared.entry_target_placement}"
    )


def _entry_lead(shared: SharedStrategyConfig) -> str:
    """Whether this strategy decides a candle before it closes, and by how much.

    Said out loud because it is the one place a live run departs from what a
    backtest could have shown: the decision is the same decision, taken on a
    candle whose last seconds have not happened yet. An operator comparing a
    live run against a report needs to know that is on.
    """

    if not shared.entry_lead_seconds:
        return "decides on closed candles only"
    return (
        f"decides {shared.entry_lead_seconds:g}s before a candle closes, to be filled "
        "ahead of the boundary; the last seconds of that candle could still move the signal"
    )


def _effective_order_policy(shared: SharedStrategyConfig) -> str:
    policy = shared.execution_policy
    if policy is None:
        return "effective primary orders follow the strategy OrderSpec (existing driver default)"
    tif = "" if policy.time_in_force is None else f"/{policy.time_in_force.value}"
    return (
        f"effective primary orders {policy.order_type.value}{tif}, "
        f"timeout {policy.timeout_seconds}s; no retry or MARKET fallback"
    )


def _price_stream(composition: LiveComposition) -> str:
    """Whether prices are pushed or asked for, which is what a decision costs.

    A strategy asks what an instrument is worth several times a decision, and each
    ask is a request against a budget the venue counts. Worth a line because a
    run that is being rate limited is one whose operator wants to know which of
    these two it is on.
    """

    if any(shared.instrument_universe is not None for shared in composition.config.strategies):
        return "dynamic price streams are bound after the exchange catalog is resolved"
    instruments = sorted(
        {
            instrument
            for shared in composition.config.strategies
            for instrument in shared.instrument_ids
        }
    )
    binding = market_stream_binding(composition.venue, instruments)
    if binding is None:
        return "no price stream: every price a strategy asks for is fetched"
    return (
        f"price stream over {len(binding.mark_price_streams)} instrument(s): "
        f"a price older than {PRICE_STALE_AFTER.total_seconds():g}s is fetched instead"
    )


def _notifier_label(config: LiveRunConfig) -> str:
    """Where this run's news reaches a person, if anywhere.

    Worth a line because a run nobody is told about is one whose failures are
    found by noticing that nothing happened, which takes as long as it takes.
    """

    if config.runtime.telegram is not None:
        return "Telegram (environment references; credentials checked at run time)"
    if config.runtime.notifier is None:
        return "the log only; this config names no notifier"
    return config.runtime.notifier


def _order_stream(composition: LiveComposition) -> str:
    """Whether fills arrive pushed as well as polled for.

    Worth a line because it is the difference between acting on a fill in the
    second it happened and acting on it a poll later, and because its absence
    is not a fault: polling is what a fill *is* either way, so a venue without
    a stream trades correctly and answers later.

    Asked without opening anything. The binding names a socket; nothing here
    connects it.
    """

    binding = order_stream_binding(composition.venue)
    if binding is None:
        return (
            "no order stream: fills are polled for, one read per open order on the "
            "coordinator's timer"
        )
    return (
        f"order stream {', '.join(binding.order_events)}: fills arrive pushed as well as polled for"
    )


def _endpoint(composition: LiveComposition) -> str:
    """Which endpoint family this run reaches, and whether that is confirmed.

    Asking is not the same as being on one. A connector that takes arbitrary
    keywords can accept ``testnet`` and report nothing, so a request that cannot
    be confirmed says so rather than being reported as a fact.
    """

    if not composition.config.venue.testnet:
        return "no testnet requested: this run reaches the venue's own default endpoint"
    if composition.testnet_confirmed:
        return "testnet endpoint requested, and the connector confirms it is on one"
    return (
        "testnet endpoint requested, but this connector does not report which "
        "endpoint it uses -- confirm it yourself before enabling orders"
    )


def _display(path: Path) -> str:
    """A path as the reader is standing: relative when it is under them.

    Every declared path is resolved before it is used, so printing the resolved
    form would put this machine's home directory in a report meant to be pasted
    into an issue. A path outside the working directory stays absolute, because
    a relative walk up out of it would be less readable, not more.
    """

    try:
        relative = os.path.relpath(path)
    except ValueError:  # pragma: no cover - a different drive on Windows
        return str(path)
    return str(path) if relative.startswith("..") else relative


def _repository_label(config: LiveRunConfig) -> str:
    stated = config.runtime.repository
    return stated if stated is not None else "portable file repository"


def _event_sink_label(config: LiveRunConfig) -> str:
    stated = config.runtime.event_sink
    return stated if stated is not None else "portable JSONL event log"


def check_live_config(
    path: Path,
    *,
    live: Path | None = None,
    runtime_directory: Path | None = None,
    workspace: Path | None = None,
) -> tuple[bool, list[str]]:
    """Assemble the run this config states and report it, without running it.

    Every refusal a caller can cause is answered here as a report rather than
    raised, so the command has one printing path: a config that resolves and
    one that does not are the same shape of answer to the same question.
    """

    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.errors import LiveApplicationError
    from ohlryn.application.root import OhlrynRootError
    from ohlryn.config import SpecValidationError

    try:
        config = load_live_run_config(
            path, live=live, runtime_directory=runtime_directory, workspace=workspace
        )
        composition = compose_live_run(config)
        # Drained inside the try as well: ``describe`` is a generator, so a
        # refusal raised while rendering would otherwise escape as a traceback
        # from the one function that promises to answer with a report.
        lines = list(describe(composition))
    except (LiveApplicationError, OhlrynRootError, SpecValidationError) as exc:
        return False, [f"config: {_display(path)}", f"  refused: {exc}"]
    return True, lines


__all__ = ["check_live_config", "describe"]
