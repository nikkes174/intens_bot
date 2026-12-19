from collections.abc import AsyncGenerator

from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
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
        LegacyPaymentReviewModel,
        CourseIntroModel,
    )

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
