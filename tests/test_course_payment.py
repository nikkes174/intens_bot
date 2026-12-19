import os
os.environ.setdefault("DB", "sqlite+aiosqlite:///:memory:")

import asyncio
import sys
from types import ModuleType
import unittest
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, patch

# YooKassa is declared in requirements.txt but is not installed in this local
# test interpreter. These tests replace its network client with mocks.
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

from tgbot.db.crud_users import UserCrud
from tgbot.db.db import AsyncSessionLocal, init_db
from tgbot.db.models import LessonDeliveryModel, LessonModel, UserModel
from tgbot.services.payment import (
    CourseAlreadyPurchased,
    PaymentService,
)


async def reset_database():
    await init_db()
    async with AsyncSessionLocal() as session:
        await session.execute(LessonDeliveryModel.__table__.delete())
        await session.execute(LessonModel.__table__.delete())
        await session.execute(UserModel.__table__.delete())
        await session.commit()


class CoursePaymentTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await reset_database()

    async def test_successful_payment_and_first_delivery_are_saved_together(self):
        async with AsyncSessionLocal() as session:
            session.add(UserModel(user_id=33, payment_id="p33", payment_ok=False))
            await session.commit()

            users = UserCrud(session)
            self.assertTrue(await users.mark_payment_succeeded(33, "p33"))
            self.assertFalse(await users.mark_payment_succeeded(33, "p33"))
            with self.assertRaisesRegex(ValueError, "already purchased"):
                await users.set_payment_pending(33, "user", "another-payment")

            delivery = await session.get(LessonDeliveryModel, (33, 1))
            user = await users.get_user(33)
            self.assertTrue(user.payment_ok)
            self.assertTrue(delivery.auto_pending)
            self.assertFalse(delivery.finished)

    async def test_pending_payment_monitor_is_deduplicated_and_removed(self):
        service = PaymentService()
        service._wait_for_payment = AsyncMock(return_value=None)
        bot = object()

        service.start_payment_monitor("payment-1", 33, bot)
        task = service._tasks["payment-1"]
        service.start_payment_monitor("payment-1", 33, bot)
        self.assertIs(service._tasks["payment-1"], task)

        await task
        await asyncio.sleep(0)
        self.assertNotIn("payment-1", service._tasks)

    async def test_startup_restores_unfinished_payment_monitors(self):
        async with AsyncSessionLocal() as session:
            session.add(UserModel(user_id=33, payment_id="pending-33", payment_ok=False))
            await session.commit()

        service = PaymentService()
        with patch.object(service, "start_payment_monitor") as start_monitor:
            await service.recover_pending_payments(object())

        start_monitor.assert_called_once_with("pending-33", 33, ANY)

    async def test_parallel_payment_requests_reuse_one_pending_payment(self):
        async with AsyncSessionLocal() as session:
            session.add(UserModel(user_id=33, payment_id=None, payment_ok=False))
            await session.commit()

        service = PaymentService()
        service.shop_id = "test-shop"
        service.secret_key = "test-key"
        created = SimpleNamespace(
            id="new-payment",
            confirmation=SimpleNamespace(confirmation_url="new-url"),
        )
        pending = SimpleNamespace(
            status="pending",
            confirmation=SimpleNamespace(confirmation_url="existing-url"),
        )
        with patch.object(service, "_configure_yookassa"), \
            patch("tgbot.services.payment.Payment.create", return_value=created) as create, \
            patch("tgbot.services.payment.Payment.find_one", return_value=pending):
            first, second = await asyncio.gather(
                service.create_payment(33, "name"),
                service.create_payment(33, "name"),
            )

        self.assertEqual(first, ("new-payment", "new-url"))
        self.assertEqual(second, ("new-payment", "existing-url"))
        create.assert_called_once()

    async def test_existing_succeeded_payment_is_confirmed_without_new_charge(self):
        async with AsyncSessionLocal() as session:
            session.add(UserModel(user_id=33, payment_id="paid-33", payment_ok=False))
            await session.commit()

        payment = SimpleNamespace(
            id="paid-33",
            status="succeeded",
            paid=True,
            metadata={"user_id": "33"},
            amount=SimpleNamespace(currency="RUB"),
        )
        service = PaymentService()
        service.shop_id = "test-shop"
        service.secret_key = "test-key"
        with patch.object(service, "_configure_yookassa"), \
            patch("tgbot.services.payment.Payment.find_one", return_value=payment), \
            patch("tgbot.services.payment.Payment.create") as create:
            with self.assertRaises(CourseAlreadyPurchased):
                await service.create_payment(33, "name")

        create.assert_not_called()
        async with AsyncSessionLocal() as session:
            user = await UserCrud(session).get_user(33)
            delivery = await session.get(LessonDeliveryModel, (33, 1))
            self.assertTrue(user.payment_ok)
            self.assertTrue(delivery.auto_pending)


if __name__ == "__main__":
    unittest.main()
