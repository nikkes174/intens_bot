from sqlalchemy import select

from tgbot.db.models import LessonModel, LessonDeliveryModel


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
            if failed_material.get("_needs_repair"):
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
