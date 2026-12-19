from datetime import date
from typing import Optional

from sqlalchemy import (
    Integer,
    BigInteger,
    String,
    Date,
    Boolean,
    JSON,
    CheckConstraint,
)
from sqlalchemy.ext.mutable import MutableList
from sqlalchemy.orm import Mapped, mapped_column

from tgbot.db.db import Base


class UserModel(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    user_id: Mapped[int] = mapped_column(BigInteger, unique=True, nullable=False)
    user_name: Mapped[Optional[str]] = mapped_column(String(255))

    payment_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    payment_ok: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    create_date: Mapped[Optional[date]] = mapped_column(Date)


class LessonModel(Base):
    __tablename__ = "lessons"
    __table_args__ = (
        CheckConstraint(
            "number >= 1 AND number <= 6",
            name="check_lesson_number",
        ),
    )

    number: Mapped[int] = mapped_column(Integer, primary_key=True)
    materials: Mapped[list] = mapped_column(
        MutableList.as_mutable(JSON), nullable=False, default=list
    )
    is_published: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )


class LessonDeliveryModel(Base):
    __tablename__ = "lesson_deliveries"

    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    lesson_number: Mapped[int] = mapped_column(Integer, primary_key=True)
    materials: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    next_item: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    finished: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    auto_pending: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
