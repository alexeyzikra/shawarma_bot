"""Чат сотрудников: ответы на заказы и стоп-лист.

Все обработчики работают только в чате сотрудников этой точки: это проверяет
in_staff_chat. Статус меняет база (transition): если заказ уже изменили, второе
нажатие просто ничего не сделает. Руки у персонала заняты, поэтому основное
действие занимает одно нажатие.
"""

from aiogram import Bot, F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.cart import format_price
from app.keyboards import unblock_keyboard
from app.orders import (
    ACCEPTED,
    DECLINE_REASONS,
    DECLINED,
    NEW,
    NO_SHOW,
    READY,
    SENDING,
    arrival_at,
    client_cancel_keyboard,
    decline_keyboard,
    refresh_staff_message,
)
from app.outbox import flush_outbox, to_client, to_manager, to_staff
from app.point import Point
from app.rules import block_state
from app.stoplist import describe_stopped, dish_is_stopped, dish_item, extra_item, item_label, size_is_stopped, size_item
from app.telegram import ack, show

# Показываем, если заказ уже изменил другой сотрудник (или кто-то нажал старую кнопку).
ALREADY_HANDLED = "Этот заказ уже обработан"


async def in_staff_chat(event, point: Point) -> bool:
    message = event.message if isinstance(event, CallbackQuery) else event
    return message is not None and message.chat.id == await point.staff_chat_id()


def order_id_from(callback: CallbackQuery) -> tuple[int | None, list[str]]:
    """Из данных "o:a:12:15" достаёт номер заказа 12 и всё, что идёт после него."""
    parts = callback.data.split(":")
    if len(parts) < 3 or not parts[2].isdecimal():
        return None, []
    return int(parts[2]), parts[3:]


async def finish(callback: CallbackQuery, bot: Bot, point: Point, order_id: int, done: bool, text: str) -> None:
    """Общее окончание: ответить нажавшему, обновить сообщение заказа, отправить уведомления."""
    await ack(callback, text if done else ALREADY_HANDLED)
    await refresh_staff_message(point, bot, order_id)
    await flush_outbox(point, bot)


async def accept_order(callback: CallbackQuery, bot: Bot, point: Point) -> None:
    order_id, rest = order_id_from(callback)
    order = await point.db.get_order(order_id) if order_id else None
    if order is None or not rest:
        await ack(callback, ALREADY_HANDLED)
        return

    now = point.timestamp()
    if rest[0] == "c":
        ready_by = arrival_at(order)
    elif rest[0].isdecimal():
        ready_by = now + int(rest[0]) * 60
    else:
        await ack(callback, ALREADY_HANDLED)
        return
    # Неявку можно отметить, только когда прошёл и срок готовности, и время, названное клиентом.
    pickup_at = max(ready_by, arrival_at(order))
    clock = point.clock_text(ready_by)
    by = callback.from_user.full_name

    done = await point.db.transition(
        order_id,
        (SENDING, NEW),
        ACCEPTED,
        now,
        actor_id=callback.from_user.id,
        actor_name=by,
        fields={"accepted_at": now, "ready_by": ready_by, "pickup_at": pickup_at},
        messages=[
            to_client(
                order,
                f"✅ Заказ №{order_id} принят! Будет готов к {clock}.\nОплата при получении.\n\n"
                f"Если планы изменились, отмените заказ кнопкой ниже: так мы не будем готовить зря.",
                client_cancel_keyboard(order_id),
            ),
            to_manager(order, f"✅ Заказ №{order_id} принят ({by}), готов к {clock}", silent=True),
        ],
    )
    await finish(callback, bot, point, order_id, done, f"Принято, клиент знает: к {clock}")


async def ask_decline_reason(callback: CallbackQuery, point: Point) -> None:
    """Отказ требует второго нажатия: случайно отказать клиенту было бы слишком просто."""
    order_id, _ = order_id_from(callback)
    order = await point.db.get_order(order_id) if order_id else None
    if order is None or order["status"] not in (SENDING, NEW, ACCEPTED):
        await ack(callback, ALREADY_HANDLED)
        return
    if isinstance(callback.message, Message):
        await callback.message.edit_reply_markup(reply_markup=decline_keyboard(order_id, order["status"]))
    await ack(callback, "Выберите причину")


async def back_to_order(callback: CallbackQuery, bot: Bot, point: Point) -> None:
    order_id, _ = order_id_from(callback)
    await ack(callback)
    if order_id:
        await refresh_staff_message(point, bot, order_id)


async def decline_order(callback: CallbackQuery, bot: Bot, point: Point) -> None:
    order_id, rest = order_id_from(callback)
    order = await point.db.get_order(order_id) if order_id else None
    reason = DECLINE_REASONS.get(rest[0]) if rest else None
    seen_status = rest[1] if len(rest) == 2 else None
    if order is None or reason is None or seen_status not in (SENDING, NEW, ACCEPTED):
        await ack(callback, ALREADY_HANDLED)
        return
    label, client_reason = reason
    by = callback.from_user.full_name
    because = f": {client_reason}" if client_reason else ""
    messages = [
        to_client(
            order,
            f"😔 К сожалению, точка не может выполнить заказ №{order_id}{because}.\n"
            f"Платить ничего не нужно. Можно оформить другой заказ: /start",
        ),
        to_manager(order, f"❌ Отказ по заказу №{order_id} ({by}): {label}. Сумма {format_price(order['total'])}"),
    ]
    if rest[0] == "item":
        messages.append(to_staff(order, "Закончилась позиция? Отметьте её, чтобы её не заказывали снова: /stop"))
    done = await point.db.transition(
        order_id,
        (SENDING, NEW) if seen_status in (SENDING, NEW) else (ACCEPTED,),
        DECLINED,
        point.timestamp(),
        actor_id=callback.from_user.id,
        actor_name=by,
        note=label,
        messages=messages,
    )
    await finish(callback, bot, point, order_id, done, "Клиент предупреждён")


async def mark_ready(callback: CallbackQuery, bot: Bot, point: Point) -> None:
    order_id, _ = order_id_from(callback)
    order = await point.db.get_order(order_id) if order_id else None
    if order is None:
        await ack(callback, ALREADY_HANDLED)
        return
    by = callback.from_user.full_name
    now = point.timestamp()
    done = await point.db.transition(
        order_id,
        (ACCEPTED,),
        READY,
        now,
        actor_id=callback.from_user.id,
        actor_name=by,
        fields={"ready_at": now},
        messages=[
            to_client(order, f"🌯 Заказ №{order_id} готов, можно забирать!\nОплата при получении."),
            to_manager(order, f"🌯 Заказ №{order_id} готов ({by})", silent=True),
        ],
    )
    await finish(callback, bot, point, order_id, done, "Клиент узнал, что заказ готов")


async def mark_no_show(callback: CallbackQuery, bot: Bot, point: Point) -> None:
    order_id, _ = order_id_from(callback)
    order = await point.db.get_order(order_id) if order_id else None
    if order is None or order["status"] not in (ACCEPTED, READY):
        await ack(callback, ALREADY_HANDLED)
        return

    now = point.timestamp()
    if now < order["pickup_at"]:
        await ack(callback, f"Ещё рано: клиент должен прийти к {point.clock_text(order['pickup_at'])}", show_alert=True)
        return

    limits = point.config.limits
    earlier = await point.db.no_show_times(order["user_id"])
    until, recent = block_state(earlier + [now], limits.no_show_limit, limits.no_show_window_days, limits.block_days)
    blocked = until is not None and until > now
    if blocked:
        date = point.moment(until).strftime("%d.%m")
        client_text = (
            f"Заказ №{order_id} не забрали, и это уже не первый раз, поэтому предзаказ недоступен до {date}. "
            f"Заказать можно на месте.\n\nЕсли это ошибка, напишите: /support"
        )
    else:
        client_text = (
            f"Заказ №{order_id} отмечен как незабранный. Пожалуйста, отменяйте заказ кнопкой, если планы изменились: "
            f"после {limits.no_show_limit} таких случаев предзаказ блокируется на {limits.block_days} дн.\n\n"
            f"Если это ошибка, напишите: /support"
        )

    by = callback.from_user.full_name
    manager_text = f"🚫 Заказ №{order_id}: клиент не пришёл (отметил {by}). Сумма {format_price(order['total'])}"
    markup = None
    if blocked:
        manager_text += f"\n⛔ {order['customer_name']}: предзаказ заблокирован до {point.moment(until).strftime('%d.%m')}"
        markup = unblock_keyboard(order["user_id"])

    done = await point.db.transition(
        order_id,
        (ACCEPTED, READY),
        NO_SHOW,
        now,
        actor_id=callback.from_user.id,
        actor_name=by,
        fields={"no_show_at": now},
        messages=[to_client(order, client_text), to_manager(order, manager_text, markup=markup)],
    )
    await finish(callback, bot, point, order_id, done, "Неявка отмечена. Если по ошибке, её можно отменить")


async def undo_no_show(callback: CallbackQuery, bot: Bot, point: Point) -> None:
    order_id, _ = order_id_from(callback)
    order = await point.db.get_order(order_id) if order_id else None
    if order is None:
        await ack(callback, ALREADY_HANDLED)
        return
    by = callback.from_user.full_name
    done = await point.db.transition(
        order_id,
        (NO_SHOW,),
        READY,
        point.timestamp(),
        actor_id=callback.from_user.id,
        actor_name=by,
        fields={"no_show_at": None},
        messages=[
            to_client(order, f"Отметка о неявке по заказу №{order_id} снята. Приносим извинения 🙏"),
            to_manager(order, f"↩️ Заказ №{order_id}: отметка о неявке отменена ({by})"),
        ],
    )
    await finish(callback, bot, point, order_id, done, "Отметка снята")


# --- Стоп-лист ---


def _button(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def stop_root_keyboard(point: Point, stopped: set[str]) -> InlineKeyboardMarkup:
    rows = [[_button(category.title, f"st:c:{category.id}")] for category in point.menu.categories.values()]
    if point.menu.extras:
        rows.append([_button("➕ Добавки", "st:extras")])
    if stopped:
        rows.append([_button("✅ Вернуть всё", "st:clear")])
    rows.append([_button("Закрыть", "st:close")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def stop_root_text(point: Point, stopped: set[str]) -> str:
    return (
        f"📋 Сейчас в стоп-листе:\n{describe_stopped(point, stopped)}\n\n"
        f"Выберите раздел и нажмите на позицию: 🚫 нет в наличии, ✅ есть."
    )


def stop_category_keyboard(point: Point, category_id: str, stopped: set[str]) -> InlineKeyboardMarkup:
    rows = []
    for dish in point.menu.dishes_in(category_id):
        partly = any(size_is_stopped(dish, index, stopped) for index in range(len(dish.sizes)))
        mark = "🚫" if dish_is_stopped(dish, stopped) else ("⚠️" if partly else "✅")
        rows.append([_button(f"{mark} {dish.name}", f"st:d:{dish.id}")])
    rows.append([_button("⬅️ Назад", "st:root")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def stop_sizes_keyboard(point: Point, dish_id: int, stopped: set[str]) -> InlineKeyboardMarkup:
    dish = point.menu.dishes[dish_id]
    rows = []
    for index, size in enumerate(dish.sizes):
        mark = "🚫" if size_is_stopped(dish, index, stopped) else "✅"
        rows.append([_button(f"{mark} {size.label}", f"st:s:{dish_id}:{index}")])
    whole = "✅ Вернуть все размеры" if dish_is_stopped(dish, stopped) else "🚫 Нет всех размеров"
    rows.append([_button(whole, f"st:a:{dish_id}")])
    rows.append([_button("⬅️ Назад", f"st:c:{dish.category}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def stop_extras_keyboard(point: Point, stopped: set[str]) -> InlineKeyboardMarkup:
    rows = [
        [_button(f"{'🚫' if extra_item(extra.id) in stopped else '✅'} {extra.name}", f"st:e:{extra.id}")]
        for extra in point.menu.extras.values()
    ]
    rows.append([_button("⬅️ Назад", "st:root")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def stop_command(message: Message, point: Point) -> None:
    stopped = await point.db.stopped_items()
    await message.answer(stop_root_text(point, stopped), reply_markup=stop_root_keyboard(point, stopped))


async def stop_root(callback: CallbackQuery, point: Point) -> None:
    stopped = await point.db.stopped_items()
    await show(callback, stop_root_text(point, stopped), stop_root_keyboard(point, stopped))
    await ack(callback)


async def stop_category(callback: CallbackQuery, point: Point) -> None:
    category_id = callback.data.split(":", 2)[2]
    category = point.menu.categories.get(category_id)
    if category is None:
        await stop_root(callback, point)
        return
    stopped = await point.db.stopped_items()
    await show(callback, category.title, stop_category_keyboard(point, category_id, stopped))
    await ack(callback)


async def _toggle(point: Point, callback: CallbackQuery, item: str) -> tuple[bool, set[str]]:
    """Переключает позицию и сообщает менеджеру. Возвращает (теперь в стопе?, весь стоп-лист)."""
    stopped = await point.db.stopped_items()
    now_stopped = item not in stopped
    by = callback.from_user.full_name
    if now_stopped:
        await point.db.stop_add([item], by, point.timestamp())
    else:
        await point.db.stop_remove([item])
    await _note_to_manager(point, f"{'🚫 В стоп-лист' if now_stopped else '✅ Снова в наличии'}: "
                                  f"{item_label(point.menu, item)} ({by})")
    return now_stopped, await point.db.stopped_items()


async def _note_to_manager(point: Point, text: str) -> None:
    await point.db.enqueue([to_manager(None, text, silent=True)], point.timestamp())


async def stop_dish(callback: CallbackQuery, bot: Bot, point: Point) -> None:
    parts = callback.data.split(":")
    dish = point.menu.dishes.get(int(parts[2])) if len(parts) == 3 and parts[2].isdecimal() else None
    if dish is None:
        await stop_root(callback, point)
        return
    if len(dish.sizes) > 1:
        stopped = await point.db.stopped_items()
        await show(callback, f"{dish.name}: какие размеры закончились?", stop_sizes_keyboard(point, dish.id, stopped))
        await ack(callback)
        return
    now_stopped, stopped = await _toggle(point, callback, dish_item(dish.id))
    await show(callback, point.menu.categories[dish.category].title, stop_category_keyboard(point, dish.category, stopped))
    await ack(callback, f"{dish.name}: {'нет в наличии' if now_stopped else 'снова есть'}")
    await flush_outbox(point, bot)


async def stop_size(callback: CallbackQuery, bot: Bot, point: Point) -> None:
    parts = callback.data.split(":")
    dish = point.menu.dishes.get(int(parts[2])) if len(parts) == 4 and parts[2].isdecimal() else None
    index = int(parts[3]) if dish is not None and parts[3].isdecimal() else None
    if dish is None or index is None or index >= len(dish.sizes):
        await stop_root(callback, point)
        return
    stopped = await point.db.stopped_items()
    if dish_item(dish.id) in stopped:
        # Всё блюдо было в стопе, а вернуть хотят один размер: остальные размеры остаются в стопе.
        await point.db.stop_remove([dish_item(dish.id)])
        others = [size_item(dish.id, i) for i in range(len(dish.sizes)) if i != index]
        await point.db.stop_add(others, callback.from_user.full_name, point.timestamp())
        await _note_to_manager(point, f"✅ Снова в наличии: {item_label(point.menu, size_item(dish.id, index))} "
                                      f"({callback.from_user.full_name})")
        stopped = await point.db.stopped_items()
    else:
        _, stopped = await _toggle(point, callback, size_item(dish.id, index))
    await show(callback, f"{dish.name}: какие размеры закончились?", stop_sizes_keyboard(point, dish.id, stopped))
    await ack(callback)
    await flush_outbox(point, bot)


async def stop_all_sizes(callback: CallbackQuery, bot: Bot, point: Point) -> None:
    parts = callback.data.split(":")
    dish = point.menu.dishes.get(int(parts[2])) if len(parts) == 3 and parts[2].isdecimal() else None
    if dish is None:
        await stop_root(callback, point)
        return
    by = callback.from_user.full_name
    items = [dish_item(dish.id)] + [size_item(dish.id, i) for i in range(len(dish.sizes))]
    if dish_is_stopped(dish, await point.db.stopped_items()):
        await point.db.stop_remove(items)
        await _note_to_manager(point, f"✅ Снова в наличии: {dish.name} ({by})")
    else:
        await point.db.stop_remove(items)
        await point.db.stop_add([dish_item(dish.id)], by, point.timestamp())
        await _note_to_manager(point, f"🚫 В стоп-лист: {dish.name} ({by})")
    stopped = await point.db.stopped_items()
    await show(callback, f"{dish.name}: какие размеры закончились?", stop_sizes_keyboard(point, dish.id, stopped))
    await ack(callback)
    await flush_outbox(point, bot)


async def stop_extras(callback: CallbackQuery, point: Point) -> None:
    stopped = await point.db.stopped_items()
    await show(callback, "Добавки:", stop_extras_keyboard(point, stopped))
    await ack(callback)


async def stop_extra(callback: CallbackQuery, bot: Bot, point: Point) -> None:
    parts = callback.data.split(":")
    extra = point.menu.extras.get(int(parts[2])) if len(parts) == 3 and parts[2].isdecimal() else None
    if extra is None:
        await stop_root(callback, point)
        return
    now_stopped, stopped = await _toggle(point, callback, extra_item(extra.id))
    await show(callback, "Добавки:", stop_extras_keyboard(point, stopped))
    await ack(callback, f"{extra.name}: {'нет в наличии' if now_stopped else 'снова есть'}")
    await flush_outbox(point, bot)


async def stop_clear(callback: CallbackQuery, bot: Bot, point: Point) -> None:
    await point.db.stop_clear()
    await _note_to_manager(point, f"✅ Стоп-лист очищен ({callback.from_user.full_name})")
    stopped = await point.db.stopped_items()
    await show(callback, stop_root_text(point, stopped), stop_root_keyboard(point, stopped))
    await ack(callback, "Всё снова в наличии")
    await flush_outbox(point, bot)


async def stop_close(callback: CallbackQuery, point: Point) -> None:
    stopped = await point.db.stopped_items()
    await show(callback, f"📋 В стоп-листе:\n{describe_stopped(point, stopped)}\n\nИзменить: /stop")
    await ack(callback)


async def staff_help(message: Message) -> None:
    await message.answer(
        "Заказы приходят сюда, отвечайте кнопками под заказом.\n"
        "Закончилась позиция: /stop\n"
        "Кнопка «Не пришёл» доступна после времени, к которому должен прийти клиент."
    )


def build_staff_router() -> Router:
    router = Router(name="staff")
    router.message.filter(in_staff_chat)
    router.callback_query.filter(in_staff_chat)

    router.message.register(stop_command, Command("stop"))
    router.message.register(staff_help, Command("help"))

    router.callback_query.register(accept_order, F.data.startswith("o:a:"))
    router.callback_query.register(ask_decline_reason, F.data.startswith("o:d:"))
    router.callback_query.register(decline_order, F.data.startswith("o:x:"))
    router.callback_query.register(back_to_order, F.data.startswith("o:b:"))
    router.callback_query.register(mark_ready, F.data.startswith("o:r:"))
    router.callback_query.register(mark_no_show, F.data.startswith("o:n:"))
    router.callback_query.register(undo_no_show, F.data.startswith("o:u:"))

    router.callback_query.register(stop_root, F.data == "st:root")
    router.callback_query.register(stop_extras, F.data == "st:extras")
    router.callback_query.register(stop_clear, F.data == "st:clear")
    router.callback_query.register(stop_close, F.data == "st:close")
    router.callback_query.register(stop_category, F.data.startswith("st:c:"))
    router.callback_query.register(stop_dish, F.data.startswith("st:d:"))
    router.callback_query.register(stop_size, F.data.startswith("st:s:"))
    router.callback_query.register(stop_all_sizes, F.data.startswith("st:a:"))
    router.callback_query.register(stop_extra, F.data.startswith("st:e:"))
    return router
