import os
os.environ.setdefault("DB", "sqlite+aiosqlite:///:memory:")

import unittest
from unittest.mock import AsyncMock, patch

from tgbot.db.crud_lessons import LessonCrud
from tgbot.db.db import AsyncSessionLocal, init_db
from tgbot.db.models import LessonDeliveryModel, LessonModel, UserModel
from tgbot.services.lessons import send_lesson


async def reset_database():
    await init_db()
    async with AsyncSessionLocal() as session:
        await session.execute(LessonDeliveryModel.__table__.delete())
        await session.execute(LessonModel.__table__.delete())
        await session.execute(UserModel.__table__.delete())
        await session.commit()


class LessonDeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await reset_database()
        async with AsyncSessionLocal() as session:
            session.add(UserModel(user_id=11, payment_id="paid-11", payment_ok=True))
            session.add(UserModel(user_id=22, payment_id=None, payment_ok=False))
            for number in range(1, 7):
                session.add(
                    LessonModel(
                        number=number,
                        materials=[{"type": "text", "text": f"content-{number}"}],
                        is_published=True,
                    )
                )
            await session.commit()

    async def test_unpaid_user_and_direct_jump_do_not_receive_materials(self):
        bot = AsyncMock()
        with patch("tgbot.services.lessons.send_material", new_callable=AsyncMock) as send:
            self.assertFalse(await send_lesson(bot, 22, 1))
            self.assertFalse(await send_lesson(bot, 11, 6))

        send.assert_not_awaited()
        self.assertEqual(bot.send_message.await_count, 2)

    async def test_lesson_delivery_saves_order_and_second_press_does_not_resend(self):
        bot = AsyncMock()
        with patch("tgbot.services.lessons.send_material", new_callable=AsyncMock) as send:
            self.assertTrue(await send_lesson(bot, 11, 1))
            self.assertTrue(await send_lesson(bot, 11, 1))

        self.assertEqual(send.await_count, 2)  # lesson heading, then saved material
        async with AsyncSessionLocal() as session:
            delivery = await LessonCrud(session).get_delivery(11, 1)
            self.assertEqual(delivery.next_item, 2)
            self.assertTrue(delivery.finished)
            self.assertFalse(delivery.auto_pending)

        first_keyboard = bot.send_message.await_args_list[0].kwargs["reply_markup"]
        self.assertEqual(
            first_keyboard.inline_keyboard[0][0].callback_data,
            "course_lesson:2",
        )

    async def test_delivery_resumes_after_telegram_error_from_last_committed_item(self):
        bot = AsyncMock()
        with patch(
            "tgbot.services.lessons.send_material",
            new_callable=AsyncMock,
            side_effect=[None, RuntimeError("telegram unavailable"), None],
        ) as send:
            with self.assertRaisesRegex(RuntimeError, "telegram unavailable"):
                await send_lesson(bot, 11, 1)

            async with AsyncSessionLocal() as session:
                delivery = await LessonCrud(session).get_delivery(11, 1)
                self.assertEqual(delivery.next_item, 1)
                self.assertFalse(delivery.finished)
                self.assertTrue(delivery.auto_pending)

            self.assertTrue(await send_lesson(bot, 11, 1))

        self.assertEqual(send.await_count, 3)
        async with AsyncSessionLocal() as session:
            delivery = await LessonCrud(session).get_delivery(11, 1)
            self.assertTrue(delivery.finished)

    async def test_sixth_lesson_finishes_without_next_lesson_button(self):
        bot = AsyncMock()
        with patch("tgbot.services.lessons.send_material", new_callable=AsyncMock):
            for number in range(1, 7):
                self.assertTrue(await send_lesson(bot, 11, number))

        final_message = bot.send_message.await_args_list[-1]
        self.assertIn("Курс завершён", final_message.args[1])
        self.assertNotIn("reply_markup", final_message.kwargs)
        async with AsyncSessionLocal() as session:
            delivery = await LessonCrud(session).get_delivery(11, 6)
            self.assertTrue(delivery.finished)


if __name__ == "__main__":
    unittest.main()
