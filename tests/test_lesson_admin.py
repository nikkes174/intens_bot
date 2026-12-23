import os
os.environ.setdefault("DB", "sqlite+aiosqlite:///:memory:")

import asyncio
import sys
import time
import unittest
from decimal import Decimal
from types import ModuleType
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

try:
    import yookassa  # noqa: F401
except ModuleNotFoundError:
    yookassa_stub = ModuleType("yookassa")
    yookassa_stub.Configuration = type("Configuration", (), {})
    yookassa_stub.Payment = type(
        "Payment",
        (),
        {
            "create": staticmethod(lambda *args, **kwargs: None),
            "find_one": staticmethod(lambda *args, **kwargs: None),
        },
    )
    sys.modules["yookassa"] = yookassa_stub

from tgbot.config import Config, Miscellaneous, TgBot
from bot import on_startup
from tgbot.db.crud_intro import IntroCrud
from tgbot.db.crud_lessons import LessonCrud
from tgbot.db.db import AsyncSessionLocal, init_db
from tgbot.db.models import (
    CoursePaymentModel,
    CourseIntroModel,
    LegacyPaymentReviewModel,
    LessonDeliveryModel,
    LessonModel,
    UserModel,
)
from tgbot.filters.admin import AdminFilter
from tgbot.handlers.user import access_ok, course_details, pay_one_month
from tgbot.keyboards.inline import (
    admin_intro_cancel_keyboard,
    admin_intro_keyboard,
    admin_lessons_keyboard,
    course_intro_keyboard,
    first_start_keyboard,
)
from tgbot.misc.states import AdminIntroStates
from tgbot.services.lesson_materials import extract_material
from tgbot.handlers.admin import (
    ALBUM_QUIET_SECONDS,
    AdminLessonStates,
    _is_not_service_command,
    _matches_upload_session,
    _save_upload_after_album_settles,
    admin_intro,
    admin_intro_cancel,
    admin_intro_preview,
    admin_intro_upload,
    cancel_upload_command,
    ordered_upload_materials,
    save_intro_video,
    save_lesson,
    upload_material,
    upload_save_tasks,
)


async def clear_database():
    await init_db()
    async with AsyncSessionLocal() as session:
        await session.execute(CourseIntroModel.__table__.delete())
        await session.execute(CoursePaymentModel.__table__.delete())
        await session.execute(LegacyPaymentReviewModel.__table__.delete())
        await session.execute(LessonDeliveryModel.__table__.delete())
        await session.execute(LessonModel.__table__.delete())
        await session.execute(UserModel.__table__.delete())
        await session.commit()


class LessonAdminTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await clear_database()

    async def test_admin_filter_accepts_messages_and_callbacks_only_for_configured_ids(self):
        admin_filter = AdminFilter()
        config = Config(TgBot(token="", admin_ids=[123]), Miscellaneous())
        admin_message = SimpleNamespace(from_user=SimpleNamespace(id=123))
        user_message = SimpleNamespace(from_user=SimpleNamespace(id=456))
        admin_callback = SimpleNamespace(from_user=SimpleNamespace(id=123))
        user_callback = SimpleNamespace(from_user=SimpleNamespace(id=456))

        self.assertTrue(await admin_filter(admin_message, config))
        self.assertFalse(await admin_filter(user_message, config))
        self.assertTrue(await admin_filter(admin_callback, config))
        self.assertFalse(await admin_filter(user_callback, config))

    async def test_admin_ids_are_read_only_from_trimmed_adm_ads_values(self):
        class EnvStub:
            def str(self, name):
                self.asserted_token_name = name
                return "bot-token"

            def list(self, name, default):
                self.asserted_admin_name = name
                self.default = default
                return [" 123 ", "", " 987"]

        env = EnvStub()
        config = TgBot.from_env(env)
        self.assertEqual(config.admin_ids, [123, 987])
        self.assertEqual(env.asserted_admin_name, "ADM_ADS")
        self.assertEqual(env.default, [])

    async def test_intro_video_can_be_saved_replaced_and_read_from_new_session(self):
        async with AsyncSessionLocal() as session:
            await IntroCrud(session).save_video("intro-first")

        async with AsyncSessionLocal() as session:
            self.assertEqual(
                await IntroCrud(session).get_video(),
                "intro-first",
            )
            await IntroCrud(session).save_video("intro-replacement")

        async with AsyncSessionLocal() as session:
            self.assertEqual(
                await IntroCrud(session).get_video(),
                "intro-replacement",
            )

        self.assertEqual(CourseIntroModel.__tablename__, "course_intro")

    async def test_admin_can_upload_and_replace_intro_video(self):
        class FakeState:
            current_state = None

            async def clear(self):
                self.current_state = None

            async def set_state(self, state):
                self.current_state = getattr(state, "state", state)

            async def get_state(self):
                return self.current_state

        state = FakeState()
        callback = SimpleNamespace(
            answer=AsyncMock(),
            from_user=SimpleNamespace(id=800),
            message=SimpleNamespace(answer=AsyncMock()),
        )
        await admin_intro_upload(callback, state)
        self.assertEqual(
            await state.get_state(),
            AdminIntroStates.waiting_video.state,
        )
        callback.message.answer.assert_awaited_once()
        self.assertEqual(
            callback.message.answer.await_args.kwargs["reply_markup"]
            .inline_keyboard[0][0]
            .callback_data,
            "admin_intro_cancel",
        )

        first_message = SimpleNamespace(
            from_user=SimpleNamespace(id=800),
            video=SimpleNamespace(file_id="intro-first"),
            answer=AsyncMock(),
        )
        await save_intro_video(first_message, state)
        self.assertIsNone(await state.get_state())
        self.assertIn(
            "Стартовое видео сохранено",
            first_message.answer.await_args_list[0].args[0],
        )
        self.assertIn(
            "Статус: Загружено",
            first_message.answer.await_args_list[1].args[0],
        )

        await state.set_state(AdminIntroStates.waiting_video)
        replacement_message = SimpleNamespace(
            from_user=SimpleNamespace(id=800),
            video=SimpleNamespace(file_id="intro-replacement"),
            answer=AsyncMock(),
        )
        await save_intro_video(replacement_message, state)

        async with AsyncSessionLocal() as session:
            self.assertEqual(
                await IntroCrud(session).get_video(),
                "intro-replacement",
            )

    async def test_failed_intro_save_keeps_previous_video_and_upload_state(self):
        async with AsyncSessionLocal() as session:
            await IntroCrud(session).save_video("intro-existing")

        class FakeState:
            async def get_state(self):
                return AdminIntroStates.waiting_video.state

            async def clear(self):
                raise AssertionError("State must remain active after save failure")

        message = SimpleNamespace(
            from_user=SimpleNamespace(id=801),
            video=SimpleNamespace(file_id="intro-new"),
            answer=AsyncMock(),
        )
        with patch(
            "tgbot.handlers.admin.IntroCrud.save_video",
            new_callable=AsyncMock,
            side_effect=RuntimeError("database write failed"),
        ), self.assertLogs(level="ERROR"):
            await save_intro_video(message, FakeState())

        message.answer.assert_awaited_once()
        self.assertIn(
            "Предыдущее видео оставлено без изменений",
            message.answer.await_args.args[0],
        )
        async with AsyncSessionLocal() as session:
            self.assertEqual(
                await IntroCrud(session).get_video(),
                "intro-existing",
            )

    async def test_admin_can_cancel_intro_upload_without_removing_saved_video(self):
        async with AsyncSessionLocal() as session:
            await IntroCrud(session).save_video("intro-existing")

        class FakeState:
            current_state = AdminIntroStates.waiting_video.state

            async def get_state(self):
                return self.current_state

            async def clear(self):
                self.current_state = None

        state = FakeState()
        message = SimpleNamespace(
            from_user=SimpleNamespace(id=802),
            answer=AsyncMock(),
        )
        await cancel_upload_command(message, state)
        self.assertIsNone(await state.get_state())
        self.assertEqual(message.answer.await_count, 2)
        self.assertIn("Загрузка отменена", message.answer.await_args_list[0].args[0])

        state.current_state = AdminIntroStates.waiting_video.state
        callback = SimpleNamespace(
            answer=AsyncMock(),
            from_user=SimpleNamespace(id=802),
            message=message,
        )
        await admin_intro_cancel(callback, state)
        self.assertIsNone(await state.get_state())
        callback.answer.assert_awaited_once_with()
        self.assertEqual(message.answer.await_count, 3)

        async with AsyncSessionLocal() as session:
            self.assertEqual(
                await IntroCrud(session).get_video(),
                "intro-existing",
            )

    async def test_admin_can_preview_saved_intro_video(self):
        async with AsyncSessionLocal() as session:
            await IntroCrud(session).save_video("intro-preview")

        callback = SimpleNamespace(
            answer=AsyncMock(),
            message=SimpleNamespace(answer=AsyncMock(), answer_video=AsyncMock()),
        )
        await admin_intro_preview(callback)
        callback.answer.assert_awaited_once_with()
        callback.message.answer_video.assert_awaited_once()
        self.assertEqual(
            callback.message.answer_video.await_args.kwargs["video"],
            "intro-preview",
        )
        self.assertEqual(
            callback.message.answer_video.await_args.kwargs["reply_markup"]
            .inline_keyboard[0][0]
            .callback_data,
            "course_details",
        )

    async def test_admin_intro_menu_shows_status_and_management_buttons(self):
        class FakeState:
            cleared = False

            async def clear(self):
                self.cleared = True

        state = FakeState()
        callback = SimpleNamespace(
            answer=AsyncMock(),
            from_user=SimpleNamespace(id=808),
            message=SimpleNamespace(answer=AsyncMock()),
        )
        await admin_intro(callback, state)

        callback.answer.assert_awaited_once_with()
        self.assertTrue(state.cleared)
        self.assertIn(
            "Статус: Не загружено",
            callback.message.answer.await_args.args[0],
        )
        self.assertEqual(
            callback.message.answer.await_args.kwargs["reply_markup"]
            .inline_keyboard[0][0]
            .callback_data,
            "admin_intro_upload",
        )

    async def test_intro_and_payment_keyboards_keep_expected_buttons_and_rows(self):
        payment_button = first_start_keyboard().inline_keyboard[0][0]
        self.assertEqual(payment_button.text, "Оплатить")
        self.assertEqual(
            payment_button.callback_data,
            "paying_for_subscriptions",
        )

        intro_button = course_intro_keyboard().inline_keyboard[0][0]
        self.assertEqual(intro_button.text, "Подробнее о курсе")
        self.assertEqual(intro_button.callback_data, "course_details")

        lesson_rows = admin_lessons_keyboard([]).inline_keyboard
        self.assertEqual([len(row) for row in lesson_rows], [1, 2, 2, 2])
        self.assertEqual(lesson_rows[0][0].callback_data, "admin_intro")
        intro_buttons = [
            button
            for row in admin_intro_keyboard().inline_keyboard
            for button in row
        ]
        self.assertEqual(
            [button.callback_data for button in intro_buttons],
            [
                "admin_intro_upload",
                "admin_intro_preview",
                "admin_lessons",
            ],
        )
        cancel_button = admin_intro_cancel_keyboard().inline_keyboard[0][0]
        self.assertEqual(cancel_button.callback_data, "admin_intro_cancel")

    async def test_access_confirmation_sends_intro_then_details_offer(self):
        from tgbot.handlers.handlers_texts import START_TEXT

        async with AsyncSessionLocal() as session:
            await IntroCrud(session).save_video("intro-user")

        bot = AsyncMock()
        access_callback = SimpleNamespace(
            answer=AsyncMock(),
            from_user=SimpleNamespace(id=803),
            message=SimpleNamespace(
                answer=AsyncMock(),
                answer_video=AsyncMock(),
            ),
        )
        await access_ok(access_callback, bot)
        access_callback.answer.assert_awaited_once_with()
        access_callback.message.answer_video.assert_awaited_once()
        access_callback.message.answer.assert_not_awaited()
        video_call = access_callback.message.answer_video.await_args
        self.assertEqual(video_call.kwargs["video"], "intro-user")
        self.assertEqual(
            video_call.kwargs["reply_markup"].inline_keyboard[0][0].text,
            "Подробнее о курсе",
        )

        details_callback = SimpleNamespace(
            answer=AsyncMock(),
            from_user=SimpleNamespace(id=803),
            message=SimpleNamespace(answer=AsyncMock()),
        )
        await course_details(details_callback, bot)
        details_callback.message.answer.assert_awaited_once_with(
            START_TEXT,
            reply_markup=first_start_keyboard(),
            parse_mode="HTML",
        )
        details_keyboard = (
            details_callback.message.answer.await_args.kwargs["reply_markup"]
        )
        self.assertEqual(
            details_keyboard.inline_keyboard[0][0].text,
            "Оплатить",
        )
        self.assertEqual(
            details_keyboard.inline_keyboard[0][0].callback_data,
            "paying_for_subscriptions",
        )

    async def test_missing_or_failed_intro_video_falls_back_to_welcome(self):
        bot = AsyncMock()
        missing_callback = SimpleNamespace(
            answer=AsyncMock(),
            from_user=SimpleNamespace(id=804),
            message=SimpleNamespace(
                answer=AsyncMock(),
                answer_video=AsyncMock(),
            ),
        )
        await access_ok(missing_callback, bot)
        missing_callback.message.answer.assert_awaited_once()
        self.assertEqual(
            missing_callback.message.answer.await_args.args[0],
            "Добро пожаловать!",
        )
        self.assertEqual(
            missing_callback.message.answer.await_args.kwargs["reply_markup"]
            .inline_keyboard[0][0]
            .callback_data,
            "course_details",
        )

        async with AsyncSessionLocal() as session:
            await IntroCrud(session).save_video("intro-invalid")

        failed_callback = SimpleNamespace(
            answer=AsyncMock(),
            from_user=SimpleNamespace(id=805),
            message=SimpleNamespace(
                answer=AsyncMock(),
                answer_video=AsyncMock(
                    side_effect=RuntimeError("telegram media unavailable")
                ),
            ),
        )
        with self.assertLogs(level="ERROR"):
            await access_ok(failed_callback, bot)
        failed_callback.message.answer.assert_awaited_once()
        self.assertEqual(
            failed_callback.message.answer.await_args.args[0],
            "Добро пожаловать!",
        )
        async with AsyncSessionLocal() as session:
            self.assertEqual(
                await IntroCrud(session).get_video(),
                "intro-invalid",
            )

    async def test_paid_user_keeps_course_resume_path_after_intro_flow(self):
        async with AsyncSessionLocal() as session:
            session.add(
                UserModel(
                    user_id=806,
                    payment_id="paid-806",
                    payment_ok=True,
                )
            )
            await session.commit()

        bot = AsyncMock()
        access_callback = SimpleNamespace(
            answer=AsyncMock(),
            from_user=SimpleNamespace(id=806),
            message=SimpleNamespace(
                answer=AsyncMock(),
                answer_video=AsyncMock(),
            ),
        )
        details_callback = SimpleNamespace(
            answer=AsyncMock(),
            from_user=SimpleNamespace(id=806),
            message=SimpleNamespace(answer=AsyncMock()),
        )
        with patch(
            "tgbot.handlers.user.resume_course",
            new_callable=AsyncMock,
        ) as resume:
            await access_ok(access_callback, bot)
            await course_details(details_callback, bot)

        self.assertEqual(resume.await_count, 2)
        access_callback.message.answer_video.assert_not_awaited()
        details_callback.message.answer.assert_not_awaited()

    async def test_payment_button_starts_existing_payment_callback(self):
        callback = SimpleNamespace(
            answer=AsyncMock(),
            from_user=SimpleNamespace(id=807, username="student"),
            message=SimpleNamespace(answer=AsyncMock()),
        )
        bot = AsyncMock()
        with patch(
            "tgbot.handlers.user.LessonCrud.course_ready",
            new_callable=AsyncMock,
            return_value=True,
        ), patch(
            "tgbot.handlers.user.payment_service.create_payment",
            new_callable=AsyncMock,
            return_value=("payment-807", "https://pay.example/807"),
        ) as create_payment, patch(
            "tgbot.handlers.user.payment_service.start_payment_monitor"
        ) as start_monitor:
            await pay_one_month(callback, bot)

        callback.answer.assert_awaited_once_with()
        create_payment.assert_awaited_once_with(
            807,
            "student",
            bot=bot,
        )
        start_monitor.assert_called_once_with("payment-807", 807, bot)
        bot.send_message.assert_awaited_once()
        self.assertIn(
            "https://pay.example/807",
            bot.send_message.await_args.args[1],
        )

    async def test_course_details_and_payment_link_show_saved_user_amount(self):
        details_callback = SimpleNamespace(
            answer=AsyncMock(),
            from_user=SimpleNamespace(id=808),
            message=SimpleNamespace(answer=AsyncMock()),
        )
        bot = AsyncMock()
        with patch(
            "tgbot.handlers.user.payment_service.get_current_amount",
            new_callable=AsyncMock,
            return_value=Decimal("50.00"),
        ):
            await course_details(details_callback, bot)
        self.assertIn("50.00 ₽", details_callback.message.answer.await_args.args[0])

        callback = SimpleNamespace(
            answer=AsyncMock(),
            from_user=SimpleNamespace(id=809, username="student"),
            message=SimpleNamespace(answer=AsyncMock()),
        )
        with patch(
            "tgbot.handlers.user.LessonCrud.course_ready",
            new_callable=AsyncMock,
            return_value=True,
        ), patch(
            "tgbot.handlers.user.payment_service.create_payment",
            new_callable=AsyncMock,
            return_value=("payment-809", "https://pay.example/809"),
        ), patch(
            "tgbot.handlers.user.payment_service.get_payment_amount",
            new_callable=AsyncMock,
            return_value=Decimal("50.00"),
        ), patch(
            "tgbot.handlers.user.payment_service.start_payment_monitor"
        ):
            await pay_one_month(callback, bot)
        self.assertIn("50.00 ₽", bot.send_message.await_args.args[1])

    async def test_payment_link_notifies_when_promotion_price_changed(self):
        callback = SimpleNamespace(
            answer=AsyncMock(),
            from_user=SimpleNamespace(id=810, username="student"),
            message=SimpleNamespace(answer=AsyncMock()),
        )
        bot = AsyncMock()
        with patch(
            "tgbot.handlers.user.LessonCrud.course_ready",
            new_callable=AsyncMock,
            return_value=True,
        ), patch(
            "tgbot.handlers.user.payment_service.create_payment",
            new_callable=AsyncMock,
            return_value=("payment-810", "https://pay.example/810"),
        ), patch(
            "tgbot.handlers.user.payment_service.get_payment_amount",
            new_callable=AsyncMock,
            return_value=Decimal("100.00"),
        ), patch(
            "tgbot.handlers.user.payment_service.consume_price_change",
            return_value=True,
        ), patch(
            "tgbot.handlers.user.payment_service.start_payment_monitor"
        ):
            await pay_one_month(callback, bot)

        self.assertIn(
            "Акционная стоимость больше недоступна",
            bot.send_message.await_args.args[1],
        )
        self.assertIn("100.00 ₽", bot.send_message.await_args.args[1])

    async def test_all_six_lessons_publish_in_order_and_replacement_is_atomic(self):
        async with AsyncSessionLocal() as session:
            crud = LessonCrud(session)
            for number in range(1, 7):
                await crud.publish_lesson(
                    number,
                    [{"type": "text", "text": f"lesson-{number}"}],
                )
            self.assertTrue(await crud.course_ready())
            lessons = await crud.get_lessons()
            self.assertEqual([item.number for item in lessons], list(range(1, 7)))

            await crud.publish_lesson(
                3,
                [
                    {"type": "text", "text": "replacement one"},
                    {"type": "document", "file_id": "doc-id"},
                ],
            )
            updated = await crud.get_lesson(3)
            self.assertEqual(
                updated.materials,
                [
                    {"type": "text", "text": "replacement one"},
                    {"type": "document", "file_id": "doc-id"},
                ],
            )

    async def test_invalid_or_empty_lesson_does_not_replace_published_materials(self):
        async with AsyncSessionLocal() as session:
            crud = LessonCrud(session)
            await crud.publish_lesson(1, [{"type": "text", "text": "kept"}])
            with self.assertRaises(ValueError):
                await crud.publish_lesson(1, [])
            with self.assertRaises(ValueError):
                await crud.publish_lesson(7, [{"type": "text", "text": "bad"}])
            lesson = await crud.get_lesson(1)
            self.assertEqual(lesson.materials, [{"type": "text", "text": "kept"}])

    async def test_material_extraction_supports_text_photo_video_and_document(self):
        def message(**overrides):
            fields = {
                "text": None,
                "entities": [],
                "caption": None,
                "caption_entities": [],
                "photo": None,
                "video": None,
                "document": None,
            }
            fields.update(overrides)
            return SimpleNamespace(**fields)

        text = extract_material(message(text="formatted", entities=[]))
        photo = extract_material(
            message(photo=[SimpleNamespace(file_id="photo-id")], caption="caption")
        )
        video = extract_material(
            message(video=SimpleNamespace(file_id="video-id"), caption="clip")
        )
        document = extract_material(
            message(document=SimpleNamespace(file_id="document-id"))
        )

        self.assertEqual(text["type"], "text")
        self.assertEqual(photo["file_id"], "photo-id")
        self.assertEqual(video["type"], "video")
        self.assertEqual(document["file_id"], "document-id")

    async def test_old_save_and_cancel_buttons_are_rejected_for_new_upload(self):
        class State:
            async def get_state(self):
                return AdminLessonStates.waiting_materials.state

        for action in ("admin_save_lesson", "admin_cancel_upload"):
            callback = SimpleNamespace(
                data=f"{action}:1:old-session",
                answer=AsyncMock(),
            )
            result = await _matches_upload_session(
                callback,
                State(),
                {"lesson_number": 2, "upload_id": "new-session"},
            )
            self.assertIsNone(result)
            callback.answer.assert_awaited_once_with(
                "Эта кнопка устарела.", show_alert=True
            )

    async def test_service_commands_are_not_accepted_as_lesson_text(self):
        for command in ("/start", "/lessons", "/admin", "/cancel"):
            self.assertFalse(
                await _is_not_service_command(SimpleNamespace(text=command))
            )
        self.assertTrue(await _is_not_service_command(SimpleNamespace(text=None)))
        self.assertTrue(await _is_not_service_command(SimpleNamespace(text="lesson text")))

    async def test_manual_payment_confirmation_command_is_not_registered(self):
        from tgbot.handlers import admin as admin_handlers

        self.assertFalse(hasattr(admin_handlers, "confirm_legacy_payment"))
        bot = AsyncMock()
        await on_startup(bot, [123])
        admin_commands = bot.set_my_commands.await_args_list[1].args[0]
        self.assertNotIn("confirm_payment", [item.command for item in admin_commands])

    async def test_album_is_waited_out_and_materials_are_sorted_by_message_id(self):
        class FakeState:
            def __init__(self):
                self.data = {
                    "lesson_number": 1,
                    "upload_id": "upload-1",
                    "materials": [
                        {"type": "text", "text": "second", "_source_message_id": 12},
                        {"type": "text", "text": "first", "_source_message_id": 11},
                    ],
                    "media_group_last_seen": {"album-1": time.monotonic()},
                }
                self.current_state = AdminLessonStates.waiting_materials.state

            async def get_data(self):
                return self.data

            async def get_state(self):
                return self.current_state

            async def clear(self):
                self.current_state = None
                self.data = {}

        state = FakeState()
        callback = SimpleNamespace(
            from_user=SimpleNamespace(id=707),
            message=SimpleNamespace(
                answer=AsyncMock(),
                edit_reply_markup=AsyncMock(),
            ),
        )

        async def late_album_update():
            await asyncio.sleep(0.3)
            state.data["materials"].append(
                {"type": "text", "text": "third", "_source_message_id": 13}
            )
            state.data["media_group_last_seen"]["album-1"] = time.monotonic()

        with patch("tgbot.handlers.admin.ALBUM_QUIET_SECONDS", 0.5), \
            patch("tgbot.handlers.admin.ALBUM_MAX_WAIT_SECONDS", 3):
            await asyncio.gather(
                _save_upload_after_album_settles(
                    callback, state, 1, "upload-1"
                ),
                late_album_update(),
            )

        async with AsyncSessionLocal() as session:
            lesson = await LessonCrud(session).get_lesson(1)
            self.assertEqual(
                [item["text"] for item in lesson.materials],
                ["first", "second", "third"],
            )

        self.assertEqual(
            ordered_upload_materials(
                [
                    {"text": "b", "_source_message_id": 2},
                    {"text": "a", "_source_message_id": 1},
                ]
            ),
            [{"text": "a"}, {"text": "b"}],
        )

    async def test_album_timeout_keeps_upload_and_does_not_publish_partial_lesson(self):
        class FakeState:
            def __init__(self):
                self.data = {
                    "lesson_number": 1,
                    "upload_id": "upload-timeout",
                    "materials": [
                        {"type": "text", "text": "partial", "_source_message_id": 4}
                    ],
                    "media_group_last_seen": {"album": time.monotonic()},
                }
                self.current_state = AdminLessonStates.waiting_materials.state

            async def get_data(self):
                return self.data

            async def get_state(self):
                return self.current_state

            async def clear(self):
                self.current_state = None
                self.data = {}

        state = FakeState()
        callback = SimpleNamespace(
            from_user=SimpleNamespace(id=711),
            message=SimpleNamespace(
                answer=AsyncMock(),
                edit_reply_markup=AsyncMock(),
            ),
        )
        with patch("tgbot.handlers.admin.ALBUM_QUIET_SECONDS", 10), patch(
            "tgbot.handlers.admin.ALBUM_MAX_WAIT_SECONDS", 0.01
        ):
            await _save_upload_after_album_settles(
                callback, state, 1, "upload-timeout"
            )

        self.assertEqual(
            state.data["materials"],
            [{"type": "text", "text": "partial", "_source_message_id": 4}],
        )
        self.assertEqual(
            await state.get_state(), AdminLessonStates.waiting_materials.state
        )
        self.assertIn("обработка материалов ещё не завершена", callback.message.answer.await_args.args[0].lower())
        async with AsyncSessionLocal() as session:
            self.assertIsNone(await LessonCrud(session).get_lesson(1))

    async def test_upload_deduplicates_same_telegram_message_id(self):
        class FakeState:
            def __init__(self):
                self.data = {
                    "lesson_number": 1,
                    "upload_id": "upload-dedup",
                    "materials": [],
                    "media_group_last_seen": {},
                }

            async def get_state(self):
                return AdminLessonStates.waiting_materials.state

            async def get_data(self):
                return self.data

            async def update_data(self, **updates):
                self.data.update(updates)

        state = FakeState()
        message = SimpleNamespace(
            from_user=SimpleNamespace(id=712),
            message_id=44,
            media_group_id="album-44",
            text="one message",
            entities=[],
            caption=None,
            caption_entities=[],
            answer=AsyncMock(),
        )
        await upload_material(message, state)
        await upload_material(message, state)
        self.assertEqual(len(state.data["materials"]), 1)
        self.assertEqual(state.data["materials"][0]["_source_message_id"], 44)

    async def test_repeated_save_click_starts_only_one_background_task(self):
        class FakeState:
            data = {
                "lesson_number": 1,
                "upload_id": "upload-save-once",
                "materials": [{"type": "text", "text": "lesson"}],
            }

            async def get_data(self):
                return self.data

            async def get_state(self):
                return AdminLessonStates.waiting_materials.state

        state = FakeState()
        release = asyncio.Event()

        async def wait_for_release(*args):
            await release.wait()

        def callback():
            return SimpleNamespace(
                data="admin_save_lesson:1:upload-save-once",
                from_user=SimpleNamespace(id=713),
                answer=AsyncMock(),
                message=SimpleNamespace(
                    answer=AsyncMock(),
                    edit_reply_markup=AsyncMock(),
                ),
            )

        first, second = callback(), callback()
        with patch(
            "tgbot.handlers.admin._save_upload_after_album_settles",
            side_effect=wait_for_release,
        ):
            await save_lesson(first, state)
            task = upload_save_tasks["upload-save-once"]
            await save_lesson(second, state)
            self.assertTrue(second.answer.await_args.kwargs["show_alert"])
            self.assertIs(upload_save_tasks["upload-save-once"], task)
            release.set()
            await task
            await asyncio.sleep(0)

        self.assertNotIn("upload-save-once", upload_save_tasks)


if __name__ == "__main__":
    unittest.main()
