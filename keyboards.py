# Все кнопки (inline-клавиатуры), которые видит клиент.

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from cart import line_label, make_cart_key, parse_cart_key
from menu import CATEGORIES, DISHES_BY_ID, EXTRAS, category_allows_extras, dishes_by_category
from utils import format_price


def _dish_button_text(dish: dict, qty: int = 0) -> str:
    if len(dish["sizes"]) == 1:
        price_text = format_price(dish["sizes"][0]["price"])
        name = f"{dish['name']} x{qty}" if qty else dish["name"]
        return f"{name} — {price_text}"
    min_price = min(size["price"] for size in dish["sizes"])
    return f"{dish['name']} — от {format_price(min_price)}"


def _cart_button_text(cart: dict) -> str:
    # Зелёная галочка — чтобы клиенту сразу было видно, что в корзине что-то
    # уже лежит, а не искать это глазами в общем списке кнопок.
    return "🛒 Корзина ✅" if cart else "🛒 Корзина"


def categories_keyboard(cart: dict = None) -> InlineKeyboardMarkup:
    """Клавиатура со списком категорий меню."""
    cart = cart or {}
    rows = [[InlineKeyboardButton(text=c["title"], callback_data=f"cat:{c['id']}")] for c in CATEGORIES]
    rows.append([InlineKeyboardButton(text=_cart_button_text(cart), callback_data="cart")])
    rows.append([InlineKeyboardButton(text="🆘 Техподдержка", callback_data="support")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def dishes_keyboard(category_id: str, cart: dict = None) -> InlineKeyboardMarkup:
    """Клавиатура со списком блюд внутри категории.

    Если передана корзина и в категории нет добавок — у блюда всегда ровно
    один "ключ" корзины (один размер, без добавок), поэтому можно честно
    показать "x2" прямо на кнопке блюда, чтобы клиенту было видно, что заказ
    уже добавлен (без этого кнопка после добавления выглядела точно так же,
    как до него, и было непонятно, сработал тап или нет).
    """
    cart = cart or {}
    allows_extras = category_allows_extras(category_id)
    rows = []
    for dish in dishes_by_category(category_id):
        qty = 0
        if not allows_extras and len(dish["sizes"]) == 1:
            qty = cart.get(make_cart_key(dish["id"], 0, []), 0)
        rows.append([InlineKeyboardButton(text=_dish_button_text(dish, qty), callback_data=f"dish:{dish['id']}")])
    rows.append([InlineKeyboardButton(text="⬅️ Категории", callback_data="categories")])
    rows.append([InlineKeyboardButton(text=_cart_button_text(cart), callback_data="cart")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def sizes_keyboard(dish: dict) -> InlineKeyboardMarkup:
    """Клавиатура выбора размера/веса для блюда с несколькими вариантами."""
    rows = [
        [InlineKeyboardButton(text=f"{size['label']} — {format_price(size['price'])}", callback_data=f"size:{dish['id']}:{i}")]
        for i, size in enumerate(dish["sizes"])
    ]
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data=f"cat:{dish['category']}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def extras_keyboard(dish_id: int, size_index: int, selected_extra_ids: list) -> InlineKeyboardMarkup:
    """Клавиатура выбора добавок: тап переключает добавку вкл/выкл."""
    rows = []
    for extra in EXTRAS:
        mark = "✅" if extra["id"] in selected_extra_ids else "➕"
        text = f"{mark} {extra['name']} (+{format_price(extra['price'])})"
        rows.append([InlineKeyboardButton(text=text, callback_data=f"extra:{dish_id}:{size_index}:{extra['id']}")])
    rows.append([InlineKeyboardButton(text="🛒 Добавить в корзину", callback_data="extras_done")])
    category_id = DISHES_BY_ID[dish_id]["category"]
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data=f"cat:{category_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def cart_keyboard(cart: dict) -> InlineKeyboardMarkup:
    """Клавиатура корзины: для каждой позиции — название и кнопки ➖ / ➕ / ❌."""
    rows = []
    for key, qty in cart.items():
        dish_id, size_index, extra_ids = parse_cart_key(key)
        label = line_label(dish_id, size_index, extra_ids)
        rows.append([InlineKeyboardButton(text=f"{label} x{qty}", callback_data="noop")])
        rows.append(
            [
                InlineKeyboardButton(text="➖", callback_data=f"dec:{key}"),
                InlineKeyboardButton(text="➕", callback_data=f"inc:{key}"),
                InlineKeyboardButton(text="❌ Убрать", callback_data=f"remove:{key}"),
            ]
        )
    if cart:
        rows.append([InlineKeyboardButton(text="✅ Оформить заказ", callback_data="checkout")])
    rows.append([InlineKeyboardButton(text="⬅️ Категории", callback_data="categories")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def name_keyboard(saved_name: str) -> InlineKeyboardMarkup:
    """Клавиатура на экране ввода имени: кнопка быстро подставить имя из прошлого заказа."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"✅ Это я, «{saved_name}»", callback_data="use_saved_name")],
        ]
    )


def confirm_keyboard() -> InlineKeyboardMarkup:
    """Клавиатура финального подтверждения заказа."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✅ Подтвердить заказ", callback_data="confirm")],
            [InlineKeyboardButton(text="❌ Отменить", callback_data="cancel_order")],
        ]
    )
