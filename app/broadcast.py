"""Фоновая отправка рекламных рассылок.

Рассылка не идёт через outbox заказов: там свои сроки жизни и приоритет.
Отдельная очередь получателей живёт в базе, поэтому перезапуск бота не
заставляет отправлять всё заново, а случайно запущенную рекламу можно
остановить, пока она ещё не ушла всем.
"""

import asyncio

from aiogram import Bot
from aiogram.dispatcher.middlewares.base import BaseMiddleware
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.consent import has_consent
from app.marketing import UNSUBSCRIBE_BUTTON
from app.point import Point
from app.telegram import send_reliably

# Telegram позволяет ботам примерно 30 сообщений в секунду. Держим запас,
# чтобы реклама не задерживала подтверждения заказов.
SEND_PAUSE = 0.05
BATCH_SIZE = 20
IDLE_SLEEP = 2
NETWORK_SLEEP = 5


def unsubscribe_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=UNSUBSCRIBE_BUTTON, callback_data="unsub")]
        ]
    )


def _summary(campaign: dict, counts: dict[str, int], status: str) -> str:
    sent = counts.get("sent", 0)
    total = campaign["total"]
    if status == "cancelled":
        return f"⏹ Рассылка #{campaign['id']} остановлена.\nОтправлено: {sent} из {total}."

    lost = counts.get("unreachable", 0) + counts.get("failed", 0)
    lines = [
        f"✅ Рассылка #{campaign['id']} завершена.",
        f"Получателей: {total}",
        f"Отправлено: {sent}",
    ]
    if lost:
        lines.append(f"Не доставлено: {lost}")
    return "\n".join(lines)


async def _notify_creator(point: Point, bot: Bot, campaign: dict, counts: dict[str, int], status: str) -> None:
    try:
        await send_reliably(bot, campaign["created_by"], _summary(campaign, counts, status))
    except Exception as error:  # noqa: BLE001 - итог не должен мешать остальным рассылкам
        point.log.warning("Не удалось сообщить менеджеру об итоге рассылки #%s: %s", campaign["id"], error)


async def _finish(point: Point, bot: Bot, campaign: dict, status: str) -> None:
    counts = await point.db.broadcast_counts(campaign["id"])
    await _notify_creator(point, bot, campaign, counts, status)


async def broadcast_step(point: Point, bot: Bot) -> bool:
    """Один шаг отправки: завершить рассылку или отправить очередную пачку.

    Возвращает True, если была работа. Отдельная функция нужна ещё и тестам:
    так сценарий можно прогнать по шагам, не запуская бесконечный цикл.
    """
    campaign = await point.db.unfinished_broadcast()
    if campaign is None:
        return False

    broadcast_id = campaign["id"]
    status = campaign["status"]
    if status == "cancelled":
        if await point.db.close_cancelled_broadcast(broadcast_id, point.timestamp()):
            await _finish(point, bot, campaign, "cancelled")
        return True

    if status not in ("queued", "sending"):
        point.log.error("Рассылка #%s в неизвестном состоянии %r: пропускаю", broadcast_id, status)
        return False

    if status == "queued":
        await point.db.start_broadcast(broadcast_id)

    targets = await point.db.pending_broadcast_targets(broadcast_id, BATCH_SIZE)
    if not targets:
        if await point.db.complete_broadcast(broadcast_id, point.timestamp()):
            campaign["status"] = "done"
            await _finish(point, bot, campaign, "done")
        return True

    keyboard = unsubscribe_keyboard()
    for target in targets:
        # Остановку проверяем прямо перед каждым сообщением: если менеджер
        # нажал «Остановить», не отправляем оставшуюся пачку.
        fresh = await point.db.get_broadcast(broadcast_id)
        if fresh is None or fresh["status"] != "sending":
            return True

        user_id = target["user_id"]
        now = point.timestamp()
        try:
            await bot.send_message(user_id, campaign["text"], reply_markup=keyboard)
        except TelegramRetryAfter as error:
            point.log.warning("Telegram просит подождать %s сек. перед продолжением рассылки", error.retry_after)
            await asyncio.sleep(error.retry_after + 1)
            return True
        except (TelegramNetworkError, TelegramServerError) as error:
            point.log.warning("Рассылка #%s ждёт связи с Telegram: %s", broadcast_id, error)
            await asyncio.sleep(NETWORK_SLEEP)
            return True
        except TelegramForbiddenError as error:
            await point.db.mark_target_failed(broadcast_id, user_id, "unreachable", str(error))
            await point.db.marketing_unreachable(user_id, now)
        except TelegramBadRequest as error:
            text = str(error).lower()
            if "chat not found" in text or "user is deactivated" in text:
                await point.db.mark_target_failed(broadcast_id, user_id, "unreachable", str(error))
                await point.db.marketing_unreachable(user_id, now)
            else:
                point.log.warning("Рассылка #%s: сообщение клиенту %s не отправлено: %s", broadcast_id, user_id, error)
                await point.db.mark_target_failed(broadcast_id, user_id, "failed", str(error))
        except TelegramAPIError as error:
            point.log.warning("Рассылка #%s: ошибка отправки клиенту %s: %s", broadcast_id, user_id, error)
            await point.db.mark_target_failed(broadcast_id, user_id, "failed", str(error))
        else:
            await point.db.mark_target_sent(broadcast_id, user_id, now)
        await asyncio.sleep(SEND_PAUSE)

    return True


async def broadcast_loop(point: Point, bot: Bot) -> None:
    """Вечный цикл отправителя точки. Любая ошибка остаётся внутри и не валит заказы."""
    while True:
        try:
            worked = await broadcast_step(point, bot)
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001 - реклама не должна ронять точку
            point.log.error("Ошибка фоновой рассылки", exc_info=error)
            point.alerts.notify(
                f"⚠️ {point.name} ({point.slug}): ошибка рассылки: {type(error).__name__}: {str(error)[:300]}",
                key=f"{point.slug}:broadcast",
            )
            await asyncio.sleep(NETWORK_SLEEP)
            continue
        if worked:
            point.alerts.forget(f"{point.slug}:broadcast")
        else:
            await asyncio.sleep(IDLE_SLEEP)


class TrackUsers(BaseMiddleware):
    """Запоминает клиентов и сотрудников, которые пишут боту.

    ID клиентов нужны для рассылок: Telegram не отдаёт список всех, кто
    запускал бота. ID сотрудников — чтобы менеджер мог найти их для списка
    доверенных. Тексты сообщений здесь не сохраняются.
    """

    def __init__(self, point: Point) -> None:
        self.point = point

    async def __call__(self, handler, event, data):
        try:
            await self._remember(event)
        except Exception as error:  # noqa: BLE001 - учёт не должен мешать заказу
            self.point.log.warning("Не удалось запомнить пользователя: %s", error)
        return await handler(event, data)

    async def _remember(self, event) -> None:
        if isinstance(event, CallbackQuery):
            message = event.message
            chat = message.chat if isinstance(message, Message) else None
        elif isinstance(event, Message):
            chat = event.chat
        else:
            return

        user = event.from_user
        if user is None or user.is_bot or chat is None:
            return

        now = self.point.timestamp()
        if chat.type == "private":
            # До согласия с политикой ничего о человеке не храним. В момент
            # согласия его запомнит accept_policy.
            if not await has_consent(self.point, user.id):
                return
            await self.point.db.remember_client(user.id, user.username, now)
        elif chat.id == await self.point.staff_chat_id():
            await self.point.db.remember_staff(user.id, user.username, user.full_name, now)
