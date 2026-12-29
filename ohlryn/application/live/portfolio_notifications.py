"""Durable built-in portfolio result messages, derived from owned fill rows."""

from __future__ import annotations

import asyncio
import copy
import json
import math
from datetime import datetime
from html import escape

from ohlryn.application.live.portfolio import FUNDING_SHORTFALL
from ohlryn.application.live.trade_notifications import number, protection_state
from ohlryn.models.trade import PositionEffect


async def _record(journal, key):
    def read(db):
        row = db.execute(
            "SELECT state FROM notification_portfolios WHERE target_key = ?", (key,)
        ).fetchone()
        record = {} if row is None else json.loads(row[0])
        terminal = record.setdefault("terminal_orders", {})
        for fact in db.execute(
            "SELECT client_id, status, quantity FROM notification_portfolio_terminals "
            "WHERE target_key = ?",
            (key,),
        ):
            terminal[fact["client_id"]] = {"status": fact["status"], "quantity": fact["quantity"]}
        return record

    return await journal.run(read)


async def record_terminal(journal, attribution, identity, status, quantity):
    """Keep terminal transport evidence before the execution outbox is acked."""
    key = f"portfolio.result:{attribution['strategy_id']}:{attribution['target_id']}"
    # A worker's older result-state upsert cannot erase a concurrently delivered
    # terminal witness. Its independent row also survives snapshot retirement.
    await journal.run(
        lambda db: db.execute(
            "INSERT INTO notification_portfolio_terminals(target_key, client_id, status, quantity) "
            "VALUES (?, ?, ?, ?) ON CONFLICT(target_key, client_id) DO UPDATE SET "
            "status = excluded.status, quantity = excluded.quantity "
            "WHERE excluded.quantity >= notification_portfolio_terminals.quantity",
            (key, identity, status, quantity),
        )
    )


async def _dispatch(journal, target_key, receipt_key, message, record, send):
    # Result state, payload and local receipt are one durable decision.
    def claim(db):
        claimed = db.execute(
            "INSERT OR IGNORE INTO notification_portfolio_dispatch(receipt_key, payload) "
            "VALUES (?, ?)",
            (receipt_key, message),
        ).rowcount
        db.execute(
            "INSERT INTO notification_portfolios(target_key, state) VALUES (?, ?) "
            "ON CONFLICT(target_key) DO UPDATE SET state = excluded.state",
            (target_key, json.dumps(record)),
        )
        return claimed

    if await journal.run(claim):
        send(message)


def _money(value, currency="USDT"):
    return "미확인" if value is None else number(round(value, 8)) + " " + escape(currency)


def _holdings_match(a, b):
    """Same holdings, regardless of the read order of their two sources.

    The engine's own snapshot is ordered by (pair, strategy); the store this
    module reads from orders by (entry_date, id). Comparing the raw lists
    flags every multi-leg completion as a late composition change.
    """

    def key(holding):
        return holding["trade_id"]

    return sorted(a, key=key) == sorted(b, key=key)


def _render(
    state, name, realized, fee, sl_ready, *, followup=False, currency="USDT", cash_account=False
):
    def money(value):
        return _money(value, currency)

    complete = state["status"] == "COMPLETE"
    if followup:
        title, icon = "리밸런싱 수수료 확인", "✅"
    elif complete:
        title, icon = "리밸런싱 완료", "✅"
    elif state.get("carried"):
        title, icon = "리밸런싱 다음 세션으로 이월", "⏸️"
    else:
        title, icon = "리밸런싱 미완료", "⚠️"
    changed = state.get("composition_changed", False)
    if changed and complete and not followup:
        title += " · 이후 구성 변경"
    lines = [f"{icon} {escape(name)} {title}"]
    if followup:
        lines.append(
            f"실현손익 {money(realized)} · 수수료 {money(fee)} · "
            f"차감 후 {money(None if realized is None else realized - fee)}"
        )
        return "\n".join(lines)
    costs = "수수료 미확인" if fee is None else "수수료 " + money(fee)
    line = f"실현손익 {money(realized)} · {costs}"
    if fee is not None and realized is not None:
        line += " · 차감 후 " + money(realized - fee)
    lines.append(line)
    snapshot = state.get("result_snapshot", {})
    estimated = snapshot.get("cost_estimated") or []
    if snapshot.get("mismatched"):
        lines.append(
            "보유 미실현손익 계산 안 함 · 원장·계좌 수량 불일치 "
            + escape(", ".join(symbol.split("/")[0] for symbol in snapshot["mismatched"]))
        )
    else:
        lines.append(
            "보유 미실현손익 "
            + money(snapshot.get("unrealized_pnl"))
            + (
                " · 불일치 뒤 원가 추정 "
                + escape(", ".join(symbol.split("/")[0] for symbol in estimated))
                if estimated
                else ""
            )
        )
    held = snapshot.get("held", [])
    weights = {w["instrument_id"]: w for w in state.get("target", {}).get("weights", [])}
    varying = len({w["weight"] for w in weights.values()}) > 1
    # A cash account holds nothing short, so there is no short book to name.
    for side, label in ((1, "롱"),) if cash_account else ((1, "롱"), (-1, "숏")):
        slots = [p for p in held if p["side"] == side]
        names = []
        for slot in slots[:16]:
            text = escape(slot["symbol"].split("/")[0])
            desired = weights.get(slot["symbol"])
            if (
                varying
                and complete
                and not changed
                and desired
                and slot["symbol"] not in state.get("dust", {})
            ):
                text += f" (목표 {desired['weight'] * state.get('scale', 1) * 100:g}%)"
            names.append(text)
        if len(slots) > 16:
            names.append(f"외 {len(slots) - 16}")
        lines.append(f"{label} {len(slots)}: " + (", ".join(names) or "없음"))
    if varying and complete:
        lines.append(
            "비중 기준: 전략 배정 자본 · " + ("목표 금액" if cash_account else "목표 증거금")
        )
    # A blocked/requoted order is retired and replanned under a new identity;
    # the retired row must not also count toward how many legs this phase has.
    planned = [e for e in state.get("orders", []) if not e.get("retired")]
    counts = {
        phase: sum(e["phase"] == phase and e["filled_quantity"] > 0 for e in planned)
        for phase in ("CLOSE", "OPEN", "REDUCE", "INCREASE")
    }
    lines.append("청산 {CLOSE} · 신규 {OPEN} · 축소 {REDUCE} · 증액 {INCREASE}".format(**counts))
    filled = sum(e["status"] == "filled" for e in planned)
    line = f"체결 {filled}/{len(planned)} · "
    if changed and complete:
        line += "완료 시 목표 대조 ✓ · 현재 구성 변경"
    else:
        line += "목표 수량 대조 " + ("✓" if complete else "미완료")
    lines.append(line)
    if not complete:
        affected = sorted({e["symbol"] for e in planned if e["status"] != "filled"})
        if affected:
            lines.append(
                "미완료 "
                + escape(", ".join(affected[:8]))
                + (f" 외 {len(affected) - 8}" if len(affected) > 8 else "")
            )
        lines.append("사유: " + escape(state.get("reason") or "확인 중"))
    lines.append(
        f"SL 확인 {sl_ready}/{len(held)}" + (" · 보호 확인 지연" if sl_ready < len(held) else "")
    )
    return "\n".join(lines)


def _render_skip(state, name):
    return "\n".join(
        [
            f"⏭️ {escape(name)} 리밸런싱 건너뜀",
            "사유: " + escape(state.get("reason") or "확인 중"),
            "이 목표로는 주문하지 않습니다. 필요하면 수동 진입 후 전략 보유로 등록하세요.",
        ]
    )


def _result_id(state) -> str:
    reason = state.get("reason") or ""
    if reason.startswith(FUNDING_SHORTFALL):
        reason = FUNDING_SHORTFALL
    return f"{state['status']}:{reason}"


async def process_results(
    store,
    journal,
    orders,
    now: datetime,
    names,
    send,
    prices=None,
    *,
    currency="USDT",
    cash_account=False,
):
    results = await store.get_kv_by_prefix("portfolio.result:")
    for key, state in results.items():
        if not state.get("notifications_enabled") or state.get("status") not in (
            "COMPLETE",
            "INCOMPLETE",
        ):
            continue
        if state["status"] == "COMPLETE" and not state.get("orders"):
            continue  # cash/no-change targets still remain observable
        record = await _record(journal, key)
        if state.get("skipped"):
            # A window that passed without its cycle: no order, nothing to settle.
            if "skipped" not in record.get("sent", []):
                record.setdefault("sent", []).append("skipped")
                strategy_id = state.get("strategy_id", "")
                message = _render_skip(state, names.get(strategy_id, strategy_id))
                await _dispatch(journal, key, key + ":skipped", message, record, send)
            continue
        result_id = _result_id(state)
        # A round that sent all it could but kept a holding it could not close
        # is over too, without being COMPLETE.
        ended = state["status"] == "COMPLETE" or bool(state.get("completed_at"))
        if (
            result_id in record.get("sent", [])
            and not record.get("financial_pending", record.get("fee_pending", False))
            and (ended or record.get("fee_followup_sent"))
        ):
            continue
        strategy_id = state.get("strategy_id") or state.get("target", {}).get("strategy_id")
        if not strategy_id:
            continue
        trades = await store.get_trades(strategy_id=strategy_id)
        identities = {e["client_order_id"] for e in state.get("orders", [])}
        fills = [
            (t, o)
            for t in trades
            for o in t.orders
            if o.is_filled and o.client_order_id in identities
        ]
        realized = sum(
            o.realized_pnl
            for _, o in fills
            if o.position_effect in (PositionEffect.REDUCE, PositionEffect.CLOSE)
        )
        book = {o.client_order_id: o for o in orders or ()}
        expected = 0.0
        quantities = {}
        terminal = dict(record.get("terminal_orders", {}))
        settled = True
        for entry in state.get("orders", []):
            identity = entry["client_order_id"]
            projected = await store.notification_fill_quantity(identity)
            observed = book.get(identity)
            quantities[identity] = projected
            if observed is not None:
                settled = settled and observed.status.is_terminal
                if observed.status.is_terminal:
                    terminal[identity] = {
                        "status": observed.status.value,
                        "quantity": observed.cumulative_filled_quantity,
                    }
                else:
                    terminal.pop(identity, None)
            elif identity in terminal:
                pass  # Retiring the coordinator snapshot does not reopen a terminal identity.
            elif entry["status"] not in {
                "filled",
                "rejected",
                "canceled",
                "expired",
                "planned",
                "blocked",
            }:
                settled = settled and projected >= entry["amount"] - 1e-10
            expected += max(
                projected,
                entry["filled_quantity"],
                0.0 if observed is None else observed.cumulative_filled_quantity,
                terminal.get(identity, {}).get("quantity", 0.0),
            )
        if terminal != record.get("terminal_orders", {}):
            record["terminal_orders"] = terminal
            await journal.run(
                lambda db, payload=json.dumps(record), target_key=key: db.execute(
                    "INSERT INTO notification_portfolios(target_key, state) VALUES (?, ?) "
                    "ON CONFLICT(target_key) DO UPDATE SET state = excluded.state",
                    (target_key, payload),
                )
            )
        covered = abs(sum(o.amount for _, o in fills) - expected) <= 1e-8
        if not covered:
            realized = None
        fees = []
        for trade_id, symbol, venue_id in {(t.id, t.pair, o.order_id) for t, o in fills}:
            fees.append(await store.notification_order_fee(trade_id, symbol, venue_id))
        fee = (
            None
            if not settled or not covered or any(value is None for value in fees)
            else sum(fees)
        )
        finished = ended or state.get("halted", False)
        financial_ready = finished and settled and covered and fee is not None
        financial = {"realized": realized, "fee": fee, "quantities": quantities}
        financial_changed = record.get("financial") != financial
        state = copy.deepcopy(state)
        held = [t for t in trades if t.is_open]
        prior = state.get("result_snapshot", {}).get("held", [])
        actual = [
            {"trade_id": t.id, "symbol": t.pair, "side": t.side.value, "amount": t.current_amount}
            for t in held
        ]
        state["composition_changed"] = not _holdings_match(actual, prior)
        state["result_snapshot"] = {
            "held": actual,
            "captured_at": now.isoformat(),
            "unrealized_pnl": None,
        }
        unrealized = 0.0
        from ohlryn.application.live.position_ledger import disagreeing_instruments

        # Priced off the ledger's quantity, a holding the account does not
        # match -- a split the ledger has not been told of -- reads as a result
        # nobody made. It is named instead of priced.
        apart = sorted(
            {t.pair for t in held}
            & disagreeing_instruments(await store.position_disagreements(), trades)
        )
        if apart:
            state["result_snapshot"]["mismatched"] = apart
        from ohlryn.application.attention import COST_ESTIMATED_KEY

        estimated = sorted({t.pair for t in held if t.get_custom_data(COST_ESTIMATED_KEY)})
        if estimated:
            state["result_snapshot"]["cost_estimated"] = estimated
        if not held:
            state["result_snapshot"]["unrealized_pnl"] = 0.0
        elif apart:
            pass
        elif prices is not None and result_id not in record.get("sent", []):
            try:
                # Existing stream-backed marks return immediately. A missing
                # cache/slow REST must not monopolize the notification worker.
                async with asyncio.timeout(0.25):
                    for trade in held:
                        mark = float(await prices(trade.pair))
                        if not math.isfinite(mark) or mark <= 0:
                            raise ValueError("invalid current portfolio mark")
                        unrealized += trade.calculate_unrealized_pnl(mark)
                state["result_snapshot"]["unrealized_pnl"] = unrealized
            except Exception:
                pass  # A failed current reading is unknown, never a prior mark.
        book = {o.client_order_id: o for o in orders or ()}
        for entry in state.get("orders", []):
            observed = book.get(entry["client_order_id"])
            if observed is not None:
                entry["filled_quantity"] = observed.cumulative_filled_quantity
                if observed.status.is_terminal:
                    entry["status"] = observed.status.value
        sl_ready = sum(
            protection_state(t, orders)[2].get("SL", {}).get("ready", False) for t in held
        )
        ready = all(protection_state(t, orders)[1] for t in held)
        name = names.get(strategy_id, strategy_id)
        if result_id not in record.get("sent", []):
            captured = state.get("completed_at") or state.get("result_snapshot", {}).get(
                "captured_at"
            )
            elapsed = (now - datetime.fromisoformat(captured)).total_seconds() if captured else 10
            if state["status"] == "COMPLETE" and elapsed < 10 and (fee is None or not ready):
                continue
            message = _render(
                state, name, realized, fee, sl_ready, currency=currency, cash_account=cash_account
            )
            record.setdefault("sent", []).append(result_id)
            record["fee_pending"] = fee is None
            record["financial_pending"] = not financial_ready
            record["financial"] = financial
            await _dispatch(journal, key, key + ":" + result_id, message, record, send)
        elif (
            (
                record.get("financial_pending", record.get("fee_pending", False))
                or ("financial" in record and financial_changed)
                or (
                    state.get("halted")
                    and "financial" not in record
                    and expected > sum(e["filled_quantity"] for e in state.get("orders", []))
                )
            )
            and financial_ready
            and not record.get("fee_followup_sent")
            and (
                ended
                or (
                    state.get("halted")
                    and orders is not None
                    and not any(
                        o.client_order_id in identities and not o.status.is_terminal for o in orders
                    )
                )
            )
        ):
            record.update(
                fee_pending=False,
                financial_pending=False,
                fee_followup_sent=True,
                financial=financial,
            )
            await _dispatch(
                journal,
                key,
                key + ":fee",
                _render(
                    state,
                    name,
                    realized,
                    fee,
                    sl_ready,
                    followup=True,
                    currency=currency,
                    cash_account=cash_account,
                ),
                record,
                send,
            )
        elif not financial_ready and not record.get("financial_pending"):
            # Older journals may have called zero current fills final while the
            # order was still live. Reopen tracking, without replaying a result.
            record["financial_pending"] = True
            await journal.run(
                lambda db, payload=json.dumps(record), target_key=key: db.execute(
                    "UPDATE notification_portfolios SET state = ? WHERE target_key = ?",
                    (payload, target_key),
                )
            )
