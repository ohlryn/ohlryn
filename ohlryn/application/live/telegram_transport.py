import asyncio
import json
import logging
import math
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from html import escape

import aiohttp

from ohlryn.application.live.notify import REPEAT_KEY
from ohlryn.models.trade import Order, Trade

logger = logging.getLogger(__name__)


class TelegramTransport:
    # 메시지 1건 최악 비용 ≈ 33초(3회 시도 × 10초 timeout + 1s/2s 백오프).
    # stop()은 systemd TimeoutStopSec=30 안에 끝나야 하므로 그보다 짧게 잡는다 —
    # 종료 시엔 알림 유실보다 SIGKILL 회피가 우선.
    STOP_DRAIN_TIMEOUT = 10.0
    # 반대로 startup 실패 알림은 그 1건이 목적이라 최악 비용(~33초)보다 넉넉해야 한다.
    # 이 경로엔 TimeoutStopSec 제약이 없다(systemd TimeoutStartSec 기본 90초).
    STARTUP_DRAIN_TIMEOUT = 40.0

    def __init__(self, token: str | None, chat_id: str | None, server_name: str | None):
        self.token = token
        self.chat_id = chat_id
        self.server_name = server_name
        if self.token and self.chat_id:
            self.base_url = f"https://api.telegram.org/bot{self.token}/sendMessage"
            self.telegram_enabled = True
        else:
            self.base_url = ""
            self.telegram_enabled = False

        self.async_session: aiohttp.ClientSession | None = None
        self.queue: asyncio.Queue = asyncio.Queue()
        self._running = False
        self._worker_task: asyncio.Task | None = None

    async def start(self) -> None:
        """Start the background worker."""
        if not self.telegram_enabled:
            logger.info("Telegram Notifier: Logging only mode (No credentials).")
            return

        if self._running:
            return
        self._running = True
        self._worker_task = asyncio.create_task(self._process_queue())
        logger.info("Telegram Notifier started.")
        # 인사 메시지를 큐에 넣지 않는다. 워커가 startup 초입에 뜨므로 이 메시지는 FIFO상
        # startup 실패 알림보다 앞서고, 텔레그램이 느릴 때 drain 예산을 대신 소진해 정작
        # 필요한 알림을 떨어뜨린다. 기동 성공 신호는 startup 완료 시점에 따로 보낸다.

    async def drain(self, timeout: float | None = None) -> bool:
        """큐가 비워질 때까지(=대기 중 알림이 실제로 전송될 때까지) 기다린다.

        `stop()`과 달리 워커와 세션을 살려둔다 — 이후 단계(정리 경로 등)에서 발생하는
        ERROR도 계속 전송돼야 하기 때문이다. 반환값은 제한 시간 안에 다 비웠는지 여부.
        """
        if not self.telegram_enabled:
            return True
        try:
            await asyncio.wait_for(self.queue.join(), timeout=timeout or self.STOP_DRAIN_TIMEOUT)
            return True
        except TimeoutError:
            logger.warning(
                "Telegram queue did not drain within %.0fs.", timeout or self.STOP_DRAIN_TIMEOUT
            )
            return False

    async def stop(self) -> None:
        """Stop the background worker."""
        # Send stop message before stopping the worker
        self.send_message(f"[{escape(str(self.server_name))}] Telegram Notifier stopped.")

        self._running = False
        if self._worker_task:
            self.queue.put_nowait(None)  # Sentinel
            try:
                # 큐를 비우되 무한정 기다리지 않는다(wait_for가 초과 시 worker를 취소한다).
                await asyncio.wait_for(self._worker_task, timeout=self.STOP_DRAIN_TIMEOUT)
            except TimeoutError:
                logger.warning(
                    "Telegram worker did not drain within %.0fs; dropping pending messages.",
                    self.STOP_DRAIN_TIMEOUT,
                )
            except asyncio.CancelledError:
                logger.info("Telegram worker task cancelled.")
            except Exception as e:
                logger.error("Error waiting for Telegram worker: %s", type(e).__name__)
            finally:
                self._worker_task = None

        if self.async_session:
            await self.async_session.close()
        logger.info("Telegram Notifier stopped.")

    def _strip_html(self, text: str) -> str:
        """Remove HTML tags for logging."""
        return re.sub(r"<[^>]+>", "", text)

    def _log_and_notify(self, message: str, level: int = logging.INFO):
        """Log the message and queue it for Telegram."""
        # Log purely the text content
        clean_msg = self._strip_html(message)
        # Add a visual separator for the logs as provided in the user request
        formatted_log = (
            f"\n============================================================\n"
            f"{clean_msg}\n"
            f"============================================================"
        )
        logger.log(level, formatted_log)

        # Send to Telegram if enabled
        if self.telegram_enabled:
            # Add server name to message
            if self.server_name:
                message = f"[{escape(self.server_name)}]\n" + message
            self.send_message(message)

    def send_message(self, message: str):
        """Enqueue a message to be sent."""
        if self.telegram_enabled:
            self.queue.put_nowait(message)

    def send_trade_entry(self, trade: Trade):
        """Format and send trade entry alert."""
        pair = escape(trade.pair)
        side = trade.side.name
        price = trade.entry_price
        amount = trade.amount
        stake_amount = trade.max_stake_amount
        tag = trade.get_custom_data("enter_tag")

        # SL/TP info
        sl = trade.stop_loss
        tp = trade.take_profit

        icon = "🟢" if side.upper() == "LONG" else "🔴"
        total_value = stake_amount * trade.leverage
        transaction_value = price * amount

        if transaction_value > 0:
            fee_pct = trade.fees / transaction_value * 100
            slippage_pct = trade.slippage / transaction_value * 100
        else:
            fee_pct = 0
            slippage_pct = 0

        tp_str = f"{tp:.6f}" if tp is not None else "N/A"
        sl_str = f"{sl:.6f}" if sl is not None else "N/A"

        msg = (
            f"{icon} <b>Entry:</b> {pair} ({side.upper()})\n"
            f"<b>Price:</b> {price:.6f} | <b>Amt:</b> {amount:.4f}\n"
            f"<b>Margin:</b> {stake_amount:.2f} | "
            f"<b>Val:</b> {total_value:.2f} ({trade.leverage}x)\n"
            f"<b>TP/SL:</b> {tp_str} / {sl_str}\n"
            f"<b>Fee:</b> {trade.fees:.4f} ({fee_pct:.3f}%) | "
            f"<b>Slip:</b> {trade.slippage:.4f} ({slippage_pct:.3f}%)\n"
            f"<i>{datetime.now(tz=UTC).strftime('%Y-%m-%d %H:%M:%S')}</i>"
        )
        if tag:
            msg += f"\nTag: {escape(str(tag))}"

        self._log_and_notify(msg)

    def send_trade_exit(self, trade: Trade):
        """Format and send trade exit alert."""
        pair = escape(trade.pair)
        side = trade.side.name
        pnl = trade.pnl
        pnl_pct = trade.pnl_pct
        tag = trade.get_custom_data("exit_tag")

        if pnl_pct >= 5.0:
            icon = "🚀"
            title = "Trade Exit"
        elif pnl_pct >= 0.0:
            icon = "💰"
            title = "Trade Exit"
        else:
            icon = "❌"
            title = "Trade Exit"

        # Total Value based on Max Stake Amount (Position Size Context)
        max_stake = trade.max_stake_amount
        total_value = max_stake * trade.leverage

        # Costs based on Total Transaction Value (Sum of all orders)
        # Fees and transaction value both include every order.
        transaction_value = sum(o.avg_price * o.amount for o in trade.orders)

        if transaction_value > 0:
            fee_pct = trade.fees / transaction_value * 100
            slippage_pct = trade.slippage / transaction_value * 100
        else:
            fee_pct = 0
            slippage_pct = 0

        # Format dates for compact display
        entry_str = trade.entry_date.strftime("%m-%d %H:%M")
        exit_str = (
            trade.exit_date.strftime("%m-%d %H:%M")
            if trade.exit_date
            else datetime.now().strftime("%m-%d %H:%M")
        )

        msg = (
            f"{icon} <b>{title}:</b> {pair} ({side.upper()})\n"
            f"<b>Time:</b> {entry_str} ~ {exit_str} ({trade.duration_str})\n"
            f"<b>PnL:</b> {pnl:.4f} ({pnl_pct:.2f}%)\n"
            f"<b>Entry -> Exit:</b> {trade.entry_price:.6f} -> {trade.exit_price:.6f}\n"
            f"<b>Margin:</b> {max_stake:.2f} | "
            f"<b>Val:</b> {total_value:.2f} ({trade.leverage}x)\n"
            f"<b>Fee:</b> {trade.fees:.4f} ({fee_pct:.3f}%) | "
            f"<b>Slip:</b> {trade.slippage:.4f} ({slippage_pct:.3f}%)\n"
            f"<i>{datetime.now(tz=UTC).strftime('%Y-%m-%d %H:%M:%S')}</i>\n"
        )
        if tag:
            msg += f"Tag: {escape(str(tag))}"
        self._log_and_notify(msg)

    def send_order_filled(self, order: Order, trade: Trade | None = None):
        """Format and send order filled alert."""
        # trade argument is optional but useful for PnL calculation context if needed
        pair = escape(order.symbol)
        side = order.side.name
        avg_price = order.avg_price
        amount = order.amount
        stake_amount = order.stake_amount
        tag = order.tag

        order_type = order.order_type.name.upper()

        # Determine Title and Icon based on Position Effect
        pe_name = order.position_effect.name.upper()
        title = "Order Filled"
        icon = "✅"

        if pe_name == "OPEN":
            title = "Entry Order Filled"
            icon = "🟢" if side.upper() == "LONG" else "🔴"
        elif pe_name == "ADD":
            title = "Position Increased (Adjust)"
            icon = "➕"
        elif pe_name == "REDUCE":
            if order.realized_pnl < 0:
                title = "Position Reduced (Loss)"
                icon = "❌"
            else:
                # We try to use trade context to calculate pnl_pct for display if missing
                pnl_pct = getattr(order, "realized_pnl_pct", 0)
                if pnl_pct == 0 and trade:
                    cap = trade.current_average_price
                    filled_price = order.avg_price
                    leverage = trade.leverage  # Assuming trade has leverage
                    if cap != 0:
                        pnl_pct = (filled_price - cap) / cap * leverage * trade.side.value * 100

                if pnl_pct >= 5.0:
                    title = "Position Reduced (Profit)"
                    icon = "🚀"
                else:
                    title = "Position Reduced (Small Profit)"
                    icon = "💰"
        elif pe_name == "CLOSE":
            title = "Close Order Filled"
            icon = "🏁"

        # Total Value based on Stake * Leverage (Position Context)
        leverage = 1
        if trade:
            leverage = trade.leverage
        elif stake_amount > 0 and avg_price > 0 and amount > 0:
            leverage = round((amount * avg_price) / stake_amount)

        total_value = stake_amount * leverage

        # Costs based on Transaction Value (Avg Price * Amount)
        transaction_value = avg_price * amount

        if transaction_value > 0:
            fee_pct = order.fees / transaction_value * 100
            slippage_pct = order.slippage / transaction_value * 100
        else:
            fee_pct = 0
            slippage_pct = 0

        realized_pnl = order.realized_pnl
        realized_pnl_pct = realized_pnl / stake_amount * 100
        msg = (
            f"{icon} <b>{title}:</b> {pair}\n"
            f"<b>Type:</b> {order_type} | <b>Price:</b> {avg_price:.6f}\n"
            f"<b>Amt:</b> {amount:.4f} | <b>Margin:</b> {stake_amount:.2f}\n"
            f"<b>Val:</b> {total_value:.2f} ({leverage}x)\n"
            f"<b>Fee:</b> {order.fees:.4f} ({fee_pct:.3f}%) | "
            f"<b>Slip:</b> {order.slippage:.4f} ({slippage_pct:.3f}%)\n"
        )
        if realized_pnl != 0:
            msg += f"<b>Realized PnL:</b> {realized_pnl:,.4f} ({realized_pnl_pct:.2f}%)\n"

        msg += f"<i>{datetime.now(tz=UTC).strftime('%Y-%m-%d %H:%M:%S')}</i>"

        if tag:
            msg += f"\nTag: {escape(str(tag))}"

        self._log_and_notify(msg)

    def send_order_placed(
        self,
        pair: str,
        side: str,
        order_type: str,
        price: float,
        amount: float,
        tag: str | None = None,
    ):
        """Format and send order placed alert (for Limit orders)."""
        icon = "⏳"
        title = "Order Placed"

        pair = escape(pair)
        # Determine total value for display context
        # Since we don't have leverage here easily without Trade context, we just show raw value
        total_value = price * amount

        msg = (
            f"{icon} <b>{title}:</b> {pair} ({side.upper()})\n"
            f"<b>Type:</b> {order_type.upper()} | <b>Price:</b> {price:.6f}\n"
            f"<b>Amt:</b> {amount:.4f} | <b>Val:</b> {total_value:.2f}\n"
            f"<i>{datetime.now(tz=UTC).strftime('%Y-%m-%d %H:%M:%S')}</i>"
        )
        if tag:
            msg += f"\nTag: {escape(str(tag))}"

        self._log_and_notify(msg)

    def send_error(self, context: str, error: str):
        """Format and send error alert."""
        # Simple HTML escape for error message to prevent parsing issues
        safe_error = error.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        msg = f"⚠️ <b>Error in {escape(context)}</b>\n<pre>{safe_error}</pre>"
        self._log_and_notify(msg, level=logging.ERROR)

    async def _process_queue(self) -> None:
        """Background worker to send messages."""
        if not self.telegram_enabled:
            return

        if not self.async_session:
            self.async_session = aiohttp.ClientSession()

        # 종료 조건은 sentinel 하나뿐이다. `self._running`을 루프 조건으로 쓰면 stop()이
        # 플래그를 내린 순간 큐에 남아 있던 메시지가 통째로 유실된다 (startup 실패 알림처럼
        # 프로세스가 곧 죽는 상황에서 정확히 그 메시지를 잃는다).
        while True:
            message = await self.queue.get()
            if message is None:
                self.queue.task_done()
                break

            try:
                payload = {"chat_id": self.chat_id, "text": message, "parse_mode": "HTML"}

                # Retry logic
                max_retries = 3
                for attempt in range(max_retries):
                    try:
                        # Use a timeout for the individual request
                        timeout = aiohttp.ClientTimeout(total=10)
                        async with self.async_session.post(
                            self.base_url, json=payload, timeout=timeout
                        ) as response:
                            if response.status != 200:
                                logger.error(
                                    "Failed to send Telegram message (attempt %s/%s): HTTP %s",
                                    attempt + 1,
                                    max_retries,
                                    response.status,
                                )
                                if response.status == 429:
                                    await asyncio.sleep(await _retry_after(response))
                            else:
                                await asyncio.sleep(0.05)  # Rate limiting
                                break  # Exit retry loop
                    except (TimeoutError, aiohttp.ClientError) as e:
                        logger.warning(
                            "Telegram connection error (attempt %s/%s): %s",
                            attempt + 1,
                            max_retries,
                            type(e).__name__,
                        )
                        if attempt < max_retries - 1:
                            await asyncio.sleep(1 * (attempt + 1))  # Backoff: 1s, 2s
                        else:
                            logger.error(
                                f"Failed to send Telegram message after {max_retries} attempts"
                            )

            except Exception as e:
                logger.error("Telegram worker error: %s", type(e).__name__)
            finally:
                self.queue.task_done()


#: How often a refusal that keeps repeating is counted to the operator after
#: its first alert. Every tick of a stuck exit refuses the same order for the
#: same reason; one message per tick buries everything else in the chat, while
#: none after the first hides that it never stopped.
REPEAT_SUMMARY_INTERVAL = timedelta(minutes=15)

#: The longest root-cause line an alert carries. A venue message is a sentence;
#: an exception that stringifies a whole response body is not a cause line.
ROOT_CAUSE_LIMIT = 300


@dataclass(slots=True)
class _Repeats:
    first_at: float
    window_from: float
    last_at: float
    unsent: int = 0


class TelegramLoggingHandler(logging.Handler):
    """
    Logging handler that sends ERROR logs to Telegram.

    The traceback stays in the log; the alert carries its root cause as one
    line. Records marked with ``REPEAT_KEY`` are coalesced: the first goes out,
    and while the same key keeps arriving only a count is sent every
    ``repeat_summary_interval``.
    """

    def __init__(
        self,
        notifier: TelegramTransport,
        *,
        repeat_summary_interval: timedelta = REPEAT_SUMMARY_INTERVAL,
    ):
        super().__init__()
        self.notifier = notifier
        self.setLevel(logging.ERROR)
        self._interval = repeat_summary_interval.total_seconds()
        self._repeats: dict[object, _Repeats] = {}

    def emit(self, record: logging.LogRecord):
        try:
            # Avoid recursion: Do not log if the record comes from TelegramNotifier itself
            # checking if record name starts with notification module
            if record.name == __name__ or getattr(record, "live_protection_notice", False):
                # The durable protection projection owns this alert's format
                # and recovery; the ordinary logger still records the error.
                return

            note = self._admit(record)
            if note is None:
                return
            # The message, its root cause in one line, never the traceback.
            msg = record.getMessage()
            cause = _root_cause(record.exc_info)
            if cause is not None:
                msg += f"\nCause: {cause}"
            if note:
                msg += f"\n{note}"
            context = f"Logger: {record.name}"
            # Send asynchronously
            self.notifier.send_error(context, msg)
        except Exception:
            self.handleError(record)

    def _admit(self, record: logging.LogRecord) -> str | None:
        """Whether a record is sent, and what to say about the repeats it stands for.

        ``None`` drops the record from Telegram. Otherwise the returned text,
        possibly empty, is appended to the alert.
        """

        key = getattr(record, REPEAT_KEY, None)
        if key is None:
            return ""
        now = record.created
        seen = self._repeats.get(key)
        if seen is None or now - seen.last_at > self._interval:
            # A new episode. One that went quiet with repeats still uncounted
            # says so here rather than never.
            self._repeats[key] = _Repeats(first_at=now, window_from=now, last_at=now)
            if seen is not None and seen.unsent:
                return (
                    f"{seen.unsent} more of these were not sent before it stopped "
                    f"at {_clock(seen.last_at)}"
                )
            return ""
        seen.last_at = now
        seen.unsent += 1
        if now - seen.window_from < self._interval:
            return None
        note = (
            f"Repeated {seen.unsent} more time{'s' if seen.unsent != 1 else ''} in the last "
            f"{_duration(now - seen.window_from)}; first at {_clock(seen.first_at)}"
        )
        seen.window_from = now
        seen.unsent = 0
        return note


def _root_cause(exc_info: object) -> str | None:
    """The innermost exception of a logged chain, as ``Type: message``.

    Follows the chain Python would print: an explicit ``__cause__``, else an
    implicit ``__context__`` unless it was suppressed with ``from None``.
    A timeout's internal task cancellation is how it timed out, not its cause.
    """

    if not isinstance(exc_info, tuple) or len(exc_info) < 2:
        return None
    exc = exc_info[1]
    if not isinstance(exc, BaseException):
        return None
    seen: set[int] = set()
    while id(exc) not in seen:
        seen.add(id(exc))
        nested = exc.__cause__
        if nested is None and not exc.__suppress_context__:
            nested = exc.__context__
        if nested is None or (
            isinstance(exc, TimeoutError) and isinstance(nested, asyncio.CancelledError)
        ):
            break
        exc = nested
    text = " ".join(str(exc).split())
    line = f"{type(exc).__name__}: {text}" if text else type(exc).__name__
    return line if len(line) <= ROOT_CAUSE_LIMIT else line[: ROOT_CAUSE_LIMIT - 1] + "…"


def _clock(created: float) -> str:
    return datetime.fromtimestamp(created, tz=UTC).strftime("%H:%M:%S UTC")


def _duration(seconds: float) -> str:
    minutes = round(seconds / 60)
    return f"{minutes}m" if minutes < 120 else f"{minutes / 60:.1f}h"


async def _retry_after(response: aiohttp.ClientResponse) -> float:
    """Telegram documents JSON parameters.retry_after; accept a proxy header too."""
    value = response.headers.get("Retry-After", 1)
    try:
        body = json.loads(await response.text())
        if isinstance(body, dict) and isinstance(body.get("parameters"), dict):
            value = body["parameters"].get("retry_after", value)
    except (ValueError, aiohttp.ClientError):
        pass
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return 1.0
    return seconds if math.isfinite(seconds) and seconds >= 0 else 1.0
