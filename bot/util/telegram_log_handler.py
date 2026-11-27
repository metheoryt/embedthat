import asyncio
import html
import logging
import queue
import threading

from aiogram.types import LinkPreviewOptions

from bot.config import settings
from bot.util.tg import make_bot

_MAX_MESSAGE_LEN = 4000  # keep under Telegram's 4096-char message cap with margin

_MAX_BODY_LEN = 500  # a glanceable alert, not a report; details live in the container log

# loggers whose records we never forward: the send path itself goes through
# aiogram/aiohttp, so forwarding those risks a send-triggers-send feedback loop
_EXCLUDED_LOGGERS = ("aiogram", "aiohttp", "asyncio")


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _short_logger_name(name: str) -> str:
    return name.rsplit(".", 1)[-1]


def _is_dramatiq_reconnect(record: logging.LogRecord) -> bool:
    """dramatiq logs CRITICAL when its consumer loses Redis -- which happens on
    every Redis container restart (Tugtainer updating the image). The worker
    exits and Docker restarts it; nothing for a human to do."""
    return record.name.startswith("dramatiq.worker.ConsumerThread") and "connection error" in record.getMessage()


class TelegramAlertHandler(logging.Handler):
    """Forwards log records at/above its level to a Telegram chat, one message
    per record -- never split across multiple messages.

    emit() only formats the record and queues it -- the actual send happens on a
    dedicated background thread with its own event loop, so callers (the bot's
    asyncio event loop, or a dramatiq worker thread) never block on network I/O.

    Alerts are short on purpose: a header, the log message cut to
    `_MAX_BODY_LEN`, and for an exception one line naming it -- no traceback.
    The full record, traceback included, stays in the container log.
    """

    def __init__(self, token: str, chat_id: int, level: int = logging.CRITICAL) -> None:
        super().__init__(level)
        self._token = token
        self._chat_id = chat_id
        self._queue: queue.Queue[str] = queue.Queue()
        self._thread = threading.Thread(target=self._run, name="telegram-alert-handler", daemon=True)
        self._thread.start()

    def emit(self, record: logging.LogRecord) -> None:
        if any(record.name == n or record.name.startswith(n + ".") for n in _EXCLUDED_LOGGERS):
            return
        if _is_dramatiq_reconnect(record):
            return
        try:
            header = f"🚨 <b>{html.escape(_short_logger_name(record.name))}</b>"
            body = _clip(record.getMessage(), _MAX_BODY_LEN)
            text = f"{header}\n{html.escape(body)}"
            if record.exc_info and record.exc_info[1] is not None:
                exc = record.exc_info[1]
                text += f"\n<code>{html.escape(_clip(f'{type(exc).__name__}: {exc}', 300))}</code>"
        except Exception:
            return
        self._queue.put_nowait(text[:_MAX_MESSAGE_LEN])

    def _run(self) -> None:
        while True:
            text = self._queue.get()
            try:
                asyncio.run(self._send(text))
            except Exception:
                pass

    async def _send(self, text: str) -> None:
        bot = make_bot(self._token)
        try:
            await bot.send_message(
                self._chat_id,
                text,
                parse_mode="HTML",
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        finally:
            await bot.session.close()


def install_admin_alert_handler() -> None:
    """Attach a CRITICAL-only Telegram handler to the root logger.

    CRITICAL (not WARNING/ERROR) because this codebase already uses those
    levels for routine, expected conditions (ack-message races, per-attempt
    retry logging, dramatiq's own per-attempt failure log) -- a lower
    threshold would flood the admin chat. CRITICAL is reserved for calls that
    mean "a human should look at this", e.g. bot.handlers.error_handler and
    bot.worker.error_reporting.report_actor_failure.
    """
    if not settings.admin_chat_id:
        return
    handler = TelegramAlertHandler(settings.bot_token, settings.admin_chat_id, level=logging.CRITICAL)
    logging.getLogger().addHandler(handler)
