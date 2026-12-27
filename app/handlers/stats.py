"""Статистика в личном чате с ботом.

Показывать выручку и другие показатели могут только numeric ID из stats_ids
в marketing.toml. В чате сотрудников команда намеренно не работает: персоналу
незачем видеть выручку точки.
"""

from aiogram import F, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import Message

from app.point import Point
from app.stats import last_days_report

MAX_STATS_DAYS = 366


async def stats_command(message: Message, command: CommandObject, point: Point) -> None:
    """/stats — за 7 дней, /stats 30 — за 30 дней."""
    if not point.marketing.is_stats_viewer(message.from_user.id):
        await message.answer("Эта команда доступна только доверенным лицам.")
        return
    argument = (command.args or "7").strip()
    if not argument.isdecimal() or not 1 <= int(argument) <= MAX_STATS_DAYS:
        await message.answer(f"Укажите число дней от 1 до {MAX_STATS_DAYS}, например: /stats 30")
        return
    orders = await point.db.list_orders()
    await message.answer(last_days_report(point.name, orders, point.now(), int(argument)))


def build_stats_router() -> Router:
    router = Router(name="stats")
    router.message.filter(F.chat.type == "private")
    router.message.register(stats_command, Command("stats"))
    return router
