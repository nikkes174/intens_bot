from __future__ import annotations

from aiogram import F, Router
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


admin_router = Router()
admin_router.message.filter(AdminFilter(), F.chat.type == "private")
admin_router.callback_query.filter(AdminFilter(), F.message.chat.type == "private")


async def show_admin_lessons(message: Message):
    async with AsyncSessionLocal() as session:
        lessons = await LessonCrud(session).get_lessons()
    await message.answer(
        "⚙️ <b>Управление курсом</b>\n\nВыберите урок для настройки.",
        reply_markup=admin_lessons_keyboard(lessons),
    )


@admin_router.message(Command("admin"))
async def admin_start(message: Message, state: FSMContext):
    await state.clear()
    await show_admin_lessons(message)


@admin_router.callback_query(F.data == "admin_lessons")
async def admin_lessons(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    await state.clear()
    await show_admin_lessons(callback.message)


def _callback_lesson_number(data: str) -> int | None:
    try:
        number = int(data.split(":", 1)[1])
    except (ValueError, IndexError):
        return None
    return number if number in range(1, 7) else None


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

    await callback.answer()
    await state.clear()
    await state.set_state(AdminLessonStates.waiting_materials)
    await state.update_data(lesson_number=number, materials=[])
    await callback.message.answer(
        f"📂 <b>Загрузка урока №{number}</b>\n\n"
        "Отправьте материалы по одному или альбомом. Поддерживаются текст, "
        "фото, видео, документы, аудио, голосовые сообщения, анимации и "
        "видеосообщения.\n\n"
        "После окончания нажмите «Сохранить урок». Новый набор заменит предыдущий.",
        reply_markup=admin_upload_keyboard(),
    )


@admin_router.message(AdminLessonStates.waiting_materials)
async def upload_material(message: Message, state: FSMContext):
    material = extract_material(message)
    if material is None:
        await message.answer("Этот тип материала не поддерживается.")
        return

    data = await state.get_data()
    materials = list(data.get("materials", []))
    materials.append(material)
    await state.update_data(materials=materials)
    await message.answer(
        f"✅ Материал №{len(materials)} добавлен.",
        reply_markup=admin_upload_keyboard(),
    )


@admin_router.callback_query(
    AdminLessonStates.waiting_materials,
    F.data == "admin_save_lesson",
)
async def save_lesson(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    number = data.get("lesson_number")
    materials = data.get("materials", [])
    if number not in range(1, 7) or not materials:
        await callback.answer("Сначала загрузите материалы.", show_alert=True)
        return

    async with AsyncSessionLocal() as session:
        await LessonCrud(session).publish_lesson(number, materials)

    await state.clear()
    await callback.answer("Урок сохранён")
    await callback.message.answer(
        f"✅ Урок №{number} опубликован.\nМатериалов: {len(materials)}",
        reply_markup=admin_lesson_keyboard(number),
    )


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


@admin_router.callback_query(
    AdminLessonStates.waiting_materials,
    F.data == "admin_cancel_upload",
)
async def cancel_upload(callback: CallbackQuery, state: FSMContext):
    await callback.answer("Загрузка отменена")
    await state.clear()
    await show_admin_lessons(callback.message)
