"""Команды программы:

    python -m app              запустить всех ботов
    python -m app check        проверить настройки всех точек (можно на работающей системе)
    python -m app chats ТОЧКА  показать чаты, куда добавлен бот точки, с их id
"""

import asyncio
import sys
import tomllib

from aiogram.exceptions import TelegramAPIError, TelegramNetworkError

from app.config import TOKEN_RE, base_dir, load_points, load_settings
from app.logs import mask_tokens, setup_logging
from app.runner import run_all
from app.telegram import make_bot


async def check_online(token: str, chat_id: int) -> str | None:
    """Проверяет токен и доступ к чату. Возвращает текст проблемы или None."""
    bot = make_bot(token)
    try:
        # Имя печатаем до проверки чата: при ошибке важно видеть, о каком боте речь.
        me = await bot.me()
        print(f"    бот @{me.username}, чат {chat_id}")
        await bot.send_chat_action(chat_id, "typing")
        return None
    except (TelegramAPIError, TelegramNetworkError) as error:
        return mask_tokens(f"{type(error).__name__}: {error}")
    finally:
        await bot.session.close()


async def command_check() -> int:
    home = base_dir()
    problems = 0

    print("Общие настройки (settings.toml):")
    settings, settings_error = load_settings(home / "settings.toml")
    if settings_error:
        print(f"  ❌ {settings_error}")
        problems += 1
    else:
        problem = await check_online(settings.alert_bot_token, settings.dev_chat_id)
        if problem:
            print(
                f"  ❌ служебный бот не может написать тебе: {problem}\n"
                f"     Открой в Telegram бота, указанного строкой выше, и нажми в нём /start.\n"
                f"     Если не поможет, проверь dev_chat_id: это твой личный id (@userinfobot)."
            )
            problems += 1
        else:
            print("  ✅ всё в порядке")

    configs, errors = load_points(home / "points")
    print("\nТочки:")
    if not configs and not errors:
        print("  в папке points/ ничего нет")
        problems += 1
    for slug, error in errors.items():
        print(f"  ❌ {slug}: {error}")
        problems += 1
    for config in configs:
        print(f"  {config.slug} — «{config.name}», блюд в меню: {len(config.menu.dishes)}")
        problem = await check_online(config.token, config.staff_chat_id)
        if problem:
            print(f"    ❌ {problem}\n       Бот добавлен в эту группу? id группы указан вместе с минусом?")
            problems += 1
        else:
            print("    ✅ всё в порядке")

    print(f"\nПроблем: {problems}" if problems else "\nВсё в порядке, можно перезапускать.")
    return 1 if problems else 0


async def command_chats(slug: str) -> int:
    path = base_dir() / "points" / slug / "point.toml"
    try:
        with path.open("rb") as file:
            token = tomllib.load(file).get("token", "")
    except FileNotFoundError:
        print(f"Нет файла {path}")
        return 1
    except tomllib.TOMLDecodeError as error:
        print(f"Ошибка в {path}: {error}")
        return 1

    if not isinstance(token, str) or not TOKEN_RE.match(token):
        print(f"В {path} неверный токен: впиши токен от @BotFather.")
        return 1

    bot = make_bot(token)
    try:
        me = await bot.me()
        # Без offset Telegram не считает обновления прочитанными: основной бот их не потеряет.
        # Типы событий указываем явно: Telegram помнит список от прошлого запуска бота,
        # и без этого сообщение о добавлении в группу могло бы не прийти.
        updates = await bot.get_updates(timeout=0, allowed_updates=["message", "my_chat_member"])
    except (TelegramAPIError, TelegramNetworkError) as error:
        print(f"Не получилось: {mask_tokens(str(error))}")
        print("Если бот сейчас запущен, останови его: читать обновления может только один процесс.")
        return 1
    finally:
        await bot.session.close()

    chats = {}
    for update in updates:
        for event in (update.message, update.my_chat_member):
            if event is not None:
                chats[event.chat.id] = event.chat
    print(f"Бот @{me.username}. Чаты из обновлений за последние сутки:")
    if not chats:
        print("  ничего не найдено.")
        print(f"  Добавь бота в группу заново или отправь в группе: /start@{me.username}, затем повтори команду.")
        return 0
    for chat in chats.values():
        print(f"  {chat.id}  ({chat.type})  {chat.title or chat.full_name}")
    print("\nВпиши id нужной группы в staff_chat_id в point.toml. id групп начинаются с минуса, минус тоже нужен.")
    return 0


def main() -> int:
    arguments = sys.argv[1:]
    if not arguments:
        setup_logging()
        return asyncio.run(run_all())
    if arguments == ["check"]:
        return asyncio.run(command_check())
    if len(arguments) == 2 and arguments[0] == "chats":
        return asyncio.run(command_chats(arguments[1]))
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
