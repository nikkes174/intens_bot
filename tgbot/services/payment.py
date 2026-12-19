from __future__ import annotations

import asyncio
import logging
import os
import uuid
from collections import defaultdict
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Optional

from aiogram import Bot
from dotenv import load_dotenv
from sqlalchemy import select
from yookassa import Configuration, Payment

from config import PAYMENT_AMOUNT
from tgbot.db.crud_payments import PaymentCrud
from tgbot.db.crud_users import UserCrud
from tgbot.db.db import AsyncSessionLocal
from tgbot.db.models import (
    CoursePaymentModel,
    LegacyPaymentReviewModel,
    LessonDeliveryModel,
    UserModel,
)
from tgbot.services.delivery_errors import handle_delivery_error, notify_admins
from tgbot.services.lessons import send_lesson


load_dotenv()

ACTIVE_PROVIDER_STATUSES = ("pending", "waiting_for_capture")
CREATING_STATUSES = ("creating",)
IDEMPOTENCY_KEY_TTL = timedelta(hours=23)
PAYMENT_CHECK_INTERVAL = 15


class CourseAlreadyPurchased(Exception):
    """Raised when the user already has a successful course payment."""


class PaymentNeedsReview(RuntimeError):
    """Raised when an old or ambiguous payment needs an admin decision."""


class _CanceledPayment(Exception):
    """Internal signal that a canceled attempt may be replaced safely."""


class PaymentService:
    def __init__(self) -> None:
        self.shop_id = os.getenv("YOOKASSA_SHOP_ID")
        self.secret_key = os.getenv("YOOKASSA_SECRET_KEY")
        self.return_url = os.getenv("YOOKASSA_RETURN_URL")
        self.amount = PAYMENT_AMOUNT
        self._tasks: dict[str, asyncio.Task] = {}
        self._payment_locks = defaultdict(asyncio.Lock)
        self._notification_locks = defaultdict(asyncio.Lock)
        self._delivery_retry_state: dict[tuple[int, int, int], tuple[int, datetime]] = {}
        self._active_bot: Bot | None = None

    def _configure_yookassa(self) -> None:
        if not self.shop_id or not self.secret_key:
            raise RuntimeError("YooKassa credentials are not configured")
        Configuration.account_id = self.shop_id
        Configuration.secret_key = self.secret_key

    @staticmethod
    def _parse_amount(value: object) -> Decimal:
        try:
            raw_amount = Decimal(str(value))
            amount = raw_amount.quantize(Decimal("0.01"))
        except (InvalidOperation, ValueError, TypeError) as error:
            raise ValueError("PAYMENT_AMOUNT must be a valid decimal amount") from error
        if not amount.is_finite() or amount <= 0 or amount != raw_amount:
            raise ValueError(
                "PAYMENT_AMOUNT must be positive and have at most two decimal places"
            )
        return amount

    def _new_payload(self, user_id: int, amount: Decimal) -> dict:
        return {
            "amount": {"value": f"{amount:.2f}", "currency": "RUB"},
            "confirmation": {
                "type": "redirect",
                "return_url": self.return_url or "https://t.me/",
            },
            "capture": True,
            "description": "Доступ к обучающему курсу из 6 уроков",
            "metadata": {"user_id": str(user_id)},
        }

    @staticmethod
    def _attempt_expired(attempt: CoursePaymentModel) -> bool:
        created_at = attempt.created_at
        if created_at is None:
            return True
        if created_at.tzinfo is not None:
            created_at = created_at.replace(tzinfo=None)
        return datetime.utcnow() - created_at >= IDEMPOTENCY_KEY_TTL

    async def create_payment(
        self,
        user_id: int,
        username: Optional[str],
        bot: Bot | None = None,
    ) -> tuple[str, Optional[str]]:
        if bot is not None:
            self._active_bot = bot
        async with self._payment_locks[user_id]:
            async with AsyncSessionLocal() as session:
                users = UserCrud(session)
                crud = PaymentCrud(session)
                user = await users.get_user(user_id)
                if user and user.payment_ok:
                    raise CourseAlreadyPurchased
                attempt = await crud.get_active_payment(user_id)
                old_payment_id = user.payment_id if user else None

            if attempt is not None:
                try:
                    return await self._reuse_attempt(attempt, user_id, username)
                except _CanceledPayment:
                    old_payment_id = None

            if old_payment_id:
                try:
                    return await self._reuse_legacy_payment(
                        old_payment_id, user_id
                    )
                except _CanceledPayment:
                    pass

            return await self._create_new_attempt(user_id, username)

    async def _create_new_attempt(
        self,
        user_id: int,
        username: Optional[str],
    ) -> tuple[str, Optional[str]]:
        amount = self._parse_amount(self.amount)
        payload = self._new_payload(user_id, amount)
        idempotency_key = uuid.uuid4().hex
        try:
            async with AsyncSessionLocal() as session:
                attempt = await PaymentCrud(session).create_payment_attempt(
                    user_id,
                    amount,
                    idempotency_key,
                    payload,
                )
        except Exception:
            logging.exception("Could not save payment attempt for user %s", user_id)
            async with AsyncSessionLocal() as session:
                attempt = await PaymentCrud(session).get_active_payment(user_id)
            if attempt is None:
                raise
            return await self._reuse_attempt(attempt, user_id, username)

        attempt, provider_status = await self._submit_attempt(attempt.id, username)
        if provider_status == "succeeded":
            await self._complete_succeeded(attempt, attempt.payment_id, None)
            raise CourseAlreadyPurchased
        if provider_status == "canceled":
            raise RuntimeError("YooKassa canceled the new payment attempt")
        if provider_status not in ACTIVE_PROVIDER_STATUSES:
            raise RuntimeError("Unknown YooKassa payment status")
        return attempt.payment_id, attempt.confirmation_url

    async def _reuse_attempt(
        self,
        attempt: CoursePaymentModel,
        user_id: int,
        username: Optional[str],
    ) -> tuple[str, Optional[str]]:
        if attempt.review_required:
            await self._notify_attempt_review(attempt.id)
            raise PaymentNeedsReview(
                "Payment attempt is waiting for administrator review"
            )

        if attempt.status == "creating":
            if self._attempt_expired(attempt):
                await self._require_attempt_review(
                    attempt.id,
                    "reconciliation_required",
                    "The idempotency-key window expired before the result "
                    "could be reconciled. No new payment was created.",
                )
                raise PaymentNeedsReview("Payment result requires reconciliation")
            if attempt.payment_id:
                payment = await self._find_payment(attempt.payment_id)
                return await self._handle_attempt_status(
                    attempt, payment, username
                )
            attempt, provider_status = await self._submit_attempt(
                attempt.id, username
            )
            if provider_status == "succeeded":
                await self._complete_succeeded(attempt, attempt.payment_id, None)
                raise CourseAlreadyPurchased
            if provider_status == "canceled":
                raise _CanceledPayment
            if provider_status not in ACTIVE_PROVIDER_STATUSES:
                raise RuntimeError("Unknown YooKassa payment status")
            return attempt.payment_id, attempt.confirmation_url

        if attempt.payment_id is None:
            await self._require_attempt_review(
                attempt.id,
                "reconciliation_required",
                "An active payment attempt has no YooKassa payment ID.",
            )
            raise PaymentNeedsReview("Payment result requires reconciliation")

        payment = await self._find_payment(attempt.payment_id)
        return await self._handle_attempt_status(attempt, payment, username)

    async def _handle_attempt_status(
        self,
        attempt: CoursePaymentModel,
        payment,
        username: Optional[str],
    ) -> tuple[str, Optional[str]]:
        status = getattr(payment, "status", None)
        if status in ACTIVE_PROVIDER_STATUSES:
            confirmation = getattr(payment, "confirmation", None)
            url = getattr(confirmation, "confirmation_url", None)
            async with AsyncSessionLocal() as session:
                await PaymentCrud(session).update_status(
                    attempt.payment_id, status
                )
            return attempt.payment_id, url or attempt.confirmation_url

        if status == "succeeded":
            await self._complete_succeeded(attempt, attempt.payment_id, None, payment)
            raise CourseAlreadyPurchased

        if status == "canceled":
            await self._cancel_attempt(attempt.user_id, attempt.payment_id)
            raise _CanceledPayment

        await self._require_attempt_review(
            attempt.id,
            "unknown_status",
            f"YooKassa returned an unrecognized status: {status!r}.",
        )
        raise PaymentNeedsReview("Unknown YooKassa payment status")

    async def _reuse_legacy_payment(
        self,
        payment_id: str,
        user_id: int,
    ) -> tuple[str, Optional[str]]:
        async with AsyncSessionLocal() as session:
            review = await PaymentCrud(session).get_legacy_review(payment_id)
        if review and review.status not in ("canceled", "manually_confirmed"):
            await self._notify_legacy_review(payment_id)
            raise PaymentNeedsReview(
                "Legacy payment has no saved expected amount and needs review"
            )

        payment = await self._find_payment(payment_id)
        status = getattr(payment, "status", None)
        if status in ACTIVE_PROVIDER_STATUSES:
            confirmation = getattr(payment, "confirmation", None)
            return payment_id, getattr(confirmation, "confirmation_url", None)
        if status == "succeeded":
            await self._record_legacy_review(
                user_id, payment_id, "awaiting_expected_amount", payment
            )
            await self._notify_legacy_review(payment_id)
            raise PaymentNeedsReview(
                "Legacy payment requires an administrator to verify its expected amount"
            )
        if status == "canceled":
            await self._record_legacy_review(user_id, payment_id, "canceled", payment)
            await self._clear_legacy_payment(user_id, payment_id)
            raise _CanceledPayment

        await self._record_legacy_review(user_id, payment_id, "unknown_status", payment)
        await self._notify_legacy_review(payment_id)
        raise PaymentNeedsReview("Unknown YooKassa payment status")

    async def _submit_attempt(
        self,
        attempt_id: int,
        username: Optional[str],
    ) -> tuple[CoursePaymentModel, str]:
        async with AsyncSessionLocal() as session:
            attempt = await PaymentCrud(session).get_by_id(attempt_id)
            if attempt is None:
                raise RuntimeError("Payment attempt was not found")
            if attempt.review_required:
                raise PaymentNeedsReview("Payment attempt requires review")
            if self._attempt_expired(attempt):
                raise PaymentNeedsReview("Payment idempotency key has expired")
            payload = dict(attempt.request_payload)
            idempotency_key = attempt.idempotency_key

        self._configure_yookassa()
        payment = await asyncio.to_thread(
            Payment.create,
            payload,
            idempotency_key,
        )
        provider_status = getattr(payment, "status", "pending")
        stored_status = (
            provider_status
            if provider_status in ACTIVE_PROVIDER_STATUSES or provider_status == "canceled"
            else "pending"
            if provider_status == "succeeded"
            else "unknown_status"
        )
        confirmation = getattr(payment, "confirmation", None)
        async with AsyncSessionLocal() as session:
            attempt = await PaymentCrud(session).bind_provider_payment(
                attempt_id,
                str(payment.id),
                getattr(confirmation, "confirmation_url", None),
                stored_status,
                username=username,
                review_required=stored_status == "unknown_status",
            )

        if stored_status == "unknown_status":
            await self._notify_attempt_review(attempt.id)
            raise PaymentNeedsReview("Unknown YooKassa payment status")
        if provider_status == "canceled":
            await self._cancel_attempt(attempt.user_id, attempt.payment_id)
        return attempt, provider_status

    async def _find_payment(self, payment_id: str):
        self._configure_yookassa()
        return await asyncio.to_thread(Payment.find_one, payment_id)

    @staticmethod
    def _is_valid_succeeded_payment(
        payment,
        payment_id: str,
        user_id: int,
        expected_amount: Decimal,
        expected_currency: str = "RUB",
    ) -> bool:
        metadata = getattr(payment, "metadata", None) or {}
        amount = getattr(payment, "amount", None)
        try:
            actual_amount = Decimal(str(getattr(amount, "value", "")))
            expected = Decimal(str(expected_amount))
            amount_valid = (
                actual_amount.is_finite()
                and expected.is_finite()
                and expected > 0
                and actual_amount == expected
            )
        except (InvalidOperation, ValueError, TypeError):
            return False

        return bool(
            getattr(payment, "status", None) == "succeeded"
            and getattr(payment, "paid", None) is True
            and str(getattr(payment, "id", "")) == str(payment_id)
            and str(metadata.get("user_id")) == str(user_id)
            and getattr(amount, "currency", None) == expected_currency
            and amount_valid
        )

    def _start_task(self, task_key: str, coroutine, name: str) -> None:
        existing = self._tasks.get(task_key)
        if existing is not None and not existing.done():
            coroutine.close()
            return
        task = asyncio.create_task(coroutine, name=name)
        self._tasks[task_key] = task

        def remove_finished(finished_task: asyncio.Task) -> None:
            if self._tasks.get(task_key) is finished_task:
                self._tasks.pop(task_key, None)
            if finished_task.cancelled():
                return
            error = finished_task.exception()
            if error is not None:
                logging.error(
                    "Payment monitor failed: %s",
                    task_key,
                    exc_info=(type(error), error, error.__traceback__),
                )

        task.add_done_callback(remove_finished)

    def start_payment_monitor(
        self,
        payment_id: str,
        user_id: int,
        bot: Bot,
        expected_amount: Decimal | None = None,
    ) -> None:
        # expected_amount is accepted for compatibility; durable attempts are
        # always checked against CoursePaymentModel.amount.
        self._start_task(
            payment_id,
            self._wait_for_payment(payment_id, user_id, bot),
            f"payment-monitor-{payment_id}",
        )

    async def _complete_succeeded(
        self,
        attempt: CoursePaymentModel,
        payment_id: str,
        bot: Bot | None,
        payment=None,
    ) -> bool:
        payment = payment or await self._find_payment(payment_id)
        if not self._is_valid_succeeded_payment(
            payment,
            payment_id,
            attempt.user_id,
            Decimal(attempt.amount),
            attempt.currency,
        ):
            await self._require_attempt_review(
                attempt.id,
                "amount_mismatch",
                "A succeeded payment did not match its saved amount/currency "
                f"(payment_id={payment_id}, expected={attempt.amount} {attempt.currency}, "
                f"received={getattr(getattr(payment, 'amount', None), 'value', None)} "
                f"{getattr(getattr(payment, 'amount', None), 'currency', None)}).",
            )
            return False

        async with AsyncSessionLocal() as session:
            newly_paid = await UserCrud(session).mark_payment_succeeded(
                attempt.user_id,
                payment_id,
            )

        if newly_paid and bot is not None:
            await self._notify_and_deliver(attempt.user_id, bot)
        return newly_paid

    async def _notify_and_deliver(self, user_id: int, bot: Bot) -> None:
        try:
            await bot.send_message(
                user_id,
                "✅ Оплата успешно подтверждена!\n\nДобро пожаловать на курс.",
            )
        except Exception:
            logging.exception("Failed to send payment confirmation")
        try:
            await send_lesson(bot, user_id, 1)
        except Exception as error:
            await handle_delivery_error(bot, user_id, error)

    async def _require_attempt_review(
        self,
        attempt_id: int,
        status: str,
        details: str,
    ) -> None:
        if self._active_bot is None:
            logging.error("Payment %s requires review: %s", attempt_id, details)
            async with AsyncSessionLocal() as session:
                attempt = await PaymentCrud(session).get_by_id(attempt_id)
                if attempt is not None:
                    attempt.status = status
                    attempt.review_required = True
                    await session.commit()
            return
        async with AsyncSessionLocal() as session:
            attempt = await PaymentCrud(session).get_by_id(attempt_id)
            if attempt is None:
                return
            payment_id = attempt.payment_id or attempt.idempotency_key
            async with self._notification_locks[payment_id]:
                # Reload inside the notification lock so only one worker sends.
                attempt = await PaymentCrud(session).get_by_id(attempt_id)
                if attempt is None:
                    return
                attempt.status = status
                attempt.review_required = True
                should_notify = not attempt.review_notified
                await session.commit()
                if should_notify:
                    await notify_admins(
                        self._active_bot,
                        "⚠️ Требуется сверка платежа курса.\n"
                        f"Пользователь: {attempt.user_id}\n"
                        f"ID платежа: {attempt.payment_id or 'не получен'}\n"
                        f"Причина: {details}\n"
                        "Новый платёж заблокирован до проверки.",
                    )
                    attempt.review_notified = True
                    await session.commit()

    async def _notify_attempt_review(self, attempt_id: int) -> None:
        if self._active_bot is None:
            return
        async with AsyncSessionLocal() as session:
            attempt = await PaymentCrud(session).get_by_id(attempt_id)
            if attempt is None or attempt.review_notified:
                return
            payment_id = attempt.payment_id or attempt.idempotency_key
            async with self._notification_locks[payment_id]:
                attempt = await PaymentCrud(session).get_by_id(attempt_id)
                if attempt is None or attempt.review_notified:
                    return
                await notify_admins(
                    self._active_bot,
                    "⚠️ Требуется сверка платежа курса.\n"
                    f"Пользователь: {attempt.user_id}\n"
                    f"ID платежа: {attempt.payment_id or 'не получен'}\n"
                    f"Статус: {attempt.status}\n"
                    "Новый платёж заблокирован до проверки.",
                )
                attempt.review_notified = True
                await session.commit()

    async def _cancel_attempt(self, user_id: int, payment_id: str) -> None:
        async with AsyncSessionLocal() as session:
            await PaymentCrud(session).update_status(
                payment_id, "canceled", commit=False
            )
            await UserCrud(session).clear_canceled_payment(
                user_id, payment_id, commit=False
            )
            await session.commit()

    async def _clear_legacy_payment(self, user_id: int, payment_id: str) -> None:
        async with AsyncSessionLocal() as session:
            await UserCrud(session).clear_canceled_payment(
                user_id, payment_id, commit=False
            )
            await session.commit()

    @staticmethod
    def _observed_amount(payment) -> tuple[Decimal | None, str | None]:
        amount = getattr(payment, "amount", None)
        value = getattr(amount, "value", None)
        try:
            parsed = Decimal(str(value)) if value is not None else None
            if parsed is not None and not parsed.is_finite():
                parsed = None
        except (InvalidOperation, ValueError, TypeError):
            parsed = None
        return parsed, getattr(amount, "currency", None)

    async def _record_legacy_review(
        self,
        user_id: int,
        payment_id: str,
        status: str,
        payment,
    ) -> None:
        observed_amount, currency = self._observed_amount(payment)
        async with AsyncSessionLocal() as session:
            await PaymentCrud(session).record_legacy_review(
                user_id,
                payment_id,
                status,
                observed_amount,
                currency,
            )

    async def _notify_legacy_review(self, payment_id: str) -> None:
        if self._active_bot is None:
            return
        async with self._notification_locks[payment_id]:
            async with AsyncSessionLocal() as session:
                review = await PaymentCrud(session).get_legacy_review(payment_id)
                if review is None or review.admin_notified:
                    return
                await notify_admins(
                    self._active_bot,
                    "⚠️ Старый платёж требует ручной сверки суммы.\n"
                    f"Пользователь: {review.user_id}\n"
                    f"ID платежа: {review.payment_id}\n"
                    f"Сумма в ЮKassa: {review.observed_amount} {review.currency}\n"
                    "Ожидаемая историческая сумма не сохранена. Сверьте её "
                    "по учётным данным и подтвердите командой: "
                    "/confirm_payment <payment_id> <expected_amount>.",
                )
                review.admin_notified = True
                await session.commit()

    async def _handle_legacy_status(
        self,
        user_id: int,
        payment_id: str,
        payment,
    ) -> str:
        status = getattr(payment, "status", None)
        if status in ACTIVE_PROVIDER_STATUSES:
            return status
        if status == "succeeded":
            await self._record_legacy_review(
                user_id, payment_id, "awaiting_expected_amount", payment
            )
            await self._notify_legacy_review(payment_id)
            return "legacy_review"
        if status == "canceled":
            await self._record_legacy_review(user_id, payment_id, "canceled", payment)
            await self._clear_legacy_payment(user_id, payment_id)
            return "canceled"
        await self._record_legacy_review(user_id, payment_id, "unknown_status", payment)
        await self._notify_legacy_review(payment_id)
        return "legacy_review"

    def start_payment_monitor(
        self,
        payment_id: str,
        user_id: int,
        bot: Bot,
        expected_amount: Decimal | None = None,
    ) -> None:
        self._active_bot = bot
        self._start_task(
            payment_id,
            self._wait_for_payment(payment_id, user_id, bot),
            f"payment-monitor-{payment_id}",
        )

    async def _wait_for_payment(
        self,
        payment_id: str,
        user_id: int,
        bot: Bot,
    ) -> None:
        while True:
            try:
                payment = await self._find_payment(payment_id)
            except Exception:
                logging.exception("Failed to check YooKassa payment %s", payment_id)
                await asyncio.sleep(PAYMENT_CHECK_INTERVAL)
                continue

            async with AsyncSessionLocal() as session:
                attempt = await PaymentCrud(session).get_by_payment_id(payment_id)

            if attempt is None:
                result = await self._handle_legacy_status(
                    user_id, payment_id, payment
                )
                if result in ("legacy_review", "canceled"):
                    return
                await asyncio.sleep(PAYMENT_CHECK_INTERVAL)
                continue

            if attempt.user_id != user_id:
                await self._require_attempt_review(
                    attempt.id,
                    "ownership_mismatch",
                    "The payment record belongs to a different user.",
                )
                return

            status = getattr(payment, "status", None)
            if status in ACTIVE_PROVIDER_STATUSES:
                async with AsyncSessionLocal() as session:
                    await PaymentCrud(session).update_status(payment_id, status)
                await asyncio.sleep(PAYMENT_CHECK_INTERVAL)
                continue

            if status == "succeeded":
                try:
                    newly_paid = await self._complete_succeeded(
                        attempt, payment_id, bot, payment
                    )
                except Exception as error:
                    logging.exception("Could not confirm payment %s", payment_id)
                    await asyncio.sleep(PAYMENT_CHECK_INTERVAL)
                    continue
                if not newly_paid:
                    async with AsyncSessionLocal() as session:
                        refreshed = await PaymentCrud(session).get_by_payment_id(
                            payment_id
                        )
                    if refreshed and refreshed.review_required:
                        return
                return

            if status == "canceled":
                await self._cancel_attempt(user_id, payment_id)
                return

            await self._require_attempt_review(
                attempt.id,
                "unknown_status",
                f"YooKassa returned an unrecognized status: {status!r}.",
            )
            return

    async def _resume_creating_attempt(self, attempt_id: int, bot: Bot) -> None:
        async with AsyncSessionLocal() as session:
            attempt = await PaymentCrud(session).get_by_id(attempt_id)
            if attempt is None:
                return
            user_id = attempt.user_id

        async with self._payment_locks[user_id]:
            async with AsyncSessionLocal() as session:
                attempt = await PaymentCrud(session).get_by_id(attempt_id)
            if attempt is None or attempt.review_required:
                return
            if self._attempt_expired(attempt):
                await self._require_attempt_review(
                    attempt.id,
                    "reconciliation_required",
                    "The idempotency-key window expired while the payment "
                    "creation result was unknown. No new payment was created.",
                )
                return
            try:
                attempt, provider_status = await self._submit_attempt(
                    attempt_id,
                    None,
                )
            except Exception:
                logging.exception("Could not resume creation of attempt %s", attempt_id)
                return

        if provider_status == "succeeded":
            await self._complete_succeeded(attempt, attempt.payment_id, bot)
        elif provider_status in ACTIVE_PROVIDER_STATUSES and attempt.payment_id:
            self.start_payment_monitor(attempt.payment_id, user_id, bot)

    async def recover_pending_payments(self, bot: Bot) -> None:
        self._active_bot = bot
        async with AsyncSessionLocal() as session:
            crud = PaymentCrud(session)
            attempts = await crud.get_pending_payments()
            result = await session.execute(
                select(UserModel).where(
                    UserModel.payment_ok.is_(False),
                    UserModel.payment_id.is_not(None),
                )
            )
            legacy_users = [
                (item.payment_id, item.user_id)
                for item in result.scalars()
            ]

        attempt_payment_ids = {
            attempt.payment_id
            for attempt in attempts
            if attempt.payment_id is not None
        }
        for attempt in attempts:
            if attempt.status in CREATING_STATUSES:
                if self._attempt_expired(attempt):
                    await self._require_attempt_review(
                        attempt.id,
                        "reconciliation_required",
                        "The idempotency-key window expired while creation "
                        "was unresolved. No new payment was created.",
                    )
                else:
                    self._start_task(
                        f"attempt:{attempt.id}",
                        self._resume_creating_attempt(attempt.id, bot),
                        f"payment-create-recovery-{attempt.id}",
                    )
            elif attempt.payment_id:
                self.start_payment_monitor(attempt.payment_id, attempt.user_id, bot)

        for payment_id, user_id in legacy_users:
            if payment_id in attempt_payment_ids:
                continue
            async with AsyncSessionLocal() as session:
                crud = PaymentCrud(session)
                attempt = await crud.get_by_payment_id(payment_id)
                review = await crud.get_legacy_review(payment_id)
            if attempt is not None:
                if attempt.status in ACTIVE_PROVIDER_STATUSES:
                    self.start_payment_monitor(payment_id, user_id, bot)
                continue
            if review is not None:
                continue
            self.start_payment_monitor(payment_id, user_id, bot)

    async def manually_confirm_legacy_payment(
        self,
        payment_id: str,
        expected_amount: Decimal,
        bot: Bot,
    ) -> bool:
        expected = self._parse_amount(expected_amount)
        async with AsyncSessionLocal() as session:
            user_result = await session.execute(
                select(UserModel).where(UserModel.payment_id == payment_id)
            )
            user = user_result.scalar_one_or_none()
            if user is None:
                raise ValueError("No legacy user is associated with this payment")
            user_id = user.user_id
            if user.payment_ok:
                raise CourseAlreadyPurchased
            existing_attempt = await PaymentCrud(session).get_by_payment_id(payment_id)
            if existing_attempt is not None:
                raise ValueError("This payment already has a saved expected amount")

        async with self._payment_locks[user_id]:
            payment = await self._find_payment(payment_id)
            if not self._is_valid_succeeded_payment(
                payment, payment_id, user_id, expected, "RUB"
            ):
                await self._record_legacy_review(
                    user_id, payment_id, "amount_mismatch", payment
                )
                async with AsyncSessionLocal() as session:
                    review = await PaymentCrud(session).get_legacy_review(payment_id)
                    if review:
                        review.expected_amount = expected
                        await session.commit()
                await self._notify_legacy_review(payment_id)
                return False

            async with AsyncSessionLocal() as session:
                crud = PaymentCrud(session)
                review = await crud.get_legacy_review(payment_id)
                await crud.create_legacy_confirmed_payment(
                    user_id,
                    payment_id,
                    expected,
                    f"legacy-{uuid.uuid4().hex}",
                )
                newly_paid = await UserCrud(session).mark_payment_succeeded(
                    user_id,
                    payment_id,
                    commit=False,
                )
                if not newly_paid:
                    await session.rollback()
                    raise CourseAlreadyPurchased
                if review:
                    review.status = "manually_confirmed"
                    review.expected_amount = expected
                await session.commit()

        await self._notify_and_deliver(user_id, bot)
        return True

    async def recovery_loop(self, bot: Bot) -> None:
        while True:
            try:
                await self.recover_pending_payments(bot)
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

                now = datetime.utcnow()
                for user_id, number in pending_deliveries:
                    key = (user_id, number, -1)
                    count, next_retry = self._delivery_retry_state.get(
                        key, (0, now)
                    )
                    if next_retry > now:
                        continue
                    try:
                        await send_lesson(bot, user_id, number)
                        self._delivery_retry_state.pop(key, None)
                    except Exception as error:
                        if count == 0:
                            await handle_delivery_error(bot, user_id, error)
                        else:
                            logging.error(
                                "Automatic lesson retry failed for %s/%s: %s",
                                user_id,
                                number,
                                error,
                                exc_info=(type(error), error, error.__traceback__),
                            )
                        count += 1
                        delay = min(60 * (2 ** min(count - 1, 4)), 900)
                        self._delivery_retry_state[key] = (
                            count,
                            now + timedelta(seconds=delay),
                        )
            except Exception:
                logging.exception("Course recovery loop failed")

            await asyncio.sleep(60)


payment_service = PaymentService()
