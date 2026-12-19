from __future__ import annotations

import asyncio
import logging
from collections import defaultdict

from aiogram import Bot
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
)
from sqlalchemy import select

from tgbot.db.crud_lessons import LessonCrud
from tgbot.db.crud_users import UserCrud
from tgbot.db.db import AsyncSessionLocal
from tgbot.db.models import LessonDeliveryModel
from tgbot.keyboards.inline import next_lesson_keyboard
from tgbot.services.delivery_errors import notify_admins
from tgbot.services.lesson_materials import send_material


user_locks = defaultdict(asyncio.Lock)
MAX_SEND_ATTEMPTS = 3


async def _send_material_with_retries(bot: Bot, user_id: int, material: dict):
    for attempt in range(MAX_SEND_ATTEMPTS):
        try:
            return await send_material(bot, user_id, material)
        except TelegramRetryAfter as error:
            if attempt + 1 >= MAX_SEND_ATTEMPTS:
                raise
            await asyncio.sleep(max(0, float(error.retry_after)))
        except TelegramNetworkError:
            if attempt + 1 >= MAX_SEND_ATTEMPTS:
                raise
            await asyncio.sleep(min(2 ** attempt, 8))


async def _notify_material_issue_once(
    bot: Bot,
    delivery: LessonDeliveryModel,
    user_id: int,
    number: int,
    item_index: int | None,
    message: str,
) -> None:
    items = [dict(item) for item in delivery.materials]
    if item_index is not None and 0 <= item_index < len(items):
        already_notified = bool(items[item_index].get("_admin_notified"))
        items[item_index]["_admin_notified"] = True
        delivery.materials = items
    else:
        already_notified = bool(delivery.materials and delivery.materials[-1].get("_admin_notified"))
        if delivery.materials:
            items[-1]["_admin_notified"] = True
            delivery.materials = items

    if not already_notified:
        await notify_admins(
            bot,
            "⚠️ Не удалось доставить материал курса.\n"
            f"Пользователь: {user_id}\n"
            f"Урок: {number}\n"
            f"Элемент: {item_index if item_index is not None else 'навигация'}\n"
            f"Причина: {message}\n"
            "Проверьте урок в /admin. После замены материала пользователь "
            "сможет продолжить с того же места.",
        )


async def _record_send_failure(
    session,
    delivery: LessonDeliveryModel,
    bot: Bot,
    user_id: int,
    number: int,
    item_index: int | None,
    error: BaseException,
) -> None:
    if isinstance(error, TelegramForbiddenError):
        delivery.auto_pending = False
        await _notify_material_issue_once(
            bot,
            delivery,
            user_id,
            number,
            item_index,
            "пользователь заблокировал бота",
        )
    elif isinstance(error, TelegramBadRequest):
        delivery.auto_pending = False
        if item_index is not None:
            items = [dict(item) for item in delivery.materials]
            items[item_index]["_needs_repair"] = True
            delivery.materials = items
        await _notify_material_issue_once(
            bot,
            delivery,
            user_id,
            number,
            item_index,
            str(error)[:400],
        )
    else:
        delivery.auto_pending = True

    await session.commit()
    logging.error(
        "Delivery failed for user %s, lesson %s, item %s",
        user_id,
        number,
        item_index,
        exc_info=(type(error), error, error.__traceback__),
    )


async def _repair_flagged_snapshot_item(
    session,
    delivery: LessonDeliveryModel,
    published_materials: list,
    item_index: int,
) -> dict:
    items = [dict(item) for item in delivery.materials]
    item = items[item_index]
    if not item.get("_needs_repair"):
        return item

    source_index = item_index - 1  # item 0 is the lesson heading.
    if source_index < 0 or source_index >= len(published_materials):
        return item

    corrected = dict(published_materials[source_index])
    if item.get("_admin_notified"):
        corrected["_admin_notified"] = True
    items[item_index] = corrected
    delivery.materials = items
    delivery.auto_pending = True
    await session.commit()
    return corrected


async def send_lesson(
    bot: Bot,
    user_id: int,
    number: int,
    *,
    show_existing_navigation: bool = False,
):
    if number not in range(1, 7):
        return False

    async with user_locks[user_id]:
        async with AsyncSessionLocal() as session:
            users = UserCrud(session)
            lessons = LessonCrud(session)

            if not await users.has_successful_payment(user_id):
                await bot.send_message(
                    user_id,
                    "Для доступа к урокам необходимо оплатить курс.",
                )
                return False

            if number > 1:
                previous = await lessons.get_delivery(user_id, number - 1)
                if not previous or not previous.finished:
                    await bot.send_message(
                        user_id,
                        "Сначала откройте предыдущий урок.",
                    )
                    return False

            lesson = await lessons.get_lesson(number)
            delivery = await lessons.get_delivery(user_id, number)
            if delivery is None or not delivery.materials:
                if not lesson or not lesson.is_published or not lesson.materials:
                    await bot.send_message(
                        user_id,
                        "Материалы урока пока недоступны.",
                    )
                    return False

                snapshot = [
                    {"type": "text", "text": f"📚 Урок №{number} из 6"},
                    *list(lesson.materials),
                ]
                if delivery is None:
                    delivery = LessonDeliveryModel(
                        user_id=user_id,
                        lesson_number=number,
                        materials=snapshot,
                        next_item=0,
                        finished=False,
                        auto_pending=True,
                    )
                    session.add(delivery)
                else:
                    delivery.materials = snapshot
                    delivery.next_item = 0
                    delivery.finished = False

            if delivery.finished:
                if not show_existing_navigation:
                    return True
                if number < 6:
                    await bot.send_message(
                        user_id,
                        f"Урок №{number} уже открыт. Когда будете готовы, "
                        "переходите к следующему уроку.",
                        reply_markup=next_lesson_keyboard(number),
                    )
                else:
                    await bot.send_message(
                        user_id,
                        "🎉 <b>Курс завершён!</b>\n\n"
                        "Вы получили все 6 уроков. Спасибо за участие!",
                    )
                return True

            delivery.auto_pending = True
            await session.commit()

            while delivery.next_item < len(delivery.materials):
                item_index = delivery.next_item
                material = await _repair_flagged_snapshot_item(
                    session,
                    delivery,
                    list(lesson.materials) if lesson else [],
                    item_index,
                )
                try:
                    await _send_material_with_retries(bot, user_id, material)
                except Exception as error:
                    await _record_send_failure(
                        session,
                        delivery,
                        bot,
                        user_id,
                        number,
                        item_index,
                        error,
                    )
                    raise

                delivery.next_item += 1
                items = [dict(item) for item in delivery.materials]
                for internal_key in ("_needs_repair", "_admin_notified", "_delivery_blocked"):
                    items[item_index].pop(internal_key, None)
                delivery.materials = items
                await session.commit()

            try:
                if number < 6:
                    await bot.send_message(
                        user_id,
                        f"Урок №{number} открыт.\n\n"
                        "Когда будете готовы, переходите к следующему уроку.",
                        reply_markup=next_lesson_keyboard(number),
                    )
                else:
                    await bot.send_message(
                        user_id,
                        "🎉 <b>Курс завершён!</b>\n\n"
                        "Вы получили все 6 уроков. Спасибо за участие!",
                    )
            except Exception as error:
                await _record_send_failure(
                    session,
                    delivery,
                    bot,
                    user_id,
                    number,
                    None,
                    error,
                )
                raise

            delivery.finished = True
            delivery.auto_pending = False
            await session.commit()
            return True


async def resume_course(bot: Bot, user_id: int):
    async with AsyncSessionLocal() as session:
        delivery = await LessonCrud(session).get_latest_delivery(user_id)
        number = delivery.lesson_number if delivery else 1
    return await send_lesson(
        bot,
        user_id,
        number,
        show_existing_navigation=True,
    )
