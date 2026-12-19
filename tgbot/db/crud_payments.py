from __future__ import annotations

from decimal import Decimal

from datetime import date

from sqlalchemy import or_, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from tgbot.db.models import (
    CoursePaymentModel,
    LegacyPaymentReviewModel,
    UserModel,
)

ACTIVE_STATUSES = ("creating", "pending", "waiting_for_capture")
TERMINAL_STATUSES = ("succeeded", "canceled")


class PaymentCrud:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def get_by_payment_id(self, payment_id: str):
        result = await self.session.execute(
            select(CoursePaymentModel).where(
                CoursePaymentModel.payment_id == payment_id
            )
        )
        return result.scalar_one_or_none()

    async def get_by_idempotency_key(self, idempotency_key: str):
        result = await self.session.execute(
            select(CoursePaymentModel).where(
                CoursePaymentModel.idempotency_key == idempotency_key
            )
        )
        return result.scalar_one_or_none()

    async def get_by_id(self, attempt_id: int):
        return await self.session.get(CoursePaymentModel, attempt_id)

    async def get_active_payment(self, user_id: int):
        result = await self.session.execute(
            select(CoursePaymentModel)
            .where(
                CoursePaymentModel.user_id == user_id,
                or_(
                    CoursePaymentModel.status.in_(ACTIVE_STATUSES),
                    CoursePaymentModel.review_required.is_(True),
                ),
            )
            .order_by(CoursePaymentModel.id.desc())
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def create_payment_attempt(
        self,
        user_id: int,
        amount: Decimal,
        idempotency_key: str,
        request_payload: dict,
    ) -> CoursePaymentModel:
        attempt = CoursePaymentModel(
            user_id=user_id,
            amount=amount,
            currency="RUB",
            status="creating",
            idempotency_key=idempotency_key,
            request_payload=request_payload,
        )
        self.session.add(attempt)
        await self.session.commit()
        await self.session.refresh(attempt)
        return attempt

    async def bind_provider_payment(
        self,
        attempt_id: int,
        payment_id: str,
        confirmation_url: str | None,
        status: str,
        username: str | None = None,
        review_required: bool = False,
    ) -> CoursePaymentModel:
        attempt = await self.session.get(CoursePaymentModel, attempt_id)
        if attempt is None:
            raise ValueError("Payment attempt was not found")

        result = await self.session.execute(
            update(CoursePaymentModel)
            .where(
                CoursePaymentModel.id == attempt_id,
                CoursePaymentModel.status.not_in(("succeeded", "canceled")),
                or_(
                    CoursePaymentModel.payment_id.is_(None),
                    CoursePaymentModel.payment_id == payment_id,
                ),
            )
            .values(
                payment_id=payment_id,
                confirmation_url=confirmation_url,
                status=status,
                review_required=review_required,
            )
        )
        if result.rowcount != 1:
            await self.session.rollback()
            raise ValueError("Payment attempt is no longer current")

        if attempt.payment_id not in (None, payment_id):
            await self.session.rollback()
            raise ValueError("Payment attempt is already bound")

        user_result = await self.session.execute(
            update(UserModel)
            .where(
                UserModel.user_id == attempt.user_id,
                UserModel.payment_ok.is_(False),
                or_(UserModel.payment_id.is_(None), UserModel.payment_id == payment_id),
            )
            .values(
                payment_id=payment_id,
                **({"user_name": username} if username else {}),
            )
        )
        if user_result.rowcount == 0:
            existing_user_result = await self.session.execute(
                select(UserModel).where(UserModel.user_id == attempt.user_id)
            )
            if existing_user_result.scalar_one_or_none() is not None:
                await self.session.rollback()
                raise ValueError("A newer payment is already current for this user")
            await self.session.execute(
                sqlite_insert(UserModel)
                .values(
                    user_id=attempt.user_id,
                    user_name=username,
                    create_date=date.today(),
                    payment_id=payment_id,
                    payment_ok=False,
                )
                .on_conflict_do_nothing(index_elements=["user_id"])
            )
            retry_result = await self.session.execute(
                update(UserModel)
                .where(
                    UserModel.user_id == attempt.user_id,
                    UserModel.payment_ok.is_(False),
                    or_(UserModel.payment_id.is_(None), UserModel.payment_id == payment_id),
                )
                .values(payment_id=payment_id)
            )
            if retry_result.rowcount != 1:
                await self.session.rollback()
                raise ValueError("A newer payment is already current for this user")

        await self.session.commit()
        attempt = await self.session.get(CoursePaymentModel, attempt_id)
        await self.session.refresh(attempt)
        return attempt

    async def update_status(
        self,
        payment_id: str,
        status: str,
        *,
        review_required: bool | None = None,
        commit: bool = True,
    ) -> CoursePaymentModel | None:
        attempt = await self.get_by_payment_id(payment_id)
        if attempt is None:
            return None

        values = {"status": status}
        if review_required is not None:
            values["review_required"] = review_required

        await self.session.execute(
            update(CoursePaymentModel)
            .where(
                CoursePaymentModel.id == attempt.id,
                CoursePaymentModel.status.not_in(TERMINAL_STATUSES),
            )
            .values(**values)
        )
        if commit:
            await self.session.commit()
        await self.session.refresh(attempt)
        return attempt

    async def get_pending_payments(self):
        result = await self.session.execute(
            select(CoursePaymentModel)
            .where(
                CoursePaymentModel.status.in_(ACTIVE_STATUSES),
                CoursePaymentModel.review_required.is_(False),
            )
            .order_by(CoursePaymentModel.id)
        )
        return result.scalars().all()

    async def get_attempts_missing_admin_notice(self):
        result = await self.session.execute(
            select(CoursePaymentModel)
            .where(
                CoursePaymentModel.review_required.is_(True),
                CoursePaymentModel.review_notified.is_(False),
            )
            .order_by(CoursePaymentModel.id)
        )
        return result.scalars().all()

    async def get_attempts_to_reconcile(self):
        result = await self.session.execute(
            select(CoursePaymentModel)
            .where(
                CoursePaymentModel.review_required.is_(True),
                CoursePaymentModel.payment_id.is_not(None),
                CoursePaymentModel.status.in_(
                    ("amount_mismatch", "unknown_status")
                ),
            )
            .order_by(CoursePaymentModel.id)
        )
        return result.scalars().all()

    async def get_legacy_reviews_missing_admin_notice(self):
        result = await self.session.execute(
            select(LegacyPaymentReviewModel)
            .where(LegacyPaymentReviewModel.admin_notified.is_(False))
            .order_by(LegacyPaymentReviewModel.created_at)
        )
        return result.scalars().all()

    async def record_legacy_review(
        self,
        user_id: int,
        payment_id: str,
        status: str,
        observed_amount: Decimal | None,
        currency: str | None,
    ) -> LegacyPaymentReviewModel:
        review = await self.session.get(LegacyPaymentReviewModel, payment_id)
        if review is None:
            review = LegacyPaymentReviewModel(
                payment_id=payment_id,
                user_id=user_id,
                status=status,
                observed_amount=observed_amount,
                currency=currency,
                admin_notified=False,
            )
            self.session.add(review)
        else:
            review.status = status
            review.observed_amount = observed_amount
            review.currency = currency
        await self.session.commit()
        return review

    async def get_legacy_review(self, payment_id: str):
        return await self.session.get(LegacyPaymentReviewModel, payment_id)

    async def create_legacy_historical_payment(
        self,
        user_id: int,
        payment_id: str,
        expected_amount: Decimal,
        idempotency_key: str,
    ) -> CoursePaymentModel:
        attempt = CoursePaymentModel(
            user_id=user_id,
            payment_id=payment_id,
            idempotency_key=idempotency_key,
            amount=expected_amount,
            currency="RUB",
            status="pending",
            request_payload={},
        )
        self.session.add(attempt)
        await self.session.flush()
        return attempt
