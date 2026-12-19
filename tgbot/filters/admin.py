from __future__ import annotations

from aiogram.filters import BaseFilter
from aiogram.types import CallbackQuery, Message

from tgbot.config import Config


class AdminFilter(BaseFilter):
    async def __call__(
        self,
        obj: Message | CallbackQuery,
        config: Config,
    ) -> bool:
        return bool(
            obj.from_user
            and obj.from_user.id in config.tg_bot.admin_ids
        )
