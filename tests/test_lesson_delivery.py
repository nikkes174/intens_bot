import os
os.environ.setdefault("DB", "sqlite+aiosqlite:///:memory:")

import unittest
from unittest.mock import AsyncMock, patch

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.methods import SendMessage

from tgbot.db.crud_lessons import LessonCrud
from tgbot.db.db import AsyncSessionLocal, init_db
from tgbot.db.models import (
    CoursePaymentModel,
    LegacyPaymentReviewModel,
    LessonDeliveryModel,
    LessonModel,
    UserModel,
)
from tgbot.services.lessons import send_lesson
from tgbot.services.delivery_errors import notify_admins


async def reset_database():
    await init_db()
    async with AsyncSessionLocal() as session:
        await session.execute(CoursePaymentModel.__table__.delete())
        await session.execute(LegacyPaymentReviewModel.__table__.delete())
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

    async def test_repeated_next_lesson_press_does_not_create_duplicate_navigation(self):
        bot = AsyncMock()
        with patch("tgbot.services.lessons.send_material", new_callable=AsyncMock):
            await send_lesson(bot, 11, 1)
            await send_lesson(bot, 11, 2)
            message_count = bot.send_message.await_count
            self.assertTrue(await send_lesson(bot, 11, 2))

        self.assertEqual(bot.send_message.await_count, message_count)

    async def test_telegram_retry_after_is_respected_and_delivery_resumes(self):
        bot = AsyncMock()
        retry = TelegramRetryAfter(
            method=SendMessage(chat_id=11, text="test"),
            message="slow down",
            retry_after=3,
        )
        with patch(
            "tgbot.services.lessons.send_material",
            new_callable=AsyncMock,
            side_effect=[retry, None, None],
        ) as send, patch(
            "tgbot.services.lessons.asyncio.sleep",
            new_callable=AsyncMock,
        ) as sleep:
            self.assertTrue(await send_lesson(bot, 11, 1))

        sleep.assert_awaited_once_with(3.0)
        self.assertEqual(send.await_count, 3)

    async def test_forbidden_user_stops_automatic_delivery_retries(self):
        bot = AsyncMock()
        forbidden = TelegramForbiddenError(
            method=SendMessage(chat_id=11, text="test"),
            message="bot was blocked by the user",
        )
        with patch("tgbot.services.lessons.send_material", new_callable=AsyncMock) as send, \
            patch("tgbot.services.lessons.notify_admins", new_callable=AsyncMock):
            send.side_effect = [forbidden]
            with self.assertRaises(TelegramForbiddenError):
                await send_lesson(bot, 11, 1)

        async with AsyncSessionLocal() as session:
            delivery = await LessonCrud(session).get_delivery(11, 1)
            self.assertFalse(delivery.auto_pending)
            self.assertEqual(delivery.next_item, 0)

    async def test_republished_lesson_repairs_only_unsent_damaged_file(self):
        bot = AsyncMock()
        async with AsyncSessionLocal() as session:
            lesson = await LessonCrud(session).get_lesson(1)
            lesson.materials = [
                {
                    "type": "document",
                    "file_id": "first-file-id",
                    "caption": "first handout",
                    "caption_entities": [],
                },
                {
                    "type": "document",
                    "file_id": "broken-file-id",
                    "caption": "lesson handout",
                    "caption_entities": [],
                }
            ]
            await session.commit()
        bad_file = TelegramBadRequest(
            method=SendMessage(chat_id=11, text="test"),
            message="wrong file identifier",
        )
        with patch(
            "tgbot.services.lessons.send_material",
            new_callable=AsyncMock,
            side_effect=[None, None, bad_file, None],
        ) as send, patch(
            "tgbot.services.lessons.notify_admins",
            new_callable=AsyncMock,
        ):
            with self.assertRaises(TelegramBadRequest):
                await send_lesson(bot, 11, 1)
            async with AsyncSessionLocal() as session:
                delivery = await LessonCrud(session).get_delivery(11, 1)
                self.assertEqual(delivery.next_item, 2)
                self.assertFalse(delivery.auto_pending)
                self.assertTrue(delivery.materials[2]["_needs_repair"])
                await LessonCrud(session).publish_lesson(
                    1,
                    [{
                        "type": "document",
                        "file_id": "fixed-file-id",
                        "caption": "lesson handout",
                        "caption_entities": [],
                    }, {
                        "type": "document",
                        "file_id": "first-file-id",
                        "caption": "first handout",
                        "caption_entities": [],
                    }],
                )
                delivery = await LessonCrud(session).get_delivery(11, 1)
                self.assertTrue(delivery.auto_pending)

            self.assertTrue(await send_lesson(bot, 11, 1))

        repaired_item = send.await_args_list[3].args[2]
        self.assertEqual(repaired_item["file_id"], "fixed-file-id")
        async with AsyncSessionLocal() as session:
            delivery = await LessonCrud(session).get_delivery(11, 1)
            self.assertTrue(delivery.finished)
            self.assertEqual(delivery.materials[1]["file_id"], "first-file-id")
            self.assertEqual(delivery.materials[2]["file_id"], "fixed-file-id")
            self.assertNotIn("_needs_repair", delivery.materials[2])

    async def test_ambiguous_repair_does_not_send_wrong_file_or_reset_progress(self):
        bot = AsyncMock()
        async with AsyncSessionLocal() as session:
            lesson = await LessonCrud(session).get_lesson(1)
            lesson.materials = [
                {
                    "type": "document",
                    "file_id": "broken-file-id",
                    "caption": "same caption",
                    "caption_entities": [],
                }
            ]
            await session.commit()

        bad_file = TelegramBadRequest(
            method=SendMessage(chat_id=11, text="test"),
            message="wrong file identifier",
        )
        with patch(
            "tgbot.services.lessons.send_material",
            new_callable=AsyncMock,
            side_effect=[None, bad_file],
        ) as send, patch(
            "tgbot.services.lessons.notify_admins",
            new_callable=AsyncMock,
            return_value=True,
        ):
            with self.assertRaises(TelegramBadRequest):
                await send_lesson(bot, 11, 1)
            async with AsyncSessionLocal() as session:
                await LessonCrud(session).publish_lesson(
                    1,
                    [
                        {
                            "type": "document",
                            "file_id": "fixed-a",
                            "caption": "same caption",
                            "caption_entities": [],
                        },
                        {
                            "type": "document",
                            "file_id": "fixed-b",
                            "caption": "same caption",
                            "caption_entities": [],
                        },
                    ],
                )

            self.assertFalse(await send_lesson(bot, 11, 1))

        self.assertEqual(send.await_count, 2)
        async with AsyncSessionLocal() as session:
            delivery = await LessonCrud(session).get_delivery(11, 1)
            self.assertEqual(delivery.next_item, 1)
            self.assertFalse(delivery.auto_pending)
            self.assertTrue(delivery.materials[1]["_repair_unmatched"])

    async def test_empty_caption_media_is_not_mistaken_for_its_replacement(self):
        bot = AsyncMock()
        async with AsyncSessionLocal() as session:
            lesson = await LessonCrud(session).get_lesson(1)
            lesson.materials = [
                {
                    "type": "video",
                    "file_id": "broken-first-video",
                    "caption": None,
                    "caption_entities": [],
                },
                {
                    "type": "video",
                    "file_id": "second-video",
                    "caption": None,
                    "caption_entities": [],
                },
            ]
            await session.commit()

        bad_file = TelegramBadRequest(
            method=SendMessage(chat_id=11, text="test"),
            message="wrong file identifier",
        )
        with patch(
            "tgbot.services.lessons.send_material",
            new_callable=AsyncMock,
            side_effect=[None, bad_file],
        ) as send, patch(
            "tgbot.services.lessons.notify_admins",
            new_callable=AsyncMock,
            return_value=True,
        ) as notify:
            with self.assertRaises(TelegramBadRequest):
                await send_lesson(bot, 11, 1)

            async with AsyncSessionLocal() as session:
                await LessonCrud(session).publish_lesson(
                    1,
                    [{
                        "type": "video",
                        "file_id": "second-video",
                        "caption": None,
                        "caption_entities": [],
                    }],
                )

            self.assertFalse(await send_lesson(bot, 11, 1))

        self.assertEqual(send.await_count, 2)
        self.assertEqual(notify.await_count, 2)
        async with AsyncSessionLocal() as session:
            delivery = await LessonCrud(session).get_delivery(11, 1)
            self.assertEqual(delivery.next_item, 1)
            self.assertFalse(delivery.auto_pending)
            self.assertEqual(delivery.materials[0]["text"], "📚 Урок №1 из 6")
            self.assertEqual(
                delivery.materials[1]["file_id"],
                "broken-first-video",
            )
            self.assertTrue(delivery.materials[1]["_repair_unmatched"])

    async def test_duplicate_identity_in_snapshot_blocks_unique_published_match(self):
        bot = AsyncMock()
        async with AsyncSessionLocal() as session:
            lesson = await LessonCrud(session).get_lesson(1)
            lesson.materials = [
                {
                    "type": "video",
                    "file_id": "broken-first-video",
                    "caption": "same clip",
                    "caption_entities": [],
                },
                {
                    "type": "video",
                    "file_id": "second-video",
                    "caption": "same clip",
                    "caption_entities": [],
                },
            ]
            await session.commit()

        bad_file = TelegramBadRequest(
            method=SendMessage(chat_id=11, text="test"),
            message="wrong file identifier",
        )
        with patch(
            "tgbot.services.lessons.send_material",
            new_callable=AsyncMock,
            side_effect=[None, bad_file],
        ) as send, patch(
            "tgbot.services.lessons.notify_admins",
            new_callable=AsyncMock,
            return_value=True,
        ):
            with self.assertRaises(TelegramBadRequest):
                await send_lesson(bot, 11, 1)

            async with AsyncSessionLocal() as session:
                await LessonCrud(session).publish_lesson(
                    1,
                    [{
                        "type": "video",
                        "file_id": "fixed-video",
                        "caption": "same clip",
                        "caption_entities": [],
                    }],
                )

            self.assertFalse(await send_lesson(bot, 11, 1))

        self.assertEqual(send.await_count, 2)
        async with AsyncSessionLocal() as session:
            delivery = await LessonCrud(session).get_delivery(11, 1)
            self.assertEqual(delivery.next_item, 1)
            self.assertFalse(delivery.auto_pending)
            self.assertEqual(
                delivery.materials[1]["file_id"],
                "broken-first-video",
            )
            self.assertTrue(delivery.materials[1]["_repair_unmatched"])

    async def test_navigation_retry_after_waits_before_retrying_next_lesson_button(self):
        bot = AsyncMock()
        retry = TelegramRetryAfter(
            method=SendMessage(chat_id=11, text="navigation"),
            message="slow down",
            retry_after=5,
        )
        bot.send_message.side_effect = [retry, None]
        with patch(
            "tgbot.services.lessons.send_material", new_callable=AsyncMock
        ), patch(
            "tgbot.services.lessons.asyncio.sleep", new_callable=AsyncMock
        ) as sleep:
            self.assertTrue(await send_lesson(bot, 11, 1))

        sleep.assert_awaited_with(5.0)
        self.assertEqual(bot.send_message.await_count, 2)

    async def test_admin_notification_retries_transient_telegram_failure(self):
        bot = AsyncMock()
        bot.send_message.side_effect = [RuntimeError("temporary"), None]
        with patch(
            "tgbot.services.delivery_errors.configured_admin_ids",
            return_value=[901],
        ), patch(
            "tgbot.services.delivery_errors.asyncio.sleep",
            new_callable=AsyncMock,
        ) as sleep:
            self.assertTrue(await notify_admins(bot, "unique transient notice"))

        self.assertEqual(bot.send_message.await_count, 2)
        sleep.assert_awaited_once_with(1)


if __name__ == "__main__":
    unittest.main()
