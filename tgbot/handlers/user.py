import logging
from contextlib import suppress
from html import escape

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, Message

from tgbot.db.crud_intro import IntroCrud
from tgbot.db.crud_lessons import LessonCrud
from tgbot.db.crud_users import UserCrud
from tgbot.db.db import AsyncSessionLocal
from tgbot.handlers.handlers_texts import (
    ACCES_HANDLER,
    course_details_text,
    format_course_amount,
)
from tgbot.keyboards.inline import (
    access_kb,
    course_intro_keyboard,
    first_start_keyboard,
    resume_course_keyboard,
)
from tgbot.services.lessons import resume_course, send_lesson
from tgbot.services.delivery_errors import handle_delivery_error
from tgbot.services.payment import (
    CourseAlreadyPurchased,
    PaymentNeedsReview,
    payment_service,
)


user_router = Router()
user_router.message.filter(F.chat.type == "private")
user_router.callback_query.filter(F.message.chat.type == "private")


async def _safe_course_call(bot: Bot, user_id: int, function, *args, **kwargs):
    try:
        return await function(*args, **kwargs)
    except Exception as error:
        await handle_delivery_error(bot, user_id, error)
        return False


@user_router.message(CommandStart())
async def user_start(message: Message):
    try:
        await message.delete()
    except Exception:
        pass

    async with AsyncSessionLocal() as session:
        paid = await UserCrud(session).has_successful_payment(message.from_user.id)

    if paid:
        await message.answer(
            "📚 <b>Ваш курс</b>\n\nУ вас уже есть доступ ко всем 6 урокам.",
            reply_markup=resume_course_keyboard(),
        )
        return

    await message.answer(
        ACCES_HANDLER,
        reply_markup=access_kb(),
        parse_mode="HTML",
        disable_web_page_preview=True,
    )


@user_router.callback_query(F.data == "access_ok")
async def access_ok(callback_query: CallbackQuery, bot: Bot):
    await callback_query.answer()
    async with AsyncSessionLocal() as session:
        paid = await UserCrud(session).has_successful_payment(
            callback_query.from_user.id
        )

    if paid:
        await _safe_course_call(
            bot,
            callback_query.from_user.id,
            resume_course,
            bot,
            callback_query.from_user.id,
        )
        return

    async with AsyncSessionLocal() as session:
        video = await IntroCrud(session).get_video()

    if video:
        try:
            await callback_query.message.answer_video(
                video=video,
                reply_markup=course_intro_keyboard(),
            )
        except Exception:
            logging.exception(
                "Could not send course intro video to user %s",
                callback_query.from_user.id,
            )
            await callback_query.message.answer(
                "Добро пожаловать!",
                reply_markup=course_intro_keyboard(),
            )
    else:
        await callback_query.message.answer(
            "Добро пожаловать!",
            reply_markup=course_intro_keyboard(),
        )


@user_router.callback_query(F.data == "course_details")
async def course_details(callback: CallbackQuery, bot: Bot):
    await callback.answer()

    async with AsyncSessionLocal() as session:
        paid = await UserCrud(session).has_successful_payment(
            callback.from_user.id
        )

    if paid:
        await _safe_course_call(
            bot,
            callback.from_user.id,
            resume_course,
            bot,
            callback.from_user.id,
        )
        return

    amount = await payment_service.get_current_amount(callback.from_user.id)
    await callback.message.answer(
        course_details_text(amount),
        reply_markup=first_start_keyboard(),
        parse_mode="HTML",
    )


@user_router.callback_query(F.data == "paying_for_subscriptions")
async def pay_one_month(callback_query: CallbackQuery, bot: Bot):
    await callback_query.answer()

    async with AsyncSessionLocal() as session:
        users = UserCrud(session)
        paid = await users.has_successful_payment(callback_query.from_user.id)
        ready = await LessonCrud(session).course_ready()

    if paid:
        await _safe_course_call(
            bot,
            callback_query.from_user.id,
            resume_course,
            bot,
            callback_query.from_user.id,
        )
        return

    if not ready:
        await callback_query.message.answer(
            "Курс пока недоступен для покупки."
        )
        return

    try:
        payment_id, payment_url = await payment_service.create_payment(
            callback_query.from_user.id,
            callback_query.from_user.username,
            bot=bot,
        )
    except CourseAlreadyPurchased:
        await _safe_course_call(
            bot,
            callback_query.from_user.id,
            resume_course,
            bot,
            callback_query.from_user.id,
        )
        return
    except PaymentNeedsReview:
        await callback_query.message.answer(
            "Не удалось подтвердить оплату.\n"
            "Если деньги были списаны, не оплачивайте курс повторно. "
            "Бот продолжит проверку платежа."
        )
        return
    except Exception:
        await callback_query.message.answer(
            "Не удалось подтвердить оплату.\n"
            "Если деньги были списаны, не оплачивайте курс повторно. "
            "Бот продолжит проверку платежа."
        )
        return

    payment_service.start_payment_monitor(
        payment_id, callback_query.from_user.id, bot
    )
    payment_amount = await payment_service.get_payment_amount(payment_id)
    formatted_amount = format_course_amount(payment_amount)
    price_notice = ""
    if payment_service.consume_price_change(
        callback_query.from_user.id,
        payment_amount,
    ) and formatted_amount:
        price_notice = (
            "⚠️ Акционная стоимость больше недоступна — "
            f"цена курса изменилась на {formatted_amount} ₽.\n\n"
        )
    if not payment_url:
        amount_text = (
            f" на сумму {formatted_amount} ₽" if formatted_amount else ""
        )
        await bot.send_message(
            callback_query.from_user.id,
            f"{price_notice}Для вас уже создан платёж{amount_text}, "
            "но ссылка недоступна. "
            "Если вы открывали её ранее, завершите оплату по ней; "
            "бот продолжит проверять статус.",
        )
        return

    amount_text = f" на сумму {formatted_amount} ₽" if formatted_amount else ""
    text = (
        price_notice +
        f'<a href="{escape(payment_url, quote=True)}">'
        f"👉 Нажмите сюда, чтобы перейти к оплате{amount_text}"
        "</a>\n\n"
        "После успешной оплаты вы получите первый урок и доступ "
        "к остальным материалам курса."
    )
    await bot.send_message(
        callback_query.from_user.id,
        text,
        parse_mode="HTML",
    )


@user_router.callback_query(F.data.startswith("course_lesson:"))
async def open_course_lesson(callback: CallbackQuery, bot: Bot):
    await callback.answer()
    try:
        number = int(callback.data.split(":", 1)[1])
    except (ValueError, IndexError):
        return
    success = await _safe_course_call(
        bot,
        callback.from_user.id,
        send_lesson,
        bot,
        callback.from_user.id,
        number,
    )
    if success:
        with suppress(TelegramBadRequest):
            await callback.message.edit_reply_markup(reply_markup=None)


@user_router.callback_query(F.data == "course_resume")
async def course_resume(callback: CallbackQuery, bot: Bot):
    await callback.answer()
    await _safe_course_call(
        bot,
        callback.from_user.id,
        resume_course,
        bot,
        callback.from_user.id,
    )


@user_router.message(Command("lessons"))
async def course_command(message: Message, bot: Bot):
    await _safe_course_call(
        bot,
        message.from_user.id,
        resume_course,
        bot,
        message.from_user.id,
    )
