import asyncio
import inspect
import logging
import betterlogging as bl

from aiogram.types import (
    BotCommand,
    BotCommandScopeChat,
    BotCommandScopeDefault,
    MenuButtonCommands,
)
from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import MemoryStorage, SimpleEventIsolation

try:
    from aiogram.client.default import DefaultBotProperties
except ImportError:  # aiogram 3.1 exposes defaults directly on Bot.
    DefaultBotProperties = None

from tgbot.config import load_config, Config
from tgbot.db.db import init_db
from tgbot.handlers.admin import admin_router, cancel_admin_background_tasks
from tgbot.handlers.user import user_router
from tgbot.middlewares.config import ConfigMiddleware
from tgbot.services.payment import payment_service


async def on_startup(bot: Bot, admin_ids: list[int]):
    commands = [
        BotCommand(command="start", description="Главное меню"),
        BotCommand(command="lessons", description="Мои уроки"),
    ]
    await bot.set_my_commands(commands, scope=BotCommandScopeDefault())

    for admin_id in admin_ids:
        try:
            await bot.set_my_commands(
                [
                    *commands,
                    BotCommand(command="admin", description="Управление курсом"),
                    BotCommand(
                        command="confirm_payment",
                        description="Сверить старый платёж",
                    ),
                    BotCommand(command="cancel", description="Отменить загрузку"),
                ],
                scope=BotCommandScopeChat(chat_id=admin_id),
            )
        except Exception:
            logging.exception("Failed to configure admin commands")

    await bot.set_chat_menu_button(menu_button=MenuButtonCommands())



def register_global_middlewares(dp: Dispatcher, config: Config, session_pool=None):
    middleware_types = [
        ConfigMiddleware(config),
    ]

    for middleware_type in middleware_types:
        dp.message.outer_middleware(middleware_type)
        dp.callback_query.outer_middleware(middleware_type)


def setup_logging():
    log_level = logging.INFO
    bl.basic_colorized_config(level=log_level)
    logging.basicConfig(
        level=logging.INFO,
        format="%(filename)s:%(lineno)d #%(levelname)-8s [%(asctime)s] - %(name)s - %(message)s",
    )
    logger = logging.getLogger(__name__)
    logger.info("Starting bot")


async def main():
    setup_logging()
    config = load_config(".env")
    storage = MemoryStorage()
    bot_kwargs = {"token": config.tg_bot.token}
    if DefaultBotProperties is not None and "default" in inspect.signature(Bot).parameters:
        bot_kwargs["default"] = DefaultBotProperties(parse_mode="HTML")
    else:
        bot_kwargs["parse_mode"] = "HTML"
    bot = Bot(**bot_kwargs)
    dp = Dispatcher(
        storage=storage,
        events_isolation=SimpleEventIsolation(),
    )

    dp.include_router(admin_router)
    dp.include_router(user_router)
    register_global_middlewares(dp, config)

    await init_db()
    await on_startup(bot, config.tg_bot.admin_ids)
    await payment_service.recover_pending_payments(bot)
    recovery_task = asyncio.create_task(payment_service.recovery_loop(bot))

    try:
        await dp.start_polling(bot, close_bot_session=False)
    finally:
        recovery_task.cancel()
        await asyncio.gather(recovery_task, return_exceptions=True)
        await cancel_admin_background_tasks()

        tasks = list(payment_service._tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logging.error("Бот остановлен!")
