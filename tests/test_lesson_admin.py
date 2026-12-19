import os
os.environ.setdefault("DB", "sqlite+aiosqlite:///:memory:")

import unittest
from types import SimpleNamespace

from tgbot.config import Config, Miscellaneous, TgBot
from tgbot.db.crud_lessons import LessonCrud
from tgbot.db.db import AsyncSessionLocal, init_db
from tgbot.db.models import LessonDeliveryModel, LessonModel, UserModel
from tgbot.filters.admin import AdminFilter
from tgbot.services.lesson_materials import extract_material


async def clear_database():
    await init_db()
    async with AsyncSessionLocal() as session:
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


if __name__ == "__main__":
    unittest.main()
