from aiogram.utils.keyboard import InlineKeyboardBuilder


def access_kb():
    builder = InlineKeyboardBuilder()
    builder.button(
        text="✅️‍ПОДТВЕРЖДАЮ✅",
        callback_data="access_ok"
    )
    builder.adjust(1, 1)
    return builder.as_markup()

def first_start_keyboard():
    builder = InlineKeyboardBuilder()
    builder.button(
        text="Оплатить",
        callback_data="paying_for_subscriptions"
    )
    builder.adjust(1)
    return builder.as_markup()


def course_intro_keyboard():
    builder = InlineKeyboardBuilder()
    builder.button(
        text="Подробнее о курсе",
        callback_data="course_details",
    )
    builder.adjust(1)
    return builder.as_markup()


def to_back():
    builder = InlineKeyboardBuilder()
    builder.button(
        text="Назад 🔙️",
        callback_data="back_to"
    )
    builder.adjust(1, 1)
    return builder.as_markup()


def admin_lessons_keyboard(lessons):
    builder = InlineKeyboardBuilder()
    published = {
        lesson.number
        for lesson in lessons
        if lesson.is_published and lesson.materials
    }
    builder.button(
        text="🎬 Стартовое видео",
        callback_data="admin_intro",
    )
    for number in range(1, 7):
        status = "✅" if number in published else "⚪"
        builder.button(
            text=f"{status} Урок №{number}",
            callback_data=f"admin_lesson:{number}",
        )
    builder.adjust(1, 2, 2, 2)
    return builder.as_markup()


def admin_intro_keyboard():
    builder = InlineKeyboardBuilder()
    builder.button(
        text="📂 Загрузить / заменить видео",
        callback_data="admin_intro_upload",
    )
    builder.button(
        text="👁 Просмотреть видео",
        callback_data="admin_intro_preview",
    )
    builder.button(
        text="◀️ Назад",
        callback_data="admin_lessons",
    )
    builder.adjust(1)
    return builder.as_markup()


def admin_intro_cancel_keyboard():
    builder = InlineKeyboardBuilder()
    builder.button(
        text="❌ Отменить",
        callback_data="admin_intro_cancel",
    )
    return builder.as_markup()


def admin_lesson_keyboard(number):
    builder = InlineKeyboardBuilder()
    builder.button(
        text="📂 Загрузить материалы",
        callback_data=f"admin_upload:{number}",
    )
    builder.button(
        text="👁 Просмотреть урок",
        callback_data=f"admin_preview:{number}",
    )
    builder.button(text="◀️ Назад", callback_data="admin_lessons")
    builder.adjust(1)
    return builder.as_markup()


def admin_upload_keyboard(number: int, upload_id: str):
    builder = InlineKeyboardBuilder()
    builder.button(
        text="💾 Сохранить урок",
        callback_data=f"admin_save_lesson:{number}:{upload_id}",
    )
    builder.button(
        text="❌ Отменить",
        callback_data=f"admin_cancel_upload:{number}:{upload_id}",
    )
    builder.adjust(1)
    return builder.as_markup()


def next_lesson_keyboard(number):
    builder = InlineKeyboardBuilder()
    if number < 6:
        builder.button(
            text=f"Следующий урок → №{number + 1}",
            callback_data=f"course_lesson:{number + 1}",
        )
    builder.adjust(1)
    return builder.as_markup()


def resume_course_keyboard():
    builder = InlineKeyboardBuilder()
    builder.button(text="📚 Продолжить обучение", callback_data="course_resume")
    builder.adjust(1)
    return builder.as_markup()
