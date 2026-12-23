from decimal import Decimal

from config import (
    OFFER_URL,
    PERSONAL_DATA_CONSENT_URL,
    PRIVACY_POLICY_URL,
)


ACCES_HANDLER = f"""
Перед началом использования бота необходимо ознакомиться с юридическими документами.

Нажимая на кнопку «ПОДТВЕРЖДАЮ», Вы подтверждаете своё <a href="{PERSONAL_DATA_CONSENT_URL}">согласие на обработку персональных данных</a> в соответствии с <a href="{PRIVACY_POLICY_URL}">политикой обработки персональных данных</a>.

Также Вы подтверждаете, что ознакомились с <a href="{OFFER_URL}">публичной офертой</a> и принимаете её условия.

"""

START_TEXT = """
✨ <b>Обучающий курс «Обнови свой интерьер»</b>

Вас ждут 6 уроков, которые помогут преобразить ваш интерьер и по-новому взглянуть на оформление пространства.

Каждый урок включает:
🎬 Обучающие видеоматериалы.
📚 PDF-материалы для самостоятельного изучения.

Сразу после оплаты вам станет доступен первый урок. Проходите обучение в удобном для вас темпе, последовательно открывая следующие уроки прямо в Telegram.
"""


def format_course_amount(amount: Decimal | str | None) -> str | None:
    if amount is None:
        return None
    return f"{Decimal(str(amount)):.2f}"


def course_details_text(amount: Decimal | str | None) -> str:
    formatted_amount = format_course_amount(amount)
    if formatted_amount is None:
        return START_TEXT
    return (
        f"{START_TEXT}\n"
        f"💳 <b>Стоимость полного курса — {formatted_amount} ₽</b>\n\n"
        "Единоразовая оплата за все 6 уроков."
    )
