"""Durable notification projection, independent of execution outbox delivery.

Receipts claim local enqueue attempts, not Telegram delivery. Pending payloads
survive process restarts; a crash after a claim can still lose an external send.
"""

from __future__ import annotations

import asyncio
import json
import math
import sqlite3
import threading
from collections.abc import Callable
from datetime import datetime, timedelta
from decimal import Decimal
from html import escape
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from ohlryn.application.live.config import MANUAL_OWNER
from ohlryn.backtest.execution import resolve_take_profit_order
from ohlryn.live import ExecutionEvent, ExecutionOrderRole, ExecutionStatus, OrderSide
from ohlryn.models.trade import OrderType, Trade

WAIT_SECONDS = 10
KST = ZoneInfo("Asia/Seoul")


def number(value: float, precision: int | None = None) -> str:
    if precision is not None:
        return f"{value:,.{precision}f}"
    # Preserve small quantities instead of rounding every instrument to one scale.
    decimal = Decimal(format(value, ".12g"))
    return (
        format(decimal, ",f").rstrip("0").rstrip(".")
        if "." in format(decimal, "f")
        else format(decimal, ",f")
    )


def percent(value: float) -> str:
    """A computed ratio as a person reads one: at most two decimals, not twelve."""
    text = f"{value:,.2f}".rstrip("0").rstrip(".")
    return "0" if text == "-0" else text


def price(trade: Trade, value: float) -> str:
    return number(value, trade.get_custom_data("live_notification_price_precision"))


def instant(value: str) -> str:
    return datetime.fromisoformat(value).astimezone(KST).strftime("%m-%d %H:%M:%S KST")


def header(trade: Trade, title: str) -> str:
    default = "수동 보유분" if trade.strategy_id == MANUAL_OWNER else trade.strategy_id
    name = trade.get_custom_data("live_notification_name", default or "전략 미확인")
    sid = trade.strategy_id or "전략 미확인"
    label = str(name) if name == sid else f"{name} ({sid})"
    return f"{title} · {escape(trade.pair)} {trade.side.name}\n{escape(label)} · #{trade.id}"


def render_fill(
    payload: dict,
    protection: str = "SL 확인 중",
    fee: float | None = None,
    *,
    currency: str | None = None,
    cash_account: bool = False,
) -> str:
    """One fill's message. ``currency`` names the unit where the pair cannot.

    A cash account states what an entry cost rather than a margin and a
    leverage it does not have, and a close names no funding.
    """

    trade = Trade.from_dict(payload["trade"])
    trade.id = payload["trade_id"]
    events = payload["fills"]
    effect = payload["effect"]
    if effect == "open":
        title = "🟢 진입 완료" if trade.side.value == 1 else "🔴 진입 완료"
        if payload.get("protection_ready") is False:
            title = "⚠️ 진입 체결 · 보호 확인 지연"
    elif effect == "add":
        title = "➕ 추가 진입"
    elif effect == "reduce":
        title = "➖ 부분 청산"
    else:
        icon = "🚀" if trade.pnl_pct >= 5 else "💰" if trade.pnl_pct >= 0 else "❌"
        title = f"{icon} 청산 완료"
    quantity = sum(e["quantity"] for e in events)
    quote = sum(e["quote"] for e in events)
    price = quote / quantity
    base = trade.pair.split("/")[0]
    # A pair names its own quote (a USDC pair on a USDT-settled account), and
    # that is what its amounts are in. Only a symbol with none -- a stock's
    # ``AAPL`` -- takes the account's currency.
    if "/" in trade.pair:
        asset = trade.pair.split(":")[-1] if ":" in trade.pair else trade.pair.split("/")[-1]
    else:
        asset = currency or trade.pair
    if trade.multiplier != 1:
        base = "계약"
    price_text = number(price, trade.get_custom_data("live_notification_price_precision"))
    execution = f"체결 {price_text} × {number(quantity)} {escape(base)}"
    if effect == "open" and cash_account:
        execution += f" · 금액 {number(quote * trade.multiplier)} {escape(asset)}"
    elif effect == "open":
        margin = number(quote * trade.multiplier / trade.leverage)
        execution += f" · 증거금 {margin} {escape(asset)} · {trade.leverage}배"
    elif effect in {"add", "reduce"}:
        before = (
            trade.current_amount - quantity if effect == "add" else trade.current_amount + quantity
        )
        execution += f"\n보유 {number(before)} → {number(trade.current_amount)} {escape(base)}"
    sections = [header(trade, title), execution]
    if effect == "close":
        label = "잠정 손익" if payload.get("total_fee") is None else "총 실현 손익"
        sections.append(f"{label} {number(trade.pnl)} {escape(asset)} ({percent(trade.pnl_pct)}%)")
    elif effect == "reduce":
        pnl = sum(e["pnl"] for e in events)
        sections.append(f"이번 실현 손익 {number(pnl)} {escape(asset)}")
    sections.append(protection)
    fee_label = "주문 누적 수수료" if payload.get("previous_batch") else "수수료"
    fee_text = "수수료 미확인" if fee is None else f"{fee_label} {number(fee)} {escape(asset)}"
    if effect == "close":
        total = payload.get("total_fee")
        fee_text = (
            "총 수수료 미확인" if total is None else f"총 수수료 {number(total)} {escape(asset)}"
        )
        funding = payload.get("funding")
        if not cash_account:
            fee_text += (
                " · 펀딩 미확인"
                if funding is None
                else f" · 확인된 펀딩 {number(funding)} {escape(asset)}"
            )
    reference = payload.get("reference")
    if reference is not None:
        slip = (price / reference - 1) * 100 * payload["direction"]
        slip_text = f"슬리피지 {slip:+.4f}%"
    else:
        slip_text = "슬리피지 미측정"
    sections.append(f"{fee_text} · {slip_text}")
    tag = events[-1]["tag"] or "전략 거래"
    reason = (
        "손절"
        if tag in {"stop_loss", "vsl"}
        else "익절"
        if tag in {"take_profit", "vtp"}
        else str(tag)
    )
    if effect in {"close", "reduce"} and events[-1].get("exit_reason"):
        reason = events[-1]["exit_reason"]
    first, last = min(e["at"] for e in events), max(e["at"] for e in events)
    time = instant(first) if first == last else f"{instant(first)} ~ {instant(last)}"
    sections.append(f"사유 {escape(reason)} · {time}")
    return "\n".join(sections)


class NotificationJournal:
    def __init__(self, path: Path):
        self.path = path
        # Opened once and schema-checked once: the worker reads it every half
        # second. Calls run on worker threads, one at a time behind this lock.
        self._db: sqlite3.Connection | None = None
        self._lock = threading.Lock()

    def _connection(self) -> sqlite3.Connection:
        if self._db is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            db = sqlite3.connect(self.path, check_same_thread=False)
            db.row_factory = sqlite3.Row
            try:
                db.executescript("""
                    CREATE TABLE IF NOT EXISTS notification_events(event_id TEXT PRIMARY KEY);
                    CREATE TABLE IF NOT EXISTS notification_cumulative(
                        client_id TEXT, quantity REAL, PRIMARY KEY(client_id, quantity));
                    CREATE TABLE IF NOT EXISTS notification_batches(
                        id INTEGER PRIMARY KEY, order_key TEXT, payload TEXT, state TEXT);
                    CREATE TABLE IF NOT EXISTS notification_portfolio_terminals(
                        target_key TEXT, client_id TEXT, status TEXT, quantity REAL,
                        PRIMARY KEY(target_key, client_id));
                    CREATE TABLE IF NOT EXISTS notification_portfolios(
                        target_key TEXT PRIMARY KEY, state TEXT);
                    CREATE TABLE IF NOT EXISTS notification_portfolio_dispatch(
                        receipt_key TEXT PRIMARY KEY, payload TEXT);
                    CREATE TABLE IF NOT EXISTS notification_protection(
                        trade_key TEXT PRIMARY KEY, payload TEXT);
                """)
            except BaseException:
                db.close()
                raise
            self._db = db
        return self._db

    async def run(self, action: Callable):
        def execute():
            with self._lock:
                db = self._connection()
                with db:
                    return action(db)

        return await asyncio.to_thread(execute)

    def close(self) -> None:
        with self._lock:
            if self._db is not None:
                self._db.close()
                self._db = None

    async def enqueue(
        self, event: ExecutionEvent, trade: Trade, order, *, reference: float | None = None
    ) -> None:
        def save(db):
            if not db.execute(
                "INSERT OR IGNORE INTO notification_events VALUES (?)", (event.event_id,)
            ).rowcount:
                return
            if not db.execute(
                "INSERT OR IGNORE INTO notification_cumulative VALUES (?, ?)",
                (event.client_order_id, event.cumulative_filled_quantity),
            ).rowcount:
                return
            key = f"{trade.id}:{event.client_order_id}"
            row = db.execute(
                "SELECT * FROM notification_batches WHERE order_key = ? AND state = '{}' "
                "ORDER BY id DESC LIMIT 1",
                (key,),
            ).fetchone()
            item = {
                "at": event.occurred_at.isoformat(),
                "quantity": event.fill_quantity,
                "quote": event.fill_quote or event.fill_price * event.fill_quantity,
                "tag": event.tag,
                "pnl": order.realized_pnl,
                "exit_reason": "손절"
                if event.order_type is OrderType.STOP_MARKET
                else "익절"
                if event.order_type is OrderType.TAKE_PROFIT_MARKET
                or (
                    event.order_type is OrderType.LIMIT
                    and event.role is ExecutionOrderRole.PROTECTIVE
                )
                or (
                    trade.take_profit_request is not None
                    and trade.take_profit_request.tag is not None
                    and event.tag == trade.take_profit_request.tag
                )
                else None,
            }
            if row:
                payload = json.loads(row["payload"])
                payload["fills"].append(item)
                payload["deadline"] = min(
                    payload["deadline"],
                    (event.occurred_at + timedelta(seconds=WAIT_SECONDS)).isoformat(),
                )
                payload["trade"] = trade.to_dict()
                if order.position_effect.value == "close":
                    payload["effect"] = "close"
                db.execute(
                    "UPDATE notification_batches SET payload = ? WHERE id = ?",
                    (json.dumps(payload), row["id"]),
                )
            else:
                payload = {
                    "trade": trade.to_dict(),
                    "trade_id": trade.id,
                    "order_id": event.order_id,
                    "client_id": event.client_order_id,
                    "effect": order.position_effect.value,
                    "reference": reference,
                    "direction": 1 if event.side is OrderSide.BUY else -1,
                    "fills": [item],
                    "previous_batch": db.execute(
                        "SELECT 1 FROM notification_batches WHERE order_key = ?", (key,)
                    ).fetchone()
                    is not None,
                    "deadline": (event.occurred_at + timedelta(seconds=WAIT_SECONDS)).isoformat(),
                }
                db.execute(
                    "INSERT INTO notification_batches(order_key, payload, state) "
                    "VALUES (?, ?, '{}')",
                    (key, json.dumps(payload)),
                )

        await self.run(save)

    async def batches(self):
        return await self.run(
            lambda db: [
                dict(row)
                for row in db.execute(
                    "SELECT * FROM notification_batches "
                    "WHERE json_extract(state, '$.done') IS NOT 1 ORDER BY id"
                )
            ]
        )

    async def payload(self, batch_id: int, payload: dict):
        await self.run(
            lambda db: (
                db.execute(
                    "UPDATE notification_batches SET payload = ? WHERE id = ?",
                    (json.dumps(payload), batch_id),
                ).rowcount
            )
        )

    async def state(self, batch_id: int, state: dict):
        await self.run(
            lambda db: (
                db.execute(
                    "UPDATE notification_batches SET state = ? WHERE id = ? AND state <> ?",
                    (json.dumps(state), batch_id, json.dumps(state)),
                ).rowcount
            )
        )

    async def protection(self, key: str) -> dict:
        def read(db):
            row = db.execute(
                "SELECT payload FROM notification_protection WHERE trade_key = ?", (key,)
            ).fetchone()
            return json.loads(row[0]) if row else {}

        return await self.run(read)

    async def save_protection(self, key: str, state: dict):
        await self.run(
            lambda db: (
                db.execute(
                    "INSERT INTO notification_protection VALUES (?, ?) "
                    "ON CONFLICT(trade_key) DO UPDATE SET payload = excluded.payload "
                    "WHERE notification_protection.payload <> excluded.payload",
                    (key, json.dumps(state)),
                ).rowcount
            )
        )


def protection_fill_count(trade: Trade) -> int:
    """The orders a position's protection was last evaluated against.

    An order that filled in parts is one order across several ledger rows,
    so rows are not counted: the evaluation of a position whose entry filled
    in two parts would otherwise never be current again.
    """

    return len({order.client_order_id for order in trade.orders})


def protection_state(trade: Trade, orders) -> tuple[str, bool, dict]:
    """Only successful callback persistence and independent venue facts grant ✓."""
    if trade.strategy_id == MANUAL_OWNER and trade.is_open:
        # The operator's own holding: nothing protects it and nothing is meant to.
        return ("수동 보유분 · SL·TP 없음", True, {})
    active = [
        o
        for o in (orders or ())
        if o.symbol == trade.pair
        and o.strategy_id == trade.strategy_id
        and o.role is ExecutionOrderRole.PROTECTIVE
        and not o.status.is_terminal
        and o.created_at >= trade.entry_date
    ]
    if not trade.is_open:
        active = [o for o in active if trade.exit_date is None or o.created_at <= trade.exit_date]
        ready = orders is not None and not active
        return (
            "잔여 SL·TP 주문 정리 ✓" if ready else "잔여 SL·TP 주문 정리 확인 중",
            ready,
            {"cleanup": {"ready": ready}},
        )
    lines: list[str] = []
    states: dict[str, Any] = {}
    ready = True
    for kind, label, level, order_type, decision in (
        ("stop_loss", "SL", trade.stop_loss, OrderType.STOP_MARKET, "vsl"),
        (
            "take_profit",
            "TP",
            trade.take_profit,
            resolve_take_profit_order(trade.take_profit_request.order_type, at_venue=True)
            if trade.take_profit_request
            else OrderType.TAKE_PROFIT_MARKET,
            "vtp",
        ),
    ):
        # Include the previous target kind while a replacement is cancelling.
        relevant = [
            o for o in active if (o.order_type is OrderType.STOP_MARKET) == (kind == "stop_loss")
        ]
        meta = trade.get_custom_data(f"live_notification_{kind}")
        evaluated = (
            isinstance(meta, dict)
            and meta.get("fill_count") == protection_fill_count(trade)
            and meta.get("quantity") == trade.current_amount
        )
        placement = meta.get("placement") if isinstance(meta, dict) else None
        if evaluated and (level is None or level <= 0):
            if not relevant:
                states[label] = {"ready": True, "level": None}
                continue
        bits = []
        local = evaluated and level is not None and level > 0 and placement in {"local", "both"}
        if placement in {"local", "both"}:
            bits.append("봇 ✓" if local else "봇 확인 중")
        venue = False
        if placement in {"venue", "both"}:
            expected = meta.get("venue_price", level)
            amount = meta.get("venue_amount", trade.current_amount)
            owner = trade.get_custom_data(f"live_position_order_id:{decision}")
            candidates = [
                o
                for o in relevant
                if o.order_type is order_type
                and o.client_order_id == owner
                and o.side is (OrderSide.SELL if trade.side.value == 1 else OrderSide.BUY)
                and o.price is not None
                and expected is not None
                and math.isclose(o.price, expected, rel_tol=0, abs_tol=1e-8)
                and math.isclose(
                    o.amount - o.cumulative_filled_quantity, amount, rel_tol=1e-8, abs_tol=1e-12
                )
                and o.status in {ExecutionStatus.PENDING, ExecutionStatus.PARTIALLY_FILLED}
                and o.last_venue_observed_at is not None
                and not o.conditional_triggered
                and not o.cancel_requested_at
            ]
            shortfall = trade.get_custom_data(f"live_venue_protection_shortfall:{decision}")
            # A target capped to nothing -- every unit offset on the account by
            # an owner leaning the other way -- is rightly absent, not missing.
            offset = amount == 0 and not relevant and not shortfall
            venue = evaluated and (
                offset or (len(relevant) == len(candidates) == 1 and not shortfall)
            )
            bits.append("거래소 ✓" if venue else "거래소 확인 중")
        item_ready = evaluated and (
            level is None
            or level <= 0
            or (
                placement == "local"
                and local
                or placement == "venue"
                and venue
                or placement == "both"
                and local
                and venue
            )
        )
        if (level is None or level <= 0) and relevant:
            item_ready = False
        ready = ready and bool(item_ready)
        states[label] = {
            "ready": bool(item_ready),
            "level": level,
            "local": bool(local),
            "venue": bool(venue),
        }
        if level is None or level <= 0:
            if label == "SL" or not evaluated:
                lines.append(f"{label} 확인 중" if not evaluated else f"{label} 비활성화 확인 중")
            continue
        pct = (level / trade.current_average_price - 1) * 100 if trade.current_average_price else 0
        signed = ("+" if pct >= 0 else "−") + percent(abs(pct))
        line = f"{label} {price(trade, level)} ({signed}%) · " + (
            " / ".join(bits) or "적용 방식 미확인"
        )
        if label == "TP" and trade.take_profit_request is not None:
            request = trade.take_profit_request
            if request.percent is not None:
                line += f" · 활성 단계 {number(request.percent * 100)}%"
            elif request.amount is not None:
                line += f" · 활성 단계 {number(request.amount)}"
        lines.append(line)
    return ("\n".join(lines) or "SL·TP 미사용", bool(ready), states)


async def project_protection(
    journal: NotificationJournal,
    trade: Trade,
    orders,
    now: datetime,
    send: Callable[[str], None],
    *,
    suppress_change: bool,
) -> None:
    key = str(trade.id)
    state = await journal.protection(key)
    text, ready, facts = protection_state(trade, orders)
    failed = state.get("failed", {})
    for kind, label, decision in (("stop_loss", "SL", "vsl"), ("take_profit", "TP", "vtp")):
        shortfall = trade.get_custom_data(f"live_venue_protection_shortfall:{decision}")
        meta = trade.get_custom_data(f"live_notification_{kind}", {})
        if shortfall and meta.get("placement") in {"venue", "both"} and trade.is_open:
            failure_key = f"shortfall:{shortfall}"
            if failed.get(label) != failure_key:
                failed[label] = failure_key
                state["failed"] = failed
                await journal.save_protection(key, state)
                occurred = trade.get_custom_data(
                    f"live_notification_failure_at:{decision}", meta.get("at")
                )
                time = "발생 " + instant(occurred) if occurred else "발생 시각 미확인"
                send(
                    header(trade, "🚨 보호 실패")
                    + "\n\n[보호]\n"
                    + text
                    + "\n\n[사유]\n"
                    + label
                    + " 거래소 최소 주문 수량·금액 미충족\n"
                    + time
                )
    recovered = [label for label in failed if facts.get(label, {}).get("ready")]
    if recovered:
        for label in recovered:
            failed.pop(label)
        state["failed"] = failed
        await journal.save_protection(key, state)
        send(
            header(trade, "✅ 보호 복구")
            + "\n\n[보호]\n"
            + text
            + "\n\n확인 "
            + instant(now.isoformat())
        )
    values: dict[str, Any] = {
        "SL": trade.stop_loss,
        "TP": trade.take_profit_request.to_dict() if trade.take_profit_request else None,
    }
    count = len(trade.orders)
    quantity = trade.current_amount
    old = state.get("values")
    new_fill = (
        state.get("fill_count", count) != count or state.get("quantity", quantity) != quantity
    )
    if old is None or new_fill or suppress_change or recovered or failed or not trade.is_open:
        state.update(values=values, fill_count=count, quantity=quantity)
        state.pop("change", None)
    elif old != values:
        changed = [label for label in values if old[label] != values[label]]
        stop, previous = values["SL"], old["SL"]
        breakeven = (
            stop is not None
            and previous is not None
            and (
                previous < trade.current_average_price <= stop
                if trade.side.value == 1
                else previous > trade.current_average_price >= stop
            )
        )
        immediate = any(old[label] is None for label in changed) or breakeven
        times = [
            trade.get_custom_data(f"live_notification_{kind}", {}).get("at")
            for label, kind in (("SL", "stop_loss"), ("TP", "take_profit"))
            if label in changed
        ]
        applied_at = max((value for value in times if value), default=now.isoformat())
        change = state.get(
            "change",
            {
                "old": old,
                "deadline": (
                    datetime.fromisoformat(applied_at) + timedelta(seconds=60)
                ).isoformat(),
            },
        )
        change.update(
            values=values,
            at=applied_at,
            reason="본전 이동" if breakeven else "보호 가격 조정",
        )
        if immediate:
            change["deadline"] = now.isoformat()
        state.update(values=values, change=change)
    change = state.get("change")
    if change and now >= datetime.fromisoformat(change["deadline"]):
        old, target = change["old"], change["values"]
        lines, labels = [], []
        for label in target:
            if old[label] == target[label]:
                continue
            labels.append(label)

            def display(value):
                if value is None:
                    return "미설정"
                if isinstance(value, dict):
                    result = number(value["price"])
                    if value.get("percent") is not None:
                        result += f" (활성 단계 {number(value['percent'] * 100)}%)"
                    elif value.get("amount") is not None:
                        result += f" (활성 단계 수량 {number(value['amount'])})"
                    return result
                return number(value)

            lines.append(f"{label} {display(old[label])} → {display(target[label])}")
        state.pop("change", None)
        if lines:
            title = (
                "🛡 보호 가격 변경"
                if len(labels) > 1
                else "🛡 손절 변경"
                if labels == ["SL"]
                else "🎯 익절 변경"
            )
            if len(labels) == 1 and old[labels[0]] is None:
                title = "🛡 손절 설정" if labels == ["SL"] else "🎯 익절 설정"
            await journal.save_protection(key, state)
            send(
                header(trade, title)
                + "\n\n[변경]\n"
                + "\n".join(lines)
                + "\n\n[보호]\n"
                + text
                + "\n\n[사유]\n"
                + change["reason"]
                + "\n적용 "
                + instant(change["at"])
            )
    await journal.save_protection(key, state)
