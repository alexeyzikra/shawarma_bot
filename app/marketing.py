"""Рассылки клиентам: настройки доверенных людей и сегменты аудитории.

Реклама не должна влиять на заказы, поэтому здесь только чтение данных и
понятные правила отбора. Отправкой занимается app/broadcast.py.
"""

import math
import tomllib
from dataclasses import dataclass
from pathlib import Path

from app.cart import format_price

AUDIENCE_ALL = "all"
AUDIENCE_ORDERED = "ordered"
AUDIENCE_LOYAL = "loyal"
AUDIENCE_KINDS = (AUDIENCE_ALL, AUDIENCE_ORDERED, AUDIENCE_LOYAL)

UNSUBSCRIBE_BUTTON = "Не получать уведомления о новинках и акциях"
PROMO_BUTTON = "🔔 Уведомления об акциях"
UNSUBSCRIBE_DONE = (
    "Готово! Больше не будем присылать сообщения о новинках и акциях. "
    "Уведомления о ваших заказах продолжат приходить.\n\n"
    f"Если передумаете, нажмите «{PROMO_BUTTON}» здесь или в меню."
)
PROMO_ON = (
    f"{PROMO_BUTTON}\n\n"
    "✅ Включены: пришлём сообщение, когда появится что-то новое или выгодное."
)
PROMO_OFF = (
    f"{PROMO_BUTTON}\n\n"
    "🔕 Выключены: такие сообщения мы вам не присылаем. "
    "Уведомления о ваших заказах приходят как обычно."
)

# 4096 — предел Telegram на текст сообщения. Оставляем небольшой запас на
# особенности подсчёта символов в разных клиентах.
MAX_BROADCAST_TEXT = 4000


@dataclass(frozen=True)
class MarketingConfig:
    """Кто может запускать рассылки, смотреть статистику и как считаются лояльные.

    Пустой список manager_ids — рассылки выключены. Это защита от того, что
    файл забыли заполнить после установки. Пустой stats_ids — выключена
    статистика в личном чате. Списки независимые: доверие к рекламе не даёт
    доступа к выручке и наоборот.
    """

    manager_ids: tuple[int, ...] = ()
    stats_ids: tuple[int, ...] = ()
    loyal_min_orders: int = 3
    loyal_within_days: int = 45
    loyal_min_total: int = 5000  # копейки: 50 BYN

    def is_manager(self, user_id: int) -> bool:
        return user_id in self.manager_ids

    def is_stats_viewer(self, user_id: int) -> bool:
        return user_id in self.stats_ids


def _parse_ids(name: str, values) -> tuple[tuple[int, ...], str | None]:
    if not isinstance(values, list):
        return (), f"{name} должен быть списком числовых Telegram ID"
    parsed: list[int] = []
    for value in values:
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            return (), f"{name}: неверный Telegram ID {value!r}"
        if value not in parsed:
            parsed.append(value)
    return tuple(parsed), None


def load_marketing_config(path: Path) -> tuple[MarketingConfig, str | None]:
    """Читает marketing.toml. При ошибке возвращает выключенные рассылки и текст проблемы."""
    try:
        with path.open("rb") as file:
            raw = tomllib.load(file)
    except FileNotFoundError:
        return MarketingConfig(), None
    except tomllib.TOMLDecodeError as error:
        return MarketingConfig(), f"ошибка в синтаксисе: {error}"

    def broken(message: str) -> tuple[MarketingConfig, str]:
        return MarketingConfig(), message

    unknown = set(raw) - {"manager_ids", "stats_ids", "loyalty"}
    if unknown:
        return broken(f"неизвестные поля {sorted(unknown)}")

    manager_ids, problem = _parse_ids("manager_ids", raw.get("manager_ids", []))
    if problem:
        return broken(problem)
    stats_ids, problem = _parse_ids("stats_ids", raw.get("stats_ids", []))
    if problem:
        return broken(problem)

    section = raw.get("loyalty", {})
    if not isinstance(section, dict):
        return broken("раздел [loyalty] должен быть таблицей")
    unknown = set(section) - {"min_orders", "within_days", "min_total_rub"}
    if unknown:
        return broken(f"раздел [loyalty]: неизвестные поля {sorted(unknown)}")

    base = MarketingConfig()
    min_orders = section.get("min_orders", base.loyal_min_orders)
    within_days = section.get("within_days", base.loyal_within_days)
    for key, value in (("min_orders", min_orders), ("within_days", within_days)):
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            return broken(f"loyalty.{key}: нужно целое число не меньше 1")

    min_total_rub = section.get("min_total_rub", base.loyal_min_total / 100)
    if (
        isinstance(min_total_rub, bool)
        or not isinstance(min_total_rub, (int, float))
        or not math.isfinite(min_total_rub)
        or min_total_rub <= 0
    ):
        return broken("loyalty.min_total_rub: нужна положительная сумма в рублях")
    min_total = round(min_total_rub * 100)
    if min_total < 1:
        return broken("loyalty.min_total_rub: сумма должна быть не меньше копейки")

    return (
        MarketingConfig(
            manager_ids=manager_ids,
            stats_ids=stats_ids,
            loyal_min_orders=min_orders,
            loyal_within_days=within_days,
            loyal_min_total=min_total,
        ),
        None,
    )


def loyalty_rule_text(config: MarketingConfig) -> str:
    """Определение лояльного клиента, которое видит менеджер перед отправкой."""
    return (
        f"от {config.loyal_min_orders} успешных заказов, или последний успешный заказ "
        f"за {config.loyal_within_days} дней, или сумма успешных заказов "
        f"от {format_price(config.loyal_min_total)}"
    )


def audience_note(kind: str, config: MarketingConfig) -> str:
    """Что именно означает выбранный сегмент. Сохраняется в базе для истории."""
    if kind == AUDIENCE_ALL:
        return "Все, до кого можем дотянуться: писали боту, заказывали или вводили имя"
    if kind == AUDIENCE_ORDERED:
        return "Есть хотя бы один успешный заказ: принят, готов или выдан"
    if kind == AUDIENCE_LOYAL:
        return f"Лояльные: {loyalty_rule_text(config)}"
    raise ValueError(f"неизвестная аудитория: {kind}")


async def audience_ids(db, kind: str, config: MarketingConfig, now: int) -> list[int]:
    """Возвращает отсортированный список получателей сегмента.

    Отказавшихся от рассылок и уже недоступных в Telegram в рекламу не включаем.
    Доверенные менеджеры и зрители статистики получают рассылку наравне со
    всеми: так они видят, как реклама выглядит и доходит ли до остальных.
    """
    if kind not in AUDIENCE_KINDS:
        raise ValueError(f"неизвестная аудитория: {kind}")

    excluded = await db.marketing_excluded_ids()

    if kind == AUDIENCE_ALL:
        ids = await db.all_client_ids()
    else:
        stats = await db.successful_order_stats()
        if kind == AUDIENCE_ORDERED:
            ids = {row["user_id"] for row in stats}
        else:
            since = now - config.loyal_within_days * 86400
            ids = {
                row["user_id"]
                for row in stats
                if row["orders_count"] >= config.loyal_min_orders
                or row["last_order"] >= since
                or row["total_sum"] >= config.loyal_min_total
            }

    return sorted(ids - excluded)
