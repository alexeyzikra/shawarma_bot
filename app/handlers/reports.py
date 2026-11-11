"""Статистика и снятие блокировки клиента. Работает в чате сотрудников, где состоит и менеджер."""

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.handlers.staff import in_staff_chat
from app.outbox import flush_outbox, to_client, to_staff
from app.point import Point
from app.rules import customer_block
from app.stats import last_days_report
from app.telegram import ack, show, show_keyboard

MAX_STATS_DAYS = 366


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
            [InlineKeyboardButton(text=f"Разблокировать {user['name']}", callback_data=f"m:ul:{user['user_id']}")]
        )
    if not lines:
        return "Заблокированных клиентов нет.", None
    return "⛔ Заблокированы за неявки:\n" + "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


async def blocked_command(message: Message, point: Point) -> None:
    text, markup = await blocked_list(point)
    await message.answer(text, reply_markup=markup)


async def unblock(callback: CallbackQuery, bot: Bot, point: Point) -> None:
    """Кнопка есть в двух местах: под записью о неявке (m:ub) и в списке /blocked (m:ul).

    Запись о неявке — это след для контроля кассы, поэтому её текст не трогаем,
    а только убираем кнопку. Список /blocked просто обновляем.
    """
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
    names = {user["user_id"]: user["name"] for user in await point.db.users_with_no_shows()}
    await point.db.forgive(user_id, now)
    await point.db.enqueue(
        [
            to_client({"id": None, "user_id": user_id}, "Предзаказ снова доступен. Ждём ваш заказ: /start"),
            to_staff(None, f"✅ Блокировка снята: {names.get(user_id, 'клиент')} (снял {callback.from_user.full_name})"),
        ],
        now,
    )
    await ack(callback, "Блокировка снята, клиент предупреждён")
    if parts[1] == "ul":
        text, markup = await blocked_list(point)
        await show(callback, text, markup)
    else:
        await show_keyboard(callback, None)
    await flush_outbox(point, bot)


def build_reports_router() -> Router:
    router = Router(name="reports")
    router.message.filter(in_staff_chat)
    router.callback_query.filter(in_staff_chat)
    router.message.register(stats_command, Command("stats"))
    router.message.register(blocked_command, Command("blocked"))
    router.callback_query.register(unblock, F.data.startswith("m:ub:") | F.data.startswith("m:ul:"))
    return router
