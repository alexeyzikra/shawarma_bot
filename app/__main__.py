"""Команды программы:

    python -m app              запустить всех ботов
    python -m app check        проверить настройки всех точек (можно на работающей системе)
    python -m app chats ТОЧКА  показать чаты, куда добавлен бот точки, с их id
    python -m app admins ТОЧКА показать людей-администраторов чата и их numeric ID
    python -m app stats ТОЧКА [ДНЕЙ]  статистика точки (по умолчанию за 7 дней)
    python -m app backup [--send]     резервная копия; --send также присылает базы служебным ботом
"""

import asyncio
import sqlite3
import sys
import tomllib
from datetime import datetime

from aiogram.exceptions import TelegramAPIError, TelegramNetworkError

from app.backup import make_backup, send_backup
from app.config import TOKEN_RE, base_dir, load_default_privacy, load_points, load_settings
from app.db import Database
from app.logs import mask_tokens, setup_logging
from app.marketing import load_marketing_config
from app.runner import run_all
from app.stats import last_days_report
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

    privacy, privacy_error = load_default_privacy(home / "settings.toml")
    if privacy_error:
        print(f"  ❌ {privacy_error}")
        problems += 1
    configs, errors = load_points(home / "points", privacy)
    print("\nТочки:")
    if not configs and not errors:
        print("  в папке points/ ничего нет")
        problems += 1
    for slug, error in errors.items():
        print(f"  ❌ {slug}: {error}")
        problems += 1
    for config in configs:
        print(f"  {config.slug} — «{config.name}», блюд в меню: {len(config.menu.dishes)}")
        marketing, marketing_error = load_marketing_config(
            home / "points" / config.slug / "marketing.toml"
        )
        if marketing_error:
            print(f"    ❌ marketing.toml: {marketing_error}")
            problems += 1
        else:
            if marketing.manager_ids:
                print(f"    ✅ рассылки: доверенных менеджеров — {len(marketing.manager_ids)}")
            else:
                print("    ℹ️ рассылки выключены: manager_ids пуст")
            if marketing.stats_ids:
                print(f"    ✅ статистика: доверенных лиц — {len(marketing.stats_ids)}")
            else:
                print("    ℹ️ статистика в личке выключена: stats_ids пуст")
        if config.privacy:
            print(f"    ✅ политика: {config.privacy.url} (версия {config.privacy.version})")
        else:
            print("    ⚠️ политика не настроена: клиентов не спрашиваем о согласии, см. [privacy] в settings.toml")
        problem = await check_online(config.token, config.staff_chat_id)
        if problem:
            if "Unauthorized" in problem:
                hint = "Токен неверный или отозван: проверь token в point.toml, его выдаёт @BotFather."
            else:
                hint = "Бот добавлен в эту группу? id группы указан вместе с минусом?"
            print(f"    ❌ {problem}\n       {hint}")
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


async def command_admins(slug: str) -> int:
    """Показывает числовые ID людей из чата сотрудников: пригодятся для списков доверенных."""
    home = base_dir()
    configs, errors = load_points(home / "points")
    config = next((item for item in configs if item.slug == slug), None)
    if config is None:
        print(errors.get(slug, f"Нет такой работающей точки: {slug}"))
        return 1

    chat_id = config.staff_chat_id
    staff_rows: list[tuple] = []
    actor_rows: list[tuple] = []
    db_path = home / "data" / f"{slug}.db"
    if db_path.exists():
        try:
            conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=10)
            try:
                row = conn.execute(
                    "SELECT value FROM settings WHERE key = ?",
                    (f"migrated_chat:{config.staff_chat_id}",),
                ).fetchone()
                if row:
                    chat_id = int(row[0])
                staff_rows = conn.execute(
                    "SELECT user_id, username, name FROM staff_users ORDER BY last_seen DESC, user_id"
                ).fetchall()
                actor_rows = conn.execute(
                    """
                    SELECT actor_id, MAX(actor_name) AS name
                    FROM order_events
                    WHERE actor_id IS NOT NULL
                      AND status IN ('accepted', 'declined', 'ready', 'done', 'no_show')
                    GROUP BY actor_id
                    ORDER BY MAX(at) DESC, actor_id
                    """
                ).fetchall()
            finally:
                conn.close()
        except sqlite3.Error:
            # Старая база или таблицы ещё нет: администраторов всё равно показать можно.
            pass

    bot = make_bot(config.token)
    try:
        administrators = await bot.get_chat_administrators(chat_id)
    except (TelegramAPIError, TelegramNetworkError) as error:
        print(f"Не получилось получить список администраторов: {mask_tokens(str(error))}")
        return 1
    finally:
        await bot.session.close()

    lines = [f"Точка {slug} — «{config.name}», чат {chat_id}", "", "Люди-администраторы чата:"]
    people = []
    for member in administrators:
        user = member.user
        if user.is_bot:
            continue
        status = "создатель" if member.status == "creator" else "администратор"
        username = f" @{user.username}" if user.username else ""
        people.append(f"  id={user.id} — {user.full_name}{username} ({status})")
    lines.extend(people or ["  никого, кроме ботов"])

    if staff_rows:
        lines.append("")
        lines.append("Сотрудники, которых бот уже видел в чате:")
        for user_id, username, name in staff_rows:
            handle = f" @{username}" if username else ""
            lines.append(f"  id={user_id} — {name or 'без имени'}{handle}")

    # Люди, которые уже нажимали кнопки по заказам, тоже могут быть менеджерами.
    known_ids = {row[0] for row in staff_rows}
    actor_lines = []
    for actor_id, name in actor_rows:
        if actor_id in known_ids:
            continue
        actor_lines.append(f"  id={actor_id} — {name or 'без имени'} (нажимал кнопки по заказам)")
    if actor_lines:
        lines.append("")
        lines.append("Кто ещё нажимал кнопки по заказам:")
        lines.extend(actor_lines)

    lines.append("")
    lines.append(
        "Добавь нужные numeric ID в manager_ids (рассылки) или stats_ids (статистика) "
        "в points/<точка>/marketing.toml."
    )
    print("\n".join(lines))
    return 0


async def command_stats(slug: str, days: int) -> int:
    home = base_dir()
    configs, errors = load_points(home / "points")
    config = next((item for item in configs if item.slug == slug), None)
    if config is None:
        print(errors.get(slug, f"Нет такой работающей точки: {slug}"))
        return 1
    db = Database(home / "data" / f"{slug}.db")
    await db.open()
    try:
        orders = await db.list_orders()
    finally:
        await db.close()
    now = datetime.now(config.timezone)
    print(last_days_report(config.name, orders, now, days))
    return 0


async def command_backup(send: bool) -> int:
    home = base_dir()
    folder, problems = make_backup(home)
    print(f"Резервная копия: {folder}")
    for problem in problems:
        print(f"❌ {problem}")
    if send:
        settings, error = load_settings(home / "settings.toml")
        if error:
            print(f"Не отправлено: {error}")
            return 1
        sent_problem = await send_backup(settings, folder)
        if sent_problem:
            print(f"❌ Не отправлено: {sent_problem}")
            problems.append(sent_problem)
        else:
            print("Базы отправлены служебным ботом.")
    return 1 if problems else 0


def main() -> int:
    arguments = sys.argv[1:]
    if not arguments:
        setup_logging()
        return asyncio.run(run_all())
    if arguments == ["check"]:
        return asyncio.run(command_check())
    if len(arguments) == 2 and arguments[0] == "chats":
        return asyncio.run(command_chats(arguments[1]))
    if len(arguments) == 2 and arguments[0] == "admins":
        return asyncio.run(command_admins(arguments[1]))
    if arguments[:1] == ["stats"] and len(arguments) in (2, 3):
        days = arguments[2] if len(arguments) == 3 else "7"
        if days.isdecimal() and int(days) >= 1:
            return asyncio.run(command_stats(arguments[1], int(days)))
    if arguments in (["backup"], ["backup", "--send"]):
        return asyncio.run(command_backup("--send" in arguments))
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
