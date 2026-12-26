"""Правила приёма заказов: часы работы, лимиты, блокировка за неявки."""

from datetime import timedelta

from app.cart import format_price
from app.hours import describe_moment
from app.point import Point
from app.ratelimit import ORDER_CREATE, order_create_limited

DAY = 24 * 3600


def block_state(times: list[int], limit: int, window_days: int, block_days: int) -> tuple[int | None, int]:
    """По списку неявок считает: до какого момента клиент заблокирован и сколько неявок идёт в счёт.

    Блокировка нигде отдельно не хранится, а каждый раз вычисляется из заказов.
    Поэтому при отмене ошибочной неявки она исчезает сама и не может «залипнуть».
    После блокировки счёт начинается заново.
    """
    window, block = window_days * DAY, block_days * DAY
    recent: list[int] = []
    until = None
    for moment in sorted(times):
        if until is not None and moment < until:
            continue
        recent = [earlier for earlier in recent if moment - earlier <= window] + [moment]
        if len(recent) >= limit:
            until = moment + block
            recent = []
    return until, len(recent)


async def customer_block(point: Point, user_id: int) -> tuple[int | None, int]:
    """(заблокирован до какого момента или None, сколько неявок сейчас в счёте)."""
    limits = point.config.limits
    times = await point.db.no_show_times(user_id)
    until, recent = block_state(times, limits.no_show_limit, limits.no_show_window_days, limits.block_days)
    now = point.timestamp()
    # Неявки, вышедшие за окно, больше не считаются.
    window = limits.no_show_window_days * DAY
    recent = min(recent, sum(1 for moment in times if now - moment <= window))
    if until is not None and until <= now:
        until = None
    return until, recent


def closed_text(point: Point) -> str | None:
    """Текст для клиента, если заказ сейчас оформить нельзя. None — можно."""
    now = point.now()
    schedule = point.config.schedule
    close = schedule.close_time(now)
    if close is not None:
        minutes_left = (close - now).total_seconds() / 60
        if minutes_left >= point.config.limits.last_order_before_close:
            return None
    next_open = schedule.next_open(now)
    when = f" Откроемся {describe_moment(next_open, now)}." if next_open else ""
    if close is not None:
        return f"Мы скоро закрываемся и новые заказы уже не принимаем.{when}"
    return f"Сейчас мы закрыты.{when}"


def allowed_minutes(point: Point) -> tuple[int, str | None]:
    """Самый поздний срок прихода в минутах и время закрытия, если именно оно ограничивает."""
    now = point.now()
    limit = point.config.limits.max_minutes
    close = point.config.schedule.close_time(now)
    if close is None:
        return limit, None
    left = int((close - now).total_seconds() // 60)
    if left < limit:
        return max(left, 1), close.strftime("%H:%M")
    return limit, None


async def order_barrier(point: Point, user_id: int, total: int) -> str | None:
    """Почему этому клиенту нельзя оформить такой заказ. None — можно."""
    limits = point.config.limits
    now = point.timestamp()

    until, _ = await customer_block(point, user_id)
    if until is not None:
        date = point.moment(until).strftime("%d.%m")
        return (
            f"Предзаказ недоступен до {date}: вы несколько раз не забрали заказ. "
            f"Заказать можно на месте, будем рады вам 🙏"
        )

    active = await point.db.active_orders_count(user_id, now)
    if active >= limits.max_active_orders:
        return f"У вас уже есть активные заказы ({active}). Новый можно оформить, когда заберёте их."

    allowed, retry_after = await point.db.rate_check(
        user_id,
        ORDER_CREATE,
        limits.order_create_limit,
        now,
        limits.order_create_window_minutes * 60,
    )
    if not allowed:
        return order_create_limited(retry_after)

    if not await point.db.has_completed_order(user_id, now) and total > limits.first_order_max:
        return (
            f"Первый заказ через бота — на сумму до {format_price(limits.first_order_max)}. "
            f"Уберите что-нибудь из корзины или закажите на месте."
        )
    if total > limits.order_max:
        return (
            f"Через бота можно заказать на сумму до {format_price(limits.order_max)}. "
            f"Уберите что-нибудь из корзины или закажите на месте."
        )
    return None


def pickup_clock(point: Point, minutes: int) -> str:
    return (point.now() + timedelta(minutes=minutes)).strftime("%H:%M")
