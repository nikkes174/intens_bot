from __future__ import annotations

from decimal import Decimal

from datetime import date

from sqlalchemy import func, or_, select, text, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from tgbot.db.models import (
    CoursePaymentModel,
    CoursePromotionReservationModel,
    CoursePromotionStateModel,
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

    async def _lock_promotion_state(self) -> None:
        """Serialize promotional allocation for both supported databases."""

        bind = self.session.get_bind()
        if bind.dialect.name == "sqlite" and not self.session.in_transaction():
            # SQLite's default deferred transaction allows two readers to see
            # the same free slot count. IMMEDIATE makes the whole decision and
            # insert one serialized write transaction.
            await self.session.execute(text("BEGIN IMMEDIATE"))

        state = await self.session.get(
            CoursePromotionStateModel,
            1,
            with_for_update=bind.dialect.name != "sqlite",
        )
        if state is None:
            self.session.add(CoursePromotionStateModel(id=1))
            await self.session.flush()

    async def _promotion_usage(self, admin_ids: set[int]) -> tuple[int, int]:
        successful_query = select(func.count(UserModel.id)).where(
            UserModel.payment_ok.is_(True)
        )
        reserved_query = select(
            func.count(CoursePromotionReservationModel.id)
        ).where(CoursePromotionReservationModel.status == "reserved")
        if admin_ids:
            successful_query = successful_query.where(
                UserModel.user_id.not_in(admin_ids)
            )
            reserved_query = reserved_query.where(
                CoursePromotionReservationModel.user_id.not_in(admin_ids)
            )
        successful = int((await self.session.execute(successful_query)).scalar() or 0)
        reserved = int((await self.session.execute(reserved_query)).scalar() or 0)
        return successful, reserved

    async def can_reserve_promotion(self, admin_ids: set[int]) -> bool:
        successful, reserved = await self._promotion_usage(admin_ids)
        return successful + reserved < 3

    async def create_course_payment_attempt(
        self,
        user_id: int,
        standard_amount: Decimal,
        promotional_amount: Decimal | None,
        idempotency_key: str,
        standard_payload: dict,
        promotional_payload: dict | None,
        admin_ids: set[int],
    ) -> CoursePaymentModel:
        """Create a payment and, when eligible, its promo reservation atomically."""

        is_admin = user_id in admin_ids
        use_promotion = False
        if promotional_amount is not None and promotional_payload is not None and not is_admin:
            await self._lock_promotion_state()
            use_promotion = await self.can_reserve_promotion(admin_ids)

        amount = promotional_amount if use_promotion else standard_amount
        payload = promotional_payload if use_promotion else standard_payload
        attempt = CoursePaymentModel(
            user_id=user_id,
            amount=amount,
            currency="RUB",
            status="creating",
            idempotency_key=idempotency_key,
            request_payload=payload,
        )
        self.session.add(attempt)
        await self.session.flush()
        if use_promotion:
            self.session.add(
                CoursePromotionReservationModel(
                    payment_attempt_id=attempt.id,
                    user_id=user_id,
                    status="reserved",
                )
            )
        await self.session.commit()
        await self.session.refresh(attempt)
        return attempt

    async def get_promotion_reservation(self, attempt_id: int):
        result = await self.session.execute(
            select(CoursePromotionReservationModel).where(
                CoursePromotionReservationModel.payment_attempt_id == attempt_id
            )
        )
        return result.scalar_one_or_none()

    async def update_promotion_reservation(
        self,
        attempt_id: int,
        status: str,
        *,
        commit: bool = True,
    ) -> None:
        await self.session.execute(
            update(CoursePromotionReservationModel)
            .where(
                CoursePromotionReservationModel.payment_attempt_id == attempt_id,
                CoursePromotionReservationModel.status == "reserved",
            )
            .values(status=status)
        )
        if commit:
            await self.session.commit()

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

    async def cancel_payment(
        self,
        payment_id: str,
        *,
        commit: bool = True,
    ) -> tuple[CoursePaymentModel | None, bool]:
        """Cancel an attempt and report whether cancellation is confirmed.

        The regular status updater intentionally keeps returning an attempt
        when a terminal row was not changed for compatibility with existing
        reconciliation code. Cancellation needs stricter semantics: a
        promotional reservation may be released only after the payment is
        known to be canceled, never after a stale canceled notification for a
        succeeded payment.
        """

        attempt = await self.get_by_payment_id(payment_id)
        if attempt is None:
            return None, False
        if attempt.status == "canceled":
            if commit:
                await self.session.commit()
            return attempt, True
        if attempt.status in TERMINAL_STATUSES:
            if commit:
                await self.session.commit()
            return attempt, False

        result = await self.session.execute(
            update(CoursePaymentModel)
            .where(
                CoursePaymentModel.id == attempt.id,
                CoursePaymentModel.status.not_in(TERMINAL_STATUSES),
            )
            .values(status="canceled", review_required=False)
        )
        canceled = result.rowcount == 1
        if commit:
            await self.session.commit()
        await self.session.refresh(attempt)
        return attempt, canceled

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
