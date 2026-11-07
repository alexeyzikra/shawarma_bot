"""Резервные копии.

Просто копировать файл работающей базы нельзя: копия может получиться
повреждённой. Поэтому используем встроенное в SQLite резервное копирование,
а потом проверяем целостность копии. Работающие боты при этом не останавливаются.
"""

import re
import shutil
import sqlite3
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

from aiogram.types import FSInputFile

from app.config import Settings
from app.logs import mask_tokens
from app.telegram import make_bot

KEEP_DAYS = 14
FOLDER_NAME = re.compile(r"^\d{4}-\d{2}-\d{2}_\d{4}$")
# Больше Telegram не примет от бота.
TELEGRAM_FILE_LIMIT = 49 * 1024 * 1024


def backup_database(source: Path, target: Path) -> None:
    """Делает копию базы и проверяет её. При повреждении вызывает ошибку."""
    # as_uri кодирует пробелы и кириллицу в пути: у этого проекта они есть.
    source_conn = sqlite3.connect(f"{source.resolve().as_uri()}?mode=ro", uri=True, timeout=30)
    target_conn = sqlite3.connect(target)
    try:
        source_conn.backup(target_conn)
        result = target_conn.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        source_conn.close()
        target_conn.close()
    if result != "ok":
        raise sqlite3.DatabaseError(f"проверка целостности: {result}")


def make_backup(home: Path, now: datetime | None = None) -> tuple[Path, list[str]]:
    """Копирует базы и настройки в backups/<дата>. Возвращает папку и список проблем."""
    now = now or datetime.now()
    folder = home / "backups" / now.strftime("%Y-%m-%d_%H%M")
    (folder / "data").mkdir(parents=True, exist_ok=True)
    (home / "backups").chmod(0o700)  # внутри токены и данные клиентов
    problems = []

    data_dir = home / "data"
    databases = [path for path in sorted(data_dir.glob("*.db")) if ".before-" not in path.name] if data_dir.is_dir() else []
    for database in databases:
        try:
            backup_database(database, folder / "data" / database.name)
        except sqlite3.Error as error:
            problems.append(f"{database.name}: {error}")

    if (home / "points").is_dir():
        shutil.copytree(home / "points", folder / "points", dirs_exist_ok=True)
    if (home / "settings.toml").exists():
        shutil.copy2(home / "settings.toml", folder / "settings.toml")

    remove_old_backups(home / "backups", now)
    return folder, problems


def remove_old_backups(backups: Path, now: datetime) -> None:
    """Удаляет копии старше KEEP_DAYS. Папки с другими именами не трогает."""
    border = now - timedelta(days=KEEP_DAYS)
    for folder in backups.iterdir():
        if not folder.is_dir() or not FOLDER_NAME.match(folder.name):
            continue
        if datetime.strptime(folder.name, "%Y-%m-%d_%H%M") < border:
            shutil.rmtree(folder)


async def send_backup(settings: Settings, folder: Path) -> str | None:
    """Присылает разработчику только базы, без токенов: диск компьютера может умереть вместе с копией."""
    with tempfile.TemporaryDirectory() as temp:
        archive = Path(shutil.make_archive(str(Path(temp) / f"backup_{folder.name}"), "zip", folder / "data"))
        size = archive.stat().st_size
        if size > TELEGRAM_FILE_LIMIT:
            return f"архив слишком большой для Telegram ({size // (1024 * 1024)} МБ)"
        bot = make_bot(settings.alert_bot_token)
        try:
            await bot.send_document(
                settings.dev_chat_id,
                FSInputFile(archive),
                caption=f"💾 Резервная копия баз {folder.name}. Здесь данные клиентов, не пересылай.",
                disable_notification=True,
            )
        except Exception as error:  # noqa: BLE001 - любая неудача означает одно: копия не отправлена
            return mask_tokens(f"{type(error).__name__}: {error}")
        finally:
            await bot.session.close()
    return None
