"""Фоновая работа точки: то, что должно происходить без нажатий.

Каждый шаг смотрит на время в базе, а не на таймеры в памяти. Поэтому после
перезапуска ничего не теряется: просроченное просто выполнится при следующем проходе.
Ошибка в одном шаге не мешает другим и не останавливает приём заказов.
"""

import asyncio
from datetime import timedelta

from aiogram import Bot
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)

from app.orders import (
    ACCEPTED,
    DONE,
    EXPIRED,
    NEW,
    READY,
    SENDING,
    UNDELIVERED,
    arrival_at,
    refresh_staff_message,
)
from app.outbox import flush_outbox, to_client, to_staff
from app.orders import order_text, staff_keyboard
from app.point import REPOST_FLAG, Point
from app.stats import week_start, weekly_report
from app.stoplist import describe_stopped, stop_reminder_keyboard
from app.telegram import send_reliably

# Заказ в статусе sending дольше этого срока: процесс упал в момент отправки.
SENDING_TIMEOUT = 180
WEEKLY_REPORT_HOUR = 10
# События защиты от спама старше этого срока не нужны. Если окно какого-то
# лимита настроено длиннее, храним не меньше самого длинного окна.
RATE_EVENT_RETENTION_SECONDS = 7 * 24 * 3600


async def fail_stuck_sending(point: Point, bot: Bot) -> None:
    now = point.timestamp()
    for order in await point.db.list_orders((SENDING,)):
        if now - order["created_at"] < SENDING_TIMEOUT:
            continue
        await point.db.transition(
            order["id"],
            (SENDING,),
            UNDELIVERED,
            now,
            messages=[
                to_client(
                    order,
                    f"😔 Заказ №{order['id']} не удалось передать точке, он не оформлен. "
                    f"Попробуйте оформить ещё раз: /start",
                )
            ],
        )
        point.alerts.notify(
            f"🔴 {point.name} ({point.slug}): заказ №{order['id']} завис при отправке персоналу",
            key=f"{point.slug}:sending",
        )


async def repost_after_migration(point: Point, bot: Bot) -> None:
    """Группа стала супергруппой: кнопки под старыми сообщениями больше не работают.

    Присылаем незакрытые заказы в новую группу со свежими кнопками. Флаг снимаем
    только после успешной отправки, поэтому при сбое сети попытка повторится.
    """
    if await point.db.get_setting(REPOST_FLAG) != "1":
        return
    orders = await point.db.list_orders((NEW, ACCEPTED, READY))
    if orders:
        chat_id = await point.staff_chat_id()
        await bot.send_message(
            chat_id,
            "ℹ️ Telegram обновил эту группу, и кнопки под старыми сообщениями перестали работать. "
            "Незакрытые заказы — заново, со свежими кнопками:",
        )
        for order in orders:
            sent = await bot.send_message(chat_id, order_text(point, order), reply_markup=staff_keyboard(point, order))
            await point.db.set_staff_message(order["id"], sent.message_id)
    await point.db.set_setting(REPOST_FLAG, "0")


async def remind_and_expire(point: Point, bot: Bot) -> None:
    timers = point.config.timers
    now = point.timestamp()
    for order in await point.db.list_orders((NEW,)):
        waited = (now - order["created_at"]) // 60
        if waited >= timers.auto_cancel_after:
            await _expire(point, bot, order, now)
            continue
        # Если бот долго был выключен, отправляем только одно, последнее напоминание.
        due = [minute for minute in timers.remind_after if minute <= waited]
        if len(due) > order["reminders_sent"]:
            await point.db.record_reminder(
                order["id"],
                len(due),
                [to_staff(order, f"⏰ Заказ №{order['id']} ждёт ответа уже {waited} мин. Клиент не знает, принят ли заказ!")],
                now,
            )


async def _expire(point: Point, bot: Bot, order: dict, now: int) -> None:
    minutes = point.config.timers.auto_cancel_after
    done = await point.db.transition(
        order["id"],
        (NEW,),
        EXPIRED,
        now,
        messages=[
            to_client(
                order,
                f"😔 Точка не успела подтвердить заказ №{order['id']}, поэтому он отменён. "
                f"Платить ничего не нужно. Можно оформить заново или заказать на месте.",
            ),
            to_staff(order, f"⌛ Заказ №{order['id']} отменён автоматически: никто не ответил за {minutes} мин."),
        ],
    )
    if done:
        await refresh_staff_message(point, bot, order["id"])


async def auto_close(point: Point, bot: Bot) -> None:
    """Заказы, по которым после срока не отмечена неявка, считаем выданными."""
    now = point.timestamp()
    after = point.config.timers.auto_close_after_hours * 3600
    for order in await point.db.list_orders((ACCEPTED, READY)):
        if now - (order["pickup_at"] or arrival_at(order)) < after:
            continue
        done = await point.db.transition(order["id"], (ACCEPTED, READY), DONE, now, fields={"closed_at": now})
        if done:
            await refresh_staff_message(point, bot, order["id"])


async def morning_stop_reminder(point: Point, bot: Bot) -> None:
    """При открытии напоминает о вчерашнем стоп-листе: иначе о позициях легко забыть, и продажи теряются."""
    now = point.now()
    opening = point.config.schedule.opening_today(now)
    if opening is None or now < opening:
        return
    today = now.strftime("%Y-%m-%d")
    if await point.db.get_setting("stop_reminder_date") == today:
        return
    await point.db.set_setting("stop_reminder_date", today)
    stopped = await point.db.stopped_items()
    if not stopped:
        return
    text = f"☀️ С прошлой смены в стоп-листе:\n{describe_stopped(point, stopped)}\n\nВсё ещё нет в наличии?"
    await point.db.enqueue([to_staff(None, text, stop_reminder_keyboard())], point.timestamp())


def weekly_report_key(user_id: int) -> str:
    """Отметка о последней отправленной сводке конкретному человеку."""
    return f"weekly_report_week:{user_id}"


async def send_weekly_report(point: Point, bot: Bot) -> None:
    """Раз в неделю — каждому доверенному зрителю статистики в личку.

    Если в понедельник бот не работал, сводка уйдёт, как только он запустится.
    Отметка хранится для каждого получателя отдельно: одному человеку отчёт не
    придёт дважды, а недоступный получатель не помешает отправить остальным.
    """
    now = point.now()
    monday = week_start(now)
    if now < monday + timedelta(hours=WEEKLY_REPORT_HOUR):
        return
    week = monday.strftime("%Y-%m-%d")
    recipients = [
        user_id
        for user_id in point.marketing.stats_ids
        if await point.db.get_setting(weekly_report_key(user_id)) != week
    ]
    if not recipients:
        return
    orders = await point.db.list_orders()
    # Точка, начавшая работу на этой неделе, не должна получать отчёт с нулями за прошлую.
    if not any(order["created_at"] < monday.timestamp() for order in orders):
        for user_id in recipients:
            await point.db.set_setting(weekly_report_key(user_id), week)
        return
    text = weekly_report(point.name, orders, monday)
    for user_id in recipients:
        try:
            await send_reliably(bot, user_id, text)
        except (TelegramForbiddenError, TelegramBadRequest) as error:
            # Не открыл бота или заблокировал его: на этой неделе уже не доставить.
            point.log.warning("Недельная сводка не доставлена %s: %s", user_id, error)
        except (TelegramNetworkError, TelegramServerError, TelegramRetryAfter) as error:
            # Временный сбой: не отмечаем неделю, повторим при следующем проходе.
            point.log.warning("Недельная сводка ждёт связи с Telegram: %s", error)
            return
        await point.db.set_setting(weekly_report_key(user_id), week)


async def cleanup_rate_events(point: Point, bot: Bot) -> None:
    """Убирает старые события лимитов, чтобы неактивные пользователи не копили их вечно."""
    limits = point.config.limits
    longest_window = max(
        limits.order_create_window_minutes,
        limits.order_cancel_window_minutes,
        limits.support_window_minutes,
    ) * 60
    retention = max(RATE_EVENT_RETENTION_SECONDS, longest_window)
    await point.db.cleanup_rate_events(point.timestamp() - retention)


STEPS = (
    repost_after_migration,
    fail_stuck_sending,
    remind_and_expire,
    auto_close,
    morning_stop_reminder,
    send_weekly_report,
    cleanup_rate_events,
)


async def run_maintenance(point: Point, bot: Bot) -> None:
    for step in STEPS:
        try:
            await step(point, bot)
        except Exception as error:  # noqa: BLE001 - сбой одного шага не должен мешать остальным
            point.log.error("Ошибка фоновой задачи %s", step.__name__, exc_info=error)
            point.alerts.notify(
                f"⚠️ {point.name} ({point.slug}): ошибка в фоновой задаче {step.__name__}: "
                f"{type(error).__name__}: {str(error)[:300]}",
                key=f"{point.slug}:maintenance:{step.__name__}",
            )
    try:
        await flush_outbox(point, bot)
    except Exception as error:  # noqa: BLE001
        point.log.error("Ошибка очереди сообщений", exc_info=error)
        point.alerts.notify(
            f"⚠️ {point.name} ({point.slug}): ошибка очереди сообщений: {type(error).__name__}",
            key=f"{point.slug}:maintenance:outbox",
        )


async def maintenance_loop(point: Point, bot: Bot, every: float) -> None:
    while True:
        # Сначала пауза, потом работа. После простоя бот должен успеть прочитать нажатия,
        # накопившиеся в Telegram. Иначе заказ, который сотрудник принял, пока бот был
        # выключен, отменился бы как оставшийся без ответа.
        await asyncio.sleep(every)
        await run_maintenance(point, bot)
