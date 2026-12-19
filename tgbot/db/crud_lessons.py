from sqlalchemy import select

from tgbot.db.models import LessonModel, LessonDeliveryModel


def _repair_identity(material: dict):
    if material.get("type") not in {
        "document",
        "video",
        "photo",
        "audio",
        "voice",
        "animation",
        "video_note",
    }:
        return None
    caption = material.get("caption")
    if not isinstance(caption, str) or not caption.strip():
        return None
    return (
        material.get("type"),
        caption,
        material.get("caption_entities") or [],
    )


def _has_unique_replacement(
    snapshot_material: dict,
    published_materials: list,
    snapshot_materials: list | None = None,
) -> bool:
    identity = _repair_identity(snapshot_material)
    if identity is None or snapshot_materials is None:
        return False
    source_matches = [
        item
        for item in snapshot_materials
        if _repair_identity(item) == identity
    ]
    if len(source_matches) != 1:
        return False
    candidates = [
        item
        for item in published_materials
        if _repair_identity(item) == identity
    ]
    return (
        len(candidates) == 1
        and candidates[0].get("file_id")
        and candidates[0].get("file_id") != snapshot_material.get("file_id")
    )


class LessonCrud:
    def __init__(self, session):
        self.session = session

    async def get_lesson(self, number: int):
        return await self.session.get(LessonModel, number)

    async def get_lessons(self):
        result = await self.session.execute(
            select(LessonModel).order_by(LessonModel.number)
        )
        return result.scalars().all()

    async def publish_lesson(self, number: int, materials: list):
        if number not in range(1, 7):
            raise ValueError("Invalid lesson number")
        if not materials:
            raise ValueError("Lesson is empty")

        lesson = await self.get_lesson(number)
        if lesson is None:
            lesson = LessonModel(number=number)
            self.session.add(lesson)

        lesson.materials = list(materials)
        lesson.is_published = True

        deliveries = await self.session.execute(
            select(LessonDeliveryModel).where(
                LessonDeliveryModel.lesson_number == number,
                LessonDeliveryModel.finished.is_(False),
            )
        )
        for delivery in deliveries.scalars():
            if delivery.next_item >= len(delivery.materials):
                continue
            failed_material = delivery.materials[delivery.next_item]
            if failed_material.get("_needs_repair") and _has_unique_replacement(
                failed_material,
                lesson.materials,
                delivery.materials,
            ):
                updated_materials = [dict(item) for item in delivery.materials]
                updated_materials[delivery.next_item].pop(
                    "_repair_unmatched", None
                )
                delivery.materials = updated_materials
                delivery.auto_pending = True

        await self.session.commit()
        return lesson

    async def course_ready(self) -> bool:
        lessons = await self.get_lessons()
        ready = {
            lesson.number
            for lesson in lessons
            if lesson.is_published and lesson.materials
        }
        return ready == set(range(1, 7))

    async def get_delivery(self, user_id: int, lesson_number: int):
        return await self.session.get(
            LessonDeliveryModel, (user_id, lesson_number)
        )

    async def get_latest_delivery(self, user_id: int):
        result = await self.session.execute(
            select(LessonDeliveryModel)
            .where(LessonDeliveryModel.user_id == user_id)
            .order_by(LessonDeliveryModel.lesson_number.desc())
            .limit(1)
        )
        return result.scalar_one_or_none()
