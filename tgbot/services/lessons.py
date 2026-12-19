import asyncio
from collections import defaultdict

from aiogram import Bot

from tgbot.db.crud_lessons import LessonCrud
from tgbot.db.crud_users import UserCrud
from tgbot.db.db import AsyncSessionLocal
from tgbot.db.models import LessonDeliveryModel
from tgbot.keyboards.inline import next_lesson_keyboard
from tgbot.services.lesson_materials import send_material


user_locks = defaultdict(asyncio.Lock)


async def send_lesson(bot: Bot, user_id: int, number: int):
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

            delivery = await lessons.get_delivery(user_id, number)
            if delivery is None or not delivery.materials:
                lesson = await lessons.get_lesson(number)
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

            # Persist the retry marker before making network calls. If a Telegram
            # request fails, recovery resumes from the last committed item.
            delivery.auto_pending = True
            await session.commit()

            while delivery.next_item < len(delivery.materials):
                material = delivery.materials[delivery.next_item]
                await send_material(bot, user_id, material)
                delivery.next_item += 1
                await session.commit()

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

            delivery.finished = True
            delivery.auto_pending = False
            await session.commit()
            return True


async def resume_course(bot: Bot, user_id: int):
    async with AsyncSessionLocal() as session:
        delivery = await LessonCrud(session).get_latest_delivery(user_id)
        number = delivery.lesson_number if delivery else 1
    return await send_lesson(bot, user_id, number)
