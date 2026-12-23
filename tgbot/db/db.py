from collections.abc import AsyncGenerator

from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy import delete, exists, insert, select
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import DeclarativeBase

from config import DB_URL

engine = create_async_engine(DB_URL, future=True, echo=False)

AsyncSessionLocal = async_sessionmaker(
    engine,
    autoflush=False,
    expire_on_commit=False,
)


class Base(DeclarativeBase):
    pass


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async with AsyncSessionLocal() as session:
        yield session


async def init_db():
    from tgbot.db.models import (
        UserModel,
        LessonModel,
        LessonDeliveryModel,
        CoursePaymentModel,
        CoursePromotionReservationModel,
        CoursePromotionStateModel,
        LegacyPaymentReviewModel,
        CourseIntroModel,
    )

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        state_insert = insert(CoursePromotionStateModel).values(id=1)
        if conn.dialect.name == "sqlite":
            state_insert = sqlite_insert(
                CoursePromotionStateModel
            ).values(id=1).on_conflict_do_nothing(index_elements=["id"])
        elif conn.dialect.name == "postgresql":
            state_insert = postgresql_insert(
                CoursePromotionStateModel
            ).values(id=1).on_conflict_do_nothing(index_elements=["id"])
        await conn.execute(state_insert)
        await conn.execute(
            delete(CoursePromotionReservationModel).where(
                ~exists(
                    select(CoursePaymentModel.id).where(
                        CoursePaymentModel.id
                        == CoursePromotionReservationModel.payment_attempt_id
                    )
                )
            )
        )
