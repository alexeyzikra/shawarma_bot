# Точка входа: отсюда бот запускается.
# Запуск: python bot.py

import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.types import BotCommand

from config import BOT_TOKEN
from database import init_db
from handlers import router


async def main() -> None:
    logging.basicConfig(level=logging.INFO)

    init_db()  # создаём таблицу в orders.db, если её ещё нет

    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.include_router(router)

    # Подсказка со списком команд, которую Telegram показывает при вводе "/"
    await bot.set_my_commands([
        BotCommand(command="start", description="Начать заказ / открыть меню"),
        BotCommand(command="support", description="Сообщить о проблеме"),
    ])

    # На случай, если раньше был включён режим webhook — отключаем его,
    # иначе polling не будет получать сообщения.
    await bot.delete_webhook(drop_pending_updates=True)

    print("Бот запущен. Для остановки нажмите Ctrl+C")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
