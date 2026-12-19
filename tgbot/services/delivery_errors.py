import asyncio
import logging
import os
import time

from aiogram import Bot
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter


USER_DELIVERY_ERROR = (
    "Не удалось отправить часть материалов. Ваш доступ сохранён. "
    "Попробуйте продолжить обучение немного позже."
)
_last_user_notice: dict[int, float] = {}
USER_NOTICE_THROTTLE_SECONDS = 60
ADMIN_NOTIFICATION_ATTEMPTS = 3
_admin_notification_retries: dict[str, tuple[int, float]] = {}


def configured_admin_ids() -> list[int]:
    admin_ids = []
    for raw_value in os.getenv("ADM_ADS", "").split(","):
        value = raw_value.strip()
        if not value:
            continue
        try:
            admin_ids.append(int(value))
        except ValueError:
            logging.error("Ignoring non-numeric ADM_ADS entry")
    return admin_ids


async def notify_admins(bot: Bot, text: str) -> bool:
    retry_key = text
    failures, retry_at = _admin_notification_retries.get(retry_key, (0, 0))
    now = time.monotonic()
    if now < retry_at:
        return False

    delivered = False
    provider_retry_delay = 0.0
    for admin_id in configured_admin_ids():
        for attempt in range(ADMIN_NOTIFICATION_ATTEMPTS):
            try:
                await bot.send_message(admin_id, text, parse_mode=None)
                delivered = True
                break
            except Exception as error:
                logging.exception(
                    "Failed to notify admin %s (attempt %s/%s)",
                    admin_id,
                    attempt + 1,
                    ADMIN_NOTIFICATION_ATTEMPTS,
                )
                if isinstance(error, TelegramRetryAfter):
                    provider_retry_delay = max(
                        provider_retry_delay,
                        max(0, float(error.retry_after)),
                    )
                    break
                if attempt + 1 >= ADMIN_NOTIFICATION_ATTEMPTS:
                    break
                delay = min(2 ** attempt, 8)
                await asyncio.sleep(delay)
    if delivered:
        _admin_notification_retries.pop(retry_key, None)
    else:
        failures += 1
        delay = min(60 * (2 ** min(failures - 1, 4)), 900)
        _admin_notification_retries[retry_key] = (
            failures,
            time.monotonic() + max(delay, provider_retry_delay),
        )
    return delivered


async def handle_delivery_error(
    bot: Bot,
    user_id: int,
    error: BaseException,
) -> None:
    logging.error(
        "Course delivery failed for user %s: %s",
        user_id,
        error,
        exc_info=(type(error), error, error.__traceback__),
    )
    if isinstance(error, TelegramForbiddenError):
        return
    now = time.monotonic()
    last_notice = _last_user_notice.get(user_id, 0)
    if now - last_notice < USER_NOTICE_THROTTLE_SECONDS:
        return
    _last_user_notice[user_id] = now
    try:
        await bot.send_message(user_id, USER_DELIVERY_ERROR)
    except Exception:
        logging.exception("Could not send delivery error notice to user %s", user_id)
