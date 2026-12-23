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
from sqlalchemy import select, update
from yookassa import Configuration, Payment

from config import FIRST_FREE, PAYMENT_AMOUNT
from tgbot.db.crud_payments import TERMINAL_STATUSES, PaymentCrud
from tgbot.db.crud_users import UserCrud
from tgbot.db.db import AsyncSessionLocal
from tgbot.db.models import (
    CoursePaymentModel,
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
    """Raised when a payment needs safe reconciliation before course access."""


class _CanceledPayment(Exception):
    """Internal signal that a canceled attempt may be replaced safely."""


class PaymentService:
    def __init__(self) -> None:
        self.shop_id = os.getenv("YOOKASSA_SHOP_ID")
        self.secret_key = os.getenv("YOOKASSA_SECRET_KEY")
        self.return_url = os.getenv("YOOKASSA_RETURN_URL")
        self.amount = PAYMENT_AMOUNT
        self.first_free = FIRST_FREE
        self._tasks: dict[str, asyncio.Task] = {}
        self._payment_locks = defaultdict(asyncio.Lock)
        self._notification_locks = defaultdict(asyncio.Lock)
        self._delivery_retry_state: dict[tuple[int, int, int], tuple[int, datetime]] = {}
        self._active_bot: Bot | None = None
        self._price_previews: dict[int, Decimal] = {}

    def _configure_yookassa(self) -> None:
        if not self.shop_id or not self.secret_key:
            raise RuntimeError("YooKassa credentials are not configured")
        Configuration.account_id = self.shop_id
        Configuration.secret_key = self.secret_key

    @staticmethod
    def _parse_amount(value: object, setting_name: str = "PAYMENT_AMOUNT") -> Decimal:
        try:
            raw_amount = Decimal(str(value))
            amount = raw_amount.quantize(Decimal("0.01"))
        except (InvalidOperation, ValueError, TypeError) as error:
            raise ValueError(
                f"{setting_name} must be a valid decimal amount"
            ) from error
        if not amount.is_finite() or amount <= 0 or amount != raw_amount:
            raise ValueError(
                f"{setting_name} must be positive and have at most two decimal places"
            )
        return amount

    @staticmethod
    def _admin_ids() -> set[int]:
        admin_ids: set[int] = set()
        for raw_value in os.getenv("ADM_ADS", "").split(","):
            value = raw_value.strip()
            if not value:
                continue
            try:
                admin_ids.add(int(value))
            except ValueError:
                logging.error("Ignoring non-numeric ADM_ADS entry")
        return admin_ids

    @staticmethod
    def _configured_value(value: object) -> object | None:
        if value is None or not str(value).strip():
            return None
        return value

    def _promotional_amount(self) -> Decimal | None:
        promotional_value = self._configured_value(self.first_free)
        if promotional_value is None:
            return None
        try:
            return self._parse_amount(promotional_value, "FIRST_FREE")
        except ValueError as error:
            logging.warning("Ignoring invalid FIRST_FREE: %s", error)
            return None

    def _remember_price_preview(
        self,
        user_id: int,
        amount: Decimal | None,
    ) -> None:
        if amount is None:
            self._price_previews.pop(user_id, None)
        else:
            self._price_previews[user_id] = Decimal(amount)

    def consume_price_change(
        self,
        user_id: int,
        actual_amount: Decimal | None,
    ) -> bool:
        """Consume a details-screen preview and compare it with saved price."""

        preview_amount = self._price_previews.pop(user_id, None)
        if preview_amount is None or actual_amount is None:
            return False
        return preview_amount != Decimal(actual_amount)

    def _new_payload(self, user_id: int, amount: Decimal) -> dict:
        return {
            "amount": {"value": f"{amount:.2f}", "currency": "RUB"},
            "payment_method_data": {"type": "sbp"},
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

    async def get_payment_amount(self, payment_id: str) -> Decimal | None:
        """Return the immutable amount saved for a YooKassa payment."""

        async with AsyncSessionLocal() as session:
            attempt = await PaymentCrud(session).get_by_payment_id(payment_id)
            return Decimal(attempt.amount) if attempt is not None else None

    async def get_current_amount(self, user_id: int) -> Decimal | None:
        """Preview the amount that would be used for a new payment."""

        admin_ids = self._admin_ids()
        async with AsyncSessionLocal() as session:
            attempt = await PaymentCrud(session).get_active_payment(user_id)
            if attempt is not None:
                amount = Decimal(attempt.amount)
                self._remember_price_preview(user_id, amount)
                return amount
            try:
                standard_amount = self._parse_amount(self.amount)
            except ValueError:
                # Keep the informational screen usable when payment settings
                # have not been configured yet. Payment creation still fails
                # loudly.
                self._remember_price_preview(user_id, None)
                return None
            if user_id in admin_ids:
                self._remember_price_preview(user_id, standard_amount)
                return standard_amount
            promotional_amount = self._promotional_amount()
            if promotional_amount is None:
                self._remember_price_preview(user_id, standard_amount)
                return standard_amount
            if await PaymentCrud(session).can_reserve_promotion(admin_ids):
                self._remember_price_preview(user_id, promotional_amount)
                return promotional_amount
        self._remember_price_preview(user_id, standard_amount)
        return standard_amount

    async def _create_new_attempt(
        self,
        user_id: int,
        username: Optional[str],
    ) -> tuple[str, Optional[str]]:
        standard_amount = self._parse_amount(self.amount)
        admin_ids = self._admin_ids()
        promotional_amount = None
        if user_id not in admin_ids:
            promotional_amount = self._promotional_amount()
        standard_payload = self._new_payload(user_id, standard_amount)
        promotional_payload = (
            self._new_payload(user_id, promotional_amount)
            if promotional_amount is not None
            else None
        )
        idempotency_key = uuid.uuid4().hex
        try:
            async with AsyncSessionLocal() as session:
                attempt = await PaymentCrud(session).create_course_payment_attempt(
                    user_id,
                    standard_amount,
                    promotional_amount,
                    idempotency_key,
                    standard_payload,
                    promotional_payload,
                    admin_ids,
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
            await self._complete_succeeded_or_raise(
                attempt, attempt.payment_id, self._active_bot
            )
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
                await self._complete_succeeded_or_raise(
                    attempt, attempt.payment_id, self._active_bot
                )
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
            await self._complete_succeeded_or_raise(
                attempt,
                attempt.payment_id,
                self._active_bot,
                payment,
            )

        if status == "canceled":
            await self._cancel_attempt(attempt.user_id, attempt.payment_id)
            raise _CanceledPayment

        await self._require_attempt_review(
            attempt.id,
            "unknown_status",
            f"YooKassa returned an unrecognized status: {status!r}.",
        )
        if self._active_bot is not None and attempt.payment_id:
            self.start_payment_monitor(
                attempt.payment_id,
                attempt.user_id,
                self._active_bot,
            )
        raise PaymentNeedsReview("Unknown YooKassa payment status")

    async def _reuse_legacy_payment(
        self,
        payment_id: str,
        user_id: int,
    ) -> tuple[str, Optional[str]]:
        async with AsyncSessionLocal() as session:
            review = await PaymentCrud(session).get_legacy_review(payment_id)

        payment = await self._find_payment(payment_id)
        status = getattr(payment, "status", None)
        if status in ACTIVE_PROVIDER_STATUSES:
            confirmation = getattr(payment, "confirmation", None)
            return payment_id, getattr(confirmation, "confirmation_url", None)
        if status == "succeeded":
            historical_amount = (
                review.expected_amount
                if review is not None and review.status == "manually_confirmed"
                else None
            )
            if historical_amount is not None:
                expected_currency = review.currency or "RUB"
                if not self._is_valid_succeeded_payment(
                    payment,
                    payment_id,
                    user_id,
                    Decimal(historical_amount),
                    expected_currency,
                ):
                    await self._record_legacy_review(
                        user_id, payment_id, "historical_amount_mismatch", payment
                    )
                    await self._notify_legacy_review(payment_id)
                    if self._active_bot is not None:
                        self.start_payment_monitor(
                            payment_id, user_id, self._active_bot
                        )
                    raise PaymentNeedsReview(
                        "Legacy payment did not match its saved historical amount"
                    )
                await self._complete_legacy_historical_payment(
                    user_id, payment_id, Decimal(historical_amount), payment
                )
                async with AsyncSessionLocal() as session:
                    paid = await UserCrud(session).has_successful_payment(user_id)
                if paid:
                    raise CourseAlreadyPurchased
                raise PaymentNeedsReview("Legacy payment confirmation is still pending")

            await self._record_legacy_review(
                user_id, payment_id, "historical_amount_unknown", payment
            )
            await self._notify_legacy_review(payment_id)
            if self._active_bot is not None:
                self.start_payment_monitor(
                    payment_id, user_id, self._active_bot
                )
            raise PaymentNeedsReview(
                "Legacy payment has no safely verifiable historical amount"
            )
        if status == "canceled":
            await self._record_legacy_review(user_id, payment_id, "canceled", payment)
            await self._clear_legacy_payment(user_id, payment_id)
            raise _CanceledPayment

        await self._record_legacy_review(user_id, payment_id, "unknown_status", payment)
        await self._notify_legacy_review(payment_id)
        if self._active_bot is not None:
            self.start_payment_monitor(payment_id, user_id, self._active_bot)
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
            if attempt.status != "creating" or attempt.payment_id is not None:
                raise RuntimeError(
                    "Payment creation is only valid for an unbound creating attempt"
                )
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
            if self._active_bot is not None and attempt.payment_id:
                self.start_payment_monitor(
                    attempt.payment_id,
                    attempt.user_id,
                    self._active_bot,
                )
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

    async def _complete_succeeded(
        self,
        attempt: CoursePaymentModel,
        payment_id: str,
        bot: Bot | None,
        payment=None,
    ) -> bool:
        async with AsyncSessionLocal() as session:
            crud = PaymentCrud(session)
            # Successful confirmations also consume a slot. Serialize them
            # with new reservations before reading the current attempt.
            await crud._lock_promotion_state()
            current_attempt = await crud.get_by_id(attempt.id)
            if (
                current_attempt is None
                or current_attempt.user_id != attempt.user_id
                or current_attempt.payment_id != payment_id
                or current_attempt.status in TERMINAL_STATUSES
            ):
                return False
            attempt = current_attempt

        payment = payment or await self._find_payment(payment_id)
        if not self._is_valid_succeeded_payment(
            payment,
            payment_id,
            attempt.user_id,
            Decimal(attempt.amount),
            attempt.currency,
        ):
            if not attempt.review_required:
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
            crud = PaymentCrud(session)
            await crud._lock_promotion_state()
            current_attempt = await crud.get_by_id(attempt.id)
            if (
                current_attempt is None
                or current_attempt.user_id != attempt.user_id
                or current_attempt.payment_id != payment_id
                or current_attempt.status in TERMINAL_STATUSES
            ):
                return False
            newly_paid = await UserCrud(session).mark_payment_succeeded(
                attempt.user_id,
                payment_id,
                commit=False,
                provider_confirmed=True,
            )
            if newly_paid:
                await PaymentCrud(session).update_promotion_reservation(
                    attempt.id,
                    "succeeded",
                    commit=False,
                )
            await session.commit()

        if newly_paid and bot is not None:
            await self._notify_and_deliver(attempt.user_id, bot)
        return newly_paid

    async def _complete_succeeded_or_raise(
        self,
        attempt: CoursePaymentModel,
        payment_id: str,
        bot: Bot | None,
        payment=None,
    ) -> None:
        try:
            await self._complete_succeeded(attempt, payment_id, bot, payment)
        except Exception as error:
            logging.exception("Could not confirm payment %s", payment_id)
            if bot is not None:
                self.start_payment_monitor(payment_id, attempt.user_id, bot)
            raise PaymentNeedsReview(
                "Payment confirmation is still pending"
            ) from error

        async with AsyncSessionLocal() as session:
            paid = await UserCrud(session).has_successful_payment(attempt.user_id)
        if paid:
            raise CourseAlreadyPurchased

        async with AsyncSessionLocal() as session:
            refreshed = await PaymentCrud(session).get_by_id(attempt.id)
        if (
            refreshed is not None
            and (
                not refreshed.review_required
                or refreshed.status in ("amount_mismatch", "unknown_status")
            )
            and bot is not None
        ):
            self.start_payment_monitor(payment_id, attempt.user_id, bot)
        raise PaymentNeedsReview("Payment was not confirmed; reconciliation continues")

    async def _complete_legacy_historical_payment(
        self,
        user_id: int,
        payment_id: str,
        expected_amount: Decimal,
        payment,
    ) -> None:
        async with AsyncSessionLocal() as session:
            crud = PaymentCrud(session)
            await crud._lock_promotion_state()
            attempt = await crud.get_by_payment_id(payment_id)
            if attempt is None:
                attempt = await crud.create_legacy_historical_payment(
                    user_id,
                    payment_id,
                    expected_amount,
                    f"legacy-{uuid.uuid4().hex}",
                )
            newly_paid = await UserCrud(session).mark_payment_succeeded(
                user_id,
                payment_id,
                commit=False,
            )
            await session.commit()

        if newly_paid and self._active_bot is not None:
            await self._notify_and_deliver(user_id, self._active_bot)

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
        logging.error("Payment %s requires review: %s", attempt_id, details)
        async with AsyncSessionLocal() as session:
            attempt = await PaymentCrud(session).get_by_id(attempt_id)
            if attempt is None or attempt.status in TERMINAL_STATUSES:
                return
            payment_id = attempt.payment_id or attempt.idempotency_key
            user_id = attempt.user_id
            await session.execute(
                update(CoursePaymentModel)
                .where(
                    CoursePaymentModel.id == attempt_id,
                    CoursePaymentModel.status.not_in(TERMINAL_STATUSES),
                )
                .values(status=status, review_required=True)
            )
            await session.refresh(attempt)
            if attempt.status in TERMINAL_STATUSES:
                return
            should_notify = not attempt.review_notified
            await session.commit()

        if not should_notify or self._active_bot is None:
            return

        async with self._notification_locks[payment_id]:
            async with AsyncSessionLocal() as session:
                attempt = await PaymentCrud(session).get_by_id(attempt_id)
                if (
                    attempt is None
                    or attempt.review_notified
                    or attempt.status in TERMINAL_STATUSES
                ):
                    return
                text = (
                    "⚠️ Требуется сверка платежа курса.\n"
                    f"Пользователь: {user_id}\n"
                    f"ID платежа: {attempt.payment_id or 'не получен'}\n"
                    f"Причина: {details}\n"
                    "Не создавайте повторный платёж до сверки в кабинете "
                    "ЮKassa или с технической поддержкой."
                )
            delivered = await notify_admins(self._active_bot, text)
            if delivered:
                async with AsyncSessionLocal() as session:
                    await session.execute(
                        update(CoursePaymentModel)
                        .where(
                            CoursePaymentModel.id == attempt_id,
                            CoursePaymentModel.status.not_in(TERMINAL_STATUSES),
                        )
                        .values(review_notified=True)
                    )
                    await session.commit()

    async def _notify_attempt_review(self, attempt_id: int) -> None:
        if self._active_bot is None:
            return
        async with AsyncSessionLocal() as session:
            attempt = await PaymentCrud(session).get_by_id(attempt_id)
            if attempt is None:
                return
            payment_id = attempt.payment_id or attempt.idempotency_key
        async with self._notification_locks[payment_id]:
            async with AsyncSessionLocal() as session:
                attempt = await PaymentCrud(session).get_by_id(attempt_id)
                if attempt is None or attempt.review_notified:
                    return
                text = (
                    "⚠️ Требуется сверка платежа курса.\n"
                    f"Пользователь: {attempt.user_id}\n"
                    f"ID платежа: {attempt.payment_id or 'не получен'}\n"
                    f"Статус: {attempt.status}\n"
                    "Не создавайте повторный платёж до сверки в кабинете "
                    "ЮKassa или с технической поддержкой."
                )
            delivered = await notify_admins(self._active_bot, text)
            if delivered:
                async with AsyncSessionLocal() as session:
                    attempt = await PaymentCrud(session).get_by_id(attempt_id)
                    if attempt is not None:
                        attempt.review_notified = True
                        await session.commit()

    async def _cancel_attempt(self, user_id: int, payment_id: str) -> None:
        async with AsyncSessionLocal() as session:
            crud = PaymentCrud(session)
            attempt, canceled = await crud.cancel_payment(
                payment_id,
                commit=False,
            )
            if attempt is not None and canceled:
                await crud.update_promotion_reservation(
                    attempt.id,
                    "canceled",
                    commit=False,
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
                text = (
                    "⚠️ Старый платёж не удалось безопасно подтвердить автоматически.\n"
                    f"Пользователь: {review.user_id}\n"
                    f"ID платежа: {review.payment_id}\n"
                    f"Сумма в ЮKassa: {review.observed_amount} {review.currency}\n"
                    "Достоверная историческая стоимость не найдена. Доступ "
                    "не предоставлен; платёж можно сверить в кабинете ЮKassa "
                    "или через техническую поддержку."
                )
            delivered = await notify_admins(self._active_bot, text)
            if delivered:
                async with AsyncSessionLocal() as session:
                    review = await PaymentCrud(session).get_legacy_review(payment_id)
                    if review is not None:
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
            async with AsyncSessionLocal() as session:
                review = await PaymentCrud(session).get_legacy_review(payment_id)
            historical_amount = (
                review.expected_amount
                if review is not None and review.status == "manually_confirmed"
                else None
            )
            if historical_amount is not None:
                if not self._is_valid_succeeded_payment(
                    payment,
                    payment_id,
                    user_id,
                    Decimal(historical_amount),
                    "RUB",
                ):
                    await self._record_legacy_review(
                        user_id, payment_id, "historical_amount_mismatch", payment
                    )
                    await self._notify_legacy_review(payment_id)
                    return "legacy_review"
                await self._complete_legacy_historical_payment(
                    user_id, payment_id, Decimal(historical_amount), payment
                )
                return "succeeded"
            await self._record_legacy_review(
                user_id, payment_id, "historical_amount_unknown", payment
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
                if result in ("legacy_review", "canceled", "succeeded"):
                    if result in ("canceled", "succeeded"):
                        return
                    await asyncio.sleep(60)
                    continue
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
                    await PaymentCrud(session).update_status(
                        payment_id,
                        status,
                        review_required=False,
                    )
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
                        paid = await UserCrud(session).has_successful_payment(
                            user_id
                        )
                        refreshed = await PaymentCrud(session).get_by_payment_id(
                            payment_id
                        )
                    if paid:
                        return
                    if refreshed and refreshed.review_required:
                        if refreshed.status in ("amount_mismatch", "unknown_status"):
                            await asyncio.sleep(60)
                            continue
                        return
                    await asyncio.sleep(PAYMENT_CHECK_INTERVAL)
                    continue
                return

            if status == "canceled":
                await self._cancel_attempt(user_id, payment_id)
                return

            if not attempt.review_required:
                await self._require_attempt_review(
                    attempt.id,
                    "unknown_status",
                    f"YooKassa returned an unrecognized status: {status!r}.",
                )
            await asyncio.sleep(60)

    async def _resume_creating_attempt(self, attempt_id: int, bot: Bot) -> None:
        async with AsyncSessionLocal() as session:
            attempt = await PaymentCrud(session).get_by_id(attempt_id)
            if attempt is None:
                return
            user_id = attempt.user_id

        async with self._payment_locks[user_id]:
            async with AsyncSessionLocal() as session:
                crud = PaymentCrud(session)
                attempt = await crud.get_by_id(attempt_id)
                paid = await UserCrud(session).has_successful_payment(user_id)
            if (
                attempt is None
                or attempt.review_required
                or attempt.status != "creating"
                or paid
            ):
                return

            if attempt.payment_id:
                try:
                    payment = await self._find_payment(attempt.payment_id)
                    await self._handle_attempt_status(attempt, payment, None)
                except CourseAlreadyPurchased:
                    return
                except _CanceledPayment:
                    return
                except PaymentNeedsReview:
                    return
                except Exception:
                    logging.exception(
                        "Could not check provider payment for attempt %s", attempt_id
                    )
                    return
                self.start_payment_monitor(attempt.payment_id, user_id, bot)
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
            try:
                await self._complete_succeeded_or_raise(
                    attempt, attempt.payment_id, bot
                )
            except CourseAlreadyPurchased:
                return
            except PaymentNeedsReview:
                return
        elif provider_status in ACTIVE_PROVIDER_STATUSES and attempt.payment_id:
            self.start_payment_monitor(attempt.payment_id, user_id, bot)

    async def recover_pending_payments(self, bot: Bot) -> None:
        self._active_bot = bot
        async with AsyncSessionLocal() as session:
            crud = PaymentCrud(session)
            attempts = await crud.get_pending_payments()
            attempts_needing_notice = await crud.get_attempts_missing_admin_notice()
            attempts_to_reconcile = await crud.get_attempts_to_reconcile()
            legacy_reviews_needing_notice = (
                await crud.get_legacy_reviews_missing_admin_notice()
            )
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

        for attempt in attempts_needing_notice:
            await self._notify_attempt_review(attempt.id)
        for review in legacy_reviews_needing_notice:
            await self._notify_legacy_review(review.payment_id)
        for attempt in attempts_to_reconcile:
            self.start_payment_monitor(
                attempt.payment_id,
                attempt.user_id,
                bot,
            )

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
            if (
                review is not None
                and review.expected_amount is None
                and review.status == "canceled"
            ):
                continue
            self.start_payment_monitor(payment_id, user_id, bot)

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
                        delivered = await send_lesson(bot, user_id, number)
                        if delivered:
                            self._delivery_retry_state.pop(key, None)
                        else:
                            count += 1
                            delay = min(60 * (2 ** min(count - 1, 4)), 900)
                            async with AsyncSessionLocal() as session:
                                delivery = await session.get(
                                    LessonDeliveryModel,
                                    (user_id, number),
                                )
                                if delivery and delivery.materials:
                                    retry_index = min(
                                        delivery.next_item,
                                        len(delivery.materials) - 1,
                                    )
                                    retry_until = delivery.materials[
                                        retry_index
                                    ].get("_retry_after_until", 0)
                                    delay = max(
                                        delay,
                                        float(retry_until) - now.timestamp(),
                                    )
                            self._delivery_retry_state[key] = (
                                count,
                                now + timedelta(seconds=max(0, delay)),
                            )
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
                        retry_after = getattr(error, "retry_after", None)
                        if retry_after is not None:
                            delay = max(delay, float(retry_after))
                        self._delivery_retry_state[key] = (
                            count,
                            now + timedelta(seconds=delay),
                        )
            except Exception:
                logging.exception("Course recovery loop failed")

            await asyncio.sleep(60)


payment_service = PaymentService()
