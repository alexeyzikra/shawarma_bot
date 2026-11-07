# Здесь бот читает секретные настройки из файла .env,
# чтобы токен и id чата персонала не были видны прямо в коде.

import os

from dotenv import load_dotenv

load_dotenv()  # подгружает значения из файла .env в переменные окружения

BOT_TOKEN = os.getenv("BOT_TOKEN")
STAFF_CHAT_ID = os.getenv("STAFF_CHAT_ID")
DEV_CHAT_ID = os.getenv("DEV_CHAT_ID")

if not BOT_TOKEN:
    raise RuntimeError(
        "Не найден BOT_TOKEN. Создайте файл .env на основе .env.example "
        "и впишите туда токен бота (см. README.md)."
    )

if not STAFF_CHAT_ID:
    raise RuntimeError(
        "Не найден STAFF_CHAT_ID. Создайте файл .env на основе .env.example "
        "и впишите туда id чата персонала (см. README.md)."
    )

if not DEV_CHAT_ID:
    raise RuntimeError(
        "Не найден DEV_CHAT_ID. Создайте файл .env на основе .env.example "
        "и впишите туда ваш личный id в Telegram (см. README.md)."
    )

STAFF_CHAT_ID = int(STAFF_CHAT_ID)
DEV_CHAT_ID = int(DEV_CHAT_ID)
