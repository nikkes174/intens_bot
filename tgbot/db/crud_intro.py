from sqlalchemy.dialects.sqlite import insert

from tgbot.db.models import CourseIntroModel


class IntroCrud:
    def __init__(self, session):
        self.session = session

    async def get_video(self):
        intro = await self.session.get(
            CourseIntroModel, 1
        )
        return intro.video_file_id if intro else None

    async def save_video(self, file_id: str):
        stmt = insert(CourseIntroModel).values(
            id=1,
            video_file_id=file_id,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=["id"],
            set_={"video_file_id": file_id},
        )
        await self.session.execute(stmt)
        await self.session.commit()
