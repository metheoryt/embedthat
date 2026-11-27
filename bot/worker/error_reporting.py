import logging
from typing import Any, TypedDict

import dramatiq

from bot.worker.broker import (
    broker,  # noqa: F401 -- registers the Redis broker before the actor is declared
)

log = logging.getLogger(__name__)

# the link (or, for process_audio_page, the link's cache hash) is always the second
# positional arg for these actors: process_youtube_link(chat_id, link, target_lang),
# process_social_link(chat_id, url), process_audio_page(chat_id, hash16, page)
_LINK_ARG_ACTORS = ("process_youtube_link", "process_social_link", "process_audio_page")

# Exception class names that mean "transient infra hiccup", not "a human should
# fix something": Telegram/aiohttp/redis network + timeout failures. When a
# permanent failure bottoms out in one of these there is nothing actionable to
# report, so we log it at ERROR (below the admin alert handler's CRITICAL
# threshold) instead of forwarding it to the admin chat. Matched as substrings
# so dotted paths (asyncio.TimeoutError, redis.exceptions.ConnectionError, ...)
# and aiogram's Telegram* wrappers are all covered.
_TRANSIENT_EXC_NAMES = (
    "TelegramNetworkError",
    "TelegramRetryAfter",
    "TimeoutError",
    "ServerDisconnectedError",
    "ClientConnectorError",
    "ClientOSError",
    "ClientPayloadError",
    "ClientConnectionError",
    "ConnectionResetError",
    "ConnectionError",
)


class RetryInfo(TypedDict):
    retries: int
    max_retries: int | None


def _extract_link(message_data: dict[str, Any]) -> str | None:
    args: list[Any] = message_data.get("args") or []
    if message_data.get("actor_name") in _LINK_ARG_ACTORS and len(args) >= 2:
        return args[1]
    return None


def _final_error_line(traceback_text: str) -> str | None:
    """The exception that actually propagated out of the actor: the last
    non-empty line of the formatted traceback."""
    for line in reversed(traceback_text.splitlines()):
        if line := line.strip():
            return line
    return None


def _is_transient_failure(traceback_text: str) -> bool:
    """True if the exception that propagated out of the actor is a known
    transient network/timeout error rather than a genuine bug."""
    line = _final_error_line(traceback_text)
    return line is not None and any(name in line for name in _TRANSIENT_EXC_NAMES)


@dramatiq.actor(max_retries=0)
def report_actor_failure(message_data: dict[str, Any], retry_info: RetryInfo) -> None:
    """Registered as `on_retry_exhausted` on worker actors; fires once, when
    dramatiq's Retries middleware gives up on a message for good. Actors whose
    `throws` option matches the exception are excluded upstream by Retries
    itself, so this only sees genuine bugs/timeouts, not routine user-facing
    failures (those are already reported to the user via `_notify_waiters_failure`).

    Reported via log.critical rather than sending to Telegram directly -- the
    root logger's TelegramAlertHandler (see bot.util.telegram_log_handler)
    picks up CRITICAL records and forwards them to the admin chat. The alert
    carries only the final exception line; the full traceback is in dramatiq's
    own ERROR log of the failed attempt.
    """
    options: dict[str, Any] = message_data.get("options") or {}
    traceback_text: str = options.get("traceback", "")

    if _is_transient_failure(traceback_text):
        # Not forwarded to the admin chat (ERROR < CRITICAL): a network/timeout
        # blip the retries couldn't outlast, nothing to act on.
        log.error(
            "%s gave up after %s retries on a transient network error (not alerted)\nlink: %s",
            message_data.get("actor_name"),
            retry_info.get("retries"),
            _extract_link(message_data) or "n/a",
        )
        return

    log.critical(
        "%s failed after %s retries: %s\nlink: %s",
        message_data.get("actor_name"),
        retry_info.get("retries"),
        _final_error_line(traceback_text) or "unknown error",
        _extract_link(message_data) or "n/a",
    )
