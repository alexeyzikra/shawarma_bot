"""Сценарий клиента: категории -> блюдо -> размер -> добавки -> корзина -> заказ.

Функции здесь обычные, а привязка к командам и кнопкам собрана в
build_client_router в конце файла. Причина: роутер aiogram можно подключить
только к одному боту, поэтому каждой точке нужен свой экземпляр.

В каждую функцию aiogram сам передаёт нужные аргументы по их именам:
point — текущая точка, state — шаг и корзина клиента, bot — бот этой точки.
"""

import re
from datetime import datetime, timedelta, timezone

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from app.cart import (
    cart_snapshot,
    cart_total,
    clean_cart,
    format_cart_text,
    format_price,
    items_summary_text,
    line_label,
    make_cart_key,
)
from app.keyboards import (
    cart_keyboard,
    categories_keyboard,
    confirm_keyboard,
    dishes_keyboard,
    extras_keyboard,
    name_keyboard,
    sizes_keyboard,
)
from app.point import DeliveryError, Point
from app.telegram import ack, show, show_keyboard

MAX_NAME_LENGTH = 40
MIN_MINUTES = 1
MAX_MINUTES = 120
MAX_SUPPORT_TEXT = 2000
# Экран подтверждения старше этого срока нельзя подтвердить вслепую: время
# прихода устарело. Например, клиент нажал кнопку, пока бот был выключен.
CONFIRM_MAX_AGE = timedelta(minutes=15)


class OrderStates(StatesGroup):
    waiting_name = State()
    waiting_minutes = State()
    confirm = State()


class SupportStates(StatesGroup):
    waiting_message = State()


# --- Вспомогательные функции ---


async def get_cart(state: FSMContext, point: Point) -> dict:
    """Корзина клиента без позиций, исчезнувших из меню."""
    data = await state.get_data()
    raw_cart = data.get("cart", {})
    cart = clean_cart(point.menu, raw_cart)
    if cart != raw_cart:
        await state.update_data(cart=cart)
    return cart


def callback_ints(callback: CallbackQuery, count: int) -> list[int] | None:
    """Разбирает числа из данных кнопки "dish:1:2". None — кнопка старого формата."""
    parts = callback.data.split(":")[1:]
    if len(parts) != count or not all(part.isdecimal() for part in parts):
        return None
    return [int(part) for part in parts]


def valid_position(point: Point, dish_id: int, size_index: int) -> bool:
    dish = point.menu.dishes.get(dish_id)
    return dish is not None and 0 <= size_index < len(dish.sizes)


async def show_menu_changed(callback: CallbackQuery, state: FSMContext, point: Point) -> None:
    """Клиент нажал кнопку блюда, которого уже нет: например, меню обновилось после перезапуска."""
    await state.update_data(building=None)
    cart = await get_cart(state, point)
    await show(callback, "Меню обновилось. Выберите категорию:", categories_keyboard(point.menu, cart))
    await ack(callback)


async def add_cart_line(state: FSMContext, point: Point, dish_id: int, size_index: int, extras: list[int]) -> str:
    cart = await get_cart(state, point)
    key = make_cart_key(dish_id, size_index, extras)
    cart[key] = cart.get(key, 0) + 1
    await state.update_data(cart=cart)
    return line_label(point.menu, key)


async def finish_selection(
    callback: CallbackQuery, state: FSMContext, point: Point, dish_id: int, size_index: int
) -> None:
    """Показывает экран добавок или сразу кладёт блюдо в корзину, если добавок в категории нет."""
    dish = point.menu.dishes[dish_id]
    if point.menu.categories[dish.category].allows_extras and point.menu.extras:
        await state.update_data(building={"dish_id": dish_id, "size_index": size_index, "extras": []})
        size = dish.sizes[size_index]
        title = dish.name + (f" ({size.label})" if size.label else "")
        await show(
            callback,
            f"{title}\n\nВыберите добавки (можно несколько или ни одной) и нажмите «Добавить в корзину»:",
            extras_keyboard(point.menu, dish_id, size_index, []),
        )
        await ack(callback)
        return
    label = await add_cart_line(state, point, dish_id, size_index, [])
    cart = await get_cart(state, point)
    category = point.menu.categories[dish.category]
    await show(callback, category.title, dishes_keyboard(point.menu, category.id, cart))
    await ack(callback, f"Добавлено: {label}")


def clean_name(text: str | None) -> str:
    """Убирает лишние пробелы, переносы строк и невидимые символы."""
    printable = "".join(char for char in (text or "") if char.isprintable() or char.isspace())
    return " ".join(printable.split())


def order_summary(point: Point, cart: dict, name: str, minutes: int) -> str:
    ready_time = (point.now() + timedelta(minutes=minutes)).strftime("%H:%M")
    return (
        f"Проверьте заказ:\n\n"
        f"{format_cart_text(point.menu, cart)}\n\n"
        f"Имя: {name}\n"
        f"Приедете через: {minutes} мин. (в {ready_time})\n\n"
        f"Всё верно?"
    )


async def ask_minutes(send, state: FSMContext) -> None:
    await state.set_state(OrderStates.waiting_minutes)
    await send(f"Через сколько минут вы будете? Введите число от {MIN_MINUTES} до {MAX_MINUTES} (например, 15):")


# --- Старт ---


async def cmd_start(message: Message, state: FSMContext, point: Point) -> None:
    await state.clear()
    await message.answer(
        f"Привет! Это бот для предварительного заказа в «{point.name}» 🌯\n\nВыберите категорию:",
        reply_markup=categories_keyboard(point.menu),
    )


# --- Техподдержка ---

SUPPORT_PROMPT = "Опишите проблему одним сообщением — я передам её в техподдержку.\nЧтобы отменить, наберите /start."


async def support_command(message: Message, state: FSMContext) -> None:
    await state.set_state(SupportStates.waiting_message)
    await message.answer(SUPPORT_PROMPT)


async def support_button(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(SupportStates.waiting_message)
    await show(callback, SUPPORT_PROMPT)
    await ack(callback)


async def support_message(message: Message, state: FSMContext, point: Point) -> None:
    text = (message.text or "").strip()
    if not text:
        await message.answer("Пожалуйста, опишите проблему текстом:")
        return

    user = message.from_user
    report = (
        f"🆘 Сообщение в техподдержку\n"
        f"Точка: {point.name} ({point.slug})\n"
        f"От: {user.full_name} (@{user.username or 'без username'}, id {user.id})\n\n"
        f"{text[:MAX_SUPPORT_TEXT]}"
    )
    if not await point.alerts.send_now(report):
        await message.answer("Не получилось отправить сообщение. Попробуйте, пожалуйста, чуть позже.")
        return
    await state.set_state(None)
    await message.answer("Спасибо! Сообщение отправлено в техподдержку.\n\nЧтобы вернуться в меню, наберите /start")


# --- Категории и блюда ---


async def show_categories(callback: CallbackQuery, state: FSMContext, point: Point) -> None:
    await state.update_data(building=None)
    cart = await get_cart(state, point)
    await show(callback, "Выберите категорию:", categories_keyboard(point.menu, cart))
    await ack(callback)


async def show_category_items(callback: CallbackQuery, state: FSMContext, point: Point) -> None:
    category_id = callback.data.split(":", 1)[1]
    category = point.menu.categories.get(category_id)
    if category is None:
        await show_menu_changed(callback, state, point)
        return
    await state.update_data(building=None)
    cart = await get_cart(state, point)
    await show(callback, category.title, dishes_keyboard(point.menu, category_id, cart))
    await ack(callback)


async def show_dish(callback: CallbackQuery, state: FSMContext, point: Point) -> None:
    numbers = callback_ints(callback, 1)
    dish = point.menu.dishes.get(numbers[0]) if numbers else None
    if dish is None:
        await show_menu_changed(callback, state, point)
        return
    if len(dish.sizes) == 1:
        await finish_selection(callback, state, point, dish.id, 0)
        return
    await show(callback, f"{dish.name} — выберите размер:", sizes_keyboard(dish))
    await ack(callback)


async def choose_size(callback: CallbackQuery, state: FSMContext, point: Point) -> None:
    numbers = callback_ints(callback, 2)
    if not numbers or not valid_position(point, *numbers):
        await show_menu_changed(callback, state, point)
        return
    await finish_selection(callback, state, point, *numbers)


# --- Добавки ---


async def toggle_extra(callback: CallbackQuery, state: FSMContext, point: Point) -> None:
    numbers = callback_ints(callback, 3)
    if not numbers or not valid_position(point, numbers[0], numbers[1]) or numbers[2] not in point.menu.extras:
        await show_menu_changed(callback, state, point)
        return
    dish_id, size_index, extra_id = numbers

    data = await state.get_data()
    building = data.get("building") or {}
    # Клиент мог вернуться к старому экрану другого блюда: начинаем набор заново.
    if building.get("dish_id") != dish_id or building.get("size_index") != size_index:
        building = {"dish_id": dish_id, "size_index": size_index, "extras": []}
    extras = building["extras"]
    if extra_id in extras:
        extras.remove(extra_id)
    else:
        extras.append(extra_id)
    await state.update_data(building=building)

    await show_keyboard(callback, extras_keyboard(point.menu, dish_id, size_index, extras))
    await ack(callback)


async def finish_extras(callback: CallbackQuery, state: FSMContext, point: Point) -> None:
    numbers = callback_ints(callback, 2)
    if not numbers or not valid_position(point, *numbers):
        await show_menu_changed(callback, state, point)
        return
    dish_id, size_index = numbers

    data = await state.get_data()
    building = data.get("building") or {}
    same_dish = building.get("dish_id") == dish_id and building.get("size_index") == size_index
    extras = [e for e in building.get("extras", []) if e in point.menu.extras] if same_dish else []
    label = await add_cart_line(state, point, dish_id, size_index, extras)
    await state.update_data(building=None)

    cart = await get_cart(state, point)
    category = point.menu.categories[point.menu.dishes[dish_id].category]
    await show(callback, category.title, dishes_keyboard(point.menu, category.id, cart))
    await ack(callback, f"Добавлено: {label}")


# --- Корзина ---


async def show_cart_screen(callback: CallbackQuery, point: Point, cart: dict) -> None:
    await show(callback, format_cart_text(point.menu, cart), cart_keyboard(point.menu, cart))
    await ack(callback)


async def show_cart(callback: CallbackQuery, state: FSMContext, point: Point) -> None:
    await show_cart_screen(callback, point, await get_cart(state, point))


async def inc_item(callback: CallbackQuery, state: FSMContext, point: Point) -> None:
    key = callback.data.split(":", 1)[1]
    cart = await get_cart(state, point)
    # Только то, что уже в корзине: старая кнопка не должна добавлять новые позиции.
    if key in cart:
        cart[key] += 1
        await state.update_data(cart=cart)
    await show_cart_screen(callback, point, cart)


async def dec_item(callback: CallbackQuery, state: FSMContext, point: Point) -> None:
    key = callback.data.split(":", 1)[1]
    cart = await get_cart(state, point)
    if key in cart:
        cart[key] -= 1
        if cart[key] <= 0:
            del cart[key]
        await state.update_data(cart=cart)
    await show_cart_screen(callback, point, cart)


async def remove_item(callback: CallbackQuery, state: FSMContext, point: Point) -> None:
    key = callback.data.split(":", 1)[1]
    cart = await get_cart(state, point)
    cart.pop(key, None)
    await state.update_data(cart=cart)
    await show_cart_screen(callback, point, cart)


async def noop(callback: CallbackQuery) -> None:
    # Кнопка-надпись с названием позиции: нажимать на неё незачем.
    await ack(callback)


# --- Оформление заказа ---


async def checkout(callback: CallbackQuery, state: FSMContext, point: Point) -> None:
    cart = await get_cart(state, point)
    if not cart:
        await ack(callback, "Корзина пуста", show_alert=True)
        return
    await state.set_state(OrderStates.waiting_name)

    saved_name = await point.db.get_saved_name(callback.from_user.id)
    if saved_name:
        await show(
            callback,
            "Как вас зовут? Можно использовать имя из прошлого заказа или написать новое:",
            name_keyboard(saved_name),
        )
    else:
        await show(callback, "Как вас зовут? Напишите имя для заказа:")
    await ack(callback)


async def use_saved_name(callback: CallbackQuery, state: FSMContext, point: Point) -> None:
    saved_name = await point.db.get_saved_name(callback.from_user.id)
    if not saved_name:
        await ack(callback)
        return
    await state.update_data(customer_name=saved_name)

    async def send(text: str) -> None:
        await show(callback, text)

    await ask_minutes(send, state)
    await ack(callback)


async def process_name(message: Message, state: FSMContext, point: Point) -> None:
    name = clean_name(message.text)
    if not name or name.startswith("/"):
        await message.answer("Пожалуйста, напишите имя текстом:")
        return
    if len(name) > MAX_NAME_LENGTH:
        await message.answer(f"Слишком длинное имя. Напишите, пожалуйста, короче, до {MAX_NAME_LENGTH} символов:")
        return
    await point.db.save_customer_name(message.from_user.id, name)
    await state.update_data(customer_name=name)
    await ask_minutes(message.answer, state)


async def process_minutes(message: Message, state: FSMContext, point: Point) -> None:
    text = (message.text or "").strip()
    # Только обычные цифры и не больше трёх: иначе огромное число ломало расчёт времени.
    if not re.fullmatch(r"[0-9]{1,3}", text) or not MIN_MINUTES <= int(text) <= MAX_MINUTES:
        await message.answer(f"Нужно вписать число минут от {MIN_MINUTES} до {MAX_MINUTES} — например, 15 ⏱️")
        return

    minutes = int(text)
    cart = await get_cart(state, point)
    data = await state.get_data()
    name = data.get("customer_name")
    if not cart or not name:
        await state.set_state(None)
        await message.answer(
            "Корзина оказалась пустой. Выберите, пожалуйста, блюда заново:",
            reply_markup=categories_keyboard(point.menu, cart),
        )
        return

    await state.update_data(minutes=minutes, confirm_total=cart_total(point.menu, cart))
    await state.set_state(OrderStates.confirm)
    await message.answer(order_summary(point, cart, name, minutes), reply_markup=confirm_keyboard())


async def resend_summary(callback: CallbackQuery, state: FSMContext, point: Point, reason: str) -> None:
    """Просит проверить заказ заново. Именно новым сообщением: возраст экрана считается по дате сообщения."""
    data = await state.get_data()
    cart = await get_cart(state, point)
    await state.update_data(confirm_total=cart_total(point.menu, cart))
    await show(callback, reason)
    await callback.bot.send_message(
        callback.from_user.id,
        order_summary(point, cart, data["customer_name"], data["minutes"]),
        reply_markup=confirm_keyboard(),
    )


async def confirm_order(callback: CallbackQuery, state: FSMContext, bot: Bot, point: Point) -> None:
    # Отвечаем сразу, чтобы кнопка не крутилась, пока заказ уходит персоналу.
    await ack(callback)
    data = await state.get_data()
    cart = await get_cart(state, point)
    name, minutes = data.get("customer_name"), data.get("minutes")
    if not cart or not name or not minutes:
        await state.set_state(None)
        await show(callback, "Корзина оказалась пустой. Выберите, пожалуйста, блюда заново:",
                   categories_keyboard(point.menu, cart))
        return

    total = cart_total(point.menu, cart)
    # Клиент должен подтверждать именно ту сумму, которую видит на экране.
    if total != data.get("confirm_total"):
        await resend_summary(callback, state, point, "Состав или цены изменились.")
        return
    sent_at = getattr(callback.message, "date", None)
    if sent_at is None or datetime.now(timezone.utc) - sent_at > CONFIRM_MAX_AGE:
        await resend_summary(callback, state, point, "Этот экран устарел, проверьте заказ ещё раз.")
        return

    user = callback.from_user
    order_id = await point.db.create_order(
        user_id=user.id,
        username=user.username,
        customer_name=name,
        items=cart_snapshot(point.menu, cart),
        total=total,
        minutes=minutes,
    )
    staff_text = (
        f"Новый заказ №{order_id}!\n\n"
        f"Клиент: {name} (@{user.username or 'без username'})\n"
        f"Состав: {items_summary_text(point.menu, cart)}\n"
        f"Сумма: {format_price(total)}\n"
        f"Приедет через: {minutes} мин."
    )
    try:
        await point.send_to_staff(bot, staff_text)
    except DeliveryError as error:
        # Главное: клиент не должен думать, что заказ принят, если его никто не видел.
        await point.db.set_order_status(order_id, "undelivered")
        point.log.error("Заказ %s не доставлен в чат сотрудников: %s", order_id, error)
        point.alerts.notify(
            f"🔴 {point.name} ({point.slug}): заказ №{order_id} не дошёл до чата сотрудников: {error}",
            key=f"{point.slug}:delivery",
        )
        await show(
            callback,
            "😔 Не получилось передать заказ точке. Корзина сохранена.\n\n"
            "Попробуйте нажать «Подтвердить» ещё раз через минуту или закажите на месте.",
            confirm_keyboard(),
        )
        return

    ready_time = (point.now() + timedelta(minutes=minutes)).strftime("%H:%M")
    text = (
        f"Спасибо за заказ, ваш заказ принят! Ждём вас через {minutes} мин. (в {ready_time}) 🙌\n\n"
        f"{format_cart_text(point.menu, cart, header='Ваш заказ:')}\n\n"
        f"Чтобы сделать новый заказ, жми /start"
    )
    # Сначала очищаем корзину: заказ уже передан, и повторное нажатие не должно создать второй.
    await state.clear()
    try:
        await show(callback, text)
    except Exception as error:  # noqa: BLE001 - заказ уже у персонала, «попробуйте ещё раз» здесь было бы неверно
        point.log.warning("Заказ %s передан, но клиент не получил подтверждение: %s", order_id, error)


async def cancel_order(callback: CallbackQuery, state: FSMContext, point: Point) -> None:
    # Отменяем оформление, но сохраняем то, что уже лежит в корзине.
    cart = await get_cart(state, point)
    await state.clear()
    await state.update_data(cart=cart)
    await show(callback, "Оформление отменено. Корзина сохранена:", cart_keyboard(point.menu, cart))
    await ack(callback)


# --- Всё остальное: бот не должен молчать ---


async def fallback_message(message: Message, state: FSMContext) -> None:
    if await state.get_state() == OrderStates.confirm.state:
        await message.answer("Нажмите кнопку под сообщением с заказом или наберите /start, чтобы начать заново.")
        return
    await message.answer("Чтобы сделать заказ, наберите /start")


async def fallback_callback(callback: CallbackQuery) -> None:
    await ack(callback, "Этот экран уже неактуален. Чтобы начать заново, наберите /start", show_alert=True)


def build_client_router() -> Router:
    """Новый набор обработчиков клиента. Порядок важен: срабатывает первый подходящий."""
    router = Router(name="client")
    # Клиентский сценарий работает только в личной переписке, а не в чате сотрудников.
    router.message.filter(F.chat.type == "private")
    router.callback_query.filter(F.message.chat.type == "private")

    # Команды идут первыми, чтобы работать даже посреди оформления заказа.
    router.message.register(cmd_start, CommandStart())
    router.message.register(support_command, Command("support"))
    router.message.register(support_message, SupportStates.waiting_message)
    router.message.register(process_name, OrderStates.waiting_name)
    router.message.register(process_minutes, OrderStates.waiting_minutes)
    router.message.register(fallback_message)

    router.callback_query.register(support_button, F.data == "support")
    router.callback_query.register(show_categories, F.data == "categories")
    router.callback_query.register(show_category_items, F.data.startswith("cat:"))
    router.callback_query.register(show_dish, F.data.startswith("dish:"))
    router.callback_query.register(choose_size, F.data.startswith("size:"))
    router.callback_query.register(toggle_extra, F.data.startswith("extra:"))
    router.callback_query.register(finish_extras, F.data.startswith("extras_done:"))
    router.callback_query.register(show_cart, F.data == "cart")
    router.callback_query.register(inc_item, F.data.startswith("inc:"))
    router.callback_query.register(dec_item, F.data.startswith("dec:"))
    router.callback_query.register(remove_item, F.data.startswith("remove:"))
    router.callback_query.register(noop, F.data == "noop")
    router.callback_query.register(checkout, F.data == "checkout")
    router.callback_query.register(use_saved_name, F.data == "use_saved_name", OrderStates.waiting_name)
    router.callback_query.register(confirm_order, F.data == "confirm", OrderStates.confirm)
    router.callback_query.register(cancel_order, F.data == "cancel_order")
    router.callback_query.register(fallback_callback)
    return router
