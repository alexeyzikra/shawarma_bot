"""Чат менеджера: статистика и снятие блокировки клиента."""

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.outbox import flush_outbox, to_client
from app.point import Point
from app.rules import customer_block
from app.stats import last_days_report
from app.telegram import ack, show

MAX_STATS_DAYS = 366


async def in_manager_chat(event, point: Point) -> bool:
    message = event.message if isinstance(event, CallbackQuery) else event
    return message is not None and message.chat.id == await point.manager_chat_id()


async def stats_command(message: Message, command: CommandObject, point: Point) -> None:
    """/stats — за 7 дней, /stats 30 — за 30 дней."""
    argument = (command.args or "7").strip()
    if not argument.isdecimal() or not 1 <= int(argument) <= MAX_STATS_DAYS:
        await message.answer(f"Укажите число дней от 1 до {MAX_STATS_DAYS}, например: /stats 30")
        return
    orders = await point.db.list_orders()
    await message.answer(last_days_report(point.name, orders, point.now(), int(argument)))


async def blocked_list(point: Point) -> tuple[str, InlineKeyboardMarkup | None]:
    rows, lines = [], []
    for user in await point.db.users_with_no_shows():
        until, _ = await customer_block(point, user["user_id"])
        if until is None:
            continue
        username = f" @{user['username']}" if user["username"] else ""
        date = point.moment(until).strftime("%d.%m")
        lines.append(f"• {user['name']}{username}: до {date}")
        rows.append(
            [InlineKeyboardButton(text=f"Разблокировать {user['name']}", callback_data=f"m:ub:{user['user_id']}")]
        )
    if not lines:
        return "Заблокированных клиентов нет.", None
    return "⛔ Заблокированы за неявки:\n" + "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


async def blocked_command(message: Message, point: Point) -> None:
    text, markup = await blocked_list(point)
    await message.answer(text, reply_markup=markup)


async def unblock(callback: CallbackQuery, bot: Bot, point: Point) -> None:
    parts = callback.data.split(":")
    if len(parts) != 3 or not parts[2].isdecimal():
        await ack(callback)
        return
    user_id = int(parts[2])
    until, _ = await customer_block(point, user_id)
    if until is None:
        await ack(callback, "Этот клиент уже не заблокирован")
        return
    now = point.timestamp()
    await point.db.forgive(user_id, now)
    await point.db.enqueue(
        [to_client({"id": None, "user_id": user_id}, "Предзаказ снова доступен. Ждём ваш заказ: /start")], now
    )
    await ack(callback, "Блокировка снята, клиент предупреждён")
    text, markup = await blocked_list(point)
    await show(callback, text, markup)
    await flush_outbox(point, bot)


async def manager_help(message: Message) -> None:
    await message.answer(
        "Сюда приходят копии всех заказов и все изменения их статусов.\n\n"
        "/stats — статистика за 7 дней\n"
        "/stats 30 — за 30 дней\n"
        "/blocked — клиенты, заблокированные за неявки\n\n"
        "Каждый понедельник сюда приходит сводка за неделю."
    )


def build_manager_router() -> Router:
    router = Router(name="manager")
    router.message.filter(in_manager_chat)
    router.callback_query.filter(in_manager_chat)
    router.message.register(stats_command, Command("stats"))
    router.message.register(blocked_command, Command("blocked"))
    router.message.register(manager_help, Command("help"))
    router.callback_query.register(unblock, F.data.startswith("m:ub:"))
    return router
