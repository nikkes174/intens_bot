from datetime import date, datetime
from decimal import Decimal
from typing import Optional

from sqlalchemy import (
    Integer,
    BigInteger,
    String,
    Date,
    Boolean,
    JSON,
    CheckConstraint,
    DateTime,
    Index,
    Numeric,
    func,
    text,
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


class CoursePaymentModel(Base):
    __tablename__ = "course_payments"
    __table_args__ = (
        Index(
            "uq_course_payments_one_active_per_user",
            "user_id",
            unique=True,
            sqlite_where=text(
                "status IN ('creating', 'pending', 'waiting_for_capture') "
                "OR review_required = 1"
            ),
            postgresql_where=text(
                "status IN ('creating', 'pending', 'waiting_for_capture') "
                "OR review_required IS TRUE"
            ),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    payment_id: Mapped[Optional[str]] = mapped_column(
        String(64), unique=True, nullable=True
    )
    idempotency_key: Mapped[str] = mapped_column(
        String(64), unique=True, nullable=False
    )
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    currency: Mapped[str] = mapped_column(
        String(3), nullable=False, default="RUB"
    )
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="creating"
    )
    confirmation_url: Mapped[Optional[str]] = mapped_column(
        String(2048), nullable=True
    )
    request_payload: Mapped[dict] = mapped_column(
        JSON, nullable=False, default=dict
    )
    review_required: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    review_notified: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )


class CoursePromotionStateModel(Base):
    """Persistent singleton used to serialize promotional-slot allocation."""

    __tablename__ = "course_promotion_state"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)


class CoursePromotionReservationModel(Base):
    """A promotional slot reserved by one course payment attempt."""

    __tablename__ = "course_promotion_reservations"
    __table_args__ = (
        Index(
            "uq_course_promotion_reservations_attempt",
            "payment_attempt_id",
            unique=True,
        ),
        Index(
            "ix_course_promotion_reservations_active",
            "status",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    payment_attempt_id: Mapped[int] = mapped_column(Integer, nullable=False)
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="reserved"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )


class LegacyPaymentReviewModel(Base):
    """Review queue for legacy payments that have no saved expected amount."""

    __tablename__ = "legacy_payment_reviews"

    payment_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    observed_amount: Mapped[Optional[Decimal]] = mapped_column(
        Numeric(12, 2), nullable=True
    )
    currency: Mapped[Optional[str]] = mapped_column(String(3), nullable=True)
    expected_amount: Mapped[Optional[Decimal]] = mapped_column(
        Numeric(12, 2), nullable=True
    )
    admin_notified: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )


class CourseIntroModel(Base):
    __tablename__ = "course_intro"

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True
    )
    video_file_id: Mapped[str] = mapped_column(
        String, nullable=False
    )
