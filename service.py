from __future__ import annotations

import asyncio
import logging
import os

import uvicorn
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BotCommand, MenuButtonWebApp, WebAppInfo

import main as telegram_bot
from api import app

logger = logging.getLogger("schoolmarket.service")
bot: Bot | None = None
dispatcher: Dispatcher | None = None
polling_task: asyncio.Task | None = None
ban_task: asyncio.Task | None = None


@app.on_event("startup")
async def start_telegram_bot() -> None:
    global bot, dispatcher, polling_task, ban_task
    telegram_bot.init_db()
    token = telegram_bot.BOT_TOKEN
    if not token:
        raise RuntimeError("BOT_TOKEN is missing. Configure it in the server environment.")
    bot = Bot(token=token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dispatcher = Dispatcher(storage=MemoryStorage())
    middleware = telegram_bot.BanMiddleware(bot)
    dispatcher.message.outer_middleware(middleware)
    dispatcher.callback_query.outer_middleware(middleware)
    dispatcher.include_router(telegram_bot.router)
    await bot.set_my_commands([
        BotCommand(command="start", description="Главное меню"),
        BotCommand(command="myid", description="Мой Telegram ID"),
        BotCommand(command="help", description="Помощь"),
        BotCommand(command="stopchat", description="Выйти из чата заказа"),
        BotCommand(command="admin", description="Панель модератора"),
    ])
    if telegram_bot.WEBAPP_URL.startswith("https://"):
        await bot.set_chat_menu_button(
            menu_button=MenuButtonWebApp(
                text="SchoolMarket",
                web_app=WebAppInfo(url=telegram_bot.WEBAPP_URL),
            )
        )
    app.state.bot = bot
    polling_task = asyncio.create_task(dispatcher.start_polling(bot), name="telegram-polling")
    ban_task = asyncio.create_task(telegram_bot.ban_worker(bot), name="ban-worker")
    logger.info("SchoolMarket API and Telegram bot started.")


@app.on_event("shutdown")
async def stop_telegram_bot() -> None:
    global bot, dispatcher, polling_task, ban_task
    if dispatcher:
        await dispatcher.stop_polling()
    for task in (polling_task, ban_task):
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
    if bot:
        await bot.session.close()
    try:
        telegram_bot.db.close()
    except Exception:
        pass


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    port = int(os.getenv("PORT", "8000"))
    uvicorn.run(app, host="0.0.0.0", port=port, log_level="info")
