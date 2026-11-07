"""Статистика для владельца: аргумент за продление пилота.

«Выдано» — все принятые заказы, кроме отмеченных неявок. Отдельной кнопки
«Забрал» нет, чтобы не добавлять нажатий занятому персоналу. Отчёт об этом честно пишет.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta

from app.cart import format_price
from app.orders import ACCEPTED, CANCELLED, DECLINED, DONE, EXPIRED, NO_SHOW, READY, SENDING, UNDELIVERED

ISSUED = (ACCEPTED, READY, DONE)
NOT_RECEIVED = (SENDING, UNDELIVERED)


@dataclass
class Stats:
    received: int = 0
    issued: int = 0
    issued_sum: int = 0
    customers: int = 0
    returned: int = 0
    no_show: int = 0
    no_show_sum: int = 0
    cancelled: int = 0
    declined: int = 0
    expired: int = 0
    avg_response_seconds: int | None = None


def compute_stats(orders: list[dict], since: int, until: int) -> Stats:
    """Считает показатели по заказам, созданным в промежутке [since, until).

    «Вернулся» — клиент, у которого в этом промежутке есть выданный заказ и
    есть более ранний выданный заказ (в том числе в прошлых периодах).
    """
    stats = Stats()
    first_issued: dict[int, int] = {}
    for order in orders:
        if order["status"] in ISSUED:
            user = order["user_id"]
            first_issued[user] = min(first_issued.get(user, order["created_at"]), order["created_at"])

    customers, returned = set(), set()
    responses = []
    for order in orders:
        if not since <= order["created_at"] < until or order["status"] in NOT_RECEIVED:
            continue
        status, user = order["status"], order["user_id"]
        stats.received += 1
        if order["accepted_at"]:
            responses.append(order["accepted_at"] - order["created_at"])
        if status in ISSUED:
            stats.issued += 1
            stats.issued_sum += order["total"]
            customers.add(user)
            if first_issued[user] < order["created_at"]:
                returned.add(user)
        elif status == NO_SHOW:
            stats.no_show += 1
            stats.no_show_sum += order["total"]
        elif status == CANCELLED:
            stats.cancelled += 1
        elif status == DECLINED:
            stats.declined += 1
        elif status == EXPIRED:
            stats.expired += 1
    stats.customers = len(customers)
    stats.returned = len(returned)
    if responses:
        stats.avg_response_seconds = sum(responses) // len(responses)
    return stats


def format_report(name: str, title: str, stats: Stats, total: Stats | None = None) -> str:
    average = format_price(stats.issued_sum // stats.issued) if stats.issued else "—"
    lines = [
        f"📊 «{name}»: {title}",
        "",
        f"Заказов через бота: {stats.received}",
        f"Выдано: {stats.issued} на сумму {format_price(stats.issued_sum)}",
        f"Средний чек: {average}",
        f"Клиентов: {stats.customers}, из них вернулись повторно: {stats.returned}",
    ]
    not_done = [
        (f"не пришли: {stats.no_show} (на {format_price(stats.no_show_sum)})", stats.no_show),
        (f"отменили клиенты: {stats.cancelled}", stats.cancelled),
        (f"отказала точка: {stats.declined}", stats.declined),
        (f"персонал не ответил: {stats.expired}", stats.expired),
    ]
    if any(count for _, count in not_done):
        lines += ["", "Не состоялось:"] + [f"• {text}" for text, count in not_done if count]
    if stats.avg_response_seconds is not None:
        minutes = max(1, round(stats.avg_response_seconds / 60))
        lines += ["", f"Персонал отвечал в среднем за {minutes} мин."]
    if total is not None:
        lines += ["", f"За всё время: выдано {total.issued} на сумму {format_price(total.issued_sum)}"]
    lines += ["", "«Выдано» — принятые заказы, кроме отмеченных неявок."]
    return "\n".join(lines)


def _local_midnight(moment: datetime) -> datetime:
    return moment.replace(hour=0, minute=0, second=0, microsecond=0)


def last_days_report(point_name: str, orders: list[dict], now: datetime, days: int) -> str:
    """Отчёт за последние N дней, включая сегодня."""
    start = _local_midnight(now) - timedelta(days=days - 1)
    stats = compute_stats(orders, int(start.timestamp()), int(now.timestamp()) + 1)
    total = compute_stats(orders, 0, int(now.timestamp()) + 1)
    title = f"с {start.strftime('%d.%m')} по {now.strftime('%d.%m')}"
    return format_report(point_name, title, stats, total)


def week_start(now: datetime) -> datetime:
    """Полночь понедельника текущей недели."""
    return _local_midnight(now) - timedelta(days=now.weekday())


def weekly_report(point_name: str, orders: list[dict], this_monday: datetime) -> str:
    """Сводка за прошедшую неделю, с понедельника по воскресенье."""
    previous = this_monday - timedelta(days=7)
    sunday = this_monday - timedelta(days=1)
    stats = compute_stats(orders, int(previous.timestamp()), int(this_monday.timestamp()))
    total = compute_stats(orders, 0, int(this_monday.timestamp()))
    return format_report(point_name, f"неделя {previous.strftime('%d.%m')}–{sunday.strftime('%d.%m')}", stats, total)
