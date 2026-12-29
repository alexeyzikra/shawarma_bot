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

from app.alerts import SUPPORT_LIMITED, SUPPORT_SENT
from app.cart import (
    cart_snapshot,
    cart_total,
    clean_cart,
    format_cart_text,
    format_price,
    line_label,
    make_cart_key,
)
from app.consent import (
    ACCEPT_PREFIX,
    TELEGRAM_STANDARD_POLICY,
    WITHOUT_CONSENT,
    ConsentGate,
    consent_screen,
    policy_key,
    policy_keyboard,
)
from app.keyboards import (
    cart_keyboard,
    categories_keyboard,
    confirm_keyboard,
    dishes_keyboard,
    extras_keyboard,
    name_keyboard,
    promo_keyboard,
    sizes_keyboard,
)
from app.marketing import PROMO_OFF, PROMO_ON
from app.orders import (
    READY,
    SENDING,
    UNDELIVERED,
    client_cancel_keyboard,
    order_text,
    refresh_staff_message,
    staff_keyboard,
)
from app.outbox import flush_outbox, to_staff
from app.point import DeliveryError, Point
from app.ratelimit import (
    ORDER_CREATE,
    SUPPORT,
    order_cancel_limited,
    order_create_limited,
    support_global_limited,
    support_user_limited,
)
from app.rules import allowed_minutes, closed_text, order_barrier, pickup_clock
from app.stoplist import dish_is_stopped, extra_item, size_is_stopped, unavailable_lines
from app.telegram import ack, show, show_keyboard

MAX_NAME_LENGTH = 40
MIN_MINUTES = 1
MAX_SUPPORT_TEXT = 2000
# Больше этого в одной строке корзины или строк в корзине кнопки Telegram не вместят.
MAX_LINE_QTY = 20
MAX_CART_LINES = 15
# Экран подтверждения старше этого срока нельзя подтвердить вслепую: время
# прихода устарело. Например, клиент нажал кнопку, пока бот был выключен.
CONFIRM_MAX_AGE = timedelta(minutes=15)
OUT_OF_STOCK = "Сейчас этого нет в наличии 😔"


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


async def drop_unavailable(state: FSMContext, point: Point, cart: dict) -> tuple[dict, list[str]]:
    """Убирает из корзины то, что персонал успел поставить в стоп-лист, пока клиент выбирал."""
    stopped = await point.db.stopped_items()
    gone = unavailable_lines(point.menu, cart, stopped)
    if not gone:
        return cart, []
    labels = [line_label(point.menu, key) for key in gone]
    cart = {key: qty for key, qty in cart.items() if key not in gone}
    await state.update_data(cart=cart)
    return cart, labels


def gone_text(labels: list[str]) -> str:
    return "Пока вы выбирали, закончилось: " + ", ".join(labels) + ". Мы убрали это из корзины."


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


async def add_cart_line(state: FSMContext, point: Point, dish_id: int, size_index: int, extras: list[int]) -> str | None:
    """Кладёт позицию в корзину и возвращает её название. None — корзина уже полна."""
    cart = await get_cart(state, point)
    key = make_cart_key(dish_id, size_index, extras)
    if cart.get(key, 0) >= MAX_LINE_QTY or (key not in cart and len(cart) >= MAX_CART_LINES):
        return None
    cart[key] = cart.get(key, 0) + 1
    await state.update_data(cart=cart)
    return line_label(point.menu, key)


async def show_dishes(callback: CallbackQuery, state: FSMContext, point: Point, category_id: str) -> None:
    cart = await get_cart(state, point)
    stopped = await point.db.stopped_items()
    title = point.menu.categories[category_id].title
    await show(callback, title, dishes_keyboard(point.menu, category_id, cart, stopped))


async def finish_selection(
    callback: CallbackQuery, state: FSMContext, point: Point, dish_id: int, size_index: int
) -> None:
    """Показывает экран добавок или сразу кладёт блюдо в корзину, если добавок в категории нет."""
    dish = point.menu.dishes[dish_id]
    if point.menu.extras_for(dish_id):
        await state.update_data(building={"dish_id": dish_id, "size_index": size_index, "extras": []})
        size = dish.sizes[size_index]
        title = dish.name + (f" ({size.label})" if size.label else "")
        stopped = await point.db.stopped_items()
        await show(
            callback,
            f"{title}\n\nВыберите добавки (можно несколько или ни одной) и нажмите «Добавить в корзину»:",
            extras_keyboard(point.menu, dish_id, size_index, [], stopped),
        )
        await ack(callback)
        return
    label = await add_cart_line(state, point, dish_id, size_index, [])
    await show_dishes(callback, state, point, dish.category)
    await ack(callback, f"Добавлено: {label}" if label else "В корзине уже слишком много позиций")


def clean_name(text: str | None) -> str:
    """Убирает лишние пробелы, переносы строк и невидимые символы."""
    printable = "".join(char for char in (text or "") if char.isprintable() or char.isspace())
    return " ".join(printable.split())


def order_summary(point: Point, cart: dict, name: str, minutes: int) -> str:
    return (
        f"Проверьте заказ:\n\n"
        f"{format_cart_text(point.menu, cart)}\n\n"
        f"Имя: {name}\n"
        f"Приедете через: {minutes} мин. (в {pickup_clock(point, minutes)})\n"
        f"Оплата при получении.\n\n"
        f"Всё верно?"
    )


def minutes_prompt(point: Point) -> str:
    limit, closing = allowed_minutes(point)
    note = f" Мы закрываемся в {closing}." if closing else ""
    return f"Через сколько минут вы будете?{note} Введите число от {MIN_MINUTES} до {limit} (например, 15):"


async def ask_minutes(send, state: FSMContext, point: Point) -> None:
    await state.set_state(OrderStates.waiting_minutes)
    await send(minutes_prompt(point))


# --- Старт ---


def welcome_text(point: Point) -> str:
    closed = closed_text(point)
    note = f"\n\n⏰ {closed} Меню можно посмотреть уже сейчас." if closed else ""
    return f"Привет! Это бот для предварительного заказа в «{point.name}» 🌯{note}\n\nВыберите категорию:"


async def cmd_start(message: Message, state: FSMContext, point: Point) -> None:
    await state.clear()
    await message.answer(welcome_text(point), reply_markup=categories_keyboard(point.menu))


# --- Правила заказа и политика конфиденциальности ---


async def accept_policy(callback: CallbackQuery, state: FSMContext, point: Point) -> None:
    """Клиент нажал «Принимаю»: запоминаем согласие и открываем меню."""
    user = callback.from_user
    privacy = point.config.privacy
    if privacy is not None:
        if callback.data.removeprefix(ACCEPT_PREFIX) != policy_key(privacy):
            # Кнопка от прежней политики: согласие с ней не означает согласия с новой.
            await show(callback, *await consent_screen(point, user.id))
            await ack(callback)
            return
        now = point.timestamp()
        await point.db.save_privacy_consent(user.id, privacy.url, privacy.version, now)
        await point.db.remember_client(user.id, user.username, now)
    # Политика могла обновиться посреди оформления: корзину клиента сохраняем.
    await state.set_state(None)
    cart = await get_cart(state, point)
    await show(callback, welcome_text(point), categories_keyboard(point.menu, cart))
    await ack(callback)


async def privacy_command(message: Message, point: Point) -> None:
    privacy = point.config.privacy
    if privacy is None:
        await message.answer(f"Для этого бота действует стандартная политика Telegram: {TELEGRAM_STANDARD_POLICY}")
        return
    await message.answer(
        "Правила заказа и политика конфиденциальности — по ссылке:",
        reply_markup=policy_keyboard(privacy, with_accept=False),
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
    limits = point.config.limits
    now = point.timestamp()
    allowed, retry_after = await point.db.rate_hit(
        user.id,
        SUPPORT,
        limits.support_limit,
        now,
        limits.support_window_minutes * 60,
    )
    if not allowed:
        await message.answer(support_user_limited(retry_after))
        return

    report = (
        f"🆘 Сообщение в техподдержку\n"
        f"Точка: {point.name} ({point.slug})\n"
        f"От: {user.full_name} (@{user.username or 'без username'}, id {user.id})\n\n"
        f"{text[:MAX_SUPPORT_TEXT]}"
    )
    status = await point.alerts.send_support(report, now=now)
    if status != SUPPORT_SENT:
        # Отправка не состоялась — не тратим личный лимит клиента зря.
        await point.db.rate_forget(user.id, SUPPORT, now)
        if status == SUPPORT_LIMITED:
            await message.answer(support_global_limited())
            return
        await message.answer("Не получилось отправить сообщение. Попробуйте, пожалуйста, чуть позже.")
        return
    await state.set_state(None)
    await message.answer("Спасибо! Сообщение отправлено в техподдержку.\n\nЧтобы вернуться в меню, наберите /start")


# --- Уведомления об акциях ---


async def show_promo(callback: CallbackQuery, point: Point) -> None:
    """Показывает, включены ли сообщения об акциях, и даёт переключить."""
    opted_out = await point.db.marketing_opted_out(callback.from_user.id)
    await show(callback, PROMO_OFF if opted_out else PROMO_ON, promo_keyboard(opted_out))
    await ack(callback)


async def switch_promo(callback: CallbackQuery, point: Point) -> None:
    if callback.data == "promo:on":
        await point.db.marketing_opt_in(callback.from_user.id)
    else:
        await point.db.marketing_opt_out(callback.from_user.id, point.timestamp())
    await show_promo(callback, point)


# --- Категории и блюда ---


async def show_categories(callback: CallbackQuery, state: FSMContext, point: Point) -> None:
    await state.update_data(building=None)
    cart = await get_cart(state, point)
    await show(callback, "Выберите категорию:", categories_keyboard(point.menu, cart))
    await ack(callback)


async def show_category_items(callback: CallbackQuery, state: FSMContext, point: Point) -> None:
    category_id = callback.data.split(":", 1)[1]
    if category_id not in point.menu.categories:
        await show_menu_changed(callback, state, point)
        return
    await state.update_data(building=None)
    await show_dishes(callback, state, point, category_id)
    await ack(callback)


async def show_dish(callback: CallbackQuery, state: FSMContext, point: Point) -> None:
    numbers = callback_ints(callback, 1)
    dish = point.menu.dishes.get(numbers[0]) if numbers else None
    if dish is None:
        await show_menu_changed(callback, state, point)
        return
    stopped = await point.db.stopped_items()
    if dish_is_stopped(dish, stopped):
        await ack(callback, OUT_OF_STOCK, show_alert=True)
        return
    if len(dish.sizes) == 1:
        await finish_selection(callback, state, point, dish.id, 0)
        return
    await show(callback, f"{dish.name} — выберите размер:", sizes_keyboard(dish, stopped))
    await ack(callback)


async def choose_size(callback: CallbackQuery, state: FSMContext, point: Point) -> None:
    numbers = callback_ints(callback, 2)
    if not numbers or not valid_position(point, *numbers):
        await show_menu_changed(callback, state, point)
        return
    dish = point.menu.dishes[numbers[0]]
    if size_is_stopped(dish, numbers[1], await point.db.stopped_items()):
        await ack(callback, OUT_OF_STOCK, show_alert=True)
        return
    await finish_selection(callback, state, point, *numbers)


# --- Добавки ---


async def toggle_extra(callback: CallbackQuery, state: FSMContext, point: Point) -> None:
    numbers = callback_ints(callback, 3)
    if (
        not numbers
        or not valid_position(point, numbers[0], numbers[1])
        or not point.menu.extra_allowed(numbers[0], numbers[2])
    ):
        await show_menu_changed(callback, state, point)
        return
    dish_id, size_index, extra_id = numbers

    stopped = await point.db.stopped_items()
    data = await state.get_data()
    building = data.get("building") or {}
    # Клиент мог вернуться к старому экрану другого блюда: начинаем набор заново.
    if building.get("dish_id") != dish_id or building.get("size_index") != size_index:
        building = {"dish_id": dish_id, "size_index": size_index, "extras": []}
    extras = building["extras"]
    if extra_id in extras:
        extras.remove(extra_id)
    elif extra_item(extra_id) in stopped:
        await ack(callback, OUT_OF_STOCK, show_alert=True)
        return
    else:
        extras.append(extra_id)
    await state.update_data(building=building)

    await show_keyboard(callback, extras_keyboard(point.menu, dish_id, size_index, extras, stopped))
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
    extras = [e for e in building.get("extras", []) if point.menu.extra_allowed(dish_id, e)] if same_dish else []
    label = await add_cart_line(state, point, dish_id, size_index, extras)
    await state.update_data(building=None)

    await show_dishes(callback, state, point, point.menu.dishes[dish_id].category)
    await ack(callback, f"Добавлено: {label}" if label else "В корзине уже слишком много позиций")


# --- Корзина ---


async def show_cart_screen(callback: CallbackQuery, point: Point, cart: dict, note: str | None = None) -> None:
    text = format_cart_text(point.menu, cart)
    await show(callback, f"{note}\n\n{text}" if note else text, cart_keyboard(point.menu, cart))
    await ack(callback)


async def show_cart(callback: CallbackQuery, state: FSMContext, point: Point) -> None:
    await show_cart_screen(callback, point, await get_cart(state, point))


async def inc_item(callback: CallbackQuery, state: FSMContext, point: Point) -> None:
    key = callback.data.split(":", 1)[1]
    cart = await get_cart(state, point)
    # Только то, что уже в корзине: старая кнопка не должна добавлять новые позиции.
    if key in cart and cart[key] < MAX_LINE_QTY:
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

    cart, gone = await drop_unavailable(state, point, cart)
    if gone:
        await show_cart_screen(callback, point, cart, gone_text(gone))
        return
    # Все причины отказа показываем сразу, а не после ввода имени и времени.
    problem = closed_text(point) or await order_barrier(point, callback.from_user.id, cart_total(point.menu, cart))
    if problem:
        await show_cart_screen(callback, point, cart, problem)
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

    await ask_minutes(send, state, point)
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
    await ask_minutes(message.answer, state, point)


async def process_minutes(message: Message, state: FSMContext, point: Point) -> None:
    closed = closed_text(point)
    if closed:
        await state.set_state(None)
        await message.answer(f"{closed} Корзина сохранится, оформить заказ можно будет в рабочее время.")
        return

    text = (message.text or "").strip()
    limit, closing = allowed_minutes(point)
    # Только обычные цифры и не больше трёх: иначе огромное число ломало расчёт времени.
    if not re.fullmatch(r"[0-9]{1,3}", text) or not MIN_MINUTES <= int(text) <= limit:
        note = f" Мы закрываемся в {closing}." if closing else ""
        await message.answer(f"Нужно вписать число минут от {MIN_MINUTES} до {limit} — например, 15 ⏱️{note}")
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


async def customer_label(point: Point, user_id: int) -> str:
    """Подсказка персоналу: можно ли этому клиенту доверять большой заказ."""
    summary = await point.db.customer_summary(user_id)
    if not summary["completed"] and not summary["no_shows"]:
        return "🆕 Новый клиент"
    label = f"Заказов раньше: {summary['completed']}"
    if summary["no_shows"]:
        label += f", ⚠️ неявок: {summary['no_shows']}"
    return label


async def confirm_order(callback: CallbackQuery, state: FSMContext, bot: Bot, point: Point) -> None:
    # Отвечаем сразу, чтобы кнопка не крутилась, пока заказ уходит персоналу.
    await ack(callback)
    data = await state.get_data()
    cart = await get_cart(state, point)
    name, minutes = data.get("customer_name"), data.get("minutes")
    if not cart or not name or not minutes:
        await state.set_state(None)
        await show(
            callback,
            "Корзина оказалась пустой. Выберите, пожалуйста, блюда заново:",
            categories_keyboard(point.menu, cart),
        )
        return

    cart, gone = await drop_unavailable(state, point, cart)
    if gone and not cart:
        await state.set_state(None)
        await show(callback, f"{gone_text(gone)}\n\nВыберите, пожалуйста, что-нибудь другое:",
                   categories_keyboard(point.menu, cart))
        return
    if gone:
        await resend_summary(callback, state, point, gone_text(gone))
        return

    user = callback.from_user
    total = cart_total(point.menu, cart)
    # Клиент должен подтверждать именно ту сумму, которую видит на экране.
    if total != data.get("confirm_total"):
        await resend_summary(callback, state, point, "Состав или цены изменились.")
        return
    sent_at = getattr(callback.message, "date", None)
    if sent_at is None or datetime.now(timezone.utc) - sent_at > CONFIRM_MAX_AGE:
        await resend_summary(callback, state, point, "Этот экран устарел, проверьте заказ ещё раз.")
        return

    # Пока клиент оформлял, точка могла закрыться, а его могли заблокировать.
    problem = closed_text(point) or await order_barrier(point, user.id, total)
    if problem:
        await state.set_state(None)
        await show(callback, f"{problem}\n\n{format_cart_text(point.menu, cart)}", cart_keyboard(point.menu, cart))
        return
    limit, _ = allowed_minutes(point)
    if minutes > limit:
        await state.set_state(OrderStates.waiting_minutes)
        await show(callback, f"К этому времени мы уже закроемся. {minutes_prompt(point)}")
        return

    now = point.timestamp()
    limits = point.config.limits
    order_id = await point.db.create_order(
        user_id=user.id,
        username=user.username,
        customer_name=name,
        items=cart_snapshot(point.menu, cart),
        total=total,
        minutes=minutes,
        customer_label=await customer_label(point, user.id),
        now=now,
        rate_limit=limits.order_create_limit,
        rate_window_seconds=limits.order_create_window_minutes * 60,
    )
    if order_id is None:
        _, retry_after = await point.db.rate_check(
            user.id,
            ORDER_CREATE,
            limits.order_create_limit,
            now,
            limits.order_create_window_minutes * 60,
        )
        await state.set_state(None)
        await show(
            callback,
            f"{order_create_limited(retry_after)}\n\n{format_cart_text(point.menu, cart)}",
            cart_keyboard(point.menu, cart),
        )
        return
    order = await point.db.get_order(order_id)
    try:
        sent = await point.send_to_staff(bot, order_text(point, order), reply_markup=staff_keyboard(point, order))
    except DeliveryError as error:
        # Главное: клиент не должен думать, что заказ принят, если его никто не видел.
        await point.db.transition(order_id, (SENDING,), UNDELIVERED, now, note=str(error)[:200])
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

    await point.db.mark_delivered(order_id, sent.message_id, now)
    # Сначала очищаем корзину: заказ уже передан, и повторное нажатие не должно создать второй.
    await state.clear()
    text = (
        f"Заказ №{order_id} отправлен в «{point.name}» 🙌\n"
        f"Сумма: {format_price(total)}, оплата при получении.\n\n"
        f"Как только точка подтвердит заказ, я напишу, к какому времени он будет готов.\n\n"
        f"Чтобы сделать новый заказ, жми /start"
    )
    try:
        await show(callback, text, client_cancel_keyboard(order_id))
    except Exception as error:  # noqa: BLE001 - заказ уже у персонала, «попробуйте ещё раз» здесь было бы неверно
        point.log.warning("Заказ %s передан, но клиент не получил подтверждение: %s", order_id, error)
    await flush_outbox(point, bot)


async def cancel_order(callback: CallbackQuery, state: FSMContext, point: Point) -> None:
    # Отменяем оформление, но сохраняем то, что уже лежит в корзине.
    cart = await get_cart(state, point)
    await state.clear()
    await state.update_data(cart=cart)
    await show(callback, "Оформление отменено. Корзина сохранена:", cart_keyboard(point.menu, cart))
    await ack(callback)


async def client_cancels_order(callback: CallbackQuery, bot: Bot, point: Point) -> None:
    """Клиент отменяет уже отправленный заказ. Так честный клиент не становится неявкой."""
    parts = callback.data.split(":")
    order = await point.db.get_order(int(parts[2])) if len(parts) == 3 and parts[2].isdecimal() else None
    # Заказ можно отменить только свой: номер в кнопке подделать нельзя, но проверять надо.
    if order is None or order["user_id"] != callback.from_user.id:
        await ack(callback, "Этот заказ уже нельзя отменить", show_alert=True)
        return
    if order["status"] == READY:
        await ack(callback, "Заказ уже готов, отменить его нельзя. Ждём вас!", show_alert=True)
        return

    order_id = order["id"]
    limits = point.config.limits
    result, retry_after = await point.db.cancel_order_by_client(
        order_id,
        callback.from_user.id,
        point.timestamp(),
        limit=limits.order_cancel_limit,
        window_seconds=limits.order_cancel_window_minutes * 60,
        actor_name=order["customer_name"],
        messages=[to_staff(order, f"🙅 Клиент отменил заказ №{order_id}. Готовить не нужно.")],
    )
    if result == "limited":
        await show(callback, order_cancel_limited(retry_after))
        await ack(callback)
        return
    if result != "cancelled":
        await ack(callback, "Этот заказ уже нельзя отменить", show_alert=True)
        return
    await ack(callback)
    await show(callback, f"Заказ №{order_id} отменён. Спасибо, что предупредили!\n\nНовый заказ: /start")
    await refresh_staff_message(point, bot, order_id)
    await flush_outbox(point, bot)


# --- Всё остальное: бот не должен молчать ---


async def fallback_message(message: Message, state: FSMContext) -> None:
    if await state.get_state() == OrderStates.confirm.state:
        await message.answer("Нажмите кнопку под сообщением с заказом или наберите /start, чтобы начать заново.")
        return
    await message.answer("Чтобы сделать заказ, наберите /start")


async def repeated_confirm(callback: CallbackQuery) -> None:
    """Повторное нажатие «Подтвердить», когда заказ уже отправлен. Пугать клиента незачем."""
    await ack(callback)


async def fallback_callback(callback: CallbackQuery) -> None:
    await ack(callback, "Этот экран уже неактуален. Чтобы начать заново, наберите /start", show_alert=True)


def build_client_router() -> Router:
    """Новый набор обработчиков клиента. Порядок важен: срабатывает первый подходящий."""
    router = Router(name="client")
    # Клиентский сценарий работает только в личной переписке, а не в чате сотрудников.
    router.message.filter(F.chat.type == "private")
    router.callback_query.filter(F.message.chat.type == "private")

    # Без согласия с политикой доступно только то, что помечено WITHOUT_CONSENT: сама
    # политика, поддержка и отмена уже сделанного заказа.
    router.message.middleware(ConsentGate())
    router.callback_query.middleware(ConsentGate())

    # Команды идут первыми, чтобы работать даже посреди оформления заказа.
    router.message.register(cmd_start, CommandStart())
    router.message.register(privacy_command, Command("privacy"), flags=WITHOUT_CONSENT)
    router.message.register(support_command, Command("support"), flags=WITHOUT_CONSENT)
    router.message.register(support_message, SupportStates.waiting_message, flags=WITHOUT_CONSENT)
    router.message.register(process_name, OrderStates.waiting_name)
    router.message.register(process_minutes, OrderStates.waiting_minutes)
    router.message.register(fallback_message)

    router.callback_query.register(accept_policy, F.data.startswith(ACCEPT_PREFIX), flags=WITHOUT_CONSENT)
    router.callback_query.register(support_button, F.data == "support", flags=WITHOUT_CONSENT)
    router.callback_query.register(show_promo, F.data == "promo")
    router.callback_query.register(switch_promo, F.data.in_({"promo:on", "promo:off"}))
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
    router.callback_query.register(client_cancels_order, F.data.startswith("co:c:"), flags=WITHOUT_CONSENT)
    router.callback_query.register(repeated_confirm, F.data == "confirm")
    router.callback_query.register(fallback_callback)
    return router
