# Вся логика бота: категории -> блюда -> размер -> добавки, корзина, оформление заказа.

from datetime import datetime, timedelta

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from cart import format_cart_text, items_summary_text, line_label, make_cart_key, cart_total
from config import DEV_CHAT_ID, STAFF_CHAT_ID
from database import get_saved_name, save_customer_name, save_order
from keyboards import cart_keyboard, categories_keyboard, confirm_keyboard, dishes_keyboard, extras_keyboard, name_keyboard, sizes_keyboard
from menu import CATEGORY_BY_ID, DISHES_BY_ID, category_allows_extras
from utils import format_price, safe_edit_reply_markup, safe_edit_text

router = Router()


class OrderStates(StatesGroup):
    """Шаги оформления заказа: сначала имя, потом время приезда, потом подтверждение."""

    waiting_name = State()
    waiting_minutes = State()
    confirm = State()


class SupportStates(StatesGroup):
    waiting_message = State()


# --- Вспомогательные функции для работы с корзиной ---
# Корзину (и текущую "сборку" блюда с добавками) храним прямо в FSMContext —
# данные, привязанные к конкретному клиенту. Отдельная база тут не нужна.

async def get_cart(state: FSMContext) -> dict:
    data = await state.get_data()
    return data.get("cart", {})


async def set_cart(state: FSMContext, cart: dict) -> None:
    await state.update_data(cart=cart)


async def add_cart_line(state: FSMContext, dish_id: int, size_index: int, extra_ids: list) -> str:
    """Добавляет позицию в корзину (или увеличивает количество для уже такой же). Возвращает подпись позиции."""
    cart = await get_cart(state)
    key = make_cart_key(dish_id, size_index, extra_ids)
    cart[key] = cart.get(key, 0) + 1
    await set_cart(state, cart)
    return line_label(dish_id, size_index, extra_ids)


async def finish_selection(callback: CallbackQuery, state: FSMContext, dish_id: int, size_index: int) -> None:
    """Либо показывает экран добавок, либо сразу кладёт блюдо в корзину (если добавки в этой категории не предусмотрены)."""
    dish = DISHES_BY_ID[dish_id]
    if category_allows_extras(dish["category"]):
        await state.update_data(building={"dish_id": dish_id, "size_index": size_index, "extras": []})
        size = dish["sizes"][size_index]
        title = dish["name"] + (f" ({size['label']})" if size["label"] else "")
        await safe_edit_text(
            callback.message,
            f"{title}\n\nВыберите добавки (можно несколько или ни одной) и нажмите «Готово»:",
            reply_markup=extras_keyboard(dish_id, size_index, []),
        )
        await callback.answer()
    else:
        label = await add_cart_line(state, dish_id, size_index, [])
        category = CATEGORY_BY_ID[dish["category"]]
        cart = await get_cart(state)
        await safe_edit_text(callback.message, category["title"], reply_markup=dishes_keyboard(dish["category"], cart))
        await callback.answer(f"Добавлено: {label}")


# --- Старт ---

@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer(
        "Привет! Это бот для предварительного заказа шаурмы в «Шаурма у дома» 🌯\n\nВыберите категорию:",
        reply_markup=categories_keyboard(),
    )


# --- Техподдержка ---
# Обработчик команды /support зарегистрирован раньше обработчиков имени/минут
# (process_name, process_minutes), чтобы он перехватывал команду, даже если
# клиент в этот момент находится в середине оформления заказа.

@router.message(Command("support"))
async def support_command(message: Message, state: FSMContext) -> None:
    await state.set_state(SupportStates.waiting_message)
    await message.answer(
        "Опишите проблему одним сообщением — я передам её в техподдержку.\n"
        "Чтобы отменить, наберите /start."
    )


@router.callback_query(F.data == "support")
async def support_button(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(SupportStates.waiting_message)
    await safe_edit_text(
        callback.message,
        "Опишите проблему одним сообщением — я передам её в техподдержку.\n"
        "Чтобы отменить, наберите /start.",
    )
    await callback.answer()


@router.message(SupportStates.waiting_message)
async def support_message(message: Message, state: FSMContext, bot: Bot) -> None:
    text = (message.text or "").strip()
    if not text:
        await message.answer("Пожалуйста, опишите проблему текстом:")
        return

    user = message.from_user
    report_text = (
        f"🆘 Сообщение в техподдержку\n\n"
        f"От: {user.full_name} (@{user.username or 'без username'}, id {user.id})\n\n"
        f"{text}"
    )
    await bot.send_message(DEV_CHAT_ID, report_text)

    await state.set_state(None)
    await message.answer("Спасибо! Сообщение отправлено в техподдержку.\n\nЧтобы вернуться в меню, наберите /start")


# --- Категории и блюда ---

@router.callback_query(F.data == "categories")
async def show_categories(callback: CallbackQuery, state: FSMContext) -> None:
    await state.update_data(building=None)
    cart = await get_cart(state)
    await safe_edit_text(callback.message, "Выберите категорию:", reply_markup=categories_keyboard(cart))
    await callback.answer()


@router.callback_query(F.data.startswith("cat:"))
async def show_category_items(callback: CallbackQuery, state: FSMContext) -> None:
    await state.update_data(building=None)
    category_id = callback.data.split(":", 1)[1]
    category = CATEGORY_BY_ID[category_id]
    cart = await get_cart(state)
    await safe_edit_text(callback.message, category["title"], reply_markup=dishes_keyboard(category_id, cart))
    await callback.answer()


@router.callback_query(F.data.startswith("dish:"))
async def show_dish(callback: CallbackQuery, state: FSMContext) -> None:
    dish_id = int(callback.data.split(":")[1])
    dish = DISHES_BY_ID[dish_id]
    if len(dish["sizes"]) == 1:
        await finish_selection(callback, state, dish_id, 0)
    else:
        await safe_edit_text(callback.message, f"{dish['name']} — выберите размер:", reply_markup=sizes_keyboard(dish))
        await callback.answer()


@router.callback_query(F.data.startswith("size:"))
async def choose_size(callback: CallbackQuery, state: FSMContext) -> None:
    _, dish_id_str, size_index_str = callback.data.split(":")
    await finish_selection(callback, state, int(dish_id_str), int(size_index_str))


# --- Добавки ---

@router.callback_query(F.data.startswith("extra:"))
async def toggle_extra(callback: CallbackQuery, state: FSMContext) -> None:
    _, dish_id_str, size_index_str, extra_id_str = callback.data.split(":")
    extra_id = int(extra_id_str)

    data = await state.get_data()
    building = data.get("building") or {}
    extras = building.get("extras", [])
    if extra_id in extras:
        extras.remove(extra_id)
    else:
        extras.append(extra_id)
    building["extras"] = extras
    await state.update_data(building=building)

    await safe_edit_reply_markup(
        callback.message,
        reply_markup=extras_keyboard(int(dish_id_str), int(size_index_str), extras),
    )
    await callback.answer()


@router.callback_query(F.data == "extras_done")
async def finish_extras(callback: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    building = data.get("building") or {}
    dish_id = building.get("dish_id")
    if dish_id is None:
        await callback.answer()
        return

    size_index = building["size_index"]
    extras = building.get("extras", [])
    label = await add_cart_line(state, dish_id, size_index, extras)
    await state.update_data(building=None)

    dish = DISHES_BY_ID[dish_id]
    category = CATEGORY_BY_ID[dish["category"]]
    cart = await get_cart(state)
    await safe_edit_text(callback.message, category["title"], reply_markup=dishes_keyboard(dish["category"], cart))
    await callback.answer(f"Добавлено: {label}")


# --- Корзина ---

@router.callback_query(F.data == "cart")
async def show_cart(callback: CallbackQuery, state: FSMContext) -> None:
    cart = await get_cart(state)
    await safe_edit_text(callback.message, format_cart_text(cart), reply_markup=cart_keyboard(cart))
    await callback.answer()


@router.callback_query(F.data.startswith("inc:"))
async def inc_item(callback: CallbackQuery, state: FSMContext) -> None:
    key = callback.data.split(":", 1)[1]
    cart = await get_cart(state)
    cart[key] = cart.get(key, 0) + 1
    await set_cart(state, cart)
    await safe_edit_text(callback.message, format_cart_text(cart), reply_markup=cart_keyboard(cart))
    await callback.answer()


@router.callback_query(F.data.startswith("dec:"))
async def dec_item(callback: CallbackQuery, state: FSMContext) -> None:
    key = callback.data.split(":", 1)[1]
    cart = await get_cart(state)
    if key in cart:
        cart[key] -= 1
        if cart[key] <= 0:
            del cart[key]
    await set_cart(state, cart)
    await safe_edit_text(callback.message, format_cart_text(cart), reply_markup=cart_keyboard(cart))
    await callback.answer()


@router.callback_query(F.data.startswith("remove:"))
async def remove_item(callback: CallbackQuery, state: FSMContext) -> None:
    key = callback.data.split(":", 1)[1]
    cart = await get_cart(state)
    cart.pop(key, None)
    await set_cart(state, cart)
    await safe_edit_text(callback.message, format_cart_text(cart), reply_markup=cart_keyboard(cart))
    await callback.answer()


@router.callback_query(F.data == "noop")
async def noop(callback: CallbackQuery) -> None:
    # Кнопка-надпись с названием позиции в корзине, на неё нажимать не нужно
    await callback.answer()


# --- Оформление заказа ---

@router.callback_query(F.data == "checkout")
async def checkout(callback: CallbackQuery, state: FSMContext) -> None:
    cart = await get_cart(state)
    if not cart:
        await callback.answer("Корзина пуста", show_alert=True)
        return
    await state.set_state(OrderStates.waiting_name)

    saved_name = get_saved_name(callback.from_user.id)
    if saved_name:
        await safe_edit_text(
            callback.message,
            "Как вас зовут? Можно использовать имя из прошлого заказа или написать новое:",
            reply_markup=name_keyboard(saved_name),
        )
    else:
        await safe_edit_text(callback.message, "Как вас зовут? Напишите имя для заказа:")
    await callback.answer()


@router.callback_query(F.data == "use_saved_name", OrderStates.waiting_name)
async def use_saved_name(callback: CallbackQuery, state: FSMContext) -> None:
    """Клиент нажал кнопку "Это я, «Имя»" — подставляем сохранённое имя, не спрашивая заново."""
    saved_name = get_saved_name(callback.from_user.id)
    if not saved_name:
        await callback.answer()
        return
    await state.update_data(customer_name=saved_name)
    await state.set_state(OrderStates.waiting_minutes)
    await safe_edit_text(callback.message, "Через сколько минут вы будете? Введите число (например, 15):")
    await callback.answer()


@router.message(OrderStates.waiting_name)
async def process_name(message: Message, state: FSMContext) -> None:
    name = (message.text or "").strip()
    if not name:
        await message.answer("Пожалуйста, введите имя текстом:")
        return
    # Запоминаем имя для следующих заказов этого клиента (перезаписывает старое, если было).
    save_customer_name(message.from_user.id, name)
    await state.update_data(customer_name=name)
    await state.set_state(OrderStates.waiting_minutes)
    await message.answer("Через сколько минут вы будете? Введите число (например, 15):")


@router.message(OrderStates.waiting_minutes)
async def process_minutes(message: Message, state: FSMContext) -> None:
    text = (message.text or "").strip()
    if not text.isdigit() or int(text) <= 0:
        await message.answer("Нужно вписать число минут — например, 15 ⏱️")
        return

    minutes = int(text)
    await state.update_data(minutes=minutes)
    await state.set_state(OrderStates.confirm)

    data = await state.get_data()
    cart = data.get("cart", {})
    ready_time = (datetime.now() + timedelta(minutes=minutes)).strftime("%H:%M")
    summary = (
        f"Проверьте заказ:\n\n"
        f"{format_cart_text(cart)}\n\n"
        f"Имя: {data['customer_name']}\n"
        f"Приедете через: {minutes} мин. (в {ready_time})\n\n"
        f"Всё верно?"
    )
    await message.answer(summary, reply_markup=confirm_keyboard())


@router.callback_query(F.data == "confirm", OrderStates.confirm)
async def confirm_order(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    data = await state.get_data()
    cart = data.get("cart", {})
    total = cart_total(cart)
    items_text = items_summary_text(cart)
    minutes = data["minutes"]
    ready_time = (datetime.now() + timedelta(minutes=minutes)).strftime("%H:%M")

    save_order(
        user_id=callback.from_user.id,
        username=callback.from_user.username or "—",
        customer_name=data["customer_name"],
        items_text=items_text,
        total_price=total,
        minutes=minutes,
    )

    staff_text = (
        f"Новый заказ!\n\n"
        f"Клиент: {data['customer_name']} (@{callback.from_user.username or 'без username'})\n"
        f"Состав: {items_text}\n"
        f"Сумма: {format_price(total)}\n"
        f"Приедет через: {minutes} мин."
    )
    await bot.send_message(STAFF_CHAT_ID, staff_text)

    await safe_edit_text(
        callback.message,
        f"Спасибо за заказ, ваш заказ принят! Ждём вас через {minutes} мин. (в {ready_time}) 🙌\n\n"
        f"{format_cart_text(cart, header='Ваш заказ:')}\n\n"
        f"Чтобы сделать новый заказ, жми /start",
    )
    await state.clear()
    await callback.answer()


@router.callback_query(F.data == "cancel_order")
async def cancel_order(callback: CallbackQuery, state: FSMContext) -> None:
    # Отменяем оформление, но сохраняем то, что уже лежит в корзине
    cart = await get_cart(state)
    await state.clear()
    await set_cart(state, cart)
    await safe_edit_text(callback.message, "Оформление отменено. Корзина сохранена:", reply_markup=cart_keyboard(cart))
    await callback.answer()
