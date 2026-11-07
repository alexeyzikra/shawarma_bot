"""Настройки: общие (settings.toml) и по точкам (points/<точка>/point.toml, menu.toml).

Главное правило: ошибка в настройках одной точки не мешает запуску остальных.
Поэтому load_points возвращает и готовые точки, и список ошибок, а не падает.
"""

import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.menu import ConfigError, Menu, load_menu

TOKEN_RE = re.compile(r"^\d{5,}:[A-Za-z0-9_-]{30,}$")
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
DEFAULT_TIMEZONE = "Europe/Minsk"


def base_dir() -> Path:
    """Папка проекта. Не зависит от того, откуда запущена программа."""
    override = os.environ.get("SHAWARMA_HOME")
    return Path(override) if override else Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class Settings:
    alert_bot_token: str | None = None
    dev_chat_id: int | None = None


@dataclass(frozen=True)
class PointConfig:
    slug: str  # имя папки точки, например shaurma_primer
    name: str  # название для клиентов
    token: str
    staff_chat_id: int
    timezone: ZoneInfo
    menu: Menu


def load_settings(path: Path) -> tuple[Settings, str | None]:
    """Возвращает настройки и текст ошибки. Без оповещений боты всё равно работают."""
    try:
        with path.open("rb") as file:
            raw = tomllib.load(file)
    except FileNotFoundError:
        return Settings(), f"нет файла {path.name}: оповещения о сбоях выключены"
    except tomllib.TOMLDecodeError as error:
        return Settings(), f"{path.name}: ошибка в синтаксисе ({error}): оповещения выключены"

    unknown = set(raw) - {"alert_bot_token", "dev_chat_id"}
    token, chat_id = raw.get("alert_bot_token"), raw.get("dev_chat_id")
    if unknown:
        return Settings(), f"{path.name}: неизвестные поля {sorted(unknown)}: оповещения выключены"
    if not isinstance(token, str) or not TOKEN_RE.match(token):
        return Settings(), f"{path.name}: неверный alert_bot_token: оповещения выключены"
    if not isinstance(chat_id, int) or isinstance(chat_id, bool) or chat_id == 0:
        return Settings(), f"{path.name}: неверный dev_chat_id: оповещения выключены"
    return Settings(alert_bot_token=token, dev_chat_id=chat_id), None


def _load_point(directory: Path) -> PointConfig | None:
    """Читает одну точку. None — точка выключена. ConfigError — точка с ошибкой."""
    slug = directory.name
    if not SLUG_RE.match(slug):
        raise ConfigError("имя папки: только латиница в нижнем регистре, цифры, _ и -")

    path = directory / "point.toml"
    try:
        with path.open("rb") as file:
            raw = tomllib.load(file)
    except FileNotFoundError:
        raise ConfigError("нет файла point.toml") from None
    except tomllib.TOMLDecodeError as error:
        raise ConfigError(f"point.toml: ошибка в синтаксисе: {error}") from None

    unknown = set(raw) - {"name", "token", "staff_chat_id", "timezone", "enabled"}
    if unknown:
        raise ConfigError(f"point.toml: неизвестные поля {sorted(unknown)} (опечатка?)")

    if raw.get("enabled", True) is False:
        return None

    name = raw.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ConfigError("point.toml: не указано название (name)")

    token = raw.get("token")
    if not isinstance(token, str) or not TOKEN_RE.match(token):
        raise ConfigError("point.toml: неверный токен (token), возьми его у @BotFather")

    staff_chat_id = raw.get("staff_chat_id")
    if not isinstance(staff_chat_id, int) or isinstance(staff_chat_id, bool) or staff_chat_id == 0:
        raise ConfigError(f"point.toml: неверный staff_chat_id ({staff_chat_id!r}), см. команду chats")

    timezone_name = raw.get("timezone", DEFAULT_TIMEZONE)
    try:
        timezone = ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        raise ConfigError(f"point.toml: неизвестный часовой пояс {timezone_name!r}") from None

    return PointConfig(
        slug=slug,
        name=name.strip(),
        token=token,
        staff_chat_id=staff_chat_id,
        timezone=timezone,
        menu=load_menu(directory / "menu.toml"),
    )


def load_points(points_dir: Path) -> tuple[list[PointConfig], dict[str, str]]:
    """Читает все точки. Возвращает (рабочие точки, {точка: текст ошибки})."""
    points: list[PointConfig] = []
    errors: dict[str, str] = {}
    if not points_dir.is_dir():
        return points, errors

    seen_tokens: dict[str, str] = {}
    seen_chats: dict[int, str] = {}
    for directory in sorted(points_dir.iterdir()):
        # Папки на "_" и "." пропускаем: так удобно держать черновики.
        if not directory.is_dir() or directory.name.startswith(("_", ".")):
            continue
        try:
            point = _load_point(directory)
        except ConfigError as error:
            errors[directory.name] = str(error)
            continue
        if point is None:
            continue
        # Копирование чужого конфига — самый вероятный путь к смешиванию данных.
        if point.token in seen_tokens:
            errors[point.slug] = f"тот же токен, что у точки {seen_tokens[point.token]}"
            continue
        if point.staff_chat_id in seen_chats:
            errors[point.slug] = f"тот же чат сотрудников, что у точки {seen_chats[point.staff_chat_id]}"
            continue
        seen_tokens[point.token] = point.slug
        seen_chats[point.staff_chat_id] = point.slug
        points.append(point)
    return points, errors
