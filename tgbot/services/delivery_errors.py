import logging
import os
import time

from aiogram import Bot
from aiogram.exceptions import TelegramForbiddenError


USER_DELIVERY_ERROR = (
    "Не удалось отправить часть материалов. Ваш доступ сохранён. "
    "Попробуйте продолжить обучение немного позже."
)
_last_user_notice: dict[int, float] = {}
USER_NOTICE_THROTTLE_SECONDS = 60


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


async def notify_admins(bot: Bot, text: str) -> None:
    for admin_id in configured_admin_ids():
        try:
            await bot.send_message(admin_id, text, parse_mode=None)
        except Exception:
            logging.exception("Failed to notify admin %s", admin_id)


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
