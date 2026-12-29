"""Кнопки, которые видит клиент. Меню всегда приходит параметром: у каждой точки своё."""

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.cart import format_price, line_label, make_cart_key
from app.marketing import PROMO_BUTTON
from app.menu import Dish, Menu
from app.stoplist import dish_is_stopped, extra_item, size_is_stopped


def _button(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def _dish_button_text(dish: Dish, qty: int = 0) -> str:
    if len(dish.sizes) == 1:
        name = f"{dish.name} x{qty}" if qty else dish.name
        return f"{name} — {format_price(dish.sizes[0].price)}"
    return f"{dish.name} — от {format_price(min(size.price for size in dish.sizes))}"


def _cart_button_text(cart: dict) -> str:
    # Галочка показывает, что в корзине уже что-то есть.
    return "🛒 Корзина ✅" if cart else "🛒 Корзина"


def categories_keyboard(menu: Menu, cart: dict | None = None) -> InlineKeyboardMarkup:
    rows = [[_button(category.title, f"cat:{category.id}")] for category in menu.categories.values()]
    rows.append([_button(_cart_button_text(cart or {}), "cart")])
    rows.append([_button(PROMO_BUTTON, "promo")])
    rows.append([_button("🆘 Техподдержка", "support")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def promo_keyboard(opted_out: bool) -> InlineKeyboardMarkup:
    """Экран «Уведомления об акциях»: кнопка предлагает противоположное тому, что включено сейчас."""
    switch = _button("🔔 Получать", "promo:on") if opted_out else _button("🔕 Не получать", "promo:off")
    return InlineKeyboardMarkup(inline_keyboard=[[switch], [_button("⬅️ Категории", "categories")]])


def promo_return_keyboard() -> InlineKeyboardMarkup:
    """Кнопка под подтверждением отписки: по ней можно вернуться к подписке."""
    return InlineKeyboardMarkup(inline_keyboard=[[_button(PROMO_BUTTON, "promo")]])


def dishes_keyboard(
    menu: Menu, category_id: str, cart: dict | None = None, stopped: set[str] | None = None
) -> InlineKeyboardMarkup:
    """Список блюд. Если у блюда один вариант без добавок, показываем количество прямо на кнопке."""
    cart = cart or {}
    stopped = stopped or set()
    allows_extras = menu.categories[category_id].allows_extras
    rows = []
    for dish in menu.dishes_in(category_id):
        qty = 0
        if not allows_extras and len(dish.sizes) == 1:
            qty = cart.get(make_cart_key(dish.id, 0, []), 0)
        text = f"🚫 {dish.name} — нет в наличии" if dish_is_stopped(dish, stopped) else _dish_button_text(dish, qty)
        rows.append([_button(text, f"dish:{dish.id}")])
    rows.append([_button("⬅️ Категории", "categories")])
    rows.append([_button(_cart_button_text(cart), "cart")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def sizes_keyboard(dish: Dish, stopped: set[str] | None = None) -> InlineKeyboardMarkup:
    stopped = stopped or set()
    rows = []
    for index, size in enumerate(dish.sizes):
        if size_is_stopped(dish, index, stopped):
            text = f"🚫 {size.label} — нет в наличии"
        else:
            text = f"{size.label} — {format_price(size.price)}"
        rows.append([_button(text, f"size:{dish.id}:{index}")])
    rows.append([_button("⬅️ Назад", f"cat:{dish.category}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def extras_keyboard(
    menu: Menu, dish_id: int, size_index: int, selected: list[int], stopped: set[str] | None = None
) -> InlineKeyboardMarkup:
    """Выбор добавок: нажатие включает или выключает добавку."""
    stopped = stopped or set()
    rows = []
    for extra in menu.extras_for(dish_id):
        if extra_item(extra.id) in stopped:
            text = f"🚫 {extra.name} — нет в наличии"
        else:
            mark = "✅" if extra.id in selected else "➕"
            text = f"{mark} {extra.name} (+{format_price(extra.price)})"
        rows.append([_button(text, f"extra:{dish_id}:{size_index}:{extra.id}")])
    rows.append([_button("🛒 Добавить в корзину", f"extras_done:{dish_id}:{size_index}")])
    rows.append([_button("⬅️ Назад", f"cat:{menu.dishes[dish_id].category}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def cart_keyboard(menu: Menu, cart: dict) -> InlineKeyboardMarkup:
    """Корзина: у каждой позиции название и кнопки ➖ ➕ ❌."""
    rows = []
    for key, qty in cart.items():
        rows.append([_button(f"{line_label(menu, key)} x{qty}", "noop")])
        rows.append([_button("➖", f"dec:{key}"), _button("➕", f"inc:{key}"), _button("❌ Убрать", f"remove:{key}")])
    if cart:
        rows.append([_button("✅ Оформить заказ", "checkout")])
    rows.append([_button("⬅️ Категории", "categories")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def name_keyboard(saved_name: str) -> InlineKeyboardMarkup:
    """Кнопка, чтобы быстро подставить имя из прошлого заказа."""
    return InlineKeyboardMarkup(inline_keyboard=[[_button(f"✅ Это я, «{saved_name}»", "use_saved_name")]])


def confirm_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [_button("✅ Подтвердить заказ", "confirm")],
            [_button("❌ Отменить", "cancel_order")],
        ]
    )


def unblock_keyboard(user_id: int) -> InlineKeyboardMarkup:
    """Для менеджера: снять с клиента блокировку за неявки."""
    return InlineKeyboardMarkup(inline_keyboard=[[_button("Разблокировать клиента", f"m:ub:{user_id}")]])
