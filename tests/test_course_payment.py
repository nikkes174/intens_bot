import os
os.environ.setdefault("DB", "sqlite+aiosqlite:///:memory:")

import asyncio
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from decimal import Decimal
from types import ModuleType, SimpleNamespace
from unittest.mock import ANY, AsyncMock, patch

# YooKassa is declared in requirements.txt but is not installed in this local
# interpreter. Payment API calls are replaced with mocks in these unit tests.
try:
    import yookassa  # noqa: F401
except ModuleNotFoundError:
    yookassa_stub = ModuleType("yookassa")

    class _Configuration:
        account_id = None
        secret_key = None

    class _Payment:
        @staticmethod
        def create(*args, **kwargs):
            raise AssertionError("Mock the YooKassa API in this test")

        @staticmethod
        def find_one(*args, **kwargs):
            raise AssertionError("Mock the YooKassa API in this test")

    yookassa_stub.Configuration = _Configuration
    yookassa_stub.Payment = _Payment
    sys.modules["yookassa"] = yookassa_stub

from sqlalchemy import select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tgbot.db.crud_payments import PaymentCrud
from tgbot.db.crud_users import UserCrud
from tgbot.db.db import AsyncSessionLocal, Base, init_db
from tgbot.db.models import (
    CoursePaymentModel,
    CoursePromotionReservationModel,
    CoursePromotionStateModel,
    LegacyPaymentReviewModel,
    LessonDeliveryModel,
    LessonModel,
    UserModel,
)
from tgbot.services.payment import (
    CourseAlreadyPurchased,
    PaymentNeedsReview,
    PaymentService,
)


async def reset_database():
    await init_db()
    async with AsyncSessionLocal() as session:
        await session.execute(CoursePaymentModel.__table__.delete())
        await session.execute(
            CoursePromotionReservationModel.__table__.delete()
        )
        await session.execute(LegacyPaymentReviewModel.__table__.delete())
        await session.execute(LessonDeliveryModel.__table__.delete())
        await session.execute(LessonModel.__table__.delete())
        await session.execute(UserModel.__table__.delete())
        await session.commit()


async def add_attempt(
    user_id=33,
    payment_id="payment-33",
    status="pending",
    amount=Decimal("125.50"),
):
    async with AsyncSessionLocal() as session:
        session.add(
            UserModel(
                user_id=user_id,
                payment_id=payment_id,
                payment_ok=False,
            )
        )
        await session.commit()
        crud = PaymentCrud(session)
        attempt = await crud.create_payment_attempt(
            user_id,
            amount,
            "idem-" + user_id.__str__(),
            {
                "amount": {"value": f"{amount:.2f}", "currency": "RUB"},
                "metadata": {"user_id": str(user_id)},
            },
        )
        if payment_id:
            attempt = await crud.bind_provider_payment(
                attempt.id,
                payment_id,
                "https://pay.example/old",
                status,
            )
        return attempt


def provider_payment(
    payment_id="payment-33",
    status="succeeded",
    user_id=33,
    value="125.50",
    currency="RUB",
    paid=True,
    url="https://pay.example/current",
):
    return SimpleNamespace(
        id=payment_id,
        status=status,
        paid=paid,
        metadata={"user_id": str(user_id)},
        amount=SimpleNamespace(value=value, currency=currency),
        confirmation=SimpleNamespace(confirmation_url=url),
    )


class CoursePaymentTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await reset_database()

    async def test_new_payment_payload_uses_sbp_with_redirect_confirmation(self):
        service = PaymentService()
        service.return_url = "https://t.me/course"

        payload = service._new_payload(33, Decimal("125.50"))

        self.assertEqual(payload["payment_method_data"], {"type": "sbp"})
        self.assertEqual(
            payload["confirmation"],
            {
                "type": "redirect",
                "return_url": "https://t.me/course",
            },
        )
        self.assertTrue(payload["capture"])

    async def _create_pending_promotion_payment(
        self,
        service: PaymentService,
        user_id: int,
    ):
        provider = provider_payment(
            payment_id=f"payment-{user_id}",
            status="pending",
            user_id=user_id,
            value="100.00",
            url=f"https://pay.example/{user_id}",
        )
        with patch.object(service, "_configure_yookassa"), patch(
            "tgbot.services.payment.Payment.create",
            return_value=provider,
        ):
            return await service.create_payment(user_id, f"user-{user_id}")

    def _promotion_service(self) -> PaymentService:
        service = PaymentService()
        service.amount = "100.00"
        service.first_free = "50.00"
        service.shop_id, service.secret_key = "test-shop", "test-key"
        return service

    async def _confirm_payment(
        self,
        service: PaymentService,
        user_id: int,
        amount: Decimal,
    ):
        await self._create_pending_promotion_payment(service, user_id)
        async with AsyncSessionLocal() as session:
            attempt = await PaymentCrud(session).get_by_payment_id(
                f"payment-{user_id}"
            )
        payment = provider_payment(
            payment_id=f"payment-{user_id}",
            status="succeeded",
            user_id=user_id,
            value=f"{amount:.2f}",
        )
        self.assertTrue(
            await service._complete_succeeded(attempt, attempt.payment_id, None, payment)
        )

    async def test_first_three_unique_buyers_get_promotional_amount(self):
        service = self._promotion_service()

        for user_id in (101, 102, 103, 104):
            await self._create_pending_promotion_payment(service, user_id)

        async with AsyncSessionLocal() as session:
            payments = (
                await session.execute(
                    select(CoursePaymentModel).order_by(CoursePaymentModel.user_id)
                )
            ).scalars().all()

        self.assertEqual(
            [Decimal(payment.amount) for payment in payments],
            [Decimal("50.00")] * 3 + [Decimal("100.00")],
        )

    async def test_admin_does_not_consume_promotional_slot(self):
        with patch.dict(os.environ, {"ADM_ADS": "9001"}, clear=False):
            service = self._promotion_service()
            await self._create_pending_promotion_payment(service, 9001)
            for user_id in (201, 202, 203):
                await self._create_pending_promotion_payment(service, user_id)

        async with AsyncSessionLocal() as session:
            payments = (
                await session.execute(
                    select(CoursePaymentModel).order_by(CoursePaymentModel.user_id)
                )
            ).scalars().all()

        self.assertEqual(
            {payment.user_id: Decimal(payment.amount) for payment in payments},
            {
                9001: Decimal("100.00"),
                201: Decimal("50.00"),
                202: Decimal("50.00"),
                203: Decimal("50.00"),
            },
        )

    async def test_canceled_promotion_payment_releases_slot(self):
        service = self._promotion_service()
        await self._create_pending_promotion_payment(service, 301)

        canceled = provider_payment(
            payment_id="payment-301",
            status="canceled",
            user_id=301,
            value="50.00",
        )
        with patch.object(service, "_configure_yookassa"), patch(
            "tgbot.services.payment.Payment.find_one",
            return_value=canceled,
        ):
            await service._wait_for_payment("payment-301", 301, AsyncMock())

        await self._create_pending_promotion_payment(service, 302)
        async with AsyncSessionLocal() as session:
            payment = (
                await PaymentCrud(session).get_by_payment_id("payment-302")
            )
            reservation = await PaymentCrud(session).get_promotion_reservation(
                payment.id
            )
        self.assertEqual(payment.amount, Decimal("50.00"))
        self.assertEqual(reservation.status, "reserved")

    async def test_parallel_buyers_cannot_exceed_three_promotional_reservations(self):
        service = self._promotion_service()
        user_ids = range(401, 411)
        database_file = tempfile.NamedTemporaryFile(suffix=".sqlite3", delete=False)
        database_file.close()
        test_engine = create_async_engine(
            f"sqlite+aiosqlite:///{database_file.name}"
        )
        test_sessionmaker = async_sessionmaker(
            test_engine,
            autoflush=False,
            expire_on_commit=False,
        )
        async with test_engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with test_sessionmaker() as session:
            session.add(CoursePromotionStateModel(id=1))
            await session.commit()

        async def create(user_id):
            return await service.create_payment(user_id, f"user-{user_id}")

        def create_provider(payload, _idempotency_key):
            user_id = int(payload["metadata"]["user_id"])
            return provider_payment(
                payment_id=f"payment-{user_id}",
                status="pending",
                user_id=user_id,
                value=payload["amount"]["value"],
                url=f"https://pay.example/{user_id}",
            )

        try:
            with patch(
                "tgbot.services.payment.AsyncSessionLocal",
                test_sessionmaker,
            ), patch.object(service, "_configure_yookassa"), patch(
                "tgbot.services.payment.Payment.create",
                side_effect=create_provider,
            ):
                await asyncio.gather(*(create(user_id) for user_id in user_ids))

            async with test_sessionmaker() as session:
                payments = (
                    await session.execute(select(CoursePaymentModel))
                ).scalars().all()
                reservations = (
                    await session.execute(
                        select(CoursePromotionReservationModel).where(
                            CoursePromotionReservationModel.status == "reserved"
                        )
                    )
                ).scalars().all()
        finally:
            await test_engine.dispose()
            os.unlink(database_file.name)

        self.assertEqual(
            sum(Decimal(payment.amount) == Decimal("50.00") for payment in payments),
            3,
        )
        self.assertEqual(len(reservations), 3)

    async def test_repeated_attempt_reuses_one_promotional_reservation(self):
        service = self._promotion_service()
        first = await self._create_pending_promotion_payment(service, 501)
        pending = provider_payment(
            payment_id="payment-501",
            status="pending",
            user_id=501,
            value="50.00",
        )
        with patch.object(service, "_configure_yookassa"), patch(
            "tgbot.services.payment.Payment.find_one",
            return_value=pending,
        ) as find_one:
            second = await service.create_payment(501, "user-501")

        self.assertEqual(first[0], second[0])
        find_one.assert_called_once()
        async with AsyncSessionLocal() as session:
            reservations = (
                await session.execute(
                    select(CoursePromotionReservationModel)
                )
            ).scalars().all()
        self.assertEqual(len(reservations), 1)

    async def test_existing_payment_keeps_saved_amount_after_configuration_change(self):
        service = self._promotion_service()
        await self._create_pending_promotion_payment(service, 601)
        service.first_free = "5.00"
        service.amount = "200.00"
        pending = provider_payment(
            payment_id="payment-601",
            status="pending",
            user_id=601,
            value="50.00",
        )
        with patch.object(service, "_configure_yookassa"), patch(
            "tgbot.services.payment.Payment.find_one",
            return_value=pending,
        ):
            await service.create_payment(601, "user-601")

        async with AsyncSessionLocal() as session:
            payment = await PaymentCrud(session).get_by_payment_id("payment-601")
        self.assertEqual(payment.amount, Decimal("50.00"))

    async def test_promotion_state_survives_new_service_instance(self):
        first_service = self._promotion_service()
        for user_id in (701, 702, 703):
            await self._create_pending_promotion_payment(first_service, user_id)

        second_service = self._promotion_service()
        await self._create_pending_promotion_payment(second_service, 704)
        async with AsyncSessionLocal() as session:
            payment = await PaymentCrud(session).get_by_payment_id("payment-704")
        self.assertEqual(payment.amount, Decimal("100.00"))

    async def test_three_successful_purchases_close_promotion(self):
        service = self._promotion_service()
        for user_id in (801, 802, 803):
            await self._confirm_payment(service, user_id, Decimal("50.00"))

        await self._create_pending_promotion_payment(service, 804)
        async with AsyncSessionLocal() as session:
            payment = await PaymentCrud(session).get_by_payment_id("payment-804")
        self.assertEqual(payment.amount, Decimal("100.00"))

    async def test_successful_admin_purchase_does_not_consume_promotion_slot(self):
        with patch.dict(os.environ, {"ADM_ADS": "9011"}, clear=False):
            service = self._promotion_service()
            await self._confirm_payment(service, 9011, Decimal("100.00"))
            await self._create_pending_promotion_payment(service, 9012)

        async with AsyncSessionLocal() as session:
            payment = await PaymentCrud(session).get_by_payment_id("payment-9012")
        self.assertEqual(payment.amount, Decimal("50.00"))

    async def test_previous_successful_purchases_are_counted(self):
        async with AsyncSessionLocal() as session:
            session.add_all(
                [
                    UserModel(user_id=user_id, payment_ok=True)
                    for user_id in (1001, 1002, 1003)
                ]
            )
            await session.commit()

        service = self._promotion_service()
        await self._create_pending_promotion_payment(service, 1004)
        async with AsyncSessionLocal() as session:
            payment = await PaymentCrud(session).get_by_payment_id("payment-1004")
        self.assertEqual(payment.amount, Decimal("100.00"))

    async def test_stale_canceled_status_does_not_release_successful_reservation(self):
        service = self._promotion_service()
        await self._confirm_payment(service, 1101, Decimal("50.00"))

        await service._cancel_attempt(1101, "payment-1101")

        async with AsyncSessionLocal() as session:
            crud = PaymentCrud(session)
            payment = await crud.get_by_payment_id("payment-1101")
            reservation = await crud.get_promotion_reservation(payment.id)
            user = await UserCrud(session).get_user(1101)
        self.assertEqual(payment.status, "succeeded")
        self.assertEqual(reservation.status, "succeeded")
        self.assertTrue(user.payment_ok)

    async def test_invalid_or_empty_first_free_falls_back_to_standard_amount(self):
        service = self._promotion_service()
        for index, value in enumerate((None, "", "not-a-price"), start=1):
            service.first_free = value
            self.assertEqual(
                await service.get_current_amount(1200 + index),
                Decimal("100.00"),
            )

    async def test_price_preview_detects_amount_change_before_payment_creation(self):
        service = self._promotion_service()
        self.assertEqual(
            await service.get_current_amount(1301),
            Decimal("50.00"),
        )

        for user_id in (1302, 1303, 1304):
            await self._create_pending_promotion_payment(service, user_id)
        await self._create_pending_promotion_payment(service, 1301)

        async with AsyncSessionLocal() as session:
            payment = await PaymentCrud(session).get_by_payment_id("payment-1301")
        self.assertEqual(payment.amount, Decimal("100.00"))
        self.assertTrue(
            service.consume_price_change(1301, payment.amount)
        )
        self.assertFalse(
            service.consume_price_change(1301, Decimal("100.00"))
        )

    async def test_atomic_success_creates_first_delivery_and_preserves_existing_progress(self):
        await add_attempt()
        async with AsyncSessionLocal() as session:
            existing = LessonDeliveryModel(
                user_id=33,
                lesson_number=1,
                materials=[{"type": "text", "text": "started"}],
                next_item=1,
                finished=False,
                auto_pending=False,
            )
            session.add(existing)
            await session.commit()

            users = UserCrud(session)
            self.assertTrue(await users.mark_payment_succeeded(33, "payment-33"))
            self.assertFalse(await users.mark_payment_succeeded(33, "payment-33"))
            with self.assertRaisesRegex(ValueError, "already purchased"):
                await users.set_payment_pending(33, "user", "another-payment")

            delivery = await session.get(LessonDeliveryModel, (33, 1))
            user = await users.get_user(33)
            attempt = await PaymentCrud(session).get_by_payment_id("payment-33")
            self.assertTrue(user.payment_ok)
            self.assertTrue(delivery.auto_pending)
            self.assertEqual(delivery.next_item, 1)
            self.assertEqual(delivery.materials[0]["text"], "started")
            self.assertEqual(attempt.status, "succeeded")

    async def test_two_database_attempts_cannot_be_active_for_one_user(self):
        async with AsyncSessionLocal() as session:
            crud = PaymentCrud(session)
            await crud.create_payment_attempt(33, Decimal("50"), "key-one", {})
            with self.assertRaises(IntegrityError):
                await crud.create_payment_attempt(33, Decimal("60"), "key-two", {})

    async def test_create_all_adds_new_tables_without_changing_legacy_user_data(self):
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        try:
            async with engine.begin() as connection:
                await connection.execute(
                    text(
                        "CREATE TABLE users ("
                        "id INTEGER PRIMARY KEY, user_id BIGINT NOT NULL UNIQUE, "
                        "user_name VARCHAR(255), payment_id VARCHAR(64), "
                        "payment_ok BOOLEAN NOT NULL, create_date DATE)"
                    )
                )
                await connection.execute(
                    text(
                        "INSERT INTO users "
                        "(id,user_id,user_name,payment_id,payment_ok) "
                        "VALUES (1,33,'old-user','old-payment',0)"
                    )
                )
                await connection.run_sync(Base.metadata.create_all)
                row = (
                    await connection.execute(
                        text(
                            "SELECT user_id,payment_id,payment_ok FROM users "
                            "WHERE user_id=33"
                        )
                    )
                ).one()
                tables = set(
                    (
                        await connection.execute(
                            text("SELECT name FROM sqlite_master WHERE type='table'")
                        )
                    ).scalars()
                )
            self.assertEqual(row, (33, "old-payment", 0))
            self.assertIn("course_payments", tables)
            self.assertIn("legacy_payment_reviews", tables)
            self.assertIn("users", tables)
        finally:
            await engine.dispose()

    async def test_parallel_requests_reuse_same_attempt_key_and_payload(self):
        service = PaymentService()
        service.amount = "125.50"
        service.shop_id, service.secret_key = "test-shop", "test-key"
        created = provider_payment(status="pending")
        pending = provider_payment(status="pending", value="125.50")
        with patch.object(service, "_configure_yookassa"), \
            patch("tgbot.services.payment.Payment.create", return_value=created) as create, \
            patch("tgbot.services.payment.Payment.find_one", return_value=pending):
            first, second = await asyncio.gather(
                service.create_payment(33, "name"),
                service.create_payment(33, "name"),
            )

        self.assertEqual(first, ("payment-33", "https://pay.example/current"))
        self.assertEqual(second, first)
        create.assert_called_once()
        payload, idempotency_key = create.call_args.args
        self.assertEqual(payload["amount"], {"value": "125.50", "currency": "RUB"})
        self.assertTrue(idempotency_key)
        async with AsyncSessionLocal() as session:
            attempt = await PaymentCrud(session).get_by_payment_id("payment-33")
            self.assertEqual(attempt.idempotency_key, idempotency_key)
            self.assertEqual(attempt.amount, Decimal("125.50"))

    async def test_create_crash_before_binding_retries_identical_payload_and_key(self):
        service = PaymentService()
        service.amount = "88.25"
        service.shop_id, service.secret_key = "test-shop", "test-key"
        api_result = provider_payment(
            payment_id="created-once", status="pending", value="88.25"
        )
        with patch.object(service, "_configure_yookassa"), \
            patch("tgbot.services.payment.Payment.create", return_value=api_result) as create:
            with patch.object(
                PaymentCrud,
                "bind_provider_payment",
                new_callable=AsyncMock,
                side_effect=RuntimeError("crash after provider create"),
            ):
                with self.assertRaisesRegex(RuntimeError, "crash after provider create"):
                    await service.create_payment(33, "name")

            async with AsyncSessionLocal() as session:
                first_attempt = await PaymentCrud(session).get_active_payment(33)
                self.assertEqual(first_attempt.status, "creating")
                self.assertIsNone(first_attempt.payment_id)
                first_payload = first_attempt.request_payload
                first_key = first_attempt.idempotency_key

            service.amount = "999.00"  # Existing attempts must ignore changed env.
            payment_id, _ = await service.create_payment(33, "name")

        self.assertEqual(payment_id, "created-once")
        self.assertEqual(create.call_count, 2)
        self.assertEqual(create.call_args_list[0].args, create.call_args_list[1].args)
        self.assertEqual(create.call_args_list[0].args[0], first_payload)
        self.assertEqual(create.call_args_list[0].args[1], first_key)

    async def test_temporary_yookassa_create_error_keeps_attempt_for_retry(self):
        service = PaymentService()
        service.amount = "125.50"
        service.shop_id, service.secret_key = "test-shop", "test-key"
        with patch.object(service, "_configure_yookassa"), patch(
            "tgbot.services.payment.Payment.create",
            side_effect=RuntimeError("temporary API outage"),
        ):
            with self.assertRaisesRegex(RuntimeError, "temporary API outage"):
                await service.create_payment(33, "name")

        async with AsyncSessionLocal() as session:
            attempt = await PaymentCrud(session).get_active_payment(33)
            self.assertIsNotNone(attempt)
            self.assertEqual(attempt.status, "creating")
            self.assertIsNone(attempt.payment_id)
            first_key = attempt.idempotency_key
            first_payload = attempt.request_payload

        result = provider_payment(status="pending")
        with patch.object(service, "_configure_yookassa"), patch(
            "tgbot.services.payment.Payment.create", return_value=result
        ) as create:
            await service.create_payment(33, "name")
        self.assertEqual(create.call_args.args, (first_payload, first_key))

    async def test_succeeded_wrong_amount_does_not_report_course_already_purchased(self):
        await add_attempt()
        service = PaymentService()
        service.shop_id, service.secret_key = "test-shop", "test-key"
        service._active_bot = AsyncMock()
        wrong = provider_payment(value="125.49")
        with patch.object(service, "_configure_yookassa"), patch(
            "tgbot.services.payment.Payment.find_one", return_value=wrong
        ), patch(
            "tgbot.services.payment.notify_admins", new_callable=AsyncMock,
            return_value=True,
        ), patch.object(service, "start_payment_monitor"):
            with self.assertRaises(PaymentNeedsReview):
                await service.create_payment(33, "name", bot=service._active_bot)

        async with AsyncSessionLocal() as session:
            self.assertFalse((await UserCrud(session).get_user(33)).payment_ok)

    async def test_succeeded_payment_after_price_change_uses_saved_amount(self):
        await add_attempt(amount=Decimal("125.50"))
        service = PaymentService()
        service.amount = "999.00"
        service.shop_id, service.secret_key = "test-shop", "test-key"
        succeeded = provider_payment(value="125.50")
        with patch.object(service, "_configure_yookassa"), \
            patch("tgbot.services.payment.Payment.find_one", return_value=succeeded), \
            patch("tgbot.services.payment.Payment.create") as create:
            with self.assertRaises(CourseAlreadyPurchased):
                await service.create_payment(33, "name")
        create.assert_not_called()
        async with AsyncSessionLocal() as session:
            user = await UserCrud(session).get_user(33)
            self.assertTrue(user.payment_ok)

    async def test_wrong_amount_does_not_unlock_and_notifies_admin_once(self):
        attempt = await add_attempt()
        service = PaymentService()
        service._active_bot = AsyncMock()
        wrong = provider_payment(value="125.49")
        with patch("tgbot.services.payment.notify_admins", new_callable=AsyncMock) as notify:
            await service._complete_succeeded(attempt, "payment-33", None, wrong)
            await service._complete_succeeded(attempt, "payment-33", None, wrong)

        async with AsyncSessionLocal() as session:
            user = await UserCrud(session).get_user(33)
            delivery = await session.get(LessonDeliveryModel, (33, 1))
            saved_attempt = await PaymentCrud(session).get_by_payment_id("payment-33")
            self.assertFalse(user.payment_ok)
            self.assertIsNone(delivery)
            self.assertTrue(saved_attempt.review_required)
            self.assertEqual(saved_attempt.status, "amount_mismatch")
        notify.assert_called_once()

    async def test_valid_provider_confirmation_clears_review_and_succeeds(self):
        attempt = await add_attempt()
        async with AsyncSessionLocal() as session:
            saved = await PaymentCrud(session).get_by_id(attempt.id)
            saved.status = "unknown_status"
            saved.review_required = True
            await session.commit()

        service = PaymentService()
        bot = AsyncMock()
        with patch.object(service, "_notify_and_deliver", new_callable=AsyncMock) as notify:
            self.assertTrue(
                await service._complete_succeeded(
                    attempt,
                    "payment-33",
                    bot,
                    provider_payment(),
                )
            )

        notify.assert_awaited_once_with(33, bot)
        async with AsyncSessionLocal() as session:
            saved = await PaymentCrud(session).get_by_id(attempt.id)
            user = await UserCrud(session).get_user(33)
            self.assertEqual(saved.status, "succeeded")
            self.assertFalse(saved.review_required)
            self.assertTrue(user.payment_ok)

    async def test_repeated_succeeded_confirmation_preserves_progress_and_status(self):
        attempt = await add_attempt()
        async with AsyncSessionLocal() as session:
            delivery = LessonDeliveryModel(
                user_id=33,
                lesson_number=1,
                materials=[
                    {"type": "text", "text": "sent"},
                    {"type": "video", "file_id": "next"},
                ],
                next_item=1,
                finished=False,
                auto_pending=False,
            )
            session.add(delivery)
            await session.commit()
            self.assertTrue(
                await UserCrud(session).mark_payment_succeeded(33, "payment-33")
            )
            delivery = await session.get(LessonDeliveryModel, (33, 1))
            delivery.auto_pending = False
            await session.commit()

        service = PaymentService()
        bot = AsyncMock()
        with patch.object(service, "_notify_and_deliver", new_callable=AsyncMock) as notify:
            self.assertFalse(
                await service._complete_succeeded(
                    attempt,
                    "payment-33",
                    bot,
                    provider_payment(),
                )
            )

        notify.assert_not_awaited()
        async with AsyncSessionLocal() as session:
            user = await UserCrud(session).get_user(33)
            saved = await PaymentCrud(session).get_by_id(attempt.id)
            delivery = await session.get(LessonDeliveryModel, (33, 1))
            self.assertTrue(user.payment_ok)
            self.assertEqual(saved.status, "succeeded")
            self.assertFalse(saved.review_required)
            self.assertEqual(delivery.next_item, 1)
            self.assertEqual(delivery.materials[0]["text"], "sent")
            self.assertFalse(delivery.auto_pending)

    async def test_terminal_payment_status_cannot_be_reactivated(self):
        await add_attempt()
        async with AsyncSessionLocal() as session:
            crud = PaymentCrud(session)
            await crud.update_status("payment-33", "succeeded")
            saved = await crud.update_status(
                "payment-33",
                "pending",
                review_required=True,
            )

        self.assertEqual(saved.status, "succeeded")
        self.assertFalse(saved.review_required)

    async def test_stale_review_task_does_not_change_terminal_payment(self):
        attempt = await add_attempt()
        async with AsyncSessionLocal() as session:
            await PaymentCrud(session).update_status(
                "payment-33",
                "canceled",
                review_required=False,
            )

        service = PaymentService()
        service._active_bot = AsyncMock()
        with patch(
            "tgbot.services.payment.notify_admins",
            new_callable=AsyncMock,
        ) as notify:
            await service._require_attempt_review(
                attempt.id,
                "amount_mismatch",
                "stale task",
            )

        notify.assert_not_awaited()
        async with AsyncSessionLocal() as session:
            saved = await PaymentCrud(session).get_by_id(attempt.id)
            self.assertEqual(saved.status, "canceled")
            self.assertFalse(saved.review_required)

    async def test_failed_admin_notice_remains_pending_until_delivery_succeeds(self):
        attempt = await add_attempt()
        service = PaymentService()
        service._active_bot = AsyncMock()
        wrong = provider_payment(value="125.49")
        with patch(
            "tgbot.services.payment.notify_admins",
            new_callable=AsyncMock,
            return_value=False,
        ):
            await service._complete_succeeded(attempt, "payment-33", None, wrong)

        async with AsyncSessionLocal() as session:
            saved = await PaymentCrud(session).get_by_payment_id("payment-33")
            self.assertTrue(saved.review_required)
            self.assertFalse(saved.review_notified)

        with patch(
            "tgbot.services.payment.notify_admins",
            new_callable=AsyncMock,
            return_value=True,
        ) as notify, patch.object(service, "start_payment_monitor"):
            await service.recover_pending_payments(service._active_bot)
        notify.assert_awaited_once()
        async with AsyncSessionLocal() as session:
            saved = await PaymentCrud(session).get_by_payment_id("payment-33")
            self.assertTrue(saved.review_notified)

    async def test_amount_mismatch_stays_in_automatic_api_reconciliation(self):
        await add_attempt()
        service = PaymentService()
        service.shop_id, service.secret_key = "test-shop", "test-key"
        service._active_bot = AsyncMock()
        wrong = provider_payment(value="125.49")
        with patch("tgbot.services.payment.Payment.find_one", return_value=wrong), \
            patch(
                "tgbot.services.payment.notify_admins",
                new_callable=AsyncMock,
                return_value=True,
            ), patch(
                "tgbot.services.payment.asyncio.sleep",
                new_callable=AsyncMock,
                side_effect=asyncio.CancelledError(),
            ):
            with self.assertRaises(asyncio.CancelledError):
                await service._wait_for_payment(
                    "payment-33", 33, service._active_bot
                )

    async def test_monitor_keeps_checking_after_more_than_thirty_minutes(self):
        await add_attempt()
        service = PaymentService()
        service.shop_id, service.secret_key = "test-shop", "test-key"
        service._active_bot = AsyncMock()
        pending = provider_payment(status="pending")
        succeeded = provider_payment(status="succeeded")
        with patch(
            "tgbot.services.payment.Payment.find_one",
            side_effect=[pending] * 121 + [succeeded],
        ) as find_one, patch(
            "tgbot.services.payment.asyncio.sleep",
            new_callable=AsyncMock,
        ):
            await service._wait_for_payment("payment-33", 33, service._active_bot)
        self.assertEqual(find_one.call_count, 122)
        async with AsyncSessionLocal() as session:
            self.assertTrue((await UserCrud(session).get_user(33)).payment_ok)

    async def test_recovery_loop_rechecks_payment_monitor_without_restart(self):
        service = PaymentService()
        service.recover_pending_payments = AsyncMock()
        with patch(
            "tgbot.services.payment.asyncio.sleep",
            new_callable=AsyncMock,
            side_effect=[None, asyncio.CancelledError()],
        ):
            with self.assertRaises(asyncio.CancelledError):
                await service.recovery_loop(AsyncMock())
        self.assertEqual(service.recover_pending_payments.await_count, 2)

    async def test_new_service_restores_pending_payment_monitor_after_restart(self):
        await add_attempt()
        service = PaymentService()
        bot = AsyncMock()
        with patch.object(service, "start_payment_monitor") as start_monitor:
            await service.recover_pending_payments(bot)
        start_monitor.assert_called_once_with("payment-33", 33, bot)

    async def test_canceled_payment_is_archived_and_cleared_from_recovery(self):
        await add_attempt()
        service = PaymentService()
        service.shop_id, service.secret_key = "test-shop", "test-key"
        service._active_bot = AsyncMock()
        canceled = provider_payment(status="canceled")
        with patch("tgbot.services.payment.Payment.find_one", return_value=canceled):
            await service._wait_for_payment("payment-33", 33, service._active_bot)
        async with AsyncSessionLocal() as session:
            user = await UserCrud(session).get_user(33)
            attempt = await PaymentCrud(session).get_by_payment_id("payment-33")
            self.assertIsNone(user.payment_id)
            self.assertEqual(attempt.status, "canceled")

        with patch.object(service, "start_payment_monitor") as start_monitor:
            await service.recover_pending_payments(service._active_bot)
        start_monitor.assert_not_called()

    async def test_waiting_for_capture_reuses_existing_payment(self):
        await add_attempt()
        service = PaymentService()
        service.shop_id, service.secret_key = "test-shop", "test-key"
        waiting = provider_payment(status="waiting_for_capture")
        with patch.object(service, "_configure_yookassa"), \
            patch("tgbot.services.payment.Payment.find_one", return_value=waiting), \
            patch("tgbot.services.payment.Payment.create") as create:
            result = await service.create_payment(33, "name")
        self.assertEqual(result[0], "payment-33")
        create.assert_not_called()

    async def test_canceled_attempt_is_archived_then_replaced_on_next_request(self):
        await add_attempt()
        service = PaymentService()
        service.amount = "125.50"
        service.shop_id, service.secret_key = "test-shop", "test-key"
        new_provider_payment = provider_payment(
            payment_id="payment-new",
            status="pending",
            value="125.50",
        )
        canceled = provider_payment(status="canceled")
        with patch.object(service, "_configure_yookassa"), \
            patch("tgbot.services.payment.Payment.find_one", return_value=canceled), \
            patch(
                "tgbot.services.payment.Payment.create",
                return_value=new_provider_payment,
            ) as create:
            payment_id, _ = await service.create_payment(33, "name")

        self.assertEqual(payment_id, "payment-new")
        create.assert_called_once()
        async with AsyncSessionLocal() as session:
            old_attempt = await PaymentCrud(session).get_by_payment_id("payment-33")
            new_attempt = await PaymentCrud(session).get_by_payment_id("payment-new")
            self.assertEqual(old_attempt.status, "canceled")
            self.assertEqual(new_attempt.status, "pending")

    async def test_expired_unknown_idempotency_attempt_waits_for_reconciliation(self):
        attempt = await add_attempt(payment_id=None, status="creating")
        async with AsyncSessionLocal() as session:
            await session.execute(
                update(CoursePaymentModel)
                .where(CoursePaymentModel.id == attempt.id)
                .values(created_at=datetime.utcnow() - timedelta(hours=24))
            )
            await session.commit()

        service = PaymentService()
        service._active_bot = AsyncMock()
        with patch("tgbot.services.payment.Payment.create") as create:
            with self.assertRaises(PaymentNeedsReview):
                await service.create_payment(33, "name", bot=service._active_bot)
        create.assert_not_called()
        async with AsyncSessionLocal() as session:
            saved = await PaymentCrud(session).get_by_id(attempt.id)
            self.assertTrue(saved.review_required)
            self.assertEqual(saved.status, "reconciliation_required")

    async def test_unknown_provider_status_never_creates_another_payment(self):
        await add_attempt()
        service = PaymentService()
        service.shop_id, service.secret_key = "test-shop", "test-key"
        service._active_bot = AsyncMock()
        unknown = provider_payment(status="processing")
        with patch.object(service, "_configure_yookassa"), \
            patch("tgbot.services.payment.Payment.find_one", return_value=unknown), \
            patch("tgbot.services.payment.Payment.create") as create, \
            patch.object(service, "start_payment_monitor") as start_monitor:
            with self.assertRaises(PaymentNeedsReview):
                await service.create_payment(33, "name", bot=service._active_bot)
        create.assert_not_called()
        start_monitor.assert_called_once_with("payment-33", 33, service._active_bot)
        async with AsyncSessionLocal() as session:
            attempt = await PaymentCrud(session).get_by_payment_id("payment-33")
            self.assertTrue(attempt.review_required)

    async def test_concurrent_confirmation_changes_payment_and_delivery_once(self):
        await add_attempt()

        async def confirm():
            async with AsyncSessionLocal() as session:
                return await UserCrud(session).mark_payment_succeeded(33, "payment-33")

        results = await asyncio.gather(confirm(), confirm())
        self.assertEqual(sorted(results), [False, True])
        async with AsyncSessionLocal() as session:
            deliveries = (
                await session.execute(select(LessonDeliveryModel))
            ).scalars().all()
            self.assertEqual(len(deliveries), 1)

    async def test_legacy_success_without_historical_amount_stays_unconfirmed(self):
        async with AsyncSessionLocal() as session:
            session.add(UserModel(user_id=33, payment_id="legacy-33", payment_ok=False))
            await session.commit()

        service = PaymentService()
        service.shop_id, service.secret_key = "test-shop", "test-key"
        service._active_bot = AsyncMock()
        actual = provider_payment(payment_id="legacy-33", value="87.00")
        with patch("tgbot.services.payment.Payment.find_one", return_value=actual), \
            patch("tgbot.services.payment.notify_admins", new_callable=AsyncMock), \
            patch(
                "tgbot.services.payment.asyncio.sleep",
                new_callable=AsyncMock,
                side_effect=asyncio.CancelledError(),
            ):
            with self.assertRaises(asyncio.CancelledError):
                await service._wait_for_payment(
                    "legacy-33", 33, service._active_bot
                )

        async with AsyncSessionLocal() as session:
            user = await UserCrud(session).get_user(33)
            review = await PaymentCrud(session).get_legacy_review("legacy-33")
            self.assertFalse(user.payment_ok)
            self.assertEqual(review.status, "historical_amount_unknown")
            self.assertIsNone(review.expected_amount)
            self.assertIsNone(await PaymentCrud(session).get_by_payment_id("legacy-33"))

        self.assertFalse(hasattr(service, "manually_confirm_legacy_payment"))
        from tgbot.handlers import admin as admin_handlers
        self.assertFalse(hasattr(admin_handlers, "confirm_legacy_payment"))

    async def test_legacy_success_uses_saved_historical_amount_automatically(self):
        async with AsyncSessionLocal() as session:
            session.add(UserModel(user_id=33, payment_id="legacy-33", payment_ok=False))
            session.add(
                LegacyPaymentReviewModel(
                    payment_id="legacy-33",
                    user_id=33,
                    status="manually_confirmed",
                    observed_amount=Decimal("87.00"),
                    currency="RUB",
                    expected_amount=Decimal("87.00"),
                )
            )
            await session.commit()

        service = PaymentService()
        service.shop_id, service.secret_key = "test-shop", "test-key"
        service._active_bot = AsyncMock()
        actual = provider_payment(payment_id="legacy-33", value="87.00")
        with patch("tgbot.services.payment.Payment.find_one", return_value=actual), \
            patch("tgbot.services.payment.notify_admins", new_callable=AsyncMock):
            await service._wait_for_payment("legacy-33", 33, service._active_bot)

        async with AsyncSessionLocal() as session:
            user = await UserCrud(session).get_user(33)
            review = await PaymentCrud(session).get_legacy_review("legacy-33")
            record = await PaymentCrud(session).get_by_payment_id("legacy-33")
            self.assertTrue(user.payment_ok)
            self.assertEqual(review.expected_amount, Decimal("87.00"))
            self.assertEqual(record.amount, Decimal("87.00"))

    async def test_recovery_ignores_stale_creating_task_after_attempt_status_changes(self):
        attempt = await add_attempt(payment_id=None, status="creating")
        async with AsyncSessionLocal() as session:
            record = await PaymentCrud(session).get_by_id(attempt.id)
            record.status = "pending"
            await session.commit()

        service = PaymentService()
        with patch("tgbot.services.payment.Payment.create") as create:
            await service._resume_creating_attempt(attempt.id, AsyncMock())
        create.assert_not_called()

    async def test_already_paid_user_cannot_create_another_attempt(self):
        async with AsyncSessionLocal() as session:
            session.add(UserModel(user_id=33, payment_id="old", payment_ok=True))
            await session.commit()
        service = PaymentService()
        with patch("tgbot.services.payment.Payment.create") as create:
            with self.assertRaises(CourseAlreadyPurchased):
                await service.create_payment(33, "name")
        create.assert_not_called()


if __name__ == "__main__":
    unittest.main()
