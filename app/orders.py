"""Заказ у персонала: статусы, тексты сообщений и кнопки.

Путь заказа:
    sending  -> new -> accepted -> ready -> done
Другие исходы:
    undelivered  не дошёл до чата сотрудников
    declined     персонал отказал
    expired      персонал не ответил вовремя
    cancelled    клиент отменил сам
    no_show      клиент не пришёл (можно отменить ошибочную отметку)
"""

import json

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramNetworkError
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.cart import format_price
from app.point import Point

SENDING = "sending"
NEW = "new"
ACCEPTED = "accepted"
READY = "ready"
DONE = "done"
UNDELIVERED = "undelivered"
DECLINED = "declined"
EXPIRED = "expired"
CANCELLED = "cancelled"
NO_SHOW = "no_show"

PRESET_MINUTES = (10, 15, 20, 30)

# Причина отказа: (подпись на кнопке, что сказать клиенту).
DECLINE_REASONS = {
    "item": ("Закончилась позиция", "закончилась одна из позиций"),
    "busy": ("Слишком много заказов", "сейчас слишком много заказов"),
    "closing": ("Скоро закрываемся", "точка скоро закрывается"),
    "other": ("Другая причина", ""),
}


def _button(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def items_lines(order: dict) -> str:
    return "\n".join(f"• {item['label']} x{item['qty']}" for item in json.loads(order["items"]))


def contact(order: dict) -> str:
    return f"@{order['username']}" if order["username"] else "без username"


def arrival_at(order: dict) -> int:
    """Когда клиент обещал прийти."""
    return order["created_at"] + order["minutes"] * 60


def status_line(point: Point, order: dict) -> str:
    status, by = order["status"], order["status_by"]
    who = f" ({by})" if by else ""
    if status in (SENDING, NEW):
        return "⏳ Ждёт ответа"
    if status == ACCEPTED:
        return f"✅ Принят{who}, готов к {point.clock_text(order['ready_by'])}"
    if status == READY:
        return f"🌯 Готов{who}"
    if status == DONE:
        return "✔️ Закрыт"
    if status == DECLINED:
        return f"❌ Отказ{who}: {order['status_note'] or 'без причины'}"
    if status == EXPIRED:
        return f"⌛ Отменён: нет ответа за {point.config.timers.auto_cancel_after} мин."
    if status == CANCELLED:
        return "🙅 Клиент отменил заказ"
    if status == NO_SHOW:
        return f"🚫 Клиент не пришёл{who}"
    return status


def order_text(point: Point, order: dict) -> str:
    label = f"\n{order['customer_label']}" if order["customer_label"] else ""
    return (
        f"🆕 Заказ №{order['id']}\n\n"
        f"Клиент: {order['customer_name']} ({contact(order)}){label}\n"
        f"{items_lines(order)}\n"
        f"Сумма: {format_price(order['total'])}, оплата при получении\n"
        f"Придёт через {order['minutes']} мин., к {point.clock_text(arrival_at(order))}\n\n"
        f"{status_line(point, order)}"
    )


def staff_keyboard(point: Point, order: dict) -> InlineKeyboardMarkup | None:
    order_id, status = order["id"], order["status"]
    rows = []
    if status in (SENDING, NEW):
        if arrival_at(order) > point.timestamp():
            client_time = point.clock_text(arrival_at(order))
            rows.append([_button(f"✅ К {client_time} (как просит клиент)", f"o:a:{order_id}:c")])
        rows.append([_button(f"{m} мин", f"o:a:{order_id}:{m}") for m in PRESET_MINUTES])
        rows.append([_button("❌ Не могу принять", f"o:d:{order_id}")])
    elif status == ACCEPTED:
        rows.append([_button("🌯 Готово", f"o:r:{order_id}")])
        rows.append([_button("🚫 Не пришёл", f"o:n:{order_id}"), _button("❌ Отказать", f"o:d:{order_id}")])
    elif status == READY:
        rows.append([_button("🚫 Не пришёл", f"o:n:{order_id}")])
    elif status == NO_SHOW:
        rows.append([_button("↩️ Отменить отметку о неявке", f"o:u:{order_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


def decline_keyboard(order_id: int, seen_status: str) -> InlineKeyboardMarkup:
    """Кнопки помнят статус, который видел сотрудник, открывая этот экран.

    Иначе возможно такое: Маша открыла отказ, Петя в это время принял заказ, Маша
    выбрала причину, и клиент получил «принят», а сразу за ним «отказ».
    """
    rows = [[_button(label, f"o:x:{order_id}:{key}:{seen_status}")] for key, (label, _) in DECLINE_REASONS.items()]
    rows.append([_button("⬅️ Назад", f"o:b:{order_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def client_cancel_keyboard(order_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[_button("❌ Отменить заказ", f"co:c:{order_id}")]])


async def refresh_staff_message(point: Point, bot: Bot, order_id: int) -> None:
    """Показывает в сообщении заказа текущий статус и кнопки.

    Если правка не удалась, ничего страшного: старые кнопки безопасны, база всё равно
    не даст выполнить действие, недопустимое для текущего статуса.
    """
    order = await point.db.get_order(order_id)
    if order is None or not order["staff_message_id"]:
        return
    # Если группа стала супергруппой, старые заказы остались под старым id.
    chats = dict.fromkeys([await point.staff_chat_id(), point.config.staff_chat_id])
    for chat_id in chats:
        try:
            await bot.edit_message_text(
                order_text(point, order),
                chat_id=chat_id,
                message_id=order["staff_message_id"],
                reply_markup=staff_keyboard(point, order),
            )
            return
        except TelegramBadRequest as error:
            if "message is not modified" in str(error):
                return
            point.log.info("Не удалось обновить сообщение заказа %s: %s", order_id, error)
        except (TelegramAPIError, TelegramNetworkError) as error:
            point.log.info("Не удалось обновить сообщение заказа %s: %s", order_id, error)
            return
