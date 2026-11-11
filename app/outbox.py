"""Отправка сообщений из очереди outbox.

Смена статуса заказа и сообщения о ней записываются в базу одной транзакцией,
а отправляются уже здесь. Если сети нет или процесс упал, сообщения остаются в
очереди и уйдут позже. В редком случае сообщение может уйти дважды, но не пропасть.
"""

from aiogram import Bot
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramMigrateToChat,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.types import InlineKeyboardMarkup, ReplyParameters

from app.point import Point

# Клиенту нет смысла получать «заказ принят» спустя долгое время после сбоя.
CLIENT_MESSAGE_MAX_AGE = 3600


def _markup_json(markup: InlineKeyboardMarkup | None) -> str | None:
    return markup.model_dump_json(exclude_none=True) if markup else None


def to_client(order: dict, text: str, markup: InlineKeyboardMarkup | None = None) -> dict:
    return {
        "target": "client",
        "chat_id": order["user_id"],
        "order_id": order["id"],
        "text": text,
        "markup": _markup_json(markup),
    }


def to_staff(order: dict | None, text: str, markup: InlineKeyboardMarkup | None = None) -> dict:
    """Новое сообщение в чат сотрудников. Если оно о заказе, то идёт ответом на него.

    Менеджер сидит в этом же чате. Обычная смена статуса только правит сообщение заказа
    и не даёт уведомления, поэтому отказы, неявки и отмены отправляем новыми сообщениями.
    """
    return {
        "target": "staff",
        "order_id": order["id"] if order else None,
        "text": text,
        "markup": _markup_json(markup),
    }


async def _send(point: Point, bot: Bot, row: dict):
    """Отправляет одно сообщение очереди в нужный чат."""
    kwargs = {}
    if row["markup"]:
        kwargs["reply_markup"] = InlineKeyboardMarkup.model_validate_json(row["markup"])
    if row["target"] == "client":
        return await bot.send_message(row["chat_id"], row["text"], **kwargs)

    if row["order_id"]:
        order = await point.db.get_order(row["order_id"])
        if order and order["staff_message_id"]:
            kwargs["reply_parameters"] = ReplyParameters(
                message_id=order["staff_message_id"], allow_sending_without_reply=True
            )
    return await bot.send_message(await point.staff_chat_id(), row["text"], **kwargs)


async def flush_outbox(point: Point, bot: Bot) -> None:
    """Отправляет всё, что можно. Сюда никогда не должна долетать ошибка сети."""
    async with point.outbox_lock:
        stuck: set[tuple] = set()  # в эти чаты пока не пишем, чтобы не нарушить порядок сообщений
        now = point.timestamp()
        for row in await point.db.outbox_pending():
            place = (row["target"], row["chat_id"])
            if place in stuck:
                continue
            if row["target"] == "client" and now - row["created_at"] > CLIENT_MESSAGE_MAX_AGE:
                point.log.warning("Устаревшее сообщение клиенту не отправлено (заказ %s)", row["order_id"])
                await point.db.outbox_delete(row["id"])
                continue
            try:
                await _send(point, bot, row)
            except TelegramMigrateToChat as error:
                await point.apply_chat_migration(error.migrate_to_chat_id)
                stuck.add(place)  # в новый чат отправим при следующем проходе
            except (TelegramNetworkError, TelegramServerError) as error:
                point.log.warning("Очередь сообщений ждёт: нет связи с Telegram: %s", error)
                return
            except TelegramRetryAfter as error:
                point.log.warning("Telegram просит подождать %s сек.", error.retry_after)
                return
            except (TelegramForbiddenError, TelegramBadRequest) as error:
                if row["target"] == "client":
                    # Клиент заблокировал бота: повторять бессмысленно.
                    point.log.info("Клиент не получил сообщение: %s", error)
                    await point.db.outbox_delete(row["id"])
                else:
                    stuck.add(place)
                    point.alerts.notify(
                        f"🔴 {point.name} ({point.slug}): сообщения не доходят в чат сотрудников: {error}",
                        key=f"{point.slug}:outbox",
                    )
            except TelegramAPIError as error:
                stuck.add(place)
                point.log.error("Сообщение из очереди не отправлено: %s", error)
            else:
                await point.db.outbox_delete(row["id"])
                if row["target"] != "client":
                    point.alerts.forget(f"{point.slug}:outbox")
