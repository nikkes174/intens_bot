from datetime import date
from typing import Optional

from sqlalchemy import select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from tgbot.db.models import CoursePaymentModel, LessonDeliveryModel, UserModel


class UserCrud:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def add_user(
        self,
        user_id: int,
        user_name: Optional[str] = None,
        create_date: Optional[date] = None,
    ):
        user = UserModel(
            user_id=user_id,
            user_name=user_name,
            create_date=create_date,
            payment_ok=False,
        )

        self.session.add(user)
        await self.session.commit()
        await self.session.refresh(user)
        return user

    async def get_users_list(self):
        result = await self.session.execute(select(UserModel))
        return result.scalars().all()

    async def get_user(self, user_id: int):
        result = await self.session.execute(
            select(UserModel).where(UserModel.user_id == user_id)
        )
        return result.scalar_one_or_none()

    async def set_payment_pending(
        self,
        user_id: int,
        user_name: Optional[str],
        payment_id: str,
        *,
        commit: bool = True,
    ) -> UserModel:
        user = await self.get_user(user_id)
        if user is not None and user.payment_ok:
            raise ValueError("Course already purchased")
        if user is None:
            user = UserModel(
                user_id=user_id,
                user_name=user_name,
                create_date=date.today(),
                payment_ok=False,
            )
            self.session.add(user)
        elif user_name:
            user.user_name = user_name

        user.payment_id = payment_id
        user.payment_ok = False
        if commit:
            await self.session.commit()
            await self.session.refresh(user)
        return user

    async def mark_payment_succeeded(
        self,
        user_id: int,
        payment_id: str,
        *,
        commit: bool = True,
        provider_confirmed: bool = False,
    ) -> bool:
        attempt_result = await self.session.execute(
            select(CoursePaymentModel).where(
                CoursePaymentModel.payment_id == payment_id
            )
        )
        attempt = attempt_result.scalar_one_or_none()
        previous_status = None
        previous_review_required = None
        if attempt is not None:
            if (
                attempt.user_id != user_id
                or attempt.status in ("succeeded", "canceled")
            ):
                return False
            if not provider_confirmed and (
                attempt.review_required
                or attempt.status
                not in ("creating", "pending", "waiting_for_capture")
            ):
                return False

            previous_status = attempt.status
            previous_review_required = attempt.review_required
            payment_result = await self.session.execute(
                update(CoursePaymentModel)
                .where(
                    CoursePaymentModel.id == attempt.id,
                    CoursePaymentModel.payment_id == payment_id,
                    CoursePaymentModel.status.not_in(("succeeded", "canceled")),
                )
                .values(status="succeeded", review_required=False)
            )
            if payment_result.rowcount != 1:
                return False

        result = await self.session.execute(
            update(UserModel)
            .where(
                UserModel.user_id == user_id,
                UserModel.payment_id == payment_id,
                UserModel.payment_ok.is_(False),
            )
            .values(payment_ok=True)
        )
        newly_paid = result.rowcount == 1
        if not newly_paid:
            if attempt is not None:
                await self.session.execute(
                    update(CoursePaymentModel)
                    .where(
                        CoursePaymentModel.id == attempt.id,
                        CoursePaymentModel.status == "succeeded",
                    )
                    .values(
                        status=previous_status,
                        review_required=previous_review_required,
                    )
                )
            return False

        await self.session.execute(
            update(LessonDeliveryModel)
            .where(
                LessonDeliveryModel.user_id == user_id,
                LessonDeliveryModel.lesson_number == 1,
                LessonDeliveryModel.finished.is_(False),
            )
            .values(auto_pending=True)
        )
        await self.session.execute(
            sqlite_insert(LessonDeliveryModel)
            .values(
                user_id=user_id,
                lesson_number=1,
                materials=[],
                next_item=0,
                finished=False,
                auto_pending=True,
            )
            .on_conflict_do_nothing(
                index_elements=["user_id", "lesson_number"]
            )
        )

        if commit:
            await self.session.commit()
        return True

    async def clear_canceled_payment(
        self,
        user_id: int,
        payment_id: str,
        *,
        commit: bool = True,
    ) -> bool:
        user = await self.get_user(user_id)
        if user is None or user.payment_ok or user.payment_id != payment_id:
            return False
        user.payment_id = None
        if commit:
            await self.session.commit()
        return True

    async def has_successful_payment(self, user_id: int) -> bool:
        user = await self.get_user(user_id)
        return bool(user and user.payment_ok)
