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


def to_client(order: dict, text: str, markup: InlineKeyboardMarkup | None = None) -> dict:
    return {
        "target": "client",
        "chat_id": order["user_id"],
        "order_id": order["id"],
        "text": text,
        "markup": markup.model_dump_json(exclude_none=True) if markup else None,
    }


def to_staff(order: dict | None, text: str, markup: InlineKeyboardMarkup | None = None) -> dict:
    return {
        "target": "staff",
        "order_id": order["id"] if order else None,
        "text": text,
        "markup": markup.model_dump_json(exclude_none=True) if markup else None,
    }


def to_manager(
    order: dict | None,
    text: str,
    silent: bool = False,
    kind: str = "",
    markup: InlineKeyboardMarkup | None = None,
) -> dict:
    """Рабочие события идут без звука, а отказы и неявки со звуком: на них менеджер должен взглянуть."""
    return {
        "target": "manager",
        "order_id": order["id"] if order else None,
        "text": text,
        "silent": silent,
        "kind": kind,
        "markup": markup.model_dump_json(exclude_none=True) if markup else None,
    }


async def _send(point: Point, bot: Bot, row: dict):
    """Отправляет одно сообщение очереди в нужный чат, по возможности ответом на заказ."""
    kwargs = {}
    if row["markup"]:
        kwargs["reply_markup"] = InlineKeyboardMarkup.model_validate_json(row["markup"])
    if row["silent"]:
        kwargs["disable_notification"] = True

    reply_to = None
    if row["target"] == "client":
        chat_id = row["chat_id"]
    else:
        configured = point.config.staff_chat_id if row["target"] == "staff" else point.config.manager_chat_id
        chat_id = await point.resolved_chat(configured)
        if row["order_id"] and row["kind"] != "manager_copy":
            order = await point.db.get_order(row["order_id"])
            if order:
                reply_to = order["staff_message_id"] if row["target"] == "staff" else order["manager_message_id"]
    if reply_to:
        kwargs["reply_parameters"] = ReplyParameters(message_id=reply_to, allow_sending_without_reply=True)
    return await bot.send_message(chat_id, row["text"], **kwargs)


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
                message = await _send(point, bot, row)
            except TelegramMigrateToChat as error:
                configured = point.config.staff_chat_id if row["target"] == "staff" else point.config.manager_chat_id
                await point.apply_chat_migration(configured, error.migrate_to_chat_id)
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
                        f"🔴 {point.name} ({point.slug}): сообщения не доходят в чат "
                        f"{'сотрудников' if row['target'] == 'staff' else 'менеджера'}: {error}",
                        key=f"{point.slug}:outbox:{row['target']}",
                    )
            except TelegramAPIError as error:
                stuck.add(place)
                point.log.error("Сообщение из очереди не отправлено: %s", error)
            else:
                if row["kind"] == "manager_copy":
                    await point.db.set_manager_message(row["order_id"], message.message_id)
                await point.db.outbox_delete(row["id"])
                if row["target"] != "client":
                    point.alerts.forget(f"{point.slug}:outbox:{row['target']}")
