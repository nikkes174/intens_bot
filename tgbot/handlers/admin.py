from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict
from contextlib import suppress
from decimal import Decimal, InvalidOperation
from uuid import uuid4

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from tgbot.db.crud_lessons import LessonCrud
from tgbot.db.db import AsyncSessionLocal
from tgbot.filters.admin import AdminFilter
from tgbot.keyboards.inline import (
    admin_lesson_keyboard,
    admin_lessons_keyboard,
    admin_upload_keyboard,
)
from tgbot.misc.states import AdminLessonStates
from tgbot.services.lesson_materials import extract_material, send_material
from tgbot.services.payment import (
    CourseAlreadyPurchased,
    PaymentNeedsReview,
    payment_service,
)


admin_router = Router()
admin_router.message.filter(AdminFilter(), F.chat.type == "private")
admin_router.callback_query.filter(AdminFilter(), F.message.chat.type == "private")
upload_locks = defaultdict(asyncio.Lock)
upload_save_tasks: set[asyncio.Task] = set()
ALBUM_QUIET_SECONDS = 1.2
ALBUM_MAX_WAIT_SECONDS = 8


async def _is_not_service_command(message: Message) -> bool:
    return not bool(message.text and message.text.startswith("/"))


async def show_admin_lessons(message: Message):
    async with AsyncSessionLocal() as session:
        lessons = await LessonCrud(session).get_lessons()
    await message.answer(
        "⚙️ <b>Управление курсом</b>\n\nВыберите урок для настройки.",
        reply_markup=admin_lessons_keyboard(lessons),
    )


def _callback_lesson_number(data: str) -> int | None:
    try:
        number = int(data.split(":", 1)[1])
    except (ValueError, IndexError):
        return None
    return number if number in range(1, 7) else None


def _parse_upload_callback(data: str) -> tuple[int, str] | None:
    try:
        _, raw_number, upload_id = data.split(":", 2)
        number = int(raw_number)
    except (ValueError, IndexError):
        return None
    if number not in range(1, 7) or not upload_id:
        return None
    return number, upload_id


def ordered_upload_materials(materials: list[dict]) -> list[dict]:
    ordered = sorted(
        materials,
        key=lambda item: item.get("_source_message_id", 0),
    )
    return [
        {
            key: value
            for key, value in item.items()
            if key != "_source_message_id"
        }
        for item in ordered
    ]


async def _matches_upload_session(
    callback: CallbackQuery,
    state: FSMContext,
    data: dict,
) -> tuple[int, str] | None:
    parsed = _parse_upload_callback(callback.data or "")
    if parsed is None:
        await callback.answer("Некорректная кнопка.", show_alert=True)
        return None
    number, upload_id = parsed
    if (
        number != data.get("lesson_number")
        or upload_id != data.get("upload_id")
        or await state.get_state() != AdminLessonStates.waiting_materials.state
    ):
        await callback.answer("Эта кнопка устарела.", show_alert=True)
        return None
    return number, upload_id


@admin_router.message(Command("admin"))
async def admin_start(message: Message, state: FSMContext):
    async with upload_locks[message.from_user.id]:
        await state.clear()
    await show_admin_lessons(message)


@admin_router.message(Command("cancel"))
async def cancel_upload_command(message: Message, state: FSMContext):
    if await state.get_state() == AdminLessonStates.waiting_materials.state:
        async with upload_locks[message.from_user.id]:
            await state.clear()
        await message.answer("Загрузка отменена.")
        await show_admin_lessons(message)
    else:
        await message.answer("Сейчас нет активной загрузки.")


@admin_router.callback_query(F.data == "admin_lessons")
async def admin_lessons(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    async with upload_locks[callback.from_user.id]:
        await state.clear()
    await show_admin_lessons(callback.message)


@admin_router.callback_query(F.data.startswith("admin_lesson:"))
async def admin_lesson(callback: CallbackQuery):
    number = _callback_lesson_number(callback.data)
    if number is None:
        await callback.answer("Некорректный урок", show_alert=True)
        return
    await callback.answer()

    async with AsyncSessionLocal() as session:
        lesson = await LessonCrud(session).get_lesson(number)

    count = len(lesson.materials) if lesson else 0
    status = "Опубликован" if lesson and lesson.is_published else "Не заполнен"
    await callback.message.answer(
        f"<b>Урок №{number}</b>\n\nСтатус: {status}\n"
        f"Количество материалов: {count}",
        reply_markup=admin_lesson_keyboard(number),
    )


@admin_router.callback_query(F.data.startswith("admin_upload:"))
async def start_upload(callback: CallbackQuery, state: FSMContext):
    number = _callback_lesson_number(callback.data)
    if number is None:
        await callback.answer("Некорректный урок", show_alert=True)
        return

    upload_id = uuid4().hex[:12]
    await callback.answer()
    async with upload_locks[callback.from_user.id]:
        await state.clear()
        await state.set_state(AdminLessonStates.waiting_materials)
        await state.update_data(
            lesson_number=number,
            materials=[],
            upload_id=upload_id,
            media_group_last_seen={},
        )
    await callback.message.answer(
        f"📂 <b>Загрузка урока №{number}</b>\n\n"
        "Отправьте материалы по одному или альбомом. Поддерживаются текст, "
        "фото, видео, документы, аудио, голосовые сообщения, анимации и "
        "видеосообщения.\n\n"
        "После окончания нажмите «Сохранить урок». Новый набор заменит предыдущий.",
        reply_markup=admin_upload_keyboard(number, upload_id),
    )


@admin_router.message(AdminLessonStates.waiting_materials, _is_not_service_command)
async def upload_material(message: Message, state: FSMContext):
    material = extract_material(message)
    if material is None:
        await message.answer("Этот тип материала не поддерживается.")
        return

    user_id = message.from_user.id
    async with upload_locks[user_id]:
        if await state.get_state() != AdminLessonStates.waiting_materials.state:
            await message.answer("Загрузка уже завершена или отменена.")
            return
        data = await state.get_data()
        upload_id = data.get("upload_id")
        materials = list(data.get("materials", []))
        material["_source_message_id"] = message.message_id
        materials.append(material)
        group_times = dict(data.get("media_group_last_seen", {}))
        if message.media_group_id:
            group_times[str(message.media_group_id)] = time.monotonic()
        await state.update_data(
            materials=materials,
            media_group_last_seen=group_times,
        )
        number = data.get("lesson_number")

    await message.answer(
        f"✅ Материал добавлен. Всего: {len(materials)}.",
        reply_markup=admin_upload_keyboard(number, upload_id),
    )


async def _save_upload_after_album_settles(
    callback: CallbackQuery,
    state: FSMContext,
    number: int,
    upload_id: str,
) -> None:
    user_id = callback.from_user.id
    deadline = time.monotonic() + ALBUM_MAX_WAIT_SECONDS
    while True:
        await asyncio.sleep(0.2)
        async with upload_locks[user_id]:
            data = await state.get_data()
            if (
                data.get("lesson_number") != number
                or data.get("upload_id") != upload_id
                or await state.get_state()
                != AdminLessonStates.waiting_materials.state
            ):
                return

            now = time.monotonic()
            most_recent_group = max(
                data.get("media_group_last_seen", {}).values(),
                default=0,
            )
            group_is_settling = now - most_recent_group < ALBUM_QUIET_SECONDS
            if group_is_settling and now < deadline:
                continue

            materials = ordered_upload_materials(data.get("materials", []))
            if not materials:
                await callback.message.answer("Сначала загрузите материалы.")
                return

            async with AsyncSessionLocal() as session:
                await LessonCrud(session).publish_lesson(number, materials)
            await state.clear()
            break

    with suppress(TelegramBadRequest):
        await callback.message.edit_reply_markup(reply_markup=None)
    await callback.message.answer(
        f"✅ Урок №{number} опубликован.\nМатериалов: {len(materials)}",
        reply_markup=admin_lesson_keyboard(number),
    )


@admin_router.callback_query(
    AdminLessonStates.waiting_materials,
    F.data.startswith("admin_save_lesson:"),
)
async def save_lesson(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    parsed = await _matches_upload_session(callback, state, data)
    if parsed is None:
        return
    number, upload_id = parsed
    await callback.answer("Обрабатываю материалы альбома…")
    task = asyncio.create_task(
        _save_upload_after_album_settles(callback, state, number, upload_id)
    )
    upload_save_tasks.add(task)

    def finish_save(finished_task: asyncio.Task) -> None:
        upload_save_tasks.discard(finished_task)
        if finished_task.cancelled():
            return
        error = finished_task.exception()
        if error is not None:
            logging.error(
                "Admin lesson save failed",
                exc_info=(type(error), error, error.__traceback__),
            )


    task.add_done_callback(finish_save)


async def cancel_admin_background_tasks() -> None:
    tasks = list(upload_save_tasks)
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


@admin_router.callback_query(
    AdminLessonStates.waiting_materials,
    F.data.startswith("admin_cancel_upload:"),
)
async def cancel_upload(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    parsed = await _matches_upload_session(callback, state, data)
    if parsed is None:
        return

    async with upload_locks[callback.from_user.id]:
        latest_data = await state.get_data()
        if latest_data.get("upload_id") != parsed[1]:
            await callback.answer("Эта кнопка устарела.", show_alert=True)
            return
        await state.clear()

    await callback.answer("Загрузка отменена")
    with suppress(TelegramBadRequest):
        await callback.message.edit_reply_markup(reply_markup=None)
    await show_admin_lessons(callback.message)


@admin_router.callback_query(
    F.data.startswith("admin_save_lesson:")
    | F.data.startswith("admin_cancel_upload:")
    | F.data.in_({"admin_save_lesson", "admin_cancel_upload"})
)
async def stale_upload_button(callback: CallbackQuery):
    await callback.answer("Эта кнопка устарела.", show_alert=True)


@admin_router.callback_query(F.data.startswith("admin_preview:"))
async def preview_lesson(callback: CallbackQuery):
    number = _callback_lesson_number(callback.data)
    if number is None:
        await callback.answer("Некорректный урок", show_alert=True)
        return
    await callback.answer()

    async with AsyncSessionLocal() as session:
        lesson = await LessonCrud(session).get_lesson(number)
        materials = list(lesson.materials) if lesson else []

    if not materials:
        await callback.message.answer("В этом уроке пока нет материалов.")
        return

    await callback.message.answer(f"👁 <b>Предпросмотр урока №{number}</b>")
    for material in materials:
        await send_material(callback.bot, callback.from_user.id, material)
    await callback.message.answer(
        "Конец предпросмотра.",
        reply_markup=admin_lesson_keyboard(number),
    )


@admin_router.message(Command("confirm_payment"))
async def confirm_legacy_payment(message: Message, bot: Bot):
    parts = (message.text or "").split()
    if len(parts) != 3:
        await message.answer(
            "Формат: /confirm_payment <payment_id> <expected_amount>. "
            "Сверьте сумму с учётными данными перед подтверждением."
        )
        return
    try:
        expected_amount = Decimal(parts[2])
        if not expected_amount.is_finite() or expected_amount <= 0:
            raise InvalidOperation
        confirmed = await payment_service.manually_confirm_legacy_payment(
            parts[1], expected_amount, bot
        )
    except CourseAlreadyPurchased:
        await message.answer("У пользователя уже есть доступ к курсу.")
        return
    except (ValueError, InvalidOperation, PaymentNeedsReview) as error:
        await message.answer(f"Платёж не подтверждён: {error}")
        return
    except Exception:
        await message.answer("Не удалось проверить платёж. История сохранена.")
        return

    if confirmed:
        await message.answer("Платёж подтверждён, первый урок поставлен в очередь.")
    else:
        await message.answer("Сумма не совпала. Доступ не открыт; запись оставлена для сверки.")
