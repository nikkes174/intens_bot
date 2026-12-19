import asyncio
import logging
import os
from collections import defaultdict
from typing import Optional

from aiogram import Bot
from dotenv import load_dotenv
from sqlalchemy import select
from yookassa import Configuration, Payment

from config import PAYMENT_AMOUNT
from tgbot.db.crud_users import UserCrud
from tgbot.db.db import AsyncSessionLocal
from tgbot.db.models import LessonDeliveryModel, UserModel
from tgbot.services.lessons import send_lesson


load_dotenv()


class CourseAlreadyPurchased(Exception):
    """Raised when the user already has a successful course payment."""


class PaymentService:
    def __init__(self) -> None:
        self.shop_id = os.getenv("YOOKASSA_SHOP_ID")
        self.secret_key = os.getenv("YOOKASSA_SECRET_KEY")
        self.return_url = os.getenv("YOOKASSA_RETURN_URL")
        self.amount = PAYMENT_AMOUNT
        self._tasks: dict[str, asyncio.Task] = {}
        self._payment_locks = defaultdict(asyncio.Lock)

    def _configure_yookassa(self) -> None:
        if not self.shop_id or not self.secret_key:
            raise RuntimeError("YooKassa credentials are not configured")
        Configuration.account_id = self.shop_id
        Configuration.secret_key = self.secret_key

    async def create_payment(
        self, user_id: int, username: Optional[str]
    ) -> tuple[str, Optional[str]]:
        async with self._payment_locks[user_id]:
            async with AsyncSessionLocal() as session:
                users = UserCrud(session)
                user = await users.get_user(user_id)
                if user and user.payment_ok:
                    raise CourseAlreadyPurchased
                old_payment_id = user.payment_id if user else None

            if old_payment_id:
                self._configure_yookassa()
                payment = await asyncio.to_thread(Payment.find_one, old_payment_id)
                if payment.status == "pending":
                    confirmation = getattr(payment, "confirmation", None)
                    payment_url = (
                        getattr(confirmation, "confirmation_url", None)
                        if confirmation
                        else None
                    )
                    return old_payment_id, payment_url

                if payment.status == "succeeded":
                    if not self._is_valid_succeeded_payment(
                        payment, old_payment_id, user_id
                    ):
                        raise RuntimeError("Existing payment could not be verified")
                    async with AsyncSessionLocal() as session:
                        await UserCrud(session).mark_payment_succeeded(
                            user_id, old_payment_id
                        )
                    raise CourseAlreadyPurchased

                if payment.status == "canceled":
                    async with AsyncSessionLocal() as session:
                        await UserCrud(session).clear_canceled_payment(
                            user_id, old_payment_id
                        )

            self._configure_yookassa()
            payload = {
                "amount": {"value": self.amount, "currency": "RUB"},
                "confirmation": {
                    "type": "redirect",
                    "return_url": self.return_url or "https://t.me/",
                },
                "capture": True,
                "description": "Доступ к обучающему курсу из 6 уроков",
                "metadata": {"user_id": str(user_id)},
            }
            payment = await asyncio.to_thread(Payment.create, payload)
            async with AsyncSessionLocal() as session:
                await UserCrud(session).set_payment_pending(
                    user_id, username, payment.id
                )
            confirmation = getattr(payment, "confirmation", None)
            return payment.id, getattr(confirmation, "confirmation_url", None)

    @staticmethod
    def _is_valid_succeeded_payment(payment, payment_id: str, user_id: int) -> bool:
        metadata = getattr(payment, "metadata", None) or {}
        amount = getattr(payment, "amount", None)
        return bool(
            getattr(payment, "status", None) == "succeeded"
            and getattr(payment, "paid", None) is True
            and str(getattr(payment, "id", "")) == str(payment_id)
            and str(metadata.get("user_id")) == str(user_id)
            and getattr(amount, "currency", None) == "RUB"
        )

    def start_payment_monitor(self, payment_id: str, user_id: int, bot: Bot) -> None:
        existing = self._tasks.get(payment_id)
        if existing is not None and not existing.done():
            return

        task = asyncio.create_task(
            self._wait_for_payment(payment_id, user_id, bot),
            name=f"payment-monitor-{payment_id}",
        )
        self._tasks[payment_id] = task

        def remove_finished(finished_task: asyncio.Task) -> None:
            if self._tasks.get(payment_id) is finished_task:
                self._tasks.pop(payment_id, None)

        task.add_done_callback(remove_finished)

    async def _wait_for_payment(
        self, payment_id: str, user_id: int, bot: Bot
    ) -> None:
        for _ in range(120):
            try:
                self._configure_yookassa()
                payment = await asyncio.to_thread(Payment.find_one, payment_id)
            except Exception:
                logging.exception("Failed to check YooKassa payment %s", payment_id)
                await asyncio.sleep(15)
                continue

            if payment.status == "succeeded":
                if not self._is_valid_succeeded_payment(
                    payment, payment_id, user_id
                ):
                    logging.error("YooKassa payment verification failed: %s", payment_id)
                    return

                async with AsyncSessionLocal() as session:
                    saved = await UserCrud(session).mark_payment_succeeded(
                        user_id, payment_id
                    )

                if saved:
                    try:
                        await bot.send_message(
                            user_id,
                            "✅ Оплата успешно подтверждена!\n\n"
                            "Добро пожаловать на курс.",
                        )
                    except Exception:
                        logging.exception("Failed to send payment confirmation")

                    try:
                        await send_lesson(bot, user_id, 1)
                    except Exception:
                        logging.exception("Failed to deliver first lesson")
                return

            if payment.status == "canceled":
                return
            await asyncio.sleep(15)

    async def recover_pending_payments(self, bot: Bot) -> None:
        async with AsyncSessionLocal() as session:
            result = await session.execute(
                select(UserModel).where(
                    UserModel.payment_ok.is_(False),
                    UserModel.payment_id.is_not(None),
                )
            )
            pending = [
                (item.payment_id, item.user_id)
                for item in result.scalars()
            ]

        for payment_id, user_id in pending:
            self.start_payment_monitor(payment_id, user_id, bot)

    async def recovery_loop(self, bot: Bot) -> None:
        while True:
            try:
                async with AsyncSessionLocal() as session:
                    result = await session.execute(
                        select(LessonDeliveryModel).where(
                            LessonDeliveryModel.auto_pending.is_(True),
                            LessonDeliveryModel.finished.is_(False),
                        )
                    )
                    pending_deliveries = [
                        (item.user_id, item.lesson_number)
                        for item in result.scalars()
                    ]

                for user_id, number in pending_deliveries:
                    try:
                        await send_lesson(bot, user_id, number)
                    except Exception:
                        logging.exception("Lesson delivery recovery failed")
            except Exception:
                logging.exception("Course recovery loop failed")

            await asyncio.sleep(60)


payment_service = PaymentService()
