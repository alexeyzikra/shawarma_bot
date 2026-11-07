"""Настройки: общие (settings.toml) и по точкам (points/<точка>/point.toml, menu.toml).

Главное правило: ошибка в настройках одной точки не мешает запуску остальных.
Поэтому load_points возвращает и готовые точки, и список ошибок, а не падает.
"""

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.hours import Schedule, parse_schedule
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
    healthcheck_url: str | None = None


@dataclass(frozen=True)
class Limits:
    """Защита от неявок и разумные лимиты. В файле суммы в рублях, здесь в копейках."""

    first_order_max: int = 6000
    order_max: int = 15000
    max_active_orders: int = 2
    max_minutes: int = 120
    last_order_before_close: int = 10  # столько минут до закрытия заказы уже не принимаем
    no_show_limit: int = 2
    no_show_window_days: int = 60
    block_days: int = 30


@dataclass(frozen=True)
class Timers:
    remind_after: tuple[int, ...] = (3, 6)  # минуты без ответа персонала
    auto_cancel_after: int = 10  # минуты без ответа до автоотмены
    auto_close_after_hours: int = 6  # через столько часов после срока заказ считается выданным


@dataclass(frozen=True)
class PointConfig:
    slug: str  # имя папки точки, например shaurma_primer
    name: str  # название для клиентов
    token: str
    staff_chat_id: int
    manager_chat_id: int
    timezone: ZoneInfo
    menu: Menu
    schedule: Schedule
    limits: Limits = field(default_factory=Limits)
    timers: Timers = field(default_factory=Timers)


def load_settings(path: Path) -> tuple[Settings, str | None]:
    """Возвращает настройки и текст ошибки. Без оповещений боты всё равно работают."""
    try:
        with path.open("rb") as file:
            raw = tomllib.load(file)
    except FileNotFoundError:
        return Settings(), f"нет файла {path.name}: оповещения о сбоях выключены"
    except tomllib.TOMLDecodeError as error:
        return Settings(), f"{path.name}: ошибка в синтаксисе ({error}): оповещения выключены"

    unknown = set(raw) - {"alert_bot_token", "dev_chat_id", "healthcheck_url"}
    token, chat_id = raw.get("alert_bot_token"), raw.get("dev_chat_id")
    healthcheck = raw.get("healthcheck_url") or None
    if unknown:
        return Settings(), f"{path.name}: неизвестные поля {sorted(unknown)}: оповещения выключены"
    if not isinstance(token, str) or not TOKEN_RE.match(token):
        return Settings(), f"{path.name}: неверный alert_bot_token: оповещения выключены"
    if not isinstance(chat_id, int) or isinstance(chat_id, bool) or chat_id == 0:
        return Settings(), f"{path.name}: неверный dev_chat_id: оповещения выключены"
    if healthcheck is not None and not (isinstance(healthcheck, str) and healthcheck.startswith("http")):
        return Settings(), f"{path.name}: неверный healthcheck_url: оповещения выключены"
    return Settings(alert_bot_token=token, dev_chat_id=chat_id, healthcheck_url=healthcheck), None


def _chat_id(raw: dict, key: str) -> int:
    value = raw.get(key)
    if not isinstance(value, int) or isinstance(value, bool) or value == 0:
        raise ConfigError(f"point.toml: неверный {key} ({value!r}), см. команду chats")
    return value


def _positive(section: dict, key: str, default: int, where: str, minimum: int = 1) -> int:
    value = section.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ConfigError(f"point.toml, [{where}]: {key} должно быть целым числом не меньше {minimum}")
    return value


def _rubles(section: dict, key: str, default_kopecks: int, where: str) -> int:
    if key not in section:
        return default_kopecks
    value = section[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        raise ConfigError(f"point.toml, [{where}]: {key} должно быть положительной суммой в рублях")
    return round(value * 100)


def _parse_limits(raw) -> Limits:
    section = raw if isinstance(raw, dict) else {}
    unknown = set(section) - set(Limits.__dataclass_fields__)
    if unknown:
        raise ConfigError(f"point.toml, [limits]: неизвестные поля {sorted(unknown)}")
    base = Limits()
    first = _rubles(section, "first_order_max", base.first_order_max, "limits")
    usual = _rubles(section, "order_max", base.order_max, "limits")
    if first > usual:
        raise ConfigError("point.toml, [limits]: first_order_max не может быть больше order_max")
    return Limits(
        first_order_max=first,
        order_max=usual,
        max_active_orders=_positive(section, "max_active_orders", base.max_active_orders, "limits"),
        max_minutes=_positive(section, "max_minutes", base.max_minutes, "limits"),
        last_order_before_close=_positive(
            section, "last_order_before_close", base.last_order_before_close, "limits", minimum=0
        ),
        no_show_limit=_positive(section, "no_show_limit", base.no_show_limit, "limits"),
        no_show_window_days=_positive(section, "no_show_window_days", base.no_show_window_days, "limits"),
        block_days=_positive(section, "block_days", base.block_days, "limits"),
    )


def _parse_timers(raw) -> Timers:
    section = raw if isinstance(raw, dict) else {}
    allowed = {"remind_after_minutes", "auto_cancel_minutes", "auto_close_after_hours"}
    unknown = set(section) - allowed
    if unknown:
        raise ConfigError(f"point.toml, [timers]: неизвестные поля {sorted(unknown)}")
    base = Timers()
    cancel = _positive(section, "auto_cancel_minutes", base.auto_cancel_after, "timers")
    remind = section.get("remind_after_minutes", list(base.remind_after))
    valid = isinstance(remind, list) and all(isinstance(m, int) and not isinstance(m, bool) and m > 0 for m in remind)
    if not valid or remind != sorted(set(remind)) or (remind and remind[-1] >= cancel):
        raise ConfigError(
            "point.toml, [timers]: remind_after_minutes — возрастающий список минут, все меньше auto_cancel_minutes"
        )
    return Timers(
        remind_after=tuple(remind),
        auto_cancel_after=cancel,
        auto_close_after_hours=_positive(section, "auto_close_after_hours", base.auto_close_after_hours, "timers"),
    )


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

    allowed = {"name", "token", "staff_chat_id", "manager_chat_id", "timezone", "enabled", "hours", "limits", "timers"}
    unknown = set(raw) - allowed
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

    staff_chat_id = _chat_id(raw, "staff_chat_id")
    manager_chat_id = _chat_id(raw, "manager_chat_id")
    if staff_chat_id == manager_chat_id:
        # Менеджер проверяет персонал, поэтому копии заказов не должны лежать в их же чате.
        raise ConfigError("point.toml: manager_chat_id должен отличаться от чата сотрудников")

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
        manager_chat_id=manager_chat_id,
        timezone=timezone,
        menu=load_menu(directory / "menu.toml"),
        schedule=parse_schedule(raw.get("hours")),
        limits=_parse_limits(raw.get("limits")),
        timers=_parse_timers(raw.get("timers")),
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


def config_warnings(points: list[PointConfig]) -> list[str]:
    """Настройки, которые могут быть намеренными, но похожи на ошибку копирования."""
    warnings = []
    staff_chats = {point.staff_chat_id: point.slug for point in points}
    managers: dict[int, list[str]] = {}
    for point in points:
        managers.setdefault(point.manager_chat_id, []).append(point.slug)
        if point.manager_chat_id in staff_chats:
            warnings.append(
                f"{point.slug}: копии заказов уходят в чат сотрудников точки {staff_chats[point.manager_chat_id]}"
            )
    for chat_id, slugs in managers.items():
        if len(slugs) > 1:
            warnings.append(f"один manager_chat_id ({chat_id}) у точек {', '.join(slugs)}: это один владелец?")
    return warnings
