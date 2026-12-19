from __future__ import annotations

from decimal import Decimal

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from tgbot.db.models import (
    CoursePaymentModel,
    LegacyPaymentReviewModel,
    UserModel,
)


ACTIVE_STATUSES = ("creating", "pending", "waiting_for_capture")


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
        attempt.payment_id = payment_id
        attempt.confirmation_url = confirmation_url
        attempt.status = status
        attempt.review_required = review_required

        result = await self.session.execute(
            select(UserModel).where(UserModel.user_id == attempt.user_id)
        )
        user = result.scalar_one_or_none()
        if user is None:
            from datetime import date

            user = UserModel(
                user_id=attempt.user_id,
                user_name=username,
                create_date=date.today(),
                payment_id=payment_id,
                payment_ok=False,
            )
            self.session.add(user)
        else:
            if user.payment_ok:
                raise ValueError("Course already purchased")
            if username:
                user.user_name = username
            user.payment_id = payment_id

        await self.session.commit()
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
        attempt.status = status
        if review_required is not None:
            attempt.review_required = review_required
        if commit:
            await self.session.commit()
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

    async def mark_review_notified(self, payment_id: str) -> None:
        attempt = await self.get_by_payment_id(payment_id)
        if attempt is not None:
            attempt.review_notified = True
            await self.session.commit()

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

    async def mark_legacy_admin_notified(self, payment_id: str) -> None:
        review = await self.get_legacy_review(payment_id)
        if review is not None:
            review.admin_notified = True
            await self.session.commit()

    async def create_legacy_confirmed_payment(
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
            status="succeeded",
            request_payload={},
        )
        self.session.add(attempt)
        await self.session.flush()
        return attempt
